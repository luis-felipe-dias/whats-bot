# app/core/expediente.py
"""
Quando a loja está aberta — e o que o cliente ouve quando não está.

POR QUE ESTE ARQUIVO EXISTE

Até 02/12/2026 a Peper respondia 24 horas por dia. Duas razões para parar:

1. CONFIANÇA. Ela ainda não foi testada de verdade. De madrugada não há
   ninguém na loja para perceber um erro, corrigir uma promessa errada ou
   assumir a conversa. Um atendimento ruim às 3h fica ruim até as 9h.
2. CUSTO. Cada mensagem que passa pela IA paga OpenAI. Mensagem de ausência
   é texto fixo: não chama modelo nenhum.

O POP de Atendimento Online (01/12/2026) já previa isso: "A Peper atende só
no horário comercial. Fora dele, quem responde é a mensagem automática de
ausência". No app WhatsApp Business essa automação é nativa; na Cloud API
não existe, então quem manda é o bot — mas sem IA no caminho.

UMA VEZ POR PERÍODO FECHADO, NÃO UMA POR MENSAGEM

O cliente que manda "oi", "tem mochila?" e "alguém aí?" às 23h não pode
receber três avisos iguais. O carimbo `ausencia_avisada_em` na sessão
guarda quando ele já foi avisado; se o aviso é posterior ao último
fechamento, ele já sabe e o bot fica quieto. A conversa continua salva e
aparece na fila do dia seguinte.

A GRADE MORA AQUI, DE PROPÓSITO

Horário de loja muda pouco e erra caro. Está em código, versionado, com
teste — não numa variável de ambiente que ninguém lembra de conferir.
Para mudar: edite GRADE abaixo. Para um feriado: acrescente a data em
FECHADO_NESTES_DIAS.

FERIADO: a lista nasce VAZIA de propósito. A Yup abre em alguns feriados e
não em outros, e isso é decisão do Pablo, não minha. Enquanto estiver
vazia, feriado é tratado como dia normal — o mesmo comportamento de antes
deste arquivo existir, sem surpresa.
"""

import logging
from datetime import date, datetime, time, timedelta, timezone as _tz
from typing import Dict, List, Optional, Tuple

from app.core.config import TIMEZONE

_UTC = _tz.utc

logger = logging.getLogger(__name__)

# Segunda = 0 ... Domingo = 6. Tupla vazia = fechado o dia inteiro.
# Fonte: ficha da loja, confirmada pelo Pablo em 13/11/2026.
GRADE: Dict[int, Tuple[Tuple[time, time], ...]] = {
    0: ((time(9, 0), time(18, 30)),),   # segunda
    1: ((time(9, 0), time(18, 30)),),   # terça
    2: ((time(9, 0), time(18, 30)),),   # quarta
    3: ((time(9, 0), time(18, 30)),),   # quinta
    4: ((time(9, 0), time(18, 30)),),   # sexta
    5: ((time(9, 0), time(13, 0)),),    # sábado
    6: (),                              # domingo não abre
}

# Datas em que a loja NÃO abre, apesar da grade. Formato: date(2026, 12, 25).
FECHADO_NESTES_DIAS: List[date] = []

# Texto oficial da /1f do POP de Atendimento Online, 01/12/2026.
# Palavra por palavra. Não reescrever sem o Pablo e a Leidiane.
MENSAGEM_AUSENCIA = (
    "Oi! Que bom ter você aqui com a gente na Papelaria Yup! 💙 "
    "Agora a loja está fechada, mas pode deixar sua mensagem, que assim "
    "que abrirmos a gente te responde. Atendemos de segunda a sexta, das "
    "9h às 18h30, e no sábado, das 9h às 13h."
)

CAMPO_AVISO = "ausencia_avisada_em"

DIAS_PARA_TRAS = 8  # uma semana inteira cobre qualquer grade; 8 dá folga


def _agora() -> datetime:
    return datetime.now(TIMEZONE)


def _turnos(dia: date) -> Tuple[Tuple[time, time], ...]:
    if dia in FECHADO_NESTES_DIAS:
        return ()
    return GRADE.get(dia.weekday(), ())


