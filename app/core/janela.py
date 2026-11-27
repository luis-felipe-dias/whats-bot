# app/core/janela.py
"""
A janela de 24 horas da Cloud API da Meta.

A REGRA, EM UMA FRASE
Depois que o cliente manda uma mensagem, a loja tem 24 horas para
responder o que quiser. Passou disso, a Meta só aceita template
previamente aprovado — qualquer texto livre é recusado com o erro
131047.

POR QUE ISSO VIRA CÓDIGO, E NÃO UM AVISO NO TREINAMENTO

O cliente da Meta (`meta_cloud_api._post`) trata o 131047 escrevendo no
log e devolvendo `None`. Quem chamou não sabe por que falhou. No painel
isso aparece como mensagem enviada: o atendente digita, vê a mensagem na
tela, e o cliente nunca recebe — o mesmo "atendente falando sozinho" que
`canal.py` já tinha descrito quando o canal de saída era adivinhado.

Reagir ao erro é tarde demais: a mensagem já foi escrita e já parece
entregue. A janela é determinística — basta saber quando o cliente falou
pela última vez. Então o lugar certo de resolver é ANTES, bloqueando o
envio e dizendo o motivo enquanto o atendente ainda está digitando.

Na Z-API nada disso existia: dava para responder a qualquer momento. É a
diferença de operação que a migração traz, e a que mais confunde quem
está no balcão.
"""

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# 24h é o que a Meta concede. A margem existe porque o relógio que vale é
# o da Meta, não o nosso: perto do limite, uma mensagem que "ainda cabe"
# para nós pode já ter estourado lá e voltar como falha silenciosa.
JANELA_HORAS = 24
MARGEM_MINUTOS = 5

# O campo é novo. Conversas antigas não o têm, e inventar uma data para
# elas seria pior que admitir que não se sabe — ver `estado()`.
CAMPO_ENTRADA = "ultima_entrada_cliente_em"

ABERTA = "aberta"
FECHANDO = "fechando"      # menos de 2h — vale avisar o atendente
FECHADA = "fechada"
DESCONHECIDA = "desconhecida"

AVISO_FECHANDO_HORAS = 2


def _agora() -> datetime:
    from app.utils.helpers import now_utc
    return now_utc()


def _como_datetime(valor: Any) -> Optional[datetime]:
    if isinstance(valor, datetime):
        return valor
    if isinstance(valor, str):
        try:
            return datetime.fromisoformat(valor.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


def registrar_entrada() -> Dict[str, Any]:
    """Campos a gravar na sessão quando o CLIENTE manda mensagem."""
    return {CAMPO_ENTRADA: _agora()}


def estado(sessao: Optional[Dict[str, Any]], canal: str = "meta") -> Dict[str, Any]:
    """
    Descreve a janela em termos que o painel consegue mostrar.

    Fora da Meta a janela não existe: a Z-API entrega a qualquer hora.
    Devolver "aberta" nesse caso não é mentira nem gambiarra — é o
    comportamento real daquele canal.
    """
    if canal != "meta":
        return {"estado": ABERTA, "pode_texto_livre": True, "canal": canal}

    ultima = _como_datetime((sessao or {}).get(CAMPO_ENTRADA))
    if ultima is None:
        # Conversa anterior a este campo. NÃO se chuta: deixar passar
        # gera a falha silenciosa, e bloquear sem saber trava atendimento
        # legítimo. O painel pergunta ao atendente, que sabe se o cliente
        # falou hoje.
        return {
            "estado": DESCONHECIDA,
            "pode_texto_livre": True,
            "canal": canal,
            "motivo": "Sem registro da última mensagem do cliente nesta conversa.",
        }

    if ultima.tzinfo is None:
        from datetime import timezone
        ultima = ultima.replace(tzinfo=timezone.utc)

    expira = ultima + timedelta(hours=JANELA_HORAS, minutes=-MARGEM_MINUTOS)
    restante = expira - _agora()
    segundos = int(restante.total_seconds())

    if segundos <= 0:
        return {
            "estado": FECHADA,
            "pode_texto_livre": False,
            "canal": canal,
            "expirou_em": expira.isoformat(),
            "motivo": (
                "Passaram mais de 24h desde a última mensagem do cliente. "
                "A Meta só entrega template aprovado agora."
            ),
        }

    return {
        "estado": FECHANDO if segundos < AVISO_FECHANDO_HORAS * 3600 else ABERTA,
        "pode_texto_livre": True,
        "canal": canal,
        "expira_em": expira.isoformat(),
        "segundos_restantes": segundos,
        "restante_legivel": _legivel(segundos),
    }


def _legivel(segundos: int) -> str:
    horas, resto = divmod(max(segundos, 0), 3600)
    minutos = resto // 60
    if horas:
        return f"{horas}h{minutos:02d}"
    return f"{minutos} min"


def pode_enviar_texto(sessao: Optional[Dict[str, Any]], canal: str = "meta") -> bool:
    return bool(estado(sessao, canal).get("pode_texto_livre"))
