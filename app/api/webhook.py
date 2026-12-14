# app/api/webhook.py - OTIMIZADO PARA ALTA PERFORMANCE
from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from app.services.mensagem_service import MensagemService
from app.services.sessao_service import SessaoService
from app.services.contato_service import ContatoService
from app.core.database import db
from app.utils.helpers import now_utc, now_utc_naive
from datetime import datetime, timedelta
import logging
import json
import asyncio

router = APIRouter()
logger = logging.getLogger(__name__)

# SEMÁFORO PARA CONTROLAR PROCESSAMENTO PARALELO
# Permite até 50 processamentos simultâneos
_semaphore = asyncio.Semaphore(50)

@router.post("/webhook")
async def whatsapp_webhook(request: Request, background_tasks: BackgroundTasks):
    try:
        body = await request.json()
        
        # Extrair dados básicos rapidamente
        from_me = body.get("fromMe", False)
        message_id = body.get("messageId")
        is_group = body.get("isGroup", False)
        # Causa raiz de grupo aparecer com nome errado (de pessoa): em
        # grupo, "chatName" é o nome DO GRUPO; quando a Z-API não manda
        # esse campo nalgum evento, caía pro fallback "senderName" (nome
        # de QUEM escreveu) e isso era salvo como nome do grupo - já que o
        # contato-grupo nasce sem "nome_personalizado", cada mensagem sem
        # chatName ia sobrescrevendo o nome certo pelo nome de quem
        # mandou. Em grupo, sem chatName, é melhor não atualizar nada
        # (None) do que salvar o nome errado.
        chat_name = body.get("chatName") if is_group else (body.get("chatName") or body.get("senderName"))
        chat_lid = body.get("chatLid")
        # A Z-API manda a foto do remetente no proprio evento. A URL vive
        # 48h (a doc deles avisa), entao guardamos COM a data e renovamos
        # depois - ver contato_service.foto_atual.
        # A API oficial da Meta nao tem equivalente: o webhook de la traz
        # so profile.name e wa_id, sem foto nenhuma.
        foto_remetente = body.get("senderPhoto") or body.get("photo") or None
        phone = body.get("phone")

        # Quem mandou de fato a mensagem: em grupo, chatName é o nome DO
        # GRUPO (usado acima pra nomear o contato-grupo) e senderName é o
        # nome da PESSOA que escreveu - sem isso o histórico do grupo não
        # dizia quem, dentro do grupo, mandou cada mensagem.
        remetente_nome = body.get("senderName") if is_group else None
        remetente_telefone = body.get("participantPhone") if is_group else None

        # Resposta a mensagem específica ou a um Status/story do WhatsApp
        is_status_reply = body.get("isStatusReply", False)
        reference_message_id = body.get("referenceMessageId")
        
        # Determinar identificador
        if is_group:
            if phone and phone.endswith("-group"):
                identificador = phone
                telefone = phone
                chat_lid = None
            elif phone:
                identificador = phone
                telefone = phone
                chat_lid = None
            else:
                identificador = f"grupo_{chat_name or message_id}"
                telefone = identificador
                chat_lid = None
        else:
            if chat_lid:
                identificador = chat_lid
            else:
                identificador = phone
            
            if phone and not phone.endswith("-group"):
                telefone = ''.join(filter(str.isdigit, phone))
                if len(telefone) >= 10 and not telefone.startswith('55'):
                    telefone = '55' + telefone
            else:
                telefone = identificador
        
        # Extrair mensagem (apenas texto para validação rápida)
        mensagem = None
        tipo_mensagem = "texto"
        file_url = None
        file_name = None
        mime_type = None
        caption = None
        
        # Detectar tipo de conteúdo rapidamente
        if "image" in body:
            img = body["image"]
            file_url = img.get("imageUrl")
            caption = img.get("caption", "")
            mime_type = img.get("mimeType", "image/jpeg")
            file_name = f"imagem_{now_utc().strftime('%Y%m%d_%H%M%S')}.jpg"
            tipo_mensagem = "imagem"
            mensagem = caption or "📷 Imagem recebida"
        
        elif "document" in body:
            doc = body["document"]
            file_url = doc.get("documentUrl")
            file_name = doc.get("filename", f"documento_{now_utc().strftime('%Y%m%d_%H%M%S')}.pdf")
            mime_type = doc.get("mimeType", "application/pdf")
            caption = doc.get("caption", "")
            tipo_mensagem = "documento"
            mensagem = caption or f"📎 Documento: {file_name}"
        
        elif "audio" in body:
            audio = body["audio"]
            file_url = audio.get("audioUrl")
            file_name = f"audio_{now_utc().strftime('%Y%m%d_%H%M%S')}.ogg"
            mime_type = audio.get("mimeType", "audio/ogg")
            tipo_mensagem = "audio"
            mensagem = "🎤 Áudio recebido"
        
        elif "video" in body:
            video = body["video"]
            file_url = video.get("videoUrl")
            file_name = f"video_{now_utc().strftime('%Y%m%d_%H%M%S')}.mp4"
            mime_type = video.get("mimeType", "video/mp4")
            tipo_mensagem = "video"
            mensagem = "📹 Vídeo recebido"
        
        elif "location" in body:
            loc = body["location"]
            lat = loc.get("latitude")
            lng = loc.get("longitude")
            tipo_mensagem = "localizacao"
            mensagem = f"📍 Localização: {lat}, {lng}"
            file_url = f"https://maps.google.com/?q={lat},{lng}"
        
        elif "contact" in body:
            contact = body["contact"]
            nome = contact.get("name")
            numero = contact.get("phone")
            tipo_mensagem = "contato"
            mensagem = f"📇 Contato: {nome} - {numero}"
        
        elif "buttonsResponseMessage" in body:
            mensagem = body["buttonsResponseMessage"].get("message")
            tipo_mensagem = "botao"
        
        elif "listResponseMessage" in body:
            mensagem = body["listResponseMessage"].get("title")
            tipo_mensagem = "lista"
        
        elif "text" in body:
            if isinstance(body["text"], dict):
                mensagem = body["text"].get("message")
            elif isinstance(body["text"], str):
                mensagem = body["text"]
            tipo_mensagem = "texto"
        
        elif "buttonReply" in body:
            mensagem = body["buttonReply"].get("message") or body["buttonReply"].get("label")
            tipo_mensagem = "reply"
        
        if not mensagem and not file_url:
            return JSONResponse(status_code=200, content={"status": "ignored"})
        
        # Verificação rápida de duplicata (apenas para mensagens com ID)
        if message_id:
            existing = await db.db.mensagens.find_one({"message_id": message_id})
            if existing:
                return JSONResponse(status_code=200, content={"status": "ignored", "reason": "duplicate"})
        
        sender = "cliente" if not from_me else "atendente"
        
        # ADICIONAR À FILA DE PROCESSAMENTO (NÃO BLOQUEAR)
        background_tasks.add_task(
            process_webhook_message_with_semaphore,
            chat_lid,
            telefone,
            identificador,
            mensagem,
            message_id,
            tipo_mensagem,
            from_me,
            sender,
            is_group,
            chat_name,
            file_url,
            file_name,
            mime_type,
            caption,
            remetente_nome=remetente_nome,
            remetente_telefone=remetente_telefone,
            is_status_reply=is_status_reply,
            reference_message_id=reference_message_id,
            foto_remetente=foto_remetente
        )
        
        return JSONResponse(status_code=200, content={"status": "received"})
        
    except Exception as e:
        logger.error(f"❌ Erro webhook: {str(e)}")
        return JSONResponse(status_code=200, content={"status": "error"})

