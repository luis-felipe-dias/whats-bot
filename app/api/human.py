# app/api/human.py - CORREÇÃO PARA USAR O HELPER DE DATAS
from fastapi import APIRouter, HTTPException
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
                "dono": sessao.get("atendente_id"),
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
            request.atendente_nome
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
# FINALIZAR SESSÃO
# ============================================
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