def _em(dia: date, hora: time) -> datetime:
    # localize(), NUNCA replace(tzinfo=...). TIMEZONE é um fuso do pytz, e
    # pytz guarda vários offsets por fuso (horário de verão, mudanças
    # históricas). Um replace() pega o PRIMEIRO da lista, que para
    # America/Sao_Paulo é o LMT de 1914: -03:06. Seis minutos de erro é o
    # suficiente para a loja "fechar" 18h24 e para o teste passar enquanto
    # a produção erra.
    ingenuo = datetime.combine(dia, hora)
    try:
        return TIMEZONE.localize(ingenuo)
    except AttributeError:
        # zoneinfo (se um dia trocarmos pytz) não tem localize().
        return ingenuo.replace(tzinfo=TIMEZONE)


def aberta(agora: Optional[datetime] = None) -> bool:
    """A loja está aberta neste instante?"""
    agora = agora or _agora()
    for inicio, fim in _turnos(agora.date()):
        if _em(agora.date(), inicio) <= agora < _em(agora.date(), fim):
            return True
    return False


def minutos_ate_fechar(agora: Optional[datetime] = None) -> Optional[int]:
    """
    Quantos minutos faltam para a loja fechar. None com a loja fechada.

    Quem pergunta isso é o follow-up: não adianta mandar "posso te ajudar
    com mais alguma coisa?" às 18h25 e fechar às 18h30. O cliente responde,
    não tem ninguém, e a pergunta — feita para acolher — vira a prova de
    que ninguém estava ouvindo.
    """
    agora = agora or _agora()
    for inicio, fim in _turnos(agora.date()):
        abre, fecha = _em(agora.date(), inicio), _em(agora.date(), fim)
        if abre <= agora < fecha:
            return int((fecha - agora).total_seconds() // 60)
    return None


def ultimo_fechamento(agora: Optional[datetime] = None) -> Optional[datetime]:
    """
    Quando a loja fechou pela última vez. É o marco que diz se o cliente já
    foi avisado NESTE período fechado ou num anterior.
    """
    agora = agora or _agora()
    melhor = None
    for d in range(DIAS_PARA_TRAS):
        dia = agora.date() - timedelta(days=d)
        for _, fim in _turnos(dia):
            quando = _em(dia, fim)
            if quando <= agora and (melhor is None or quando > melhor):
                melhor = quando
    return melhor


def proxima_abertura(agora: Optional[datetime] = None) -> Optional[datetime]:
    """Quando a loja abre de novo. Serve para o painel e para log."""
    agora = agora or _agora()
    for d in range(DIAS_PARA_TRAS):
        dia = agora.date() + timedelta(days=d)
        for inicio, _ in _turnos(dia):
            quando = _em(dia, inicio)
            if quando > agora:
                return quando
    return None


def deve_avisar(sessao: Dict, agora: Optional[datetime] = None) -> bool:
    """
    Verdadeiro quando este cliente ainda não ouviu o aviso NESTE período
    fechado. Sessão sem o carimbo nunca foi avisada: avisa.
    """
    agora = agora or _agora()
    if aberta(agora):
        return False

    avisado = (sessao or {}).get(CAMPO_AVISO)
    if not avisado:
        return True

    # O Mongo devolve datetime naive em UTC. Comparar com o marco local
    # exige trazer os dois para o mesmo fuso — foi assim que a janela de
    # 24h quebrou antes; aqui já nasce resolvido.
    if getattr(avisado, "tzinfo", None) is None:
        avisado = avisado.replace(tzinfo=_UTC)
    avisado = avisado.astimezone(TIMEZONE)

    fechou = ultimo_fechamento(agora)
    if fechou is None:
        return True
    return avisado < fechou


def registrar_aviso(agora: Optional[datetime] = None) -> Dict:
    """O que gravar na sessão depois de mandar o aviso."""
    agora = agora or _agora()
    return {CAMPO_AVISO: agora.astimezone(_UTC).replace(tzinfo=None)}
