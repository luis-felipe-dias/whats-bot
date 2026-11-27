# app/services/ia_catalogo.py
"""
Acesso a produto/preço/estoque para a Peper IA.

REGRA DE ARQUITETURA (a mais importante deste arquivo):
o bot NÃO fala com o Olist. Ele fala com o backend de estoque
(`meu_projeto`, o MVP de reposição onde a Daiane trabalha).

Motivo: o rate limit da API v3 do Olist é POR CONTA, não por app —
30/min no plano Construa, 60/min no Impulsione. O balcão roda na conta da
FILIAL (54/min configurados), e esse teto já está sendo consumido pelo
sync de reposição. Se o bot abrisse um segundo cliente,
seriam dois limitadores independentes disputando uma cota única, e eles
colidem justamente no dia de movimento. Um dono do token, um limitador.

Dois caminhos, de propósito:

1. BUSCAR (que produto o cliente quer) -> espelho local do backend.
   Custo zero de API, resposta instantânea, e é busca textual, que a API
   do Olist faz mal de qualquer jeito.

2. CONFIRMAR (preço e saldo do item escolhido) -> tempo real.
   Uma chamada, só quando a conversa chegou ao ponto de falar valor.

Com teto por conversa (IA_MAX_CONSULTAS_ERP) para uma conversa não comer
a cota de todas.
"""

import logging
from typing import Any, Dict, List

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

# Depósitos que valem como "tem na loja" para o cliente do balcão.
# "Fiscal" fica fora de propósito: é saldo fiscal, não prateleira.
DEPOSITOS_VENDAVEIS = ("Controle Geral", "Deposito Loja")


def _url(caminho: str) -> str:
    return f"{settings.backend_estoque_url.rstrip('/')}{caminho}"


def _saldo_vendavel(produto: Dict[str, Any]) -> int:
    estoque = produto.get("estoque") or {}
    return sum(int(estoque.get(d) or 0) for d in DEPOSITOS_VENDAVEIS)


def _ativo(produto: Dict[str, Any]) -> bool:
    """
    Produto inativo ou excluído no Olist não se oferece, mesmo com sobra
    de saldo. Ausência de `situacao` conta como ATIVO de propósito: o
    espelho só grava esse campo quando o produto passa pela validação, e
    tratar "ainda não sei" como inativo esconderia metade do catálogo.
    """
    situacao = (produto.get("tiny") or {}).get("situacao")
    return situacao in (None, "", "A")


def _resumir(codigo: str, produto: Dict[str, Any]) -> Dict[str, Any]:
    """Só o que a IA precisa para redigir. Menos campo = menos token."""
    return {
        "codigo": produto.get("codigo") or codigo,
        "descricao": produto.get("descricao"),
        "preco": produto.get("preco"),
        "unidade": produto.get("unidade"),
        "saldo": _saldo_vendavel(produto),
    }


async def _get(caminho: str, params: Dict[str, Any] | None = None) -> Dict[str, Any] | None:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(8.0, connect=4.0)) as client:
            r = await client.get(_url(caminho), params=params)
        if r.status_code == 200:
            return r.json()
        logger.warning("Backend de estoque %s -> %s", caminho, r.status_code)
    except httpx.TimeoutException:
        # 8s é o limite do que o cliente aceita esperar. Estourar aqui não
        # é erro fatal: a IA responde "deixa eu confirmar" e chama humano.
        logger.warning("Timeout no backend de estoque em %s", caminho)
    except Exception as e:  # noqa: BLE001
        logger.warning("Falha no backend de estoque em %s: %s", caminho, e)
    return None


# ---------------------------------------------------------------------- #
# Vocabulário: o cliente e o cadastro falam línguas diferentes
# ---------------------------------------------------------------------- #

