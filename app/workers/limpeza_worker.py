# app/workers/limpeza_worker.py
"""
Arquiva conversa parada. NAO apaga mais nada.

O QUE MUDOU EM 25/11/2026 E POR QUE
Ate aqui este worker rodava a cada 30 min e, para sessao parada ha 7 dias,
fazia delete_many em mensagens, fila_envio, fila_humana e eventos, mais
delete_one na sessao. O historico do cliente sumia. Uma segunda rotina
(_remover_dados_orfaos) apagava mensagem cuja sessao nao existia mais, o
que tornava a perda definitiva.

Isso e incompativel com tudo que estamos construindo: pasta "Concluidos",
historico no painel do contato, auditoria de quem respondeu. Dado apagado
nao volta, e ninguem percebe que sumiu.

Agora a sessao parada recebe `arquivada=True` e sai da lista ativa. As
mensagens ficam. Se um dia for preciso apagar de verdade, sera com prazo
muito maior e decisao explicita de quem manda - nunca como efeito colateral
de uma limpeza automatica.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Optional
from app.core.database import db
from bson import ObjectId
import logging

logger = logging.getLogger(__name__)

# Dias de inatividade até a conversa sair da lista ativa (sem apagar nada).
DIAS_ATE_ARQUIVAR = 7

class LimpezaWorker:
    def __init__(self):
        self.running = False
        self.task: Optional[asyncio.Task] = None
        
    async def start(self):
        self.running = True
        self.task = asyncio.create_task(self._worker_loop())
        logger.info("✅ Limpeza worker iniciado")
        
    async def stop(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("🛑 Limpeza worker parado")
        
    async def _worker_loop(self):
        while self.running:
            try:
                await self._limpar_sessoes_antigas()
                await self._remover_dados_orfãos()
                await asyncio.sleep(1800)
                
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Erro no loop de limpeza: {str(e)}")
                await asyncio.sleep(60)
    
    async def _limpar_sessoes_antigas(self):
        try:
            agora = datetime.now(timezone.utc)
            # O nome antigo era `limite_3h` e o valor ja era 7 dias ha
            # tempos. Nome que mente e armadilha para quem le com pressa.
            limite_arquivo = agora - timedelta(days=DIAS_ATE_ARQUIVAR)
            
            # NUNCA REMOVER GRUPOS
            # 1. Finalizadas
            sessoes_finalizadas = await db.db.sessoes.find({
                "status": "finalizada",
                "ultima_interacao": {"$lt": limite_arquivo},
                "is_group": {"$ne": True},
                "arquivada": {"$ne": True}
            }).to_list(length=None)
            
            for sessao in sessoes_finalizadas:
                await self._arquivar_sessao(sessao, "finalizada")
            
            # 2. Ativas inativas
            sessoes_inativas = await db.db.sessoes.find({
                "status": "ativa",
                "setor_responsavel": None,
                "aguardando_atendente": False,
                "ultima_interacao": {"$lt": limite_arquivo},
                "is_group": {"$ne": True},
                "arquivada": {"$ne": True}
            }).to_list(length=None)
            
            for sessao in sessoes_inativas:
                await self._arquivar_sessao(sessao, "inativa")

            # 3. Humanas respondidas - o Pablo confirmou que quer manter essa
            # limpeza (cliente sumiu por 3h depois do atendente responder).
            # O bug real era só a sessão iniciada pelo atendente nascer como
            # status "ativa"/setor None (igual sessão de bot abandonada) em
            # vez de "humano" - já corrigido em /sessoes/iniciar. Com isso
            # corrigido, essa limpeza volta a valer só pro caso que ela
            # sempre foi pensada pra pegar: conversa realmente parada.
            sessoes_humanas = await db.db.sessoes.find({
                "status": {"$in": ["humano", "aguardando_atendente"]},
                "human_response_sent": True,
                "ultima_interacao": {"$lt": limite_arquivo},
                "is_group": {"$ne": True},
                "arquivada": {"$ne": True}
            }).to_list(length=None)

            for sessao in sessoes_humanas:
                await self._arquivar_sessao(sessao, "humana_respondida")

            total = len(sessoes_finalizadas) + len(sessoes_inativas) + len(sessoes_humanas)
            if total > 0:
                logger.info(f"📦 {total} sessão(ões) arquivada(s). Nada foi apagado.")
            
        except Exception as e:
            logger.error(f"Erro na limpeza: {str(e)}")
    
    async def _arquivar_sessao(self, sessao: dict, motivo: str):
        """
        Tira da lista ativa e preserva tudo. O oposto do que esta funcao
        fazia antes.
        """
        try:
            sessao_id = str(sessao["_id"])

            if sessao.get("is_group") is True:
                logger.info(f"⏭️ Ignorando grupo: {sessao_id}")
                return

            await db.db.sessoes.update_one(
                {"_id": sessao["_id"]},
                {"$set": {
                    "arquivada": True,
                    "arquivada_em": datetime.now(timezone.utc),
                    "arquivada_motivo": motivo,
                    # A conversa sai da Entrada, mas continua existindo.
                    "pasta": "concluidos",
                    "posse_de": None,
                    "posse_expira_em": None,
                }},
            )

            # A fila de ENVIO e a unica coisa que some: mensagem pendente de
            # uma semana atras nao pode sair agora, ia chegar sem contexto
            # nenhum no WhatsApp do cliente.
            await db.db.fila_envio.delete_many({"sessao_id": sessao_id, "status": "pendente"})

            logger.info(f"📦 Sessão {sessao_id} arquivada ({motivo}).")

        except Exception as e:
            logger.error(f"Erro ao arquivar: {str(e)}")
    
    async def _remover_dados_orfãos(self):
        """
        Só limpa fila de ENVIO pendente sem sessão — isso é lixo de verdade:
        mensagem que nunca vai sair.

        A versão antiga apagava `mensagens` cujo `sessao_id` não constava
        mais em `sessoes`. Como a outra rotina apagava a sessão primeiro,
        as duas juntas destruíam o histórico em dois passos, e com uma
        varredura de coleção inteira a cada 30 minutos. Mensagem órfã não
        atrapalha ninguém; mensagem apagada não volta.
        """
        try:
            sessoes = await db.db.sessoes.find({}, {"_id": 1}).to_list(length=None)
            ids_sessoes = [str(s["_id"]) for s in sessoes]
            if not ids_sessoes:
                return

            resultado = await db.db.fila_envio.delete_many(
                {"sessao_id": {"$nin": ids_sessoes}, "status": "pendente"}
            )
            if resultado.deleted_count:
                logger.info(f"🧹 {resultado.deleted_count} envio(s) pendente(s) sem sessão removido(s).")

        except Exception as e:
            logger.error(f"Erro ao limpar órfãos: {str(e)}")

_limpeza_worker = LimpezaWorker()

async def start_limpeza_worker():
    await _limpeza_worker.start()
    return _limpeza_worker.task

async def stop_limpeza_worker():
    await _limpeza_worker.stop()
