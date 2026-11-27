# app/workers/posse_worker.py
"""
O relógio que ninguém estava olhando.

POR QUE EXISTE
Até 25/11/2026 o prazo de devolução só era avaliado QUANDO O CLIENTE
MANDAVA MENSAGEM. Se o cliente sumia, nada acontecia: a conversa ficava
marcada como "humano", atribuída a alguém, ocupando a fila do painel para
sempre. O prazo existia no código e não vencia nunca sozinho.

Este worker é quem olha o relógio. A cada minuto ele varre as conversas
cuja posse expirou e as devolve.

PARA ONDE A CONVERSA VOLTA
Depende do CONTATO, não da conversa:
  - contato "peper"  -> a Peper reassume;
  - contato "manual" -> volta para a Entrada, sem dono, esperando gente.
Devolver um contato manual para a Peper seria entregar ao robô justamente
o cliente que foi marcado para ele não tocar.
"""

import asyncio
import logging
from typing import Optional

from bson import ObjectId

from app.core.atendimento import MANUAL, modo_do_contato
from app.core.database import db
from app.utils.helpers import now_utc, now_utc_naive

logger = logging.getLogger(__name__)

INTERVALO_SEGUNDOS = 60


class PosseWorker:
    def __init__(self):
        self.running = False
        self.task: Optional[asyncio.Task] = None

    async def start(self):
        self.running = True
        self.task = asyncio.create_task(self._loop())
        logger.info("✅ Posse worker iniciado")

    async def stop(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("🛑 Posse worker parado")

    async def _loop(self):
        while self.running:
            try:
                await self._vencer_posses()
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                logger.error("Erro no posse worker: %s", e)
            await asyncio.sleep(INTERVALO_SEGUNDOS)

    async def _vencer_posses(self):
        vencidas = await db.db.sessoes.find({
            "posse_expira_em": {"$ne": None, "$lt": now_utc_naive()},
            "arquivada": {"$ne": True},
        }).to_list(length=200)

        if not vencidas:
            return

        for sessao in vencidas:
            try:
                await self._devolver(sessao)
            except Exception as e:  # noqa: BLE001
                logger.error("Falha ao vencer posse de %s: %s", sessao.get("_id"), e)

        logger.info("⏰ %d posse(s) vencida(s).", len(vencidas))

    async def _devolver(self, sessao: dict):
        sessao_id = str(sessao["_id"])
        contato = None
        if sessao.get("contato_id"):
            try:
                contato = await db.db.contatos.find_one({"_id": ObjectId(sessao["contato_id"])})
            except Exception:  # noqa: BLE001
                contato = None

        if modo_do_contato(contato) == MANUAL:
            # Sem dono, de volta para a Entrada. Ninguém automático assume.
            await db.db.sessoes.update_one(
                {"_id": sessao["_id"]},
                {"$set": {
                    "posse_de": None,
                    "posse_expira_em": None,
                    "atendente_id": None,
                    "status": "humano",
                    "aguardando_atendente": True,
                    "aguardando_desde": now_utc(),
                    "pasta": "entrada",
                    "atendido_por": "ninguem",
                    "motivo_fila": "posse vencida",
                }},
            )
            logger.info("⏰ Posse vencida em %s — volta para a Entrada (contato manual).", sessao_id)
            return

        from app.services.ia_handler import devolver_para_ia
        await devolver_para_ia(sessao_id, motivo="posse do atendente venceu")


_posse_worker = PosseWorker()


async def start_posse_worker():
    await _posse_worker.start()


async def stop_posse_worker():
    await _posse_worker.stop()