# O cadastro da loja nomeia por padrão de fornecedor, não por como o
# cliente pede. "marcador de texto" não existe em lugar nenhum; o que
# existe é "MARCA TEXTO BOSS 70/23 CORES ... | STABILO".
SINONIMOS = {
    "marcador": "marca texto",
    "marcadores": "marca texto",
    "marcatexto": "marca texto",
    "grifador": "marca texto",
    "grifa": "marca texto",
    "canetinha": "caneta hidrografica",
    "canetinhas": "caneta hidrografica",
    "hidrocor": "caneta hidrografica",
    "giz de cera": "giz cera",
    "lapis de cor": "lapis cor",
    "apontador": "apontador",
    "xerox": "copia",
    "fotocopia": "copia",
}

# Palavras que o cliente usa para pedir, mas que não descrevem produto.
RUIDO = {
    "de", "da", "do", "das", "dos", "para", "pra", "com", "sem", "um", "uma",
    "uns", "umas", "o", "a", "os", "as", "e", "em", "no", "na", "nos", "nas",
    "tem", "teria", "tenho", "quero", "queria", "gostaria", "preciso",
    "procuro", "voces", "vcs", "ai", "aqui", "por", "favor", "se", "qual",
    "quais", "quanto", "quanta", "custa", "preco", "valor", "me", "ver",
}


def _normalizar(texto: str) -> str:
    import unicodedata
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    ).lower().strip()


def _variacoes(termo: str) -> List[str]:
    """
    Gera tentativas, da mais específica para a mais ampla.

    Por que em cascata: a busca do backend exige que TODOS os tokens
    apareçam. "marcador de texto stabilo" não acha nada; "texto stabilo"
    acha dezenas. Em vez de a Peper concluir "não temos" — que foi o que
    aconteceu com o catálogo cheio de Stabilo em estoque —, ela tenta
    formas progressivamente mais largas antes de desistir.
    """
    bruto = _normalizar(termo)
    if not bruto:
        return []

    tentativas: List[str] = [bruto]

    # 1. aplica sinônimos conhecidos da loja
    traduzido = bruto
    for de, para in SINONIMOS.items():
        if de in traduzido:
            traduzido = traduzido.replace(de, para)
    if traduzido != bruto:
        tentativas.append(traduzido)

    # 2. tira as palavras de pedido, fica só o que descreve produto
    #    (sem repetir token, que a tradução de sinônimo às vezes duplica)
    uteis: List[str] = []
    for t in traduzido.split():
        if t not in RUIDO and len(t) > 1 and t not in uteis:
            uteis.append(t)
    if uteis and " ".join(uteis) not in tentativas:
        tentativas.append(" ".join(uteis))

    # 3. últimas cartadas: as PRIMEIRAS palavras, não as mais longas.
    #    Em português o cliente diz o produto antes da marca — "caderno
    #    tilibra", "marca texto stabilo". Escolher pela maior palavra
    #    descartava justamente a marca ("tilibra" perdia para "materias").
    if len(uteis) > 2 and " ".join(uteis[:2]) not in tentativas:
        tentativas.append(" ".join(uteis[:2]))
    if len(uteis) > 1 and uteis[0] not in tentativas:
        tentativas.append(uteis[0])

    return tentativas


# ---------------------------------------------------------------------- #
# Ferramenta 1 — buscar (espelho, 0 chamadas ao Olist)
# ---------------------------------------------------------------------- #

# Serviços têm saldo zero por natureza — impressão, cópia, encadernação.
# Filtrar por estoque esconderia o catálogo inteiro de serviço, que foi o
# que aconteceu na primeira versão. Então o filtro de saldo NÃO se aplica
# quando o cliente está pedindo serviço.
TERMOS_SERVICO = {
    "impressao", "impressoes", "copia", "copias", "xerox", "encadernacao",
    "plastificacao", "laminacao", "digitalizacao", "scanner", "foto 3x4",
}

MAX_CANDIDATOS = 80   # quanto o espelho devolve por tentativa (custo zero)
MAX_OPCOES = 5        # quanto a IA vê. Mais que isso vira lista despejada.
MAX_MARCAS = 4


