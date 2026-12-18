# app/api/human.py - CORREÇÃO PARA USAR O HELPER DE DATAS
from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from typing import Optional
from app.core.atendimento import CAMPOS_SEM_POSSE, campos_de_posse, modo_do_contato
from app.services.sessao_service import SessaoService
from app.services.mensagem_service import MensagemService
from app.services.contato_service import ContatoService
from app.services.fila_humana_service import FilaHumanaService
from app.core.database import db
from app.core.canal import canal_de
from app.core import janela
from app.core.whatsapp_api import WhatsAppAPI
from app.utils.helpers import now_utc, now_utc_naive, format_iso_brasilia
from bson import ObjectId
from datetime import datetime, timedelta
import logging


def _ultima_do(ultima_msg, sessao):
    return ultima_msg.get(str(sessao["_id"])) or {}


def _ultima_e_do_cliente(ultima_msg, sessao) -> bool:
    """A conversa parou numa fala do cliente: ninguem respondeu ainda."""
    return _ultima_do(ultima_msg, sessao).get("direcao") == "recebida"


def _espera_desde(ultima_msg, sessao):
    """Quando o cliente falou pela ultima vez, se ainda nao houve resposta."""
    u = _ultima_do(ultima_msg, sessao)
    if u.get("direcao") != "recebida" or not u.get("quando"):
        return None
    return format_iso_brasilia(u["quando"])


router = APIRouter()
logger = logging.getLogger(__name__)

SETORES_VALIDOS = {
    "atendimento": "Atendimento",
    "financeiro": "Financeiro",
    "comercial": "Comercial",
    "ouvidoria": "Ouvidoria",
    "tecnico": "Técnico",
    "rh": "RH",
    "qualidade": "Qualidade",
}

SETOR_PARA_TIPO_TICKET = {
    "atendimento": "atendimento",
    "financeiro": "pedido",
    "comercial": "trocas",
    "ouvidoria": "reclamacao",
    "tecnico": "impressao",
    "rh": "curriculo",
    "qualidade": "reclamacao",
}

class MensagemRequest(BaseModel):
    mensagem: str
    atendente_nome: Optional[str] = "Atendente"
    # Perfil de quem respondeu ("Administrativo", "Vendedor"...). Fica
    # SÓ no histórico interno — nunca vai para o cliente. Ver o comentário
    # em get_historico_sessao.
    atendente_perfil: Optional[str] = None
    # wamid da mensagem que o atendente está respondendo. Opcional: sem
    # ele a mensagem sai solta, como sempre saiu.
    responder_a: Optional[str] = None
    # Quem está respondendo. Com ele a posse fica no id do usuário; sem
    # ele o backend cai no nome, para a conversa nunca ficar sem dono.
    atendente_id: Optional[str] = None

class MensagemMidiaRequest(BaseModel):
    tipo_midia: str
    midia_url: str
    legenda: Optional[str] = None
    nome_arquivo: Optional[str] = None
    atendente_nome: Optional[str] = "Atendente"

class IniciarConversaRequest(BaseModel):
    telefone: str
    mensagem: str
    atendente_nome: Optional[str] = "Atendente"

class TransferirSetorRequest(BaseModel):
    setor: str
    atendente_nome: Optional[str] = "Atendente"
    avisar_cliente: Optional[bool] = True

