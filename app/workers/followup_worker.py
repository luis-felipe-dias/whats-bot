# app/workers/followup_worker.py
"""
O cliente parou de responder. Alguém volta nele.

POR QUE EXISTE (04/12/2026)
---------------------------
A conversa mais cara da loja é a que morre no meio. O cliente pergunta o
preço, recebe, some — e ninguém nunca mais fala com ele. Não por decisão:
por esquecimento. Com dezenas de conversas abertas, quem ia lembrar de
voltar na de 40 minutos atrás?

Este worker lembra. Passados 30 minutos sem o cliente escrever, e com a
ÚLTIMA palavra sendo nossa, ele manda uma pergunta curta — uma vez só,
dentro do expediente.

AS SETE TRAVAS, E POR QUE CADA UMA EXISTE
-----------------------------------------
Cada uma delas nasceu de um jeito de essa mensagem dar errado:

1. A última mensagem tem que ser NOSSA.
   Se a última foi do cliente, nós é que estamos devendo resposta.
   Perguntar "posso ajudar em mais alguma coisa?" para quem está
   esperando resposta há meia hora é deboche, não atendimento.

2. Uma vez por conversa (`followup_enviado_em`).
   Sem isso o worker reenviaria a cada ciclo, para sempre. Um lembrete é
   cuidado; três é perseguição, e a quarta é o bloqueio.

3. Só com a loja aberta, e NÃO nos últimos 30 minutos.
   Mandar "posso te ajudar?" às 18h25 e fechar às 18h30 é pior que não
   mandar: o cliente responde e fala sozinho.

4. Só dentro da janela de 24h da Meta.
   Fora dela o envio é recusado (131047) e a conversa fica marcada como
   abordada sem o cliente ter recebido nada.

5. Contato em modo manual não recebe.
   Esse cliente foi marcado para a Peper não tocar. Um automático
   assinado por ela fura exatamente essa decisão.

6. Grupo não recebe.
   "Ficou alguma dúvida?" num grupo de vinte pessoas não tem destinatário.

7. Conversa finalizada ou arquivada não recebe.
   Ela já teve a despedida; reabrir sozinha confunde o cliente e
   ressuscita a conversa na fila de quem já tinha terminado.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Optional

from bson import ObjectId

from app.core.atendimento import MANUAL, modo_do_contato
from app.core.config import settings
from app.core.database import db
from app.core import expediente, janela
from app.utils.helpers import now_utc, now_utc_naive

logger = logging.getLogger(__name__)

# Dois minutos: o prazo é de 30, não precisa de precisão de segundo, e
# varrer de minuto em minuto só multiplica consulta no Atlas à toa.
INTERVALO_SEGUNDOS = 120

CAMPO = "followup_enviado_em"

# Margem antes de fechar. 30 minutos é o tempo de o cliente ler, responder
# e alguém ainda conseguir atender.
MARGEM_FECHAMENTO_MIN = 30

# Teto por ciclo. Se algo represar (loja reabrindo depois do domingo, por
# exemplo), é melhor sair aos poucos do que disparar centenas de mensagens
# no mesmo minuto — a Meta trata isso como surto e o número paga por ele.
MAX_POR_CICLO = 25


def _minutos() -> int:
    """Prazo configurável, com 30 de padrão (o que o Pablo pediu)."""
    return int(getattr(settings, "followup_minutos", 30) or 30)


def _texto(nome: Optional[str]) -> str:
    """
    Curta, sem cobrança e sem oferta nova.

    Não é hora de empurrar produto: o cliente sumiu, e insistir em venda
    afasta. A mensagem só reabre a porta e devolve a palavra a ele.
    """
    primeiro = (nome or "").strip().split(" ")[0]
    if primeiro.islower() or primeiro.isupper():
        # O WhatsApp entrega o nome como a pessoa digitou: "pamella",
        # "LUIS". Chamar o cliente em caixa baixa parece desleixo, em
        # caixa alta parece grito. Só mexemos quando está todo de um
        # jeito — nome com caixa mista o dono escolheu assim.
        primeiro = primeiro.capitalize()
    ola = f"Oi, {primeiro}!" if primeiro and primeiro.lower() != "none" else "Oi!"
    # "Fico por aqui" é ambíguo em português: tanto "sigo à disposição"
    # quanto "vou embora". Numa mensagem que existe para reabrir a
    # conversa, a segunda leitura estraga tudo.
    return (
        f"{ola} Passando só pra saber se ficou alguma dúvida ou se posso "
        "te ajudar com mais alguma coisa. Qualquer coisa é só me chamar 💙"
    )


class FollowupWorker:
    def __init__(self):
        self.running = False
        self.task: Optional[asyncio.Task] = None

    async def start(self):
        self.running = True
        self.task = asyncio.create_task(self._loop())
        logger.info("✅ Follow-up worker iniciado (%d min)", _minutos())

    async def stop(self):
        self.running = False
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        logger.info("🛑 Follow-up worker parado")

    async def _loop(self):
        while self.running:
            try:
                await self._rodada()
            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001
                logger.error("Erro no follow-up worker: %s", e)
            await asyncio.sleep(INTERVALO_SEGUNDOS)

    async def _rodada(self):
        # TRAVA 3 — fora do expediente nem vale consultar o banco.
        if not expediente.aberta():
            return
        faltam = expediente.minutos_ate_fechar()
        if faltam is not None and faltam < MARGEM_FECHAMENTO_MIN:
            return

        corte = now_utc_naive() - timedelta(minutes=_minutos())

        candidatas = await db.db.sessoes.find({
            janela.CAMPO_ENTRADA: {"$ne": None, "$lt": corte},
            CAMPO: {"$exists": False},                      # TRAVA 2
            "is_group": {"$ne": True},                      # TRAVA 6
            "arquivada": {"$ne": True},                     # TRAVA 7
            # TRAVA 8: quem ja recebeu a despedida nao e cutucado 30 min depois.
            # 17/12/2026: o Giulliano foi encerrado as 17:21 e recebeu "ficou
            # alguma duvida?" as 17:52 - e a conversa voltou para a Entrada.
            # data_fim preenchido significa despedida dada, qualquer que seja
            # o status em que a sessao tenha parado.
            "data_fim": None,
            "status": {"$in": ["ativa", "humano", "aguardando_atendente"]},
        }).to_list(length=MAX_POR_CICLO * 4)

        enviados = 0
        for sessao in candidatas:
            if enviados >= MAX_POR_CICLO:
                break
            try:
                if await self._tratar(sessao):
                    enviados += 1
            except Exception as e:  # noqa: BLE001
                logger.error("Follow-up falhou em %s: %s", sessao.get("_id"), e)

        if enviados:
            logger.info("💬 %d follow-up(s) enviado(s).", enviados)

    async def _tratar(self, sessao: dict) -> bool:
        sessao_id = str(sessao["_id"])

        # TRAVA 4 — fora da janela de 24h a Meta recusa o texto.
        if not janela.pode_enviar_texto(sessao):
            return False

        # TRAVA 1 — a última palavra tem que ser nossa.
        ultima = await db.db.mensagens.find_one(
            {"sessao_id": sessao_id}, sort=[("data_hora", -1)]
        )
        if not ultima or ultima.get("direcao") != "enviada":
            return False

        # TRAVA 5 — contato manual é território de gente, não da Peper.
        contato = None
        if sessao.get("contato_id"):
            try:
                contato = await db.db.contatos.find_one(
                    {"_id": ObjectId(sessao["contato_id"])}
                )
            except Exception:  # noqa: BLE001
                contato = None
        if modo_do_contato(contato) == MANUAL:
            return False

        nome = sessao.get("cliente_nome") or (contato or {}).get("nome")

        # MARCA ANTES DE ENVIAR, de propósito.
        #
        # Se o envio falhar, o cliente não recebeu nada e perdemos um
        # follow-up — chato, mas barato. Se marcássemos depois e o processo
        # caísse entre o envio e a marcação, o worker mandaria de novo no
        # ciclo seguinte. Na dúvida entre não insistir e insistir, a loja
        # prefere não insistir.
        await db.db.sessoes.update_one(
            {"_id": sessao["_id"], CAMPO: {"$exists": False}},
            {"$set": {CAMPO: now_utc()}},
        )

        from app.services.sessao_service import SessaoService
        resultado = await SessaoService().enviar_mensagem_humana(
            sessao_id, _texto(nome), "Peper", tomar_posse=False,
        )
        if not (resultado or {}).get("success", True):
            logger.warning("Follow-up não saiu em %s: %s", sessao_id, resultado)
            return False

        logger.info("💬 Follow-up enviado para a sessão %s.", sessao_id)
        return True


_followup_worker = FollowupWorker()


async def start_followup_worker():
    await _followup_worker.start()


async def stop_followup_worker():
    await _followup_worker.stop()