async def process_webhook_message_with_semaphore(*args, **kwargs):
    """Processa mensagem com controle de concorrência"""
    async with _semaphore:
        await process_webhook_message(*args, **kwargs)

async def process_webhook_message(chat_lid: str, telefone: str, identificador: str, mensagem: str, message_id: str, tipo: str, from_me: bool, sender: str, is_group: bool, chat_name: str, file_url: str = None, file_name: str = None, mime_type: str = None, caption: str = None, remetente_nome: str = None, remetente_telefone: str = None, is_status_reply: bool = False, reference_message_id: str = None, canal: str = "zapi", foto_remetente: str = None):
    """Processa mensagem do webhook - OTIMIZADO"""
    try:
        # Buscar ou criar contato (com cache em memória)
        contato_service = ContatoService()
        
        if is_group:
            contato = await contato_service.get_or_create_contato(
                chat_lid=None,
                telefone=identificador,
                nome=chat_name or f"Grupo {identificador}",
                is_group=True
            )
        else:
            contato = await contato_service.get_or_create_contato(
                chat_lid=chat_lid,
                telefone=telefone,
                nome=chat_name,
                is_group=False
            )
        
        # Foto do remetente, quando o canal manda (Z-API manda; a API
        # oficial da Meta nao tem esse dado).
        if foto_remetente and not is_group:
            await contato_service.registrar_foto(contato["id"], foto_remetente)

        # Buscar sessão (com cache)
        sessao_service = SessaoService()
        sessao = await sessao_service.get_or_create_sessao(
            contato_id=contato["id"],
            is_group=is_group,
            identificador=identificador
        )
        
        # Grava por onde a conversa ENTROU. Toda saída (painel, bot, IA)
        # lê isso para responder pelo mesmo canal. Sem esta linha, uma
        # conversa da Meta recebe resposta pela Z-API e o cliente nunca vê.
        from app.core.canal import gravar_canal
        await gravar_canal(contato["id"], sessao["id"], canal)
        sessao["canal"] = canal

        # Verificar duplicata de atendente (rápido)
        if from_me:
            limite = now_utc() - timedelta(seconds=60)
            duplicata = await db.db.mensagens.find_one({
                "sessao_id": sessao["id"],
                "conteudo": mensagem,
                "data_hora": {"$gte": limite},
                "direcao": "enviada"
            })
            
            if duplicata:
                await sessao_service.atualizar_sessao(sessao["id"], {
                    "ultima_interacao": now_utc()
                })
                if not is_group:
                    await sessao_service.registrar_resposta_atendente(sessao["id"])
                return
        
        # Salvar mensagem (assíncrono)
        mensagem_service = MensagemService()
        
        if tipo in ["imagem", "documento", "audio", "video", "localizacao", "contato"]:
            await mensagem_service.salvar_mensagem_webhook(
                sessao_id=sessao["id"],
                contato_id=contato["id"],
                conteudo=mensagem,
                message_id=message_id,
                tipo=tipo,
                sender=sender,
                from_me=from_me,
                file_url=file_url,
                file_name=file_name,
                mime_type=mime_type,
                caption=caption,
                remetente_nome=remetente_nome,
                remetente_telefone=remetente_telefone,
                is_status_reply=is_status_reply,
                reference_message_id=reference_message_id
            )
        else:
            await mensagem_service.salvar_mensagem_webhook(
                sessao_id=sessao["id"],
                contato_id=contato["id"],
                conteudo=mensagem,
                message_id=message_id,
                tipo=tipo,
                sender=sender,
                from_me=from_me,
                remetente_nome=remetente_nome,
                remetente_telefone=remetente_telefone,
                is_status_reply=is_status_reply,
                reference_message_id=reference_message_id
            )
        
        # Atualizar sessão
        await sessao_service.atualizar_sessao(sessao["id"], {
            "ultima_interacao": now_utc()
        })
        
        # Processar mensagem do cliente (não grupo)
        if not from_me and not is_group:
            # CARIMBO DA JANELA DE 24h DA META — antes de qualquer roteamento.
            #
            # 02/12/2026: estava dentro de `cliente_enviou_mensagem`, que o
            # comentário de lá chamava de "o ponto por onde passa TODA
            # mensagem de cliente". Era verdade até o roteamento ganhar os
            # caminhos 3, 4 e 5 (Peper, contato manual, menu). Nenhum deles
            # chama aquela função — então, em toda conversa atendida pela
            # Peper, o carimbo ficava congelado na última vez que um
            # ATENDENTE tinha falado com o cliente.
            #
            # O efeito aparecia no pior momento: a Peper transferia uma
            # conversa quente, o atendente abria o painel e lia "passou de
            # 24h desde a última mensagem do cliente", com a mensagem dele
            # dois minutos acima na tela. O campo de texto ficava
            # bloqueado e a conversa morria ali.
            #
            # Aqui em cima não tem como escapar: toda mensagem de cliente,
            # dos dois canais, passa por esta linha antes de qualquer
            # decisão de quem responde.
            try:
                from app.core import janela
                await sessao_service.atualizar_sessao(
                    sessao["id"], janela.registrar_entrada()
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("Não consegui carimbar a janela de 24h: %s", e)

            # CANCELAR
            if mensagem.upper() == "CANCELAR" or mensagem == "❌ CANCELAR":
                await sessao_service.cancelar_atendimento_humano(sessao["id"])
                await mensagem_service.enfileirar_resposta(
                    contato_id=contato["id"],
                    sessao_id=sessao["id"],
                    mensagem="✅ Atendimento cancelado! Volte ao menu principal. 💙",
                    botoes=["🛍️ PROMOÇÕES", "🖨️ SERVIÇOS", "🤝 ATENDIMENTO", "📍 INFORMAÇÕES", "💼 TRABALHE CONOSCO"]
                )
                return
            
            # ---------------------------------------------------------
            # QUEM RESPONDE ESTE CLIENTE
            #
            # A ordem importa e foi definida pelo Pablo em 25/11/2026:
            #   1. POSSE  - o atendente respondeu ha pouco: a conversa e
            #      dele e nada automatico fala, nem em contato "peper".
            #   2. MODO DO CONTATO - campo no Mongo, nao mais IA_NUMEROS.
            #      "peper" faz a triagem; "manual" so espera gente.
            #   3. Quem ainda nao tem modo gravado cai no menu de sempre.
            # ---------------------------------------------------------
            from app.core.atendimento import (
                MODOS,
                modo_do_contato,
                peper_responde,
                posse_ativa,
            )
            from app.services.ia_handler import (
                cliente_pediu_bot,
                devolucao_automatica_elegivel,
                devolver_para_ia,
                ia_responder,
            )

            tem_modo = (contato.get("atendimento") or "").strip().lower() in MODOS
            e_peper = peper_responde(contato, telefone)

            # 1. POSSE — substituiu `bot_suspenso_ate`, que so existia
            #    quando o atendente INICIAVA a conversa pelo painel. Quem
            #    assumia uma conversa da fila nao ganhava protecao nenhuma.
            if posse_ativa(sessao):
                # A mensagem do cliente desliza a janela: ele respondeu,
                # entao a conversa continua sendo do atendente.
                await sessao_service.cliente_enviou_mensagem(sessao["id"])
                return

            # 2. Conversa que ja esta com a equipe
            if sessao.get("status") == "humano":
                if e_peper:
                    motivo = None
                    if cliente_pediu_bot(mensagem):
                        motivo = "cliente pediu o bot"
                    elif await devolucao_automatica_elegivel(sessao):
                        # Ninguem respondeu dentro do prazo da fila. Em vez
                        # de deixar o cliente falando sozinho, a Peper
                        # reassume.
                        motivo = "ninguem atendeu no prazo"

                    if motivo and await devolver_para_ia(sessao["id"], motivo):
                        sessao["status"] = "ativa"
                        sessao["aguardando_atendente"] = False
                        await ia_responder(
                            sessao=sessao,
                            contato=contato,
                            telefone=telefone,
                            mensagem=mensagem,
                            tipo=tipo,
                            file_url=file_url,
                            mime_type=mime_type,
                        )
                        return

                # O cliente continua escrevendo enquanto espera. Se o
                # assunto mudou, o setor muda junto — enquanto ninguem
                # assumiu. Ver reclassificar_setor() no ia_handler.
                try:
                    from app.services.ia_handler import reclassificar_setor
                    await reclassificar_setor(sessao, str(contato.get("id") or ""))
                except Exception as e:  # noqa: BLE001
                    logger.warning("Nao reclassifiquei o setor: %s", e)

                # Contato manual nunca volta para a Peper: nao ha para onde
                # devolver. A conversa segue na fila, esperando uma pessoa.
                await sessao_service.cliente_enviou_mensagem(sessao["id"])
                return

            # 2.5 FORA DO HORÁRIO — nada automático fala, só o aviso.
            #
            # Entra DEPOIS da posse e do status humano de propósito: se um
            # atendente está trabalhando fora do horário, a conversa é
            # dele e já retornou acima. Aqui só chega cliente que seria
            # atendido por bot.
            #
            # O aviso sai UMA VEZ por período fechado (carimbo na sessão),
            # não uma por mensagem: o cliente que manda três mensagens às
            # 23h recebe um aviso, não três.
            from app.core import expediente
            from app.core.config import settings

            if not settings.atender_fora_do_horario and not expediente.aberta():
                if expediente.deve_avisar(sessao):
                    await mensagem_service.enfileirar_resposta(
                        contato_id=contato["id"],
                        sessao_id=sessao["id"],
                        mensagem=expediente.MENSAGEM_AUSENCIA,
                    )
                    await sessao_service.atualizar_sessao(
                        sessao["id"], expediente.registrar_aviso()
                    )
                    logger.info(
                        "Fora do horário: aviso enviado para %s. Reabre em %s.",
                        telefone, expediente.proxima_abertura(),
                    )
                else:
                    logger.info(
                        "Fora do horário: %s já avisado neste período, calado.",
                        telefone,
                    )
                return

            # 3. Peper atende
            if e_peper:
                await ia_responder(
                    sessao=sessao,
                    contato=contato,
                    telefone=telefone,
                    mensagem=mensagem,
                    tipo=tipo,
                    file_url=file_url,
                    mime_type=mime_type,
                )
                return

            # 4. Contato manual: direto para a fila, sem menu.
            if tem_modo and modo_do_contato(contato) == "manual":
                await sessao_service.encaminhar_para_atendente(
                    sessao["id"],
                    setor=contato.get("setor_padrao") or "atendimento",
                    motivo="contato manual",
                )
                return

            # 5. Sem modo gravado ainda: menu de botoes, como sempre foi.
            # PROCESSAR RESPOSTA DO BOT
            from app.core.state_machine import StateMachine
            sm = StateMachine()
            novo_estado, resposta = await sm.process_message(sessao, mensagem)
            
            menu_anterior = sessao.get("estado_atual", "menu_principal")
            
            await sessao_service.atualizar_sessao(sessao["id"], {
                "estado_atual": novo_estado,
                "ultima_interacao": now_utc(),
                "menu_anterior": menu_anterior
            })
            
            # ATIVAR ATENDIMENTO HUMANO
            if resposta.get("status_humano"):
                setor = resposta.get("setor")
                await sessao_service.atualizar_sessao(sessao["id"], {
                    "setor_responsavel": setor,
                    "menu_anterior": resposta.get("menu_anterior", menu_anterior),
                    "status": "humano",
                    "human_response_sent": False,
                    "aguardando_atendente": True
                })
            
            # ENVIAR RESPOSTA
            if resposta.get("texto"):
                await mensagem_service.enfileirar_resposta(
                    contato_id=contato["id"],
                    sessao_id=sessao["id"],
                    mensagem=resposta["texto"],
                    botoes=resposta.get("botoes", [])
                )
            
            # FILA HUMANA
            if resposta.get("criar_fila_humana"):
                from app.services.fila_humana_service import FilaHumanaService
                fila_service = FilaHumanaService()
                await fila_service.criar_ticket(
                    sessao_id=sessao["id"],
                    contato_id=contato["id"],
                    tipo=resposta.get("tipo_fila", "atendimento")
                )
        
        # MENSAGEM DO ATENDENTE OU GRUPO
        elif from_me or is_group:
            if not is_group:
                await sessao_service.registrar_resposta_atendente(sessao["id"])
        
    except Exception as e:
        logger.error(f"❌ Erro processando: {str(e)}")