# ============================================
# LISTAR TODAS AS SESSÕES
# ============================================
@router.get("/sessoes")
async def listar_todas_sessoes(search: Optional[str] = None):
    try:
        sessao_service = SessaoService()
        # Antes: ordenava por data_inicio (data de CRIAÇÃO da sessão). Grupos
        # são criados uma vez e reaproveitados pra sempre, então com o tempo
        # a data_inicio deles ficava velha e o corte de 150 mais recentes
        # (por criação) empurrava os grupos pra fora da lista - sumiam do
        # painel mesmo com mensagem chegando todo dia. Ordenar por
        # ultima_interacao (atividade real) resolve isso pra grupos e
        # conversas antigas que voltaram a ficar ativas.
        # `arquivada` entrou em 25/11: conversa parada sai da lista ativa
        # em vez de ser apagada. O filtro usa $ne porque a esmagadora
        # maioria dos documentos nao tem o campo.
        sessoes = await db.db.sessoes.find(
            {"arquivada": {"$ne": True}}
        ).sort("ultima_interacao", -1).to_list(length=150)
        # QUEM ESTA ESPERANDO DE VERDADE (17/12/2026, pedido do Pablo)
        #
        # `aguardando_atendente` so vira True quando a PEPER transfere.
        # Medicao de hoje: 9 conversas com o cliente falando por ultimo e
        # apenas 5 marcadas assim. Quatro pessoas esperando sem o painel
        # avisar ninguem - uma delas havia 4h38.
        #
        # Tentei deduzir de `ultima_entrada_cliente_em` contra
        # `ultima_interacao`, que sairia de graca: erra em 13 de 41,
        # porque `ultima_interacao` tambem anda por coisas que nao sao
        # mensagem. Entao a pergunta e respondida onde ela vive - qual
        # foi a ultima mensagem, e de que lado.
        #
        # Uma agregacao para a lista inteira, nao uma consulta por linha.
        ids_sessoes = [str(s["_id"]) for s in sessoes]
        ultima_msg = {}
        try:
            async for doc in db.db.mensagens.aggregate([
                {"$match": {"sessao_id": {"$in": ids_sessoes}}},
                {"$sort": {"data_hora": -1}},
                {"$group": {
                    "_id": "$sessao_id",
                    "direcao": {"$first": "$direcao"},
                    "quando": {"$first": "$data_hora"},
                }},
            ]):
                ultima_msg[doc["_id"]] = doc
        except Exception as e:  # noqa: BLE001
            # Sem isto a fila perde a prioridade, nao a lista.
            logger.warning("Nao consegui medir quem esta sem resposta: %s", e)

        resultado = []
        for sessao in sessoes:
            contato_id = sessao.get("contato_id")
            contato = None

            if contato_id:
                try:
                    contato = await db.db.contatos.find_one({"_id": ObjectId(contato_id)})
                except:
                    contato = None

            if sessao.get("is_group"):
                # Nome do grupo vem do contato (chat_name do WhatsApp), não
                # do "Grupo <identificador>" salvo na sessão na criação -
                # esse é só um fallback pra quando o contato não existe.
                nome_cliente = (contato.get("nome") if contato else None) or sessao.get("cliente_nome") or "Grupo"
            else:
                nome_cliente = sessao.get("cliente_nome") or (contato.get("nome") if contato else "Desconhecido")

            resultado.append({
                "sessao_id": str(sessao["_id"]),
                "cliente": nome_cliente,
                "telefone": sessao.get("identificador") if sessao.get("is_group") else (contato.get("telefone") if contato else "Desconhecido"),
                "status": sessao.get("status"),
                "estado_atual": sessao.get("estado_atual"),
                "setor_responsavel": sessao.get("setor_responsavel"),
                "aguardando_atendente": sessao.get("aguardando_atendente", False),
                # Desde quando o cliente está esperando resposta - diferente
                # de ultima_interacao (última mensagem, seja de quem for).
                # É o que o badge vermelho do painel deve mostrar.
                "aguardando_desde": format_iso_brasilia(sessao.get("aguardando_desde")) if sessao.get("aguardando_desde") else None,
                "data_inicio": format_iso_brasilia(sessao.get("data_inicio")),
                "ultima_interacao": format_iso_brasilia(sessao.get("ultima_interacao")),
                "is_group": sessao.get("is_group", False),
                "iniciada_por_atendente": sessao.get("iniciada_por_atendente", False),
                # --- campos de 25/11: a Caixa de Entrada precisa deles.
                # `contato_id` nao era devolvido, e sem ele o painel do
                # contato (modo de atendimento, etiquetas, notas) nao tem
                # como saber de quem esta falando.
                "contato_id": str(contato["_id"]) if contato else None,
                # Foto ja gravada, sem renovar: renovar aqui seria uma
                # chamada a Z-API POR LINHA da lista. A ficha do contato
                # (aberta de uma em uma) e quem renova.
                "foto_url": (contato or {}).get("foto_url"),
                # A janela de 24h da Meta. O painel precisa dela ANTES de
                # o atendente digitar — depois do erro já é tarde, a
                # mensagem aparece escrita na tela e o cliente não recebe.
                "janela": janela.estado(sessao, canal_de(sessao, contato)),
                "atendimento": modo_do_contato(contato),
                "etiquetas": (contato or {}).get("etiquetas", []),
                # QUEM E O DONO (17/12/2026)
                # `campos_de_posse` grava `posse_de`; `atendente_id` so e
                # escrito em um caminho. Lendo so o segundo, o painel via
                # dono=None em 33 de 33 sessoes e nao mostrava quem estava
                # atendendo, mesmo tendo a informacao.
                "dono": sessao.get("posse_de") or sessao.get("atendente_id"),
                "lida_por": sessao.get("lida_por") or {},
                # A BOLA ESTA COM A LOJA?
                # True = a ultima mensagem da conversa e do CLIENTE. E o que
                # manda a conversa para o topo da fila no painel, e `desde` e o
                # relogio que diz ha quanto tempo ele espera.
                "sem_resposta": _ultima_e_do_cliente(ultima_msg, sessao),
                "sem_resposta_desde": _espera_desde(ultima_msg, sessao),
                "posse_expira_em": format_iso_brasilia(sessao.get("posse_expira_em")) if sessao.get("posse_expira_em") else None,
                "pasta": sessao.get("pasta", "entrada"),
            })

        # A busca do painel manda "search" pra essa mesma rota há tempos,
        # mas nunca era lida aqui - o campo simplesmente não filtrava
        # nada. Como o nome já vem resolvido do contato (join feito
        # acima), filtra em Python em vez de tentar isso via query Mongo.
        if search and search.strip():
            termo = search.strip().lower()
            resultado = [
                r for r in resultado
                if termo in (r["cliente"] or "").lower() or termo in (r["telefone"] or "").lower()
            ]

        return {"sucesso": True, "sessoes": resultado}
    except Exception as e:
        logger.error(f"Erro ao listar sessões: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# ATENDENTE INICIA A CONVERSA (fala primeiro com o cliente)
# ============================================
@router.post("/sessoes/iniciar")
async def iniciar_conversa_atendente(request: IniciarConversaRequest):
    """
    Atendente manda a PRIMEIRA mensagem para um cliente (a Peper nunca
    falou com ele nessa sessão, ou o atendente quer puxar assunto antes).
    Sem isso, assim que o cliente respondesse o bot tomava conta da
    conversa como se fosse uma sessão normal. Aqui a sessão fica com o
    bot suspenso por 30min - mesma janela usada em outras regras do
    painel - e volta sozinha ao normal automático se ninguém mexer.
    """
    try:
        telefone = ''.join(filter(str.isdigit, request.telefone))
        if len(telefone) >= 10 and not telefone.startswith('55'):
            telefone = '55' + telefone
        if len(telefone) < 10:
            raise HTTPException(status_code=400, detail="Telefone inválido")

        if not request.mensagem or not request.mensagem.strip():
            raise HTTPException(status_code=400, detail="Mensagem não pode ser vazia")

        contato_service = ContatoService()
        sessao_service = SessaoService()
        whatsapp = WhatsAppAPI()

        # Confirma com a própria Z-API qual é a grafia real desse número no
        # WhatsApp (com/sem 9º dígito) antes de buscar/criar o contato -
        # elimina duplicidade quando o atendente digita o número numa
        # grafia diferente da que já está salva.
        telefone = await whatsapp.resolver_telefone_whatsapp(telefone)

        contato = await contato_service.get_or_create_contato(telefone=telefone)
        sessao = await sessao_service.get_or_create_sessao(contato["id"], is_group=False, identificador=telefone)

        sucesso = await whatsapp.send_text(telefone, request.mensagem)
        if not sucesso:
            raise HTTPException(status_code=502, detail="Falha ao enviar mensagem pelo WhatsApp")

        # A conversa nasce em POSSE de quem a iniciou — o mesmo mecanismo
        # usado quando o atendente responde uma conversa da fila. Antes
        # existia um campo só para este caso (`bot_suspenso_ate`), e quem
        # assumia uma conversa já aberta não ganhava proteção nenhuma: o
        # bot podia atropelar o atendente no meio do atendimento.
        posse = campos_de_posse(request.atendente_nome)

        # setor_responsavel ficava None (valor de sessão nova criada por
        # get_or_create_sessao) e, aos olhos do limpeza_worker, isso era
        # igual a uma sessão de funil abandonada. Só setar o setor resolve.
        await sessao_service.atualizar_sessao(sessao["id"], {
            **posse,
            "iniciada_por_atendente": True,
            "human_response_sent": True,
            "aguardando_atendente": False,
            "atendente_id": request.atendente_nome,
            "pasta": "entrada",
            "atendido_por": "humano",
            "setor_responsavel": sessao.get("setor_responsavel") or "atendimento"
        })

        mensagem_data = {
            "sessao_id": sessao["id"],
            "contato_id": contato["id"],
            "direcao": "enviada",
            "sender": "human",
            "tipo": "texto",
            "conteudo": request.mensagem,
            "data_hora": now_utc(),
            "respondida": True,
            "atendente": request.atendente_nome
        }
        await db.db.mensagens.insert_one(mensagem_data)

        return {
            "sucesso": True,
            "sessao_id": sessao["id"],
            "contato": {"id": contato["id"], "nome": contato.get("nome"), "telefone": telefone},
            "posse_expira_em": posse["posse_expira_em"].isoformat()
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao iniciar conversa: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# LISTAR SESSÕES ABERTAS
# ============================================
@router.get("/sessoes/abertas")
async def get_sessoes_abertas():
    try:
        sessao_service = SessaoService()
        sessions = await sessao_service.listar_sessoes_abertas()
        return {"sucesso": True, "sessoes": sessions}
    except Exception as e:
        logger.error(f"Erro ao listar sessões abertas: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# BUSCAR UMA SESSÃO ESPECÍFICA
# ============================================
@router.get("/sessoes/{session_id}")
async def buscar_sessao(session_id: str):
    try:
        sessao_service = SessaoService()
        sessao = await sessao_service.get_sessao_por_id(session_id)
        if not sessao:
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        return {"sucesso": True, "sessao": sessao}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao buscar sessão: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# HISTÓRICO DE MENSAGENS DA SESSÃO
# ============================================
@router.get("/sessoes/{session_id}/mensagens")
async def get_sessao_mensagens(session_id: str):
    try:
        sessao_service = SessaoService()
        messages = await sessao_service.get_historico_sessao(session_id)
        return {"sucesso": True, "mensagens": messages}
    except Exception as e:
        logger.error(f"Erro ao buscar histórico: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# ENVIAR MENSAGEM DE TEXTO
# ============================================
async def _barrar_fora_da_janela(session_id: str) -> None:
    """
    Recusa o envio quando a janela de 24h da Meta já fechou.

    Acontece ANTES de chamar a Meta de propósito. Se deixássemos a Meta
    recusar, `meta_cloud_api._post` devolveria None e o painel mostraria
    só "falha ao enviar", sem dizer que o problema é a janela nem o que
    fazer a respeito. O atendente tentaria de novo, e de novo.
    """
    try:
        consulta = {"_id": ObjectId(session_id)} if len(str(session_id)) == 24 else {"_id": session_id}
        sessao = await db.db.sessoes.find_one(consulta)
    except Exception:  # noqa: BLE001
        return  # não dá para checar: deixa seguir e a Meta decide
    if not sessao:
        return
    contato = None
    if sessao.get("contato_id"):
        try:
            contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
        except Exception:  # noqa: BLE001
            contato = None
    situacao = janela.estado(sessao, canal_de(sessao, contato))
    if situacao.get("pode_texto_livre"):
        return
    raise HTTPException(
        status_code=409,
        detail={
            "erro": "janela_fechada",
            "mensagem": situacao.get("motivo"),
            "expirou_em": situacao.get("expirou_em"),
            "saida": "Use um template aprovado para reabrir a conversa.",
        },
    )


@router.post("/sessoes/{session_id}/enviar")
async def enviar_mensagem_humana(session_id: str, request: MensagemRequest):
    try:
        await _barrar_fora_da_janela(session_id)
        sessao_service = SessaoService()
        result = await sessao_service.enviar_mensagem_humana(
            session_id,
            request.mensagem,
            request.atendente_nome,
            request.atendente_perfil,
            responder_a=request.responder_a,
            atendente_id=request.atendente_id,
        )
        # Antes: sempre retornava 200 mesmo quando o WhatsApp recusou o envio
        # (result["success"] = False), e o painel tratava qualquer resposta
        # como sucesso. Resultado: atendente via a mensagem "enviada" no
        # histórico e o cliente nunca recebia nada, sem nenhum aviso.
        if not result.get("success", False):
            raise HTTPException(status_code=502, detail=result.get("error") or result.get("message") or "Falha ao enviar mensagem pelo WhatsApp")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao enviar mensagem: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# ENVIAR MÍDIA
# ============================================
@router.post("/sessoes/{session_id}/enviar-midia")
async def enviar_midia_humana(session_id: str, request: MensagemMidiaRequest):
    await _barrar_fora_da_janela(session_id)
    try:
        sessao_service = SessaoService()
        
        sessao = await db.db.sessoes.find_one({"_id": ObjectId(session_id)})
        if not sessao:
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        
        contato_telefone = None
        if sessao.get("is_group"):
            contato_telefone = sessao.get("identificador")
        else:
            contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
            if not contato:
                raise HTTPException(status_code=404, detail="Contato não encontrado")
            contato_telefone = contato["telefone"]
        
        tipos_validos = ["imagem", "documento", "audio", "video"]
        if request.tipo_midia not in tipos_validos:
            raise HTTPException(status_code=400, detail=f"Tipo de mídia inválido. Use: {', '.join(tipos_validos)}")
        
        # Canal da sessão, não mais Z-API fixa (ver app/core/canal.py).
        from app.core.canal import api_por_sessao_id
        whatsapp = await api_por_sessao_id(session_id)

        sucesso = False
        if request.tipo_midia == "imagem":
            sucesso = await whatsapp.send_image(contato_telefone, request.midia_url, request.legenda or "")
        elif request.tipo_midia == "documento":
            sucesso = await whatsapp.send_document(contato_telefone, request.midia_url, request.nome_arquivo or "documento.pdf", request.legenda or "")
        elif request.tipo_midia == "audio":
            sucesso = await whatsapp.send_audio(contato_telefone, request.midia_url)
        elif request.tipo_midia == "video":
            sucesso = await whatsapp.send_video(contato_telefone, request.midia_url, request.legenda or "")
        
        if not sucesso:
            # Mesmo motivo do /enviar: sem isso, o painel mostrava "encaminhada
            # com sucesso" mesmo quando a Z-API recusou (ex.: link da mídia
            # expirado, formato inválido) e o cliente nunca recebia o arquivo.
            raise HTTPException(status_code=502, detail="Falha ao enviar mídia (link pode ter expirado ou a Z-API recusou o envio)")
        
        mensagem_data = {
            "sessao_id": session_id,
            "contato_id": sessao["contato_id"],
            "direcao": "enviada",
            "sender": "human",
            "tipo": request.tipo_midia,
            "conteudo": request.legenda or f"Mídia enviada: {request.tipo_midia}",
            "data_hora": now_utc(),
            "respondida": True,
            "atendente": request.atendente_nome,
            "file_url": request.midia_url,
            "file_name": request.nome_arquivo
        }
        await db.db.mensagens.insert_one(mensagem_data)
        
        await sessao_service.registrar_resposta_atendente(session_id)
        
        return {"success": True, "message": "Mídia enviada com sucesso"}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao enviar mídia: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# ANEXAR ARQUIVO (upload do painel)
# ============================================

# Teto da Meta por tipo, em bytes. Estourar devolve erro genérico lá, então
# barramos aqui para o atendente ver o motivo em vez de um "falhou".
LIMITES_MIDIA = {
    "imagem": 5 * 1024 * 1024,
    "documento": 100 * 1024 * 1024,
    "video": 16 * 1024 * 1024,
    "audio": 16 * 1024 * 1024,
}

# HEIC, HEIF e WEBP não são aceitos pelo WhatsApp, mas SÃO o que o
# celular produz: foto de iPhone sai em HEIC por padrão. Aceitamos na
# entrada e convertemos para JPEG antes de subir — ver _normalizar_imagem.
# Rejeitar aqui seria a atendente tirar a foto do produto e levar "formato
# inválido" na cara, sem entender por quê.
IMAGENS_CONVERSIVEIS = {"image/heic", "image/heif", "image/webp", "image/tiff"}

MIMES_ACEITOS = {
    "imagem": {"image/jpeg", "image/png"} | IMAGENS_CONVERSIVEIS,
    "documento": {
        "application/pdf", "application/msword", "text/plain",
        "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    },
    "video": {"video/mp4", "video/3gpp"},
    "audio": {"audio/aac", "audio/mp4", "audio/mpeg", "audio/amr", "audio/ogg"},
}

LADO_MINIATURA = 320      # px no maior lado
MINIATURA_QUALIDADE = 70


def _tipo_por_mime(mime: str) -> Optional[str]:
    for tipo, aceitos in MIMES_ACEITOS.items():
        if mime in aceitos:
            return tipo
    return None


def _normalizar_imagem(conteudo: bytes, mime: str, nome: str):
    """
    Converte para JPEG o que o WhatsApp não aceita. Devolve (bytes, mime, nome).

    Também é onde a foto grande encolhe: uma câmera de celular entrega 8 a
    12 MB por foto e o teto da Meta para imagem é 5 MB. Em vez de recusar,
    reduzimos — a foto de um produto no WhatsApp é vista num retângulo de
    poucos centímetros, e 2000px de lado já é mais do que suficiente.
    """
    if mime not in IMAGENS_CONVERSIVEIS and len(conteudo) <= LIMITES_MIDIA["imagem"]:
        return conteudo, mime, nome

    try:
        import io as _io
        from PIL import Image

        if mime in ("image/heic", "image/heif"):
            try:
                import pillow_heif  # noqa: F401
                pillow_heif.register_heif_opener()
            except ImportError:
                raise HTTPException(
                    415,
                    "Foto em HEIC (formato do iPhone) e o servidor ainda não "
                    "sabe converter. No iPhone: Ajustes > Câmera > Formatos > "
                    "Mais Compatível, ou mande a foto pela galeria.",
                )

        img = Image.open(_io.BytesIO(conteudo))
        # EXIF de orientação: sem isso a foto do celular chega deitada.
        try:
            from PIL import ImageOps
            img = ImageOps.exif_transpose(img)
        except Exception:  # noqa: BLE001
            pass
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.thumbnail((2000, 2000))

        buf = _io.BytesIO()
        qualidade = 85
        img.save(buf, format="JPEG", quality=qualidade, optimize=True)
        # Ainda grande? Baixa a qualidade por passos, não a resolução.
        while buf.tell() > LIMITES_MIDIA["imagem"] and qualidade > 45:
            qualidade -= 10
            buf = _io.BytesIO()
            img.save(buf, format="JPEG", quality=qualidade, optimize=True)

        base = (nome or "foto").rsplit(".", 1)[0]
        logger.info(
            "Imagem convertida: %s %d KB -> JPEG %d KB (q=%d)",
            mime, len(conteudo) // 1024, buf.tell() // 1024, qualidade,
        )
        return buf.getvalue(), "image/jpeg", f"{base}.jpg"
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        logger.error("Falha ao converter a imagem: %s", e)
        raise HTTPException(422, "Não consegui preparar essa imagem para envio.")


def _miniatura(conteudo: bytes, mime: str) -> Optional[str]:
    """
    Miniatura em data URI, para o painel mostrar o que foi enviado.

    O arquivo original sai do disco assim que a Meta confirma o upload —
    ela guarda a cópia por 30 dias e é de lá que o cliente baixa. Mas sem
    nenhum resquício aqui, o histórico da conversa viraria um balão vazio
    quando alguém fosse revisar o atendimento dias depois.

    São poucos KB por mensagem, guardados no próprio documento: não cria
    arquivo, não cria pasta para limpar, não vaza nada para a internet.
    """
    if mime not in {"image/jpeg", "image/png"}:
        return None
    try:
        import base64, io as _io
        from PIL import Image

        img = Image.open(_io.BytesIO(conteudo))
        img.thumbnail((LADO_MINIATURA, LADO_MINIATURA))
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = _io.BytesIO()
        img.save(buf, format="JPEG", quality=MINIATURA_QUALIDADE, optimize=True)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as e:  # noqa: BLE001
        # Miniatura é conforto, não requisito: o envio não pode falhar por ela.
        logger.warning("Não consegui gerar a miniatura: %s", e)
        return None


@router.post("/sessoes/{session_id}/anexar")
async def anexar_arquivo(
    session_id: str,
    arquivo: UploadFile = File(...),
    legenda: str = Form(""),
    atendente_nome: str = Form("Atendente"),
    atendente_perfil: str = Form(""),
):
    """
    Recebe o arquivo do painel, manda para o cliente e NÃO guarda o original.

    O caminho inteiro numa chamada só: o painel faz um POST multipart e
    pronto. Antes só existia `/enviar-midia`, que exigia a mídia já
    hospedada numa URL pública — ou seja, o painel não tinha como enviar
    uma foto tirada na hora.

    Ordem das coisas, e o porquê:
      1. valida tipo e tamanho AQUI, para o atendente ver o motivo;
      2. barra fora da janela de 24h, antes de gastar upload;
      3. sobe para a Meta e recebe o media_id (ela guarda 30 dias);
      4. envia ao cliente usando o id;
      5. guarda só a miniatura no histórico;
      6. o conteúdo original morre com o fim desta função — nunca toca o
         disco e nunca vai parar numa URL pública.
    """
    await _barrar_fora_da_janela(session_id)

    conteudo = await arquivo.read()
    if not conteudo:
        raise HTTPException(400, "Arquivo vazio.")

    mime = (arquivo.content_type or "").split(";")[0].strip().lower()
    tipo = _tipo_por_mime(mime)
    if not tipo:
        raise HTTPException(
            415,
            f"O WhatsApp não aceita '{mime or 'tipo desconhecido'}'. "
            "Use JPG ou PNG para imagem, PDF ou Office para documento, "
            "MP4 para vídeo.",
        )

    nome_arquivo = arquivo.filename or "arquivo"
    if tipo == "imagem":
        conteudo, mime, nome_arquivo = _normalizar_imagem(conteudo, mime, nome_arquivo)

    teto = LIMITES_MIDIA[tipo]
    if len(conteudo) > teto:
        raise HTTPException(
            413,
            f"Arquivo de {len(conteudo) / 1048576:.1f} MB. "
            f"O limite do WhatsApp para {tipo} é {teto // 1048576} MB.",
        )

    sessao = await db.db.sessoes.find_one({"_id": ObjectId(session_id)})
    if not sessao:
        raise HTTPException(404, "Sessão não encontrada")

    if sessao.get("is_group"):
        destino = sessao.get("identificador")
    else:
        contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
        if not contato:
            raise HTTPException(404, "Contato não encontrado")
        destino = contato["telefone"]

    from app.core.canal import api_por_sessao_id

    whatsapp = await api_por_sessao_id(session_id)

    # Upload só existe na Cloud API. No canal antigo não há para onde subir.
    if not hasattr(whatsapp, "upload_midia"):
        raise HTTPException(
            501,
            "Esta conversa está num canal que não aceita upload de arquivo.",
        )

    media_id = await whatsapp.upload_midia(conteudo, mime, nome_arquivo)
    if not media_id:
        raise HTTPException(502, "A Meta recusou o upload do arquivo.")

    nome = nome_arquivo
    if tipo == "imagem":
        ok = await whatsapp.send_image(destino, media_id, legenda)
    elif tipo == "documento":
        ok = await whatsapp.send_document(destino, media_id, nome, legenda)
    elif tipo == "video":
        ok = await whatsapp.send_video(destino, media_id, legenda)
    else:
        ok = await whatsapp.send_audio(destino, media_id)

    if not ok:
        raise HTTPException(502, "Upload deu certo, mas a Meta recusou o envio.")

    await db.db.mensagens.insert_one({
        "sessao_id": session_id,
        "contato_id": sessao["contato_id"],
        "direcao": "enviada",
        "sender": "human",
        "tipo": tipo,
        "conteudo": legenda or f"{tipo.capitalize()} enviado",
        "data_hora": now_utc(),
        "respondida": True,
        "atendente": atendente_nome,
        "atendente_perfil": atendente_perfil or None,
        "file_name": nome,
        "file_mime": mime,
        "file_bytes": len(conteudo),
        "meta_media_id": media_id,
        "miniatura": _miniatura(conteudo, mime),
    })

    await SessaoService().registrar_resposta_atendente(session_id)
    logger.info(
        "Anexo enviado por %s na sessão %s: %s (%s, %d KB) media_id=%s",
        atendente_nome, session_id, nome, mime, len(conteudo) // 1024, media_id,
    )
    return {"sucesso": True, "tipo": tipo, "media_id": media_id, "nome": nome}


# ============================================
# FINALIZAR SESSÃO
# ============================================
# ============================================
# LEITURA DA CONVERSA (17/12/2026, pedido do Pablo)
#
# "Eu nao sei qual cliente eu ja olhei." Nao existia nada que respondesse
# isso: o card dizia "Em atendimento" para todas, inclusive para as que a
# Peper estava tocando sozinha.
#
# POR QUE UM MAPA E NAO UM CARIMBO SO
# Hoje a equipe inteira entra como `adm` para agilizar o teste, mas cada
# pessoa ja tem login proprio. Com um carimbo unico, a leitura da Marcela
# apagaria o aviso do Pablo. Gravando `{login: quando}`, enquanto todos
# usam `adm` o efeito e "a loja ja olhou" (que ja evita dois atendentes
# no mesmo cliente) e, no dia em que cada um entrar com o seu, vira
# "EU ja olhei" sem tocar em mais nada.
#
# Nao existe rotina para desmarcar quando chega mensagem nova: quem
# compara e o painel, com `ultima_interacao > lida_por[meu_login]`.
# Mensagem do cliente ou da Peper empurra `ultima_interacao` para frente
# e o card reacende sozinho.
#
# O ponto vira "_" porque chave de documento no Mongo nao aceita ponto.
# ============================================
@router.post("/sessoes/{session_id}/lida")
async def marcar_lida(session_id: str, quem: str = "adm", lida: bool = True):
    try:
        from datetime import datetime, timezone
        chave = (quem or "adm").strip().replace(".", "_").replace("$", "_")
        campo = f"lida_por.{chave}"
        if lida:
            quando = datetime.now(timezone.utc)
            op = {"$set": {campo: quando}}
        else:
            quando = None
            op = {"$unset": {campo: ""}}
        await db.db.sessoes.update_one({"_id": ObjectId(session_id)}, op)
        return {
            "sucesso": True,
            "quem": chave,
            "lida_em": quando.isoformat() if quando else None,
        }
    except Exception as e:
        logger.error(f"Erro ao marcar leitura: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================
# CHAMAR ATENDENTE NA MAO (17/12/2026, pedido do Pablo)
#
# A Peper transfere quando reconhece que nao da conta. Quando ela NAO
# reconhece - e isso acontece - a conversa fica cinza no painel e
# ninguem e avisado. Ate agora o atendente so podia responder por cima,
# o que nao poe a conversa na fila nem conta em lugar nenhum.
#
# Este endpoint e o atalho manual: poe na fila, em vermelho, como se a
# propria Peper tivesse pedido ajuda.
#
# Limpa `data_fim` de proposito. A trava NAO REABRE SOZINHA existe para
# impedir que o sistema reabra conversa despedida por conta propria;
# aqui quem esta reabrindo e uma pessoa, de dedo, e isso vale mais.
#
# `nao_devolver` entra junto: se um atendente precisou chamar gente, o
# relogio de 15 minutos nao pode mandar a Peper reassumir depois.
# ============================================
@router.post("/sessoes/{session_id}/chamar-atendente")
async def chamar_atendente(session_id: str, setor: str = "", motivo: str = ""):
    try:
        sessao = await db.db.sessoes.find_one({"_id": ObjectId(session_id)})
        if not sessao:
            raise HTTPException(status_code=404, detail="sessao nao encontrada")

        destino = setor or sessao.get("setor_responsavel") or "atendimento"
        await db.db.sessoes.update_one(
            {"_id": ObjectId(session_id)},
            {
                "$set": {
                    "status": "humano",
                    "aguardando_atendente": True,
                    "aguardando_desde": now_utc(),
                    "setor_responsavel": destino,
                    "human_response_sent": False,
                    "nao_devolver": True,
                    "pasta": "entrada",
                    "dados_contexto.motivo_ia": motivo or "atendente chamou a equipe pelo painel",
                },
                "$unset": {"data_fim": ""},
            },
        )

        try:
            from app.services.fila_humana_service import FilaHumanaService
            await FilaHumanaService().criar_ticket(
                sessao_id=session_id,
                contato_id=str(sessao.get("contato_id") or ""),
                tipo=destino,
            )
        except Exception as e:  # noqa: BLE001
            # Sem ticket a conversa ja esta na fila pelo campo acima.
            logger.warning("Nao consegui abrir ticket para %s: %s", session_id, e)

        return {"sucesso": True, "setor": destino}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao chamar atendente: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/sessoes/{session_id}/finalizar")
async def finalizar_sessao(session_id: str):
    try:
        sessao_service = SessaoService()
        await sessao_service.finalizar_sessao(session_id)
        return {"sucesso": True, "message": "Sessão finalizada com sucesso"}
    except Exception as e:
        logger.error(f"Erro ao finalizar sessão: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# DEVOLVER AO BOT (Peper IA)
# ============================================
@router.post("/sessoes/{session_id}/devolver-ao-bot")
async def devolver_ao_bot(session_id: str):
    """
    Tira a sessão do atendimento humano e devolve para a Peper.

    É o botão "Devolver ao bot" do painel. Existe porque, sem ele, uma
    sessão que entrou em atendimento humano ficava presa ali para sempre:
    o bot calava e só uma finalização manual encerrava a conversa.

    Não confundir com /finalizar (encerra a conversa) nem com /cancelar
    (o cliente desistiu). Aqui a conversa continua — só muda quem atende.
    """
    try:
        from app.services.ia_handler import devolver_para_ia

        sessao = await db.db.sessoes.find_one({"_id": ObjectId(session_id)})
        if not sessao:
            raise HTTPException(status_code=404, detail="Sessão não encontrada")

        if sessao.get("status") != "humano":
            return {
                "sucesso": False,
                "message": f"A sessão não está em atendimento humano (status: {sessao.get('status')})",
            }

        ok = await devolver_para_ia(session_id, motivo="atendente devolveu pelo painel")
        if not ok:
            raise HTTPException(status_code=500, detail="Falha ao devolver a sessão")

        return {"sucesso": True, "message": "Sessão devolvida para a Peper"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao devolver sessão ao bot: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# ============================================
# CANCELAR ATENDIMENTO
# ============================================
@router.post("/sessoes/{session_id}/cancelar")
async def cancelar_atendimento(session_id: str):
    try:
        sessao_service = SessaoService()
        mensagem_service = MensagemService()
        
        sessao = await db.db.sessoes.find_one({"_id": ObjectId(session_id)})
        if not sessao:
            raise HTTPException(status_code=404, detail="Sessão não encontrada")
        
        menu_anterior = sessao.get("menu_anterior", "menu_principal")
        
        await sessao_service.cancelar_atendimento_humano(session_id, menu_anterior)
        
        # 30/11/2026 — reescrito no tom da marca.
        #
        # Dizia "O atendente encerrou o atendimento humano. Você está de
        # volta ao atendimento automático com a Peper. Como posso ajudar
        # você hoje?" — três problemas: "atendimento humano/automático" é
        # vocabulário de sistema, não de loja; o ✅ não está na lista de
        # emojis da marca; e "como posso ajudar" é justamente a frase que
        # o documento de tom de voz proíbe na recepção.
        mensagem_confirmacao = (
            "Voltei pra cá com você 💙 Se precisar de mais alguma coisa, "
            "é só me falar — e quando quiser, chamo alguém da equipe de novo."
        )
        
        telefone_destino = None
        if sessao.get("is_group"):
            telefone_destino = sessao.get("identificador")
        else:
            contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
            if contato:
                telefone_destino = contato["telefone"]
        
        if telefone_destino:
            await mensagem_service.enfileirar_resposta(
                contato_id=sessao["contato_id"],
                sessao_id=session_id,
                mensagem=mensagem_confirmacao,
                botoes=["🛍️ PROMOÇÕES", "🖨️ SERVIÇOS", "🤝 ATENDIMENTO", "📍 INFORMAÇÕES", "💼 TRABALHE CONOSCO"]
            )
        
        return {
            "sucesso": True,
            "message": "Atendimento cancelado com sucesso. Cliente retornou ao menu anterior.",
            "menu_anterior": menu_anterior
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao cancelar atendimento: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))

# ============================================
# TRANSFERIR PARA OUTRO SETOR
# ============================================
@router.post("/sessoes/{session_id}/transferir")
async def transferir_setor(session_id: str, request: TransferirSetorRequest):
    try:
        setor = (request.setor or "").strip().lower()
        if setor not in SETORES_VALIDOS:
            raise HTTPException(status_code=400, detail=f"Setor inválido. Use: {', '.join(SETORES_VALIDOS.keys())}")

        sessao = await db.db.sessoes.find_one({"_id": ObjectId(session_id)})
        if not sessao:
            raise HTTPException(status_code=404, detail="Sessão não encontrada")

        setor_atual = (sessao.get("setor_responsavel") or "atendimento").lower()
        if setor_atual == setor:
            raise HTTPException(status_code=400, detail=f"Essa sessão já está no setor {SETORES_VALIDOS[setor]}")

        sessao_service = SessaoService()
        fila_service = FilaHumanaService()

        await sessao_service.atualizar_sessao(session_id, {
            "setor_responsavel": setor,
            "status": "humano",
            "human_response_sent": False,
            "aguardando_atendente": True
        })

        await fila_service.fechar_tickets_da_sessao(session_id, motivo="transferido")
        await fila_service.criar_ticket(session_id, sessao["contato_id"], SETOR_PARA_TIPO_TICKET.get(setor, "atendimento"))

        if request.avisar_cliente:
            mensagem_service = MensagemService()
            await mensagem_service.enfileirar_resposta(
                contato_id=sessao["contato_id"],
                sessao_id=session_id,
                mensagem=f"🔄 Seu atendimento foi transferido para o setor de *{SETORES_VALIDOS[setor]}*. Só um instante que já te atendem por aqui mesmo. 💙"
            )

        return {"sucesso": True, "setor_anterior": setor_atual, "setor_novo": setor}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao transferir setor: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))