def _marca(descricao: str) -> str:
    """
    O cadastro da loja nomeia "DESCRIÇÃO ... | MARCA". A marca é o que o
    cliente usa para escolher ("tem da Tilibra?"), então ela precisa sair
    do nome e virar campo.
    """
    if "|" in (descricao or ""):
        return descricao.rsplit("|", 1)[1].strip().upper()
    return ""


def _e_servico(termo_normalizado: str) -> bool:
    return any(t in termo_normalizado for t in TERMOS_SERVICO)


async def buscar_produto(termo: str, limite: int = MAX_OPCOES) -> Dict[str, Any]:
    """
    Devolve POSSIBILIDADES, não uma amostra aleatória.

    O QUE MUDOU E POR QUÊ (13/11/2026)
    A versão anterior pedia 5 produtos ao espelho e entregava os 5
    primeiros que viessem — a ordem do arquivo, sem critério. Com 14 mil
    itens ativos, "caderno" devolvia cinco cadernos quaisquer, às vezes
    todos sem saldo, e a Peper oferecia o que a loja não tinha. O cliente
    pedia opções e recebia uma lista curta e ruim.

    Agora: o espelho devolve até 80 candidatos (custo zero, é local), e
    aqui se monta o que a atendente de verdade diria — "tem caderno da
    Tilibra a partir de R$ 12,90, temos mais 40 opções". Para isso a
    ferramenta entrega faixa de preço, marcas disponíveis e as opções
    mais baratas COM SALDO, nessa ordem.

    FORA DE ESTOQUE NÃO É OPÇÃO. Produto com saldo zero não entra em
    `opcoes`. Se nenhum tiver saldo, ele vai para `esgotados`, separado e
    rotulado, para a IA dizer "esse acabou" em vez de oferecer.
    """
    for tentativa, termo_usado in enumerate(_variacoes(termo), start=1):
        dados = await _get(
            "/estoque/produtos/buscar",
            {"termo": termo_usado, "limite": MAX_CANDIDATOS},
        )
        if dados is None:
            return {"ok": False, "motivo": "catalogo_indisponivel", "opcoes": []}

        # O filtro de situação roda sobre o produto CRU: `_resumir` é
        # usado também na confirmação de preço, e campo de controle não
        # pode vazar para o prompt.
        achados = [
            _resumir(codigo, p)
            for codigo, p in (dados.get("produtos") or {}).items()
            if _ativo(p)
        ]
        if not achados:
            continue

        servico = _e_servico(_normalizar(termo))
        vendaveis = achados if servico else [p for p in achados if (p.get("saldo") or 0) > 0]
        esgotados = [] if servico else [p for p in achados if (p.get("saldo") or 0) <= 0]

        # Preço zero é cadastro incompleto, não promoção: não se oferece.
        com_preco = [p for p in vendaveis if (p.get("preco") or 0) > 0]
        com_preco.sort(key=lambda p: p["preco"])

        # --- marcas, para a IA conseguir perguntar algo útil em vez de
        #     "qual você quer?" diante de 300 resultados.
        por_marca: Dict[str, Dict[str, Any]] = {}
        for p in com_preco:
            m = _marca(p.get("descricao") or "")
            if not m:
                continue
            atual = por_marca.setdefault(m, {"marca": m, "qtd": 0, "a_partir_de": p["preco"]})
            atual["qtd"] += 1
            atual["a_partir_de"] = min(atual["a_partir_de"], p["preco"])
        marcas = sorted(por_marca.values(), key=lambda m: -m["qtd"])[:MAX_MARCAS]

        total = dados.get("total_encontrados", len(achados))
        opcoes = com_preco[:limite]

        if not opcoes:
            # Existe no cadastro, mas não dá para vender hoje.
            return {
                "ok": True,
                "termo_usado": termo_usado,
                "total": total,
                "disponiveis": 0,
                "opcoes": [],
                "esgotados": [
                    {"descricao": p["descricao"], "codigo": p["codigo"]}
                    for p in esgotados[:3]
                ],
                "instrucao": (
                    "Encontrei no cadastro, mas sem saldo na loja. NÃO ofereça "
                    "esses itens. Diga que no momento não tem e ofereça procurar "
                    "algo parecido, ou chame a equipe se o cliente quiser encomendar."
                ),
            }

        return {
            "ok": True,
            "termo_usado": termo_usado,
            "tentativa": tentativa,
            "total": total,
            "disponiveis": len(com_preco),
            "a_partir_de": com_preco[0]["preco"],
            "ate": com_preco[-1]["preco"],
            "marcas": marcas,
            "opcoes": opcoes,
            "tem_mais": len(com_preco) > len(opcoes),
            "instrucao": (
                "Ofereça no máximo 3 dessas opções, da mais barata para a mais "
                "cara, e diga que há outras. Use `a_partir_de` para dar o 'a partir "
                "de R$'. Se `marcas` tiver mais de uma, pergunte a marca ou o tipo "
                "em vez de listar tudo. Só fale um valor depois de confirmar com "
                "confirmar_preco_estoque."
            ),
        }

    return {
        "ok": True, "total": 0, "disponiveis": 0, "opcoes": [],
        "instrucao": "Nada encontrado nem com variações do termo. Pergunte a "
                     "marca ou o tipo exato antes de afirmar que não tem.",
    }


