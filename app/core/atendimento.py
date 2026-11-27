# app/core/atendimento.py
"""
Quem responde cada cliente — e por quanto tempo.

POR QUE ESTE ARQUIVO EXISTE

Até 25/11/2026, quem a Peper atendia era a variável de ambiente
`IA_NUMEROS`: uma lista branca de telefones no `.env`. Para dizer que o
Luis é sempre manual e a Leidiane sempre passa pela triagem da Peper era
preciso editar um arquivo no servidor e reiniciar o bot. Configuração de
negócio morando em configuração de infraestrutura.

Agora isso é um campo do CONTATO, que já vive no Mongo junto do nome e do
telefone. Antes de responder, o bot consulta o contato. Trocar o modo é um
clique no painel.

DOIS MODOS, E SÓ DOIS

    peper   -> a Peper faz a triagem e, quando precisa, chama a equipe.
    manual  -> ninguém automático fala. A conversa espera o atendente.

"manual" NÃO cai na máquina de estados (o menu de botões). A decisão do
Pablo em 25/11 foi explícita: cliente que a Peper não atende apenas aguarda
o contato do atendente. O menu continua no código e é usado por quem ainda
está nele, mas deixa de ser o destino de quem for marcado manual.

A POSSE É OUTRA COISA

Modo de atendimento é permanente e pertence ao contato. POSSE é temporária
e pertence à conversa: o atendente respondeu, então a conversa é dele por
um tempo e a Peper fica quieta mesmo num contato "peper". Misturar os dois
num botão só faria o atendente, ao responder uma vez, marcar o cliente como
manual para sempre sem perceber.
"""

import logging
from datetime import timedelta
from typing import Any, Dict, Optional

from app.core.config import settings
from app.utils.helpers import now_utc_naive

logger = logging.getLogger(__name__)

PEPER = "peper"
MANUAL = "manual"
MODOS = (PEPER, MANUAL)


def _so_digitos(valor: str) -> str:
    return "".join(filter(str.isdigit, valor or ""))


def modo_do_contato(contato: Optional[Dict[str, Any]]) -> str:
    """
    O modo gravado no contato. Sem contato ou sem campo, cai no padrão —
    que é `manual`, de propósito: na dúvida, quem fala com o cliente é
    gente. Um erro de leitura não pode jogar a loja inteira na IA.
    """
    if not contato:
        return MANUAL
    modo = (contato.get("atendimento") or "").strip().lower()
    if modo in MODOS:
        return modo
    return settings.contato_atendimento_padrao if settings.contato_atendimento_padrao in MODOS else MANUAL


def legado_na_lista_branca(telefone: str) -> bool:
    """
    `IA_NUMEROS` continua sendo lido, mas só como SEMENTE: serve para o
    contato que ainda não foi migrado. Quando a migração rodar, todo mundo
    da lista já terá `atendimento: "peper"` gravado e esta função deixa de
    importar.
    """
    permitidos = {_so_digitos(n) for n in (settings.ia_numeros or "").split(",") if n.strip()}
    return _so_digitos(telefone) in permitidos if permitidos else False


def peper_responde(contato: Optional[Dict[str, Any]], telefone: str = "") -> bool:
    """
    A pergunta que o webhook faz antes de tudo.

    `IA_ENABLED` continua sendo o disjuntor geral: desligou, ninguém é
    atendido por IA, por mais que o contato diga `peper`.
    """
    if not settings.ia_enabled:
        return False

    if contato is not None and (contato.get("atendimento") or "").strip().lower() in MODOS:
        return modo_do_contato(contato) == PEPER

    # Contato ainda sem o campo: respeita a lista branca antiga.
    return legado_na_lista_branca(telefone)


# ------------------------------------------------------------------ posse

def posse_ativa(sessao: Dict[str, Any]) -> bool:
    """Verdadeiro enquanto a conversa pertence a um atendente."""
    expira = sessao.get("posse_expira_em")
    if not expira:
        return False
    if getattr(expira, "tzinfo", None) is not None:
        expira = expira.replace(tzinfo=None)
    return now_utc_naive() < expira


def nova_expiracao_posse():
    """Instante em que a posse cai, contado a partir de agora."""
    return now_utc_naive() + timedelta(minutes=settings.posse_minutos)


def campos_de_posse(atendente_id: Optional[str]) -> Dict[str, Any]:
    """
    O que gravar na sessão quando o atendente responde — ou quando o
    cliente responde dentro da posse e a janela precisa deslizar.
    """
    return {
        "posse_de": atendente_id,
        "posse_expira_em": nova_expiracao_posse(),
    }


CAMPOS_SEM_POSSE: Dict[str, Any] = {"posse_de": None, "posse_expira_em": None}
