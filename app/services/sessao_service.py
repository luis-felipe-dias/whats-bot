# app/services/sessao_service.py
from app.core.database import db
from datetime import datetime, timezone
from bson import ObjectId
from app.core.config import TIMEZONE
from app.core.atendimento import campos_de_posse
from app.core.config import settings
from app.utils.helpers import now_utc, format_iso_brasilia
import logging

logger = logging.getLogger(__name__)

class SessaoService:
    
    MAPA_SETORES = {
        "atendente": "atendimento",
        "atendimento_humano": "atendimento",
        "humano": "atendimento",
        "meupedido": "financeiro",
        "pedido": "financeiro",
        "trocas": "comercial",
        "devolucoes": "comercial",
        "reclamacao": "ouvidoria",
        "reclamacoes": "ouvidoria",
        "servicos": "tecnico",
        "impressao": "tecnico",
        "encadernacao": "tecnico",
        "plastificacao": "tecnico",
        "curriculo": "rh",
        "trabalhe": "rh",
        "trabalhe_conosco": "rh",
        "promocoes": "comercial",
        "sugestoes": "qualidade",
        "informacoes": "atendimento",
        "default": "atendimento"
    }
    
    
    
    
    def _determinar_setor(self, menu_anterior: str) -> str:
        if not menu_anterior:
            return "atendimento"
        menu_lower = menu_anterior.lower().strip()
        for key, value in self.MAPA_SETORES.items():
            if key in menu_lower or menu_lower in key:
                return value
        return self.MAPA_SETORES["default"]
    
    async def get_or_create_sessao(self, contato_id: str, is_group: bool = False, identificador: str = None) -> dict:
        """
        Busca uma sessão existente ou cria uma nova para o contato.
        UM CONTATO = UMA SESSÃO ATIVA
        """
        try:
            logger.info(f"🔍 Buscando sessão para contato_id: {contato_id}")
            
            sessao = await db.db.sessoes.find_one({
                "contato_id": contato_id,
                "status": {"$in": ["ativa", "humano", "aguardando_atendente"]}
            })
            
            if sessao:
                logger.info(f"📌 Sessão existente: {sessao['_id']}")
                formatada = self._format_sessao(sessao)
                formatada["_recem_criada"] = False
                return formatada
            
            logger.info(f"✨ Criando nova sessão para contato: {contato_id}")
            
            if is_group:
                sessao_data = {
                    "contato_id": contato_id,
                    "identificador": identificador,
                    "is_group": True,
                    "status": "humano",
                    "estado_atual": "grupo",
                    "dados_contexto": {},
                    "data_inicio": now_utc(),
                    "ultima_interacao": now_utc(),
                    "arquivo_pendente": False,
                    "human_response_sent": False,
                    "last_menu": None,
                    "menu_anterior": None,
                    "setor_responsavel": "grupo",
                    "aguardando_atendente": False,
                    "cliente_nome": f"Grupo {identificador}"
                }
            else:
                sessao_data = {
                    "contato_id": contato_id,
                    "identificador": identificador,
                    "is_group": False,
                    "status": "ativa",
                    "estado_atual": "menu_principal",
                    "dados_contexto": {},
                    "data_inicio": now_utc(),
                    "ultima_interacao": now_utc(),
                    "arquivo_pendente": False,
                    "human_response_sent": False,
                    "last_menu": None,
                    "menu_anterior": None,
                    "setor_responsavel": None,
                    "aguardando_atendente": False,
                    "cliente_nome": None
                }
            
            result = await db.db.sessoes.insert_one(sessao_data)
            sessao_data["_id"] = result.inserted_id

            # TRAVA DE CORRIDA (17/12/2026)
            #
            # A Noh mandou "Boa tarde", "Ola" e "Ate qual horario fica aberto hj"
            # no MESMO segundo (18:12:56). O webhook atendeu as tres em paralelo,
            # nenhuma achou sessao aberta no find_one la em cima, e duas criaram:
            # os _id sairam consecutivos (...958d41 e ...958d42). A cliente
            # recebeu duas saudacoes e dois follow-ups; o painel mostrou duas
            # linhas dela.
            #
            # Entre o find_one e o insert_one cabe uma requisicao inteira, e nao
            # da para fechar essa janela com upsert: sem indice unico, dois
            # upserts simultaneos inserem os dois mesmo assim.
            #
            # Entao a ordem se inverte: insere primeiro e reconcilia depois.
            # Todas as requisicoes da rajada enxergam o mesmo conjunto e todas
            # elegem a MESMA vencedora (o menor _id, que e a mais antiga). Quem
            # nao venceu apaga a propria e devolve a vencedora, com
            # `_recem_criada` falso - e por isso que a saudacao nao sai de novo.
            # A sessao perdedora e apagada microssegundos depois de nascer, antes
            # de qualquer mensagem ser gravada nela.
            try:
                irmas = await db.db.sessoes.find({
                    "contato_id": contato_id,
                    "is_group": is_group,
                    "status": {"$in": ["ativa", "humano", "aguardando_atendente"]},
                }).sort("_id", 1).to_list(length=5)
                if irmas and irmas[0]["_id"] != result.inserted_id:
                    vencedora = irmas[0]
                    await db.db.sessoes.delete_one({"_id": result.inserted_id})
                    logger.warning(
                        "Sessao %s nasceu em corrida com %s; fiquei com a mais antiga.",
                        result.inserted_id, vencedora["_id"],
                    )
                    formatada = self._format_sessao(vencedora)
                    formatada["_recem_criada"] = False
                    return formatada
            except Exception as e:  # noqa: BLE001
                # Reconciliar e protecao, nao caminho critico: se falhar, a
                # conversa segue com a sessao recem-criada.
                logger.warning("Nao consegui reconciliar sessoes em corrida: %s", e)
            logger.info(f"✅ Sessão criada: {result.inserted_id}")

            formatada = self._format_sessao(sessao_data)
            # Marca que essa sessão acabou de nascer - o state_machine usa
            # isso pra reconhecer "início de conversa" e mostrar as boas-
            # vindas na primeira mensagem, qualquer que seja o texto
            # (antes só reconhecia uma lista fixa tipo "oi"/"olá" - se o
            # cliente abrisse com qualquer outra frase, ex "entendo", caía
            # direto em "OPÇÃO INVÁLIDA").
            formatada["_recem_criada"] = True
            return formatada
            
        except Exception as e:
            logger.error(f"❌ Erro ao buscar/criar sessão: {str(e)}")
            raise
    
    async def atualizar_sessao(self, sessao_id, dados: dict):
        try:
            if isinstance(sessao_id, str):
                if sessao_id.endswith("-group"):
                    pass
                elif len(sessao_id) == 24:
                    try:
                        sessao_id = ObjectId(sessao_id)
                    except:
                        pass
            
            # NAO REABRE SOZINHA (17/12/2026)
            #
            # Medicao: 12 conversas com `data_fim` gravado, status de volta
            # em "ativa" e pasta "entrada" - todas com a DESPEDIDA como
            # ultima mensagem. Ninguem falou depois; o atendente clicou
            # Finalizar e a conversa reapareceu na Entrada.
            #
            # De manha atribui isso ao follow-up de 30 min e corrigi aquele
            # caminho; o sintoma voltou, entao quem reverte e outro. Em vez
            # de seguir cacando o culpado, a regra fica aqui, no unico
            # lugar por onde TODA mudanca de status passa: conversa que ja
            # recebeu despedida so reabre se o CLIENTE falar depois dela.
            #
            # Trava so o campo `status` - o resto do update segue normal,
            # para nao engolir gravacoes legitimas junto.
            if (dados or {}).get("status") in ("ativa", "humano", "aguardando_atendente"):
                try:
                    atual = await db.db.sessoes.find_one({"_id": sessao_id})
                    fim = (atual or {}).get("data_fim")
                    if fim:
                        voltou = await db.db.mensagens.find_one({
                            "sessao_id": str(sessao_id),
                            "direcao": "recebida",
                            "data_hora": {"$gt": fim},
                        })
                        if not voltou:
                            logger.info(
                                "Sessao %s ja foi despedida: ignorei a volta para %s.",
                                sessao_id, dados.get("status"),
                            )
                            dados = {k: v for k, v in dados.items() if k != "status"}
                except Exception as e:  # noqa: BLE001
                    logger.warning("Nao consegui checar reabertura de %s: %s", sessao_id, e)

            if not dados:
                return

            dados["ultima_interacao"] = now_utc()
            await db.db.sessoes.update_one({"_id": sessao_id}, {"$set": dados})
            logger.info(f"📝 Sessão atualizada: {sessao_id}")
            
        except Exception as e:
            logger.error(f"Erro ao atualizar sessão: {str(e)}")
            raise
    
    async def ativar_atendimento_humano(self, sessao_id: str, novo_estado: str, menu_anterior: str):
        try:
            setor = self._determinar_setor(menu_anterior)
            
            await self.atualizar_sessao(sessao_id, {
                "status": "humano",
                "last_menu": novo_estado,
                "menu_anterior": menu_anterior,
                "setor_responsavel": setor,
                "human_response_sent": False,
                "aguardando_atendente": True,
                # Marca desde quando o cliente está esperando atendente -
                # é isso que o badge vermelho do painel mostra (não confundir
                # com ultima_interacao, que é só "quando foi a última
                # mensagem", usado no texto "há cerca de X" ao lado).
                "aguardando_desde": now_utc()
            })

            logger.info(f"👤 Atendimento humano ativado - Menu: '{menu_anterior}' -> Setor: {setor}")
            return setor
            
        except Exception as e:
            logger.error(f"Erro ao ativar atendimento humano: {str(e)}")
            raise
    
    async def cancelar_atendimento_humano(self, sessao_id: str, menu_anterior: str = "menu_principal"):
        try:
            await self.atualizar_sessao(sessao_id, {
                "status": "ativa",
                "estado_atual": "menu_principal",
                "setor_responsavel": None,
                "human_response_sent": False,
                "aguardando_atendente": False,
                "aguardando_desde": None,
                "last_menu": None,
                "menu_anterior": None
            })

            from app.services.fila_humana_service import FilaHumanaService
            await FilaHumanaService().fechar_tickets_da_sessao(str(sessao_id), motivo="cancelado")

            logger.info(f"❌ Atendimento humano cancelado - Sessão resetada para menu_principal")
        except Exception as e:
            logger.error(f"Erro ao cancelar atendimento humano: {str(e)}")
            raise
    
    async def registrar_resposta_atendente(self, sessao_id: str, atendente_id: str = None):
        try:
            # RESPONDER e o que transfere a conversa para o atendente.
            # Abrir ou "pegar" nao vale: o Pablo foi explicito em 25/11.
            await self.atualizar_sessao(sessao_id, {
                "human_response_sent": True,
                "aguardando_atendente": False,
                "aguardando_desde": None,
                "atendente_id": atendente_id,
                **campos_de_posse(atendente_id),
            })
            logger.info("💬 Atendente respondeu — posse aberta por %s min.", settings.posse_minutos)
        except Exception as e:
            logger.error(f"Erro ao registrar resposta: {str(e)}")
            raise
    
    async def cliente_enviou_mensagem(self, sessao_id: str):
        try:
            logger.info(f"📨 Processando mensagem do cliente para sessão: {sessao_id}")
            
            sessao = None
            try:
                if len(sessao_id) == 24:
                    sessao = await db.db.sessoes.find_one({"_id": ObjectId(sessao_id)})
                else:
                    sessao = await db.db.sessoes.find_one({"_id": sessao_id})
            except:
                sessao = await db.db.sessoes.find_one({"_id": sessao_id})
            
            if not sessao:
                logger.error(f"❌ Sessão não encontrada: {sessao_id}")
                return

            # O carimbo da janela de 24h NÃO mora mais aqui: mudou para o
            # webhook, antes do roteamento (02/12/2026). Esta função só é
            # chamada em dois dos cinco caminhos, então o carimbo nunca
            # acontecia nas conversas da Peper.

            status = sessao.get("status")
            human_response_sent = sessao.get("human_response_sent", False)
            
            logger.info(f"📊 Status atual: status={status}, human_response_sent={human_response_sent}")
            
            # "ativa" entra aqui também por causa da sessão iniciada pelo
            # atendente pelo painel (fica "ativa" de propósito, pro bot
            # poder voltar sozinho depois dos 30min - ver human.py e
            # webhook.py). Sem isso, a resposta do cliente pra uma
            # conversa que o atendente puxou nunca marcava
            # aguardando_atendente=True, e o toggle "aguardando pessoa vs
            # atendente" não funcionava pra esse caso. Não afeta sessão de
            # bot pura porque human_response_sent só fica True quando um
            # humano de fato mandou mensagem (nunca acontece no fluxo só-bot).
            if status in ["humano", "aguardando_atendente", "ativa"]:
                if human_response_sent == True:
                    # CORRIGIDO EM 25/11/2026.
                    # Antes isto gravava "aguardando_desde": now_utc() a
                    # cada mensagem do cliente. Como o prazo de devolucao
                    # para a Peper conta a partir desse campo, uma conversa
                    # JA ATENDIDA por gente voltava para o bot sempre que o
                    # atendente demorava 15 min para responder a mensagem
                    # seguinte - o oposto da regra. Agora `aguardando_desde`
                    # so e marcado quando a conversa ENTRA na fila; a
                    # mensagem do cliente renova a POSSE do atendente, nao o
                    # relogio da fila.
                    await self.atualizar_sessao(sessao_id, {
                        "aguardando_atendente": True,
                        "human_response_sent": False,
                        **campos_de_posse(sessao.get("posse_de") or sessao.get("atendente_id")),
                    })
                    logger.info("📨 Cliente respondeu — posse do atendente renovada.")
                else:
                    logger.info(f"⏳ Cliente aguardando atendente - mensagem salva")
            else:
                logger.info(f"📩 Mensagem do cliente salva - sessão ativa (status={status})")
                
        except Exception as e:
            logger.error(f"Erro ao processar mensagem do cliente: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
    
    async def listar_sessoes_abertas(self):
        try:
            sessoes = await db.db.sessoes.find({
                "status": {"$in": ["humano", "aguardando_atendente"]},
                "arquivada": {"$ne": True},
            }).sort("data_inicio", 1).to_list(length=None)
            
            resultado = []
            for sessao in sessoes:
                contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
                
                resultado.append({
                    "session_id": str(sessao["_id"]),
                    "phone": sessao.get("identificador") or (contato.get("telefone") if contato else "unknown"),
                    "contact_name": sessao.get("cliente_nome") or (contato.get("nome") if contato else "Cliente"),
                    "menu_anterior": sessao.get("menu_anterior"),
                    "last_menu": sessao.get("last_menu"),
                    "setor_responsavel": sessao.get("setor_responsavel", "atendimento"),
                    "human_response_sent": sessao.get("human_response_sent", False),
                    "aguardando_atendente": sessao.get("aguardando_atendente", True),
                    "created_at": format_iso_brasilia(sessao.get("data_inicio")),
                    "last_interaction": format_iso_brasilia(sessao.get("ultima_interacao")),
                    "is_group": sessao.get("is_group", False),
                    "unread_messages": await db.db.mensagens.count_documents({
                        "sessao_id": str(sessao["_id"]),
                        "direcao": "recebida",
                        "respondida": {"$ne": True}
                    })
                })
            return resultado
        except Exception as e:
            logger.error(f"Erro ao listar sessões abertas: {str(e)}")
            return []
    
    async def get_historico_sessao(self, sessao_id: str):
        """
        Histórico do CONTATO, não só desta sessão.

        03/12/2026, decisão do Pablo: quando o atendente finaliza e o
        cliente escreve de novo, nasce uma sessão nova — é assim que as
        métricas por atendimento e a etiqueta de resultado do POP
        funcionam. Mas na TELA isso aparecia como se fosse outra pessoa:
        a mesma Luís virava duas conversas na lista, e o atendente perdia
        o que tinha sido combinado meia hora antes.

        Agora a sessão continua sendo a unidade de medida, e a tela mostra
        a conversa inteira em ordem. Cada mensagem leva `sessao_id`, então
        o painel sabe onde um atendimento acabou e outro começou.
        """
        try:
            sessao = None
            try:
                consulta = (
                    {"_id": ObjectId(sessao_id)}
                    if len(str(sessao_id)) == 24 else {"_id": sessao_id}
                )
                sessao = await db.db.sessoes.find_one(consulta)
            except Exception:  # noqa: BLE001
                sessao = None

            contato_id = (sessao or {}).get("contato_id")
            if contato_id:
                irmas = await db.db.sessoes.find(
                    {"contato_id": contato_id}, {"_id": 1}
                ).to_list(length=None)
                ids = [str(s["_id"]) for s in irmas] or [sessao_id]
                filtro = {"sessao_id": {"$in": ids}}
            else:
                # Sem contato (sessão sumiu, id inválido): comporta-se como antes.
                filtro = {"sessao_id": sessao_id}

            mensagens = await db.db.mensagens.find(filtro).sort(
                "data_hora", 1
            ).to_list(length=None)
            
            resultado = []
            for msg in mensagens:
                remetente = "cliente"
                if msg.get("direcao") == "enviada":
                    if msg.get("sender") == "human":
                        remetente = "atendente"
                    else:
                        remetente = "pepper"
                
                item = {
                    "sender": remetente,
                    "message": msg.get("conteudo"),
                    "timestamp": format_iso_brasilia(msg.get("data_hora")),
                    "type": msg.get("tipo", "texto"),
                    "respondida": msg.get("respondida", False),
                    # De qual atendimento esta mensagem veio. O painel usa
                    # para desenhar a linha que separa um do outro.
                    "sessao_id": msg.get("sessao_id"),
                    # wamid da mensagem no WhatsApp. É o que o painel
                    # devolve quando o atendente clica em "Responder":
                    # sem ele, só dá para citar de um lado.
                    "message_id": msg.get("message_id"),
                }

                # QUEM RESPONDEU, mensagem a mensagem (03/12/2026).
                #
                # O nome do atendente já era gravado em cada mensagem, mas
                # ficava só no banco: o histórico não o devolvia, então o
                # painel mostrava uma parede de balões iguais sem dizer se
                # foi a Marcela, o Luís ou a Peper. Numa conversa que passa
                # por três pessoas ao longo do dia, descobrir quem prometeu
                # o quê virava arqueologia.
                #
                # Isto é INTERNO: o cliente não vê nada disso. O que ele
                # recebe é a mensagem, e só.
                if msg.get("atendente"):
                    item["atendente"] = msg.get("atendente")
                if msg.get("atendente_perfil"):
                    item["atendente_perfil"] = msg.get("atendente_perfil")

                # Miniatura do anexo enviado pelo painel: o original foi
                # para a Meta e saiu do disco, isto é o que sobra para o
                # histórico mostrar.
                if msg.get("miniatura"):
                    item["miniatura"] = msg.get("miniatura")

                if msg.get("file_url"):
                    item["file_url"] = msg.get("file_url")
                    item["file_name"] = msg.get("file_name")
                    item["mime_type"] = msg.get("mime_type")

                # Quem escreveu dentro de um grupo (nome/telefone da pessoa,
                # não do grupo)
                if msg.get("remetente_nome"):
                    item["remetente_nome"] = msg.get("remetente_nome")
                if msg.get("remetente_telefone"):
                    item["remetente_telefone"] = msg.get("remetente_telefone")

                # Resposta a Status/story ou a uma mensagem específica
                if msg.get("is_status_reply"):
                    item["is_status_reply"] = True
                if msg.get("reference_message_id"):
                    item["reference_message_id"] = msg.get("reference_message_id")
                if msg.get("reference_preview"):
                    item["reference_preview"] = msg.get("reference_preview")
                if msg.get("reference_autor"):
                    item["reference_autor"] = msg.get("reference_autor")

                resultado.append(item)
            return resultado
        except Exception as e:
            logger.error(f"Erro ao buscar histórico: {str(e)}")
            return []
    
    async def enviar_mensagem_humana(
        self,
        sessao_id: str,
        mensagem: str,
        atendente_nome: str = "Atendente",
        atendente_perfil: str = None,
        responder_a: str = None,
        atendente_id: str = None,
        tomar_posse: bool = True,
    ):
        try:
            logger.info(f"📤 Enviando mensagem humana para sessão: {sessao_id}")
            
            sessao = None
            try:
                if len(sessao_id) == 24:
                    sessao = await db.db.sessoes.find_one({"_id": ObjectId(sessao_id)})
                else:
                    sessao = await db.db.sessoes.find_one({"_id": sessao_id})
            except:
                sessao = await db.db.sessoes.find_one({"_id": sessao_id})
            
            if not sessao:
                logger.error(f"❌ Sessão não encontrada: {sessao_id}")
                return {"success": False, "error": "Sessão não encontrada"}
            
            logger.info(f"✅ Sessão encontrada: {sessao['_id']} - is_group: {sessao.get('is_group', False)}")
            
            telefone_destino = None
            
            if sessao.get("is_group"):
                telefone_destino = sessao.get("identificador")
                if not telefone_destino:
                    return {"success": False, "error": "Group ID não encontrado"}
                logger.info(f"📤 Enviando mensagem para grupo: {telefone_destino}")
            else:
                contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
                if not contato:
                    return {"success": False, "error": "Contato não encontrado"}
                telefone_destino = contato.get("telefone")
                if not telefone_destino:
                    return {"success": False, "error": "Telefone não encontrado"}
                logger.info(f"📤 Enviando mensagem para contato: {telefone_destino}")
            
            # ENVIA PRIMEIRO, grava depois.
            #
            # Antes era o contrário: a mensagem ia para o histórico, a
            # sessão era marcada como respondida, e só então tentava-se o
            # envio. Quando o envio falhava, o atendente via a mensagem
            # no painel como se tivesse saído, e o cliente nunca recebia.
            #
            # E o canal vem da sessão/contato, não mais fixo na Z-API: a
            # conversa que entra pela Meta tem que ser respondida pela
            # Meta, senão a resposta sai por um canal que não alcança o
            # cliente.
            from app.core.canal import api_de, canal_de

            whatsapp = api_de(sessao=sessao)
            # `responder_a` é o wamid da mensagem citada. Vai como kwarg
            # porque o canal antigo (Z-API) não sabe citar e simplesmente
            # ignora o argumento.
            sucesso = await whatsapp.send_text(
                telefone_destino, mensagem, responder_a=responder_a
            )

            if not sucesso:
                logger.error(
                    f"❌ Falha ao enviar para {telefone_destino} pelo canal "
                    f"'{canal_de(sessao=sessao)}' - nada foi gravado no histórico"
                )
                return {"success": False, "message": "Falha ao enviar"}

            logger.info(f"✅ Mensagem enviada com sucesso para {telefone_destino}")

            mensagem_data = {
                "sessao_id": sessao_id,
                "contato_id": sessao["contato_id"],
                "direcao": "enviada",
                "sender": "human",
                "tipo": "texto",
                "conteudo": mensagem,
                "data_hora": now_utc(),
                "respondida": True,
                "atendente": atendente_nome,
                # Perfil de quem respondeu, para o histórico do painel.
                # Nunca entra no texto que vai ao cliente.
                "atendente_perfil": atendente_perfil,
            }

            # CITAÇÃO (04/12/2026)
            #
            # Guardamos o wamid da própria mensagem para que, se o cliente
            # responder a ela depois, o webhook consiga casar o context.id
            # e o painel mostre o trecho certo. E guardamos a referência da
            # mensagem citada para desenhar a citação do nosso lado também —
            # senão o atendente vê no WhatsApp do cliente uma conversa que
            # o painel não reproduz.
            if isinstance(sucesso, dict):
                wamid = ((sucesso.get("messages") or [{}])[0] or {}).get("id")
                if wamid:
                    mensagem_data["message_id"] = wamid

            if responder_a:
                mensagem_data["reference_message_id"] = responder_a
                try:
                    citada = await db.db.mensagens.find_one({"message_id": responder_a})
                    if citada:
                        mensagem_data["reference_preview"] = (citada.get("conteudo") or "")[:120]
                        autor = citada.get("sender")
                        mensagem_data["reference_autor"] = (
                            "atendente" if autor == "human"
                            else "cliente" if autor == "cliente"
                            else "pepper"
                        )
                except Exception:  # noqa: BLE001
                    pass

            await db.db.mensagens.insert_one(mensagem_data)
            logger.info(f"✅ Mensagem do atendente salva no histórico")

            # A POSSE NASCE AQUI (04/12/2026)
            #
            # Antes quem registrava a posse era `registrar_resposta_atendente`,
            # chamada pelo PAINEL antes do envio — e só quando o painel tinha
            # o id do atendente em mãos. Sem o id, a chamada era pulada: a
            # mensagem saía para o cliente e a sessão continuava sem dono. Era
            # isso que punha "Ninguém assumiu" numa conversa que acabara de
            # ser respondida.
            #
            # O doc da Central já dizia a regra certa: o evento que marca a
            # posse é A RESPOSTA ENVIADA AO CLIENTE. Quem sabe que ela saiu é
            # este ponto do backend, não o front. Então é daqui que ela sai.
            #
            # Sem id, o nome serve de identificador: o painel mostra `dono`
            # como texto, e "Em atendimento com Marcela" é infinitamente mais
            # útil para a equipe do que um "Ninguém assumiu" mentiroso.
            # `tomar_posse=False` existe para as mensagens que a LOJA manda
            # sem ninguém estar atendendo: a despedida ao finalizar e o
            # follow-up de 30 minutos. Sem essa saída, um "posso te ajudar?"
            # automático poria a Peper como dona da conversa e a suspenderia
            # por 30 min — ela deixaria de responder justamente o cliente
            # que acabou de ser cutucado.
            dono = atendente_id or (atendente_nome or "").strip() or None
            if tomar_posse and dono:
                await self.atualizar_sessao(sessao_id, {
                    "atendente_id": dono,
                    "human_response_sent": True,
                    "aguardando_atendente": False,
                    "aguardando_desde": None,
                    **campos_de_posse(dono),
                })

            await db.db.mensagens.update_many(
                {"sessao_id": sessao_id, "direcao": "recebida", "respondida": {"$ne": True}},
                {"$set": {"respondida": True}}
            )

            await self.registrar_resposta_atendente(sessao_id)

            return {"success": True, "message": "Mensagem enviada"}
            
        except Exception as e:
            logger.error(f"Erro ao enviar mensagem humana: {str(e)}")
            import traceback
            logger.error(traceback.format_exc())
            return {"success": False, "error": str(e)}
    
    # Despedida oficial do POP de Atendimento Online (01/12/2026).
    # A DESPEDIDA TEM TRÊS TAREFAS, NESTA ORDEM (04/12/2026)
    #
    # A versão anterior era só a terceira: "Obrigada pela visita! Leva um
    # abraço pra família e volta sempre." Bonita, mas o cliente recebia um
    # abraço do nada, sem entender que o atendimento tinha acabado — e sem
    # saber que podia voltar. Quem fica com dúvida depois disso acha que
    # precisa começar tudo de novo, ou simplesmente não escreve mais.
    #
    # 1. avisar que está encerrando (senão o abraço vem do nada)
    # 2. deixar a porta aberta, com todas as letras
    # 3. aí sim se despedir
    DESPEDIDA = (
        "Vou encerrar nosso atendimento por aqui, tá bom? Mas se bater "
        "qualquer dúvida depois, é só mandar mensagem que a gente volta a "
        "conversar na hora.\n\n"
        "Obrigada pela visita! Leva um abraço pra família e volta sempre 💙"
    )

    async def finalizar_sessao(self, sessao_id: str, despedir: bool = True):
        """
        Encerra o atendimento e se despede do cliente.

        03/12/2026: antes o botão só mudava o status. Para o cliente, a
        conversa simplesmente parava — ele ficava esperando resposta de
        alguém que já tinha considerado o assunto resolvido.

        A despedida sai ANTES de marcar como finalizada, porque depois
        disso a sessão não é mais a ativa do contato e o envio teria de
        caçar o telefone por outro caminho. Se o envio falhar, a sessão
        fecha do mesmo jeito: o botão é do atendente e não pode travar
        por causa do WhatsApp.
        """
        try:
            if despedir:
                try:
                    await self.enviar_mensagem_humana(
                        sessao_id, self.DESPEDIDA, "Peper", tomar_posse=False,
                    )
                except Exception as e:  # noqa: BLE001
                    logger.warning(
                        "Não consegui mandar a despedida da sessão %s: %s",
                        sessao_id, e,
                    )

            await self.atualizar_sessao(sessao_id, {
                "status": "finalizada",
                "data_fim": now_utc(),
                # SAI DA ENTRADA (08/12/2026)
                #
                # Finalizar mudava só o status. A conversa continuava na
                # Entrada, no topo da lista (que ordena por última
                # interação) e com o mesmo destaque de quem está
                # esperando resposta. Resultado: a pasta "Concluídos"
                # existia vazia e a Entrada nunca esvaziava — e fila sem
                # fundo é fila que ninguém confia.
                #
                # Cliente que escreve de novo reabre a conversa, e aí ela
                # volta para a Entrada pelo caminho normal.
                "pasta": "concluidos",
                "pasta_em": now_utc(),
                "pasta_por": "Peper"
            })

            from app.services.fila_humana_service import FilaHumanaService
            await FilaHumanaService().fechar_tickets_da_sessao(str(sessao_id), motivo="resolvido")

            logger.info(f"🏁 Sessão finalizada: {sessao_id}")
        except Exception as e:
            logger.error(f"Erro ao finalizar sessão: {str(e)}")
            raise
    
    async def get_sessao_por_id(self, sessao_id: str):
        try:
            sessao = await db.db.sessoes.find_one({"_id": sessao_id})
            if not sessao:
                return None
            
            contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
            
            return {
                "sessao_id": str(sessao["_id"]),
                "cliente": sessao.get("cliente_nome") or (contato.get("nome") if contato else "Desconhecido"),
                "telefone": sessao.get("identificador") or (contato.get("telefone") if contato else "Desconhecido"),
                "status": sessao.get("status"),
                "estado_atual": sessao.get("estado_atual"),
                "setor_responsavel": sessao.get("setor_responsavel"),
                "aguardando_atendente": sessao.get("aguardando_atendente", False),
                "aguardando_desde": format_iso_brasilia(sessao.get("aguardando_desde")) if sessao.get("aguardando_desde") else None,
                "data_inicio": format_iso_brasilia(sessao.get("data_inicio")),
                "ultima_interacao": format_iso_brasilia(sessao.get("ultima_interacao")),
                "menu_anterior": sessao.get("menu_anterior"),
                "last_menu": sessao.get("last_menu"),
                "human_response_sent": sessao.get("human_response_sent", False),
                "is_group": sessao.get("is_group", False),
                "identificador": sessao.get("identificador")
            }
        except Exception as e:
            logger.error(f"Erro ao buscar sessão: {str(e)}")
            return None
    
    def _format_sessao(self, sessao: dict) -> dict:
        """Formata a sessão para retorno"""
        sessao["id"] = str(sessao["_id"])
        return sessao

    async def encaminhar_para_atendente(self, sessao_id: str, setor: str = "atendimento",
                                        motivo: str = "contato manual") -> None:
        """
        Põe a conversa na fila humana direto, sem menu e sem bot.

        É o destino de todo contato marcado como `manual`: ele não escolhe
        opção nenhuma, só escreve e espera uma pessoa. Idempotente — o
        cliente que manda cinco mensagens seguidas não cria cinco filas nem
        reinicia o relógio da espera.
        """
        try:
            filtro = {"_id": ObjectId(sessao_id)} if len(str(sessao_id)) == 24 else {"_id": sessao_id}
        except Exception:  # noqa: BLE001
            filtro = {"_id": sessao_id}
        sessao = await db.db.sessoes.find_one(filtro)
        if sessao and sessao.get("status") == "humano" and sessao.get("aguardando_desde"):
            return

        await self.atualizar_sessao(sessao_id, {
            "status": "humano",
            "setor_responsavel": setor,
            "human_response_sent": False,
            "aguardando_atendente": True,
            "aguardando_desde": now_utc(),
            "pasta": "entrada",
            "atendido_por": "ninguem",
            "motivo_fila": motivo,
        })
        logger.info("👤 Sessão %s encaminhada para a fila (%s / %s).", sessao_id, setor, motivo)