# ---------------------------------------------------------------------- #
# Ferramenta 2 — confirmar (tempo real)
# ---------------------------------------------------------------------- #

def _codigo_plausivel(codigo: str) -> bool:
    """
    Código de produto do Olist não tem espaço nem sublinhado.

    Em 06/11/2026 a IA, sem achar impressão na busca, inventou o código
    `impressao_colorida` e pediu o preço dele. Duas chamadas desperdiçadas,
    dois 404 e um "não consegui confirmar o preço" para o cliente.

    Barrar aqui é melhor que deixar o backend responder 404: a mensagem de
    erro pode dizer ao modelo exatamente o que fazer em vez de só falhar.
    """
    c = (codigo or "").strip()
    if not c or len(c) > 24:
        return False
    return not any(ch in c for ch in (" ", "_", "/", "\\", "\t"))


async def confirmar_preco_estoque(codigo: str) -> Dict[str, Any]:
    """
    Preço e saldo que PODEM ser falados para o cliente.

    Tenta o endpoint de tempo real primeiro (consulta o Olist na hora).
    Se ele não existir ou falhar, cai no espelho e marca
    `fonte: "espelho"` — a IA é instruída a avisar que vai confirmar
    quando a fonte não for tempo real. Melhor um "confirmo já" do que um
    preço errado dito com convicção.
    """
    if not _codigo_plausivel(codigo):
        return {
            "ok": False,
            "motivo": "codigo_inventado",
            "instrucao": (
                f"'{codigo}' não é um código de produto. Códigos vêm do campo "
                "`codigo` do resultado de buscar_produto. Busque o produto "
                "primeiro e use o código que vier de lá."
            ),
        }

    tempo_real = await _get(f"/estoque/produtos/{codigo}/tempo-real")
    if tempo_real and tempo_real.get("sucesso"):
        p = tempo_real.get("produto") or {}
        return {"ok": True, "fonte": "tempo_real", **_resumir(codigo, p)}

    # ATENÇÃO AO FORMATO: /estoque/produtos/{codigo} devolve o produto
    # DIRETO, sem envelope {"sucesso": ...}. A primeira versão checava
    # `sucesso` e por isso NUNCA confirmava preço — a Peper dizia "não
    # consegui confirmar o preço agora" para todo produto que existia.
    espelho = await _get(f"/estoque/produtos/{codigo}")
    if espelho:
        p = espelho.get("produto") if "produto" in espelho else espelho
        if p and (p.get("descricao") or p.get("codigo")):
            return {"ok": True, "fonte": "espelho", **_resumir(codigo, p)}

    return {
        "ok": False,
        "motivo": "codigo_nao_encontrado",
        "codigo": codigo,
        "instrucao": (
            "Esse código não existe no catálogo. NÃO diga ao cliente que não "
            "conseguiu confirmar o preço: busque o produto de novo com outras "
            "palavras e use o código que a busca devolver."
        ),
    }
