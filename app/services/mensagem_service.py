# app/services/mensagem_service.py
from app.core.database import db
from app.core.whatsapp_api import WhatsAppAPI
from app.utils.helpers import now_utc
from datetime import datetime
import logging
from bson import ObjectId

logger = logging.getLogger(__name__)

class MensagemService:
    
    def __init__(self):
        self.whatsapp_api = WhatsAppAPI()
    
    async def salvar_mensagem_webhook(self, sessao_id: str, contato_id: str, conteudo: str, message_id: str, tipo: str, sender: str, from_me: bool, file_url: str = None, file_name: str = None, mime_type: str = None, caption: str = None, remetente_nome: str = None, remetente_telefone: str = None, is_status_reply: bool = False, reference_message_id: str = None):
        """Salva mensagem do webhook - FONTE ÚNICA DE VERDADE"""
        try:
            mensagem = {
                "sessao_id": sessao_id,
                "contato_id": contato_id,
                "message_id": message_id,
                "direcao": "recebida" if not from_me else "enviada",
                "sender": sender,
                "from_me": from_me,
                "tipo": tipo,
                "conteudo": conteudo,
                "data_hora": now_utc(),
                "respondida": False
            }

            if file_url:
                mensagem["file_url"] = file_url
                mensagem["file_name"] = file_name
                mensagem["mime_type"] = mime_type
                mensagem["caption"] = caption or ""

            # Quem escreveu dentro de um grupo (o grupo é o "contato", mas
            # quem manda a mensagem é uma pessoa específica dele)
            if remetente_nome:
                mensagem["remetente_nome"] = remetente_nome
            if remetente_telefone:
                mensagem["remetente_telefone"] = remetente_telefone

            # Resposta a um Status/story ou a uma mensagem específica
            if is_status_reply:
                mensagem["is_status_reply"] = True
            if reference_message_id:
                mensagem["reference_message_id"] = reference_message_id
                if not is_status_reply:
                    # Guarda um preview da mensagem citada pra dar contexto
                    # no histórico sem precisar buscar de novo depois
                    try:
                        citada = await db.db.mensagens.find_one({"message_id": reference_message_id})
                        if citada:
                            trecho = (citada.get("conteudo") or "")[:120]
                            mensagem["reference_preview"] = trecho
                            # Quem escreveu o que está sendo citado. O
                            # WhatsApp mostra isso em destaque na bolha, e
                            # faz falta: sem o nome, o atendente lê o
                            # trecho sem saber se a promessa citada foi da
                            # Peper, dele ou de outro colega.
                            autor = citada.get("sender")
                            mensagem["reference_autor"] = (
                                "atendente" if autor == "human"
                                else "cliente" if autor == "cliente"
                                else "pepper"
                            )
                    except Exception:
                        pass

            result = await db.db.mensagens.insert_one(mensagem)
            logger.info(f"📝 Mensagem webhook salva: {result.inserted_id} - sender: {sender}")
            return result.inserted_id
        except Exception as e:
            logger.error(f"Erro salvar mensagem webhook: {str(e)}")
            raise
    
    async def salvar_mensagem_recebida(self, sessao_id: str, contato_id: str, conteudo: str, conteudo_original: str, tipo: str = "texto"):
        """Salva mensagem recebida (mantido para compatibilidade)"""
        try:
            mensagem = {
                "sessao_id": sessao_id,
                "contato_id": contato_id,
                "direcao": "recebida",
                "tipo": tipo,
                "conteudo": conteudo,
                "conteudo_original": conteudo_original,
                "data_hora": now_utc(),
                "respondida": False
            }
            result = await db.db.mensagens.insert_one(mensagem)
            return result.inserted_id
        except Exception as e:
            logger.error(f"Erro salvar mensagem: {str(e)}")
            raise
    
    async def salvar_mensagem_com_midia(self, sessao_id: str, contato_id: str, conteudo: str, conteudo_original: str, tipo: str, file_url: str = None, file_name: str = None, mime_type: str = None, caption: str = None):
        """Salva mensagem com mídia (mantido para compatibilidade)"""
        try:
            mensagem = {
                "sessao_id": sessao_id,
                "contato_id": contato_id,
                "direcao": "recebida",
                "tipo": tipo,
                "conteudo": conteudo,
                "conteudo_original": conteudo_original,
                "data_hora": now_utc(),
                "file_name": file_name,
                "mime_type": mime_type,
                "caption": caption or "",
                "respondida": False
            }
            
            if file_url:
                mensagem["file_url"] = file_url
            else:
                mensagem["file_url"] = None
                mensagem["status"] = "url_pendente"
            
            result = await db.db.mensagens.insert_one(mensagem)
            return result.inserted_id
        except Exception as e:
            logger.error(f"Erro salvar mídia: {str(e)}")
            raise
    
    async def salvar_mensagem_enviada(self, sessao_id: str, contato_id: str, conteudo: str, message_id: str = None):
        """Salva mensagem enviada pelo atendente"""
        try:
            mensagem = {
                "sessao_id": sessao_id,
                "contato_id": contato_id,
                "direcao": "enviada",
                "sender": "human",
                "tipo": "texto",
                "conteudo": conteudo,
                "data_hora": now_utc(),
                "respondida": True
            }
            if message_id:
                mensagem["message_id"] = message_id
            
            result = await db.db.mensagens.insert_one(mensagem)
            logger.info(f"📤 Mensagem enviada salva: {result.inserted_id}")
            return result.inserted_id
        except Exception as e:
            logger.error(f"Erro salvar mensagem enviada: {str(e)}")
            raise
    
    async def enfileirar_resposta(self, contato_id: str, sessao_id: str, mensagem: str, botoes: list = None):
        """Envia resposta para o cliente"""
        try:
            if isinstance(contato_id, ObjectId):
                contato_id = str(contato_id)
            
            contato = await db.db.contatos.find_one({"_id": ObjectId(contato_id)})
            if not contato:
                logger.error(f"Contato não encontrado: {contato_id}")
                return None
            
            # O canal vem do contato/sessão. `self.whatsapp_api` continua
            # existindo para quem já dependia dele, mas o envio passa por
            # aqui — senão a resposta de uma conversa que entrou pela Meta
            # sai pela Z-API e o cliente não recebe nada.
            from app.core.canal import api_de
            api = api_de(contato=contato)

            if botoes and len(botoes) > 0:
                sucesso = await api.send_interactive(contato["telefone"], mensagem, botoes)
            else:
                sucesso = await api.send_text(contato["telefone"], mensagem)
            
            if sucesso:
                # Registrar mensagem enviada pelo bot (Pepper)
                mensagem_enviada = {
                    "sessao_id": sessao_id,
                    "contato_id": contato_id,
                    "direcao": "enviada",
                    "sender": "pepper",
                    "tipo": "texto",
                    "conteudo": mensagem,
                    "data_hora": now_utc(),
                    "respondida": True
                }
                await db.db.mensagens.insert_one(mensagem_enviada)
                logger.info(f"✅ Resposta enviada com sucesso")
                return True
            else:
                logger.error(f"❌ Falha ao enviar mensagem")
                return False
                
        except Exception as e:
            logger.error(f"Erro enfileirar: {str(e)}")
            raise
