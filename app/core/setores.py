# app/core/setores.py
"""
A qual área da equipe uma conversa pertence.

POR QUE ISTO EXISTE (04/12/2026)
--------------------------------
Os sete setores já estavam no modelo (`SetorResponsavel`) e o painel já
filtrava a fila por eles — mas NINGUÉM preenchia. A Peper transferia tudo
com `setor_responsavel: "atendimento"` cravado no código, e o mapa antigo
(`MAPA_SETORES`, em sessao_service) dependia do menu de botões, que a
Peper não usa mais. Resultado: o seletor de área existia e estava morto;
reclamação, pedido de boleto e currículo caíam todos na mesma fila.

COMO FUNCIONA
-------------
Duas camadas, de propósito:

1. A Peper declara a área ao chamar `chamar_humano` (parâmetro `area`).
   É ela quem tem o contexto da conversa inteira — ninguém classifica
   melhor que quem acabou de conversar.

2. Se ela não declarar, declarar errado ou a transferência vier de um
   caminho que não passa pela IA (falha técnica, filtro de palavras,
   pedido de foto), entra a classificação por termos aqui embaixo.

A segunda camada é determinística e sem custo de token. Isso importa:
classificar chamando o modelo de novo dobraria o custo de toda
transferência, e transferência é justamente o momento em que o cliente
já está esperando.

REGRA DE DESEMPATE
------------------
A ordem de PRIORIDADE não é alfabética nem aleatória: vai do assunto mais
específico para o mais genérico. "Quero devolver uma nota fiscal errada"
tem termo de financeiro (nota fiscal) e de ouvidoria (devolver). Deve ir
para ouvidoria, porque quem está insatisfeito precisa de quem resolve
insatisfação — não de quem emite documento.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Dict, Iterable, List, Optional, Tuple

# Os sete setores, como já estão em app/models/sessao.py. Mudar aqui exige
# mudar lá — são a mesma lista, e o Literal de lá é quem valida.
SETORES: Dict[str, str] = {
    "comercial": "Comercial",
    "financeiro": "Financeiro",
    "ouvidoria": "Ouvidoria",
    "tecnico": "Serviços gráficos",
    "rh": "RH",
    "qualidade": "Qualidade",
    "atendimento": "Atendimento geral",
}

PADRAO = "atendimento"

# Ordem de prioridade: o primeiro que casar, vence.
PRIORIDADE: Tuple[str, ...] = (
    "rh",          # currículo é inconfundível e não pode cair em vendas
    "ouvidoria",   # quem reclama tem que ser visto antes de ser roteado
    "financeiro",
    "tecnico",
    "qualidade",
    "comercial",
    "atendimento",
)

# Termos em minúsculas e SEM acento — o texto é normalizado antes de comparar.
TERMOS: Dict[str, Tuple[str, ...]] = {
    "rh": (
        "curriculo", "curriculum", "vaga", "vagas", "trabalhar na", "trabalhe conosco",
        "curriculos",
        "emprego", "contratando", "processo seletivo", "banco de talentos",
    ),
    "ouvidoria": (
        "reclam", "insatisf", "pessimo", "pessima",
        "absurdo", "descaso", "procon", "processo", "advogado", "me enganaram",
        "propaganda enganosa", "quero devolver", "devolucao", "devolver",
        "troca", "trocar", "garantia", "defeito", "quebrado", "veio errado",
        "nao funciona", "faltou item", "nao chegou", "atraso na entrega",
        # Radical não: "atras" sem acento é "atrás", que aparece em frase
        # comum ("ficou atrás do balcão"). As formas verbais, sim.
        "atrasou", "atrasada", "atrasado", "atrasando", "em atraso",
        "ainda nao recebi", "ainda nao veio",
        "cancelar pedido", "quero meu dinheiro",
    ),
    "financeiro": (
        "boleto", "pagamento", "pagar", "pix", "transferencia bancaria",
        "nota fiscal", "nf-e", "nfe", "nfse", "cupom fiscal", "danfe",
        "cnpj", "faturamento", "faturar", "prazo de pagamento", "a prazo",
        "carne", "parcelamento", "parcelar", "segunda via", "2a via",
        "comprovante", "reembolso", "estorno", "cobranca", "em aberto",
        "dados bancarios", "recibo", "empenho", "licitacao",
    ),
    "tecnico": (
        "impress", "imprim", "xerox", "copia", "fotocopia",
        "encaderna", "espiral", "plastifica", "laminar", "capa dura",
        "digitalizar", "escanear", "scanner", "foto 3x4", "documento colorido",
        "carimbo", "banner", "adesivo", "papel timbrado",
    ),
    "qualidade": (
        "sugestao", "sugerir", "elogi", "parabens pelo atendimento", "parabenizar",
        "pesquisa de satisfacao", "poderia melhorar", "feedback",
    ),
    "comercial": (
        "orcament", "orcar", "cotacao", "preco", "valor", "quanto custa",
        "comprar", "compra", "pedido", "encomend",
        "disponivel", "tem em estoque", "estoque", "promocao", "desconto",
        "lista escolar", "lista de material", "material escolar",
        "atacado", "revenda", "quantidade grande", "para escola",
        "catalogo", "produto", "brinquedo", "presente",
        # Jeito que o cliente REALMENTE pergunta. Sem isto, "vocês têm
        # cola bastão?" — que é uma venda inteira — caía em atendimento
        # geral. Termos genéricos são seguros aqui porque comercial é o
        # penúltimo da prioridade: reclamação, boleto, impressão e
        # currículo já foram testados antes de chegar nesta linha.
        # Entrega e frete são pergunta de VENDA: quem quer saber se a loja
        # entrega está decidindo a compra. Caso real de 03/12: "gostaria de
        # saber se vocês fazem a entrega" caía em atendimento genérico.
        # Reclamação de entrega não vem para cá — "atraso na entrega" e
        # "não chegou" estão em ouvidoria, que é testada antes.
        "entrega", "entregam", "entregar", "frete", "motoboy",
        "receber em casa", "levar em casa", "entrega em",
        "voces tem", "vcs tem", "voce tem", "tem ai", "vende", "vendem",
        "procuro", "to procurando", "estou procurando", "queria um",
        "queria uma", "chegou algum", "qual marca", "qual modelo",
    ),
    "atendimento": (),  # rede de segurança: nunca casa, é o padrão
}


def _limpar(texto: str) -> str:
    """Minúsculas, sem acento, espaços normalizados."""
    t = unicodedata.normalize("NFKD", str(texto or ""))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t.lower()).strip()


def valido(setor: Optional[str]) -> Optional[str]:
    """Devolve o setor se ele for um dos sete; senão, None."""
    s = _limpar(setor or "")
    return s if s in SETORES else None


def classificar(
    textos: Iterable[str] | str,
    sugerido: Optional[str] = None,
) -> str:
    """
    Decide a área da conversa.

    `sugerido` é o que a Peper declarou. Ele VENCE quando é um dos sete
    setores e não é o genérico — a IA leu a conversa toda, os termos aqui
    leem só palavras. Mas "atendimento" declarado por ela não vence nada:
    é o valor que sai quando o modelo não quis escolher, e aceitar isso
    cego nos traria de volta ao problema que este módulo resolve.
    """
    escolhido = valido(sugerido)
    if escolhido and escolhido != PADRAO:
        return escolhido

    if isinstance(textos, str):
        textos = [textos]
    alvo = _limpar(" ".join(t for t in textos if t))
    if not alvo:
        return escolhido or PADRAO

    for setor in PRIORIDADE:
        for termo in TERMOS.get(setor, ()):
            if termo in alvo:
                return setor

    return escolhido or PADRAO


def rotulo(setor: Optional[str]) -> str:
    """Nome que a equipe lê na tela."""
    return SETORES.get(valido(setor) or PADRAO, SETORES[PADRAO])


def lista() -> List[Dict[str, str]]:
    """Para o painel montar o seletor sem repetir a lista no front."""
    return [{"id": k, "rotulo": v} for k, v in SETORES.items()]
