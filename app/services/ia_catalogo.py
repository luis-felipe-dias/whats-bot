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
import re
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
    """
    Só o que a IA precisa para redigir. Menos campo = menos token.

    `categoria` entrou em 27/11/2026. Sem ela não existe o filtro por
    TIPO, que é o corte mais forte do catálogo: "caneta" devolve 675
    itens com saldo, mas 379 são esferográficas, 98 técnicas e 93 gel.
    Perguntar o tipo resolve mais que perguntar a marca.
    """
    return {
        "codigo": produto.get("codigo") or codigo,
        "descricao": produto.get("descricao"),
        "preco": produto.get("preco"),
        "unidade": produto.get("unidade"),
        # O SALDO NÃO VAI PARA A IA (14/12/2026, regra do Pablo).
        #
        # O cliente não pode ouvir quantas unidades temos nem que faltou
        # estoque. Enquanto o número estava aqui, ele estava no contexto
        # do modelo — e o que está no contexto uma hora sai na resposta.
        # Quem precisa do saldo é o código (`_vendavel`, o filtro da
        # busca), e esse lê do produto cru, não daqui.
        "tem": _saldo_vendavel(produto) > 0,
        "categoria": produto.get("categoria") or "",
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


# Palavras do pedido que não descrevem o produto e por isso não contam
# como atributo não atendido.
_PALAVRAS_VAZIAS = {
    "grande", "pequeno", "pequena", "medio", "media", "bonito",
    "bonita", "barato", "barata", "caro", "cara", "bom", "boa",
    "novo", "nova", "legal", "simples", "melhor", "qualquer",
    "algum", "alguma", "outro", "outra", "tudo", "todos", "todas",
    "mais", "menos", "muito", "muita", "pouco", "pouca",

    "para", "pra", "com", "sem", "uma", "uns", "umas", "dos", "das",
    "que", "tem", "quero", "preciso", "voces", "vcs", "tipo", "coisa",
    "produto", "item", "aqui", "sobre", "qual", "quanto", "custa",
    "valor", "preco", "mais", "menos", "muito", "pouco", "tambem",
}


def atributos_nao_atendidos(opcoes: List[Dict[str, Any]], termo: str) -> List[str]:
    """
    Palavras do pedido que NÃO aparecem em nenhuma opção encontrada.

    POR QUE EXISTE (02/12/2026)

    O cliente pediu COPO TÉRMICO. A busca trouxe COPO AMERICANO — que é
    copo, casa com metade do pedido e ordena bem. A Peper ofereceu como
    se fosse o que ele pediu, sem dizer que de térmico não tinha nada, e
    sem chamar ninguém para confirmar. É o pior tipo de erro de
    atendimento: não parece erro. O cliente só descobre quando abre a
    sacola.

    A busca casa por aproximação, então sempre vai trazer algo. O que
    faltava era alguém dizer QUAL PARTE DO PEDIDO não foi atendida. Isso
    é comparação de texto, não julgamento — então é trabalho de código,
    não do modelo.
    """
    pedido = [
        p for p in _normalizar(termo).split()
        if len(p) >= 4 and p not in _PALAVRAS_VAZIAS
    ]
    if not pedido:
        return []

    nomes = " ".join(_normalizar(o.get("descricao") or "") for o in opcoes)
    faltando = []
    for palavra in pedido:
        # Raiz de 4 letras cobre plural e flexão: "termico"/"termica",
        # "esportivo"/"esportiva".
        if palavra[:4] not in nomes:
            faltando.append(palavra)
    return faltando


def _tres_faixas(com_preco: List[Dict[str, Any]], termo: str) -> List[Dict[str, Any]]:
    """
    Três opções: uma mais em conta, uma recomendada e uma mais completa.

    POR QUE TRÊS, E POR QUE ESPAÇADAS (02/12/2026)

    A lista saía com os 5 mais baratos. Dois problemas. O primeiro é que
    cinco itens quase idênticos e quase do mesmo preço não ajudam a
    escolher — ajudam a adiar. No estudo das geleias, 30% compraram
    quando havia 6 sabores e só 3% quando havia 24 (Iyengar & Lepper,
    2000); o POP da Yup fixa três.

    O segundo é mais sutil: pegar os mais baratos esconde a loja. O
    cliente vê três canetas de R$ 1,42 e conclui que é isso que a Yup
    tem. Com uma barata, uma do meio e uma melhor, ele vê a faixa — e
    escolhe dentro dela.

    A do meio é a que vende. Com três opções a pessoa tende à
    intermediária: ela não é a decisão de quem está contando moeda nem a
    de quem está gastando demais (Simonson, 1989 — o efeito compromisso,
    citado no POP). Por isso a instrução manda indicar a segunda.

    A escolha sai só entre os itens de MELHOR relevância: num pedido de
    "copo térmico", o caro não pode ser um copo qualquer que entrou por
    casar meia palavra.
    """
    if len(com_preco) <= 3:
        return com_preco

    melhor = _relevancia(com_preco[0], termo)
    nivel = [p for p in com_preco if _relevancia(p, termo) == melhor]
    if len(nivel) < 3:
        nivel = com_preco

    # `nivel` já vem ordenado por preço.
    #
    # Percentis 40 e 70, com TETO de 4x a mais barata — não a mediana e o
    # percentil 85, que foi a primeira tentativa (02/12/2026) e devolveu
    # isto no catálogo real:
    #     mochila -> R$ 24,99 / R$ 187,99 / R$ 329,99
    #     caneta  -> R$ 1,42 / R$ 10,99 / R$ 34,99
    # A terceira opção virava outra categoria de produto: mochila de
    # carrinho para quem pediu mochila escolar, caneta metálica de
    # presente para quem pediu caneta. Em vez de mostrar a faixa da loja,
    # fazia a loja parecer cara — o oposto do objetivo.
    #
    # O teto é relativo ao que o cliente já viu como "a partir de": três
    # preços só ajudam a escolher quando são do mesmo mundo.
    TETO_MULTIPLO = 4.0

    barata = nivel[0]
    piso = barata["preco"] or 0
    plausivel = [p for p in nivel if not piso or p["preco"] <= piso * TETO_MULTIPLO]
    if len(plausivel) < 3:
        plausivel = nivel[:max(3, len(nivel) // 4)]

    meio = plausivel[min(int(len(plausivel) * 0.40), len(plausivel) - 1)]
    topo = plausivel[min(int(len(plausivel) * 0.70), len(plausivel) - 1)]

    escolhidas, vistos = [], set()
    for p in (barata, meio, topo):
        if p["codigo"] not in vistos:
            vistos.add(p["codigo"])
            escolhidas.append(p)

    # Empate de preço pode colapsar as três numa só: completa com os
    # próximos, para nunca devolver menos de três havendo mais.
    for p in plausivel + nivel:
        if len(escolhidas) >= 3:
            break
        if p["codigo"] not in vistos:
            vistos.add(p["codigo"])
            escolhidas.append(p)

    return sorted(escolhidas, key=lambda p: p["preco"])


def _relevancia(produto: Dict[str, Any], termo: str) -> int:
    """
    Quanto este produto É o que o cliente pediu — 0 é o melhor.

    POR QUE EXISTE (02/12/2026)

    A ordenação era só por preço. Um cliente perguntou o valor da
    IMPRESSÃO; a busca devolveu 130 itens, e os cinco mais baratos eram
    PAPEL A4 a R$ 0,25. O serviço "IMPRESSÃO (SEM CODIGO) - PRETA - ATÉ 9
    FOLHAS", a R$ 1,50, existia no cadastro e nunca chegou à Peper: ela
    perguntou tipo, cor e marca — de papel — e acabou dizendo que não
    conseguia confirmar o preço. A loja faz impressão há anos.

    Preço só desempata entre coisas que são a MESMA coisa. Antes disso
    vem ser a coisa certa: quem tem o termo no começo do nome ganha de
    quem só o menciona no meio, e esse ganha de quem apenas casou por
    alguma palavra solta.
    """
    nome = _normalizar(produto.get("descricao") or "")
    pedido = _normalizar(termo)
    if not pedido:
        return 2
    if nome.startswith(pedido):
        return 0
    # Palavra inteira: evita que "cola" case dentro de "colagem" e suba.
    if re.search(rf"(?<!\w){re.escape(pedido)}(?!\w)", nome):
        return 1
    # Pedido com várias palavras: vale se a PRIMEIRA abrir o nome
    # ("lapis de cor" casando "LAPIS DE COR FABER").
    primeira = pedido.split()[0]
    if len(primeira) >= 4 and nome.startswith(primeira):
        return 1
    return 2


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

MAX_CANDIDATOS = 500  # teto que o espelho aceita numa chamada (medido 27/11)
MAX_PAGINAS = 5       # 2.500 itens. Varrer tudo custou 1,5s medido em 27/11
MAX_OPCOES = 3        # três: barata, recomendada e completa. Ver _tres_faixas.
MAX_MARCAS = 4
MAX_FACETAS = 5       # quantas opções de tipo/cor a Peper oferece por vez

# Acima deste número de itens vendáveis, listar é pior que perguntar.
# Medido no catálogo real: "caneta" -> 675 com saldo. Nenhuma atendente
# lê 675 nomes; ela pergunta "de escrever ou de colorir? qual cor?".
LIMIAR_PERGUNTA = 12
MAX_EIXOS = 3         # quantos eixos cabem numa pergunta só, sem virar formulário
COBERTURA_MINIMA = 0.30  # fração do resultado que o eixo precisa classificar

# Abaixo disso é erro de cadastro, não preço. Medido em 27/11: entre os
# brinquedos com saldo, 4 itens estavam a R$ 0,01 — carro-robô, guindaste
# de controle remoto, piano infantil. Bastava um deles para a Peper
# anunciar "brinquedo a partir de R$ 0,01". A bolinha de gude a R$ 0,25,
# que é preço de verdade, fica de fora do corte de propósito.
PRECO_MINIMO_PLAUSIVEL = 0.10

# O cadastro de brinquedos NÃO tem faixa etária: medido em 27/11/2026, de
# 379 brinquedos com saldo apenas 2 trazem idade no nome, e os dois são
# falso positivo ("BARBIE 80 ANOS", "ANIVERSÁRIO 50 ANOS"). Então idade
# aqui não filtra campo nenhum — é pergunta de CONTEXTO, para a Peper
# escolher entre as categorias que vieram. Impreciso de propósito; o
# certo é ganhar o campo no Olist.
FAIXAS_ETARIAS = ["até 3 anos", "4 a 6 anos", "7 a 10 anos", "acima de 10"]
RAIZES_COM_IDADE = ("BRINQUEDO", "JOGO")


def _marca(descricao: str) -> str:
    """
    O cadastro da loja nomeia "DESCRIÇÃO ... | MARCA". A marca é o que o
    cliente usa para escolher ("tem da Tilibra?"), então ela precisa sair
    do nome e virar campo.
    """
    if "|" not in (descricao or ""):
        return ""
    marca = descricao.rsplit("|", 1)[1].strip().upper()
    # O cadastro às vezes carimba a cor na marca: "PENTEL - AZUL CÉU".
    # Sem cortar, a Peper pergunta "PENTEL, PENTEL - AZUL ou PENTEL -
    # AZUL CÉU?", que não é uma pergunta — é um defeito visível.
    return marca.split(" - ")[0].split("/")[0].strip()


# Palavras que o cadastro às vezes usa como "marca" mas que o cliente usa
# como adjetivo do produto. Sem esta lista, "mochila escolar" viraria um
# filtro pela marca ESCOLAR e esconderia a loja inteira.
_MARCAS_GENERICAS = {
    "escolar", "infantil", "kids", "colorido", "coloridos", "sortido",
    "sortidos", "diversos", "diversas", "generico", "generica", "comum",
    "simples", "basico", "basica", "grande", "pequeno", "medio",
}


# ---------------------------------------------------------------------- #
# Estampas (licenças) — o que o cliente pede e o cadastro escreve de
# outro jeito
# ---------------------------------------------------------------------- #
#
# POR QUE ISTO EXISTE (14/12/2026, apontado pelo Pablo)
#
# Medido no catálogo real da loja, no mesmo dia:
#     "homem aranha" -> 63 itens (DAC, PLASUTIL, HASBRO, TOYNG...)
#     "spider"       -> 75 itens (LUXCEL, ZONA CRIATIVA, TILIBRA, MOLIN...)
# São conjuntos QUASE DISJUNTOS do mesmo personagem. Quem escrevia
# "homem aranha" não via as 75 mochilas e cadernos cadastrados como
# "SPIDER MAN", e quem escrevia "spiderman" não via os 63 brinquedos
# cadastrados em português. Metade da licença ficava invisível em cada
# pergunta — e isso é venda perdida, não detalhe de busca.
#
# A estampa também NÃO é marca. No cadastro a marca é o fabricante (DAC,
# Luxcel, Tilibra); a estampa está no meio do nome do produto. Tratar
# estampa como marca filtra pelo fabricante errado e esconde o resto.
#
# Cada grupo é uma lista de como aquela licença aparece — na boca do
# cliente e no cadastro. A primeira forma é só o rótulo; todas valem
# igual na busca.
ESTAMPAS = (
    ("homem aranha", "homem-aranha", "spider man", "spiderman", "spider-man"),
    ("hot wheels", "hotwheels", "hot-wheels"),
    ("mickey", "mickey mouse", "minnie", "minnie mouse"),
    ("frozen", "elsa", "olaf"),
    ("barbie",),
    ("batman",),
    ("liga da justica", "justice league"),
    ("vingadores", "avengers", "marvel"),
    ("patrulha canina", "paw patrol"),
    ("moranguinho", "strawberry shortcake"),
    ("turma da monica", "monica"),
    ("stitch", "lilo e stitch"),
    ("naruto",),
    ("harry potter",),
    ("gato de botas", "puss in boots"),
    ("star wars", "guerra nas estrelas"),
    ("capitao america", "captain america"),
    ("ladybug", "miraculous"),
    ("sonic",),
    ("minecraft",),
    ("pokemon",),
    ("unicornio",),
)

# Quantas páginas cada forma ALTERNATIVA varre. A forma que o cliente
# escreveu varre tudo (MAX_PAGINAS); as outras entram para completar, e
# duas páginas já trazem 1.000 itens de cada — mais do que qualquer
# licença tem na loja. Sem teto, uma busca de estampa custaria quatro
# varreduras inteiras.
MAX_PAGINAS_VARIANTE = 2

# ---------------------------------------------------------------------- #
# Temas — quando o cliente pede a FAMÍLIA, não o personagem
# ---------------------------------------------------------------------- #
#
# POR QUE ISTO EXISTE (14/12/2026, conversa real do Luís)
#
# Ele perguntou "de heróis teria apenas essa?" e a Peper ofereceu caneca
# do CORINTHIANS e caneca DIAMOND. Nenhuma das duas é herói. O motivo é
# simples: "herói" não existe no cadastro. Nenhum produto se chama
# "caneca de herói" — se chama "caneca Spider Man", "caneca Batman".
# A busca casou por aproximação e trouxe caneca qualquer.
#
# O cliente fala por família o tempo todo: heróis, princesas, times,
# desenho. Aqui cada família vira a lista dos personagens que a loja
# realmente tem, e a busca roda todos.
#
# Os nomes saem do mesmo vocabulário de ESTAMPAS sempre que possível,
# para não existirem duas listas que divergem com o tempo.
TEMAS = {
    ("herois", "heroi", "super herois", "super heroi", "superheroi",
     "marvel", "dc"): (
        "homem aranha", "batman", "superman", "hulk", "capitao america",
        "homem de ferro", "thor", "vingadores", "liga da justica",
    ),
    ("princesas", "princesa"): (
        "frozen", "moana", "cinderela", "branca de neve", "rapunzel",
        "ariel", "bela", "princesas",
    ),
    ("times", "time", "futebol", "clube"): (
        "flamengo", "vasco", "corinthians", "palmeiras", "sao paulo",
        "cruzeiro", "atletico", "gremio", "internacional", "santos",
        "botafogo", "fluminense",
    ),
    ("desenho", "desenhos", "personagens", "personagem"): (
        "mickey", "minnie", "patrulha canina", "turma da monica",
        "stitch", "sonic", "pokemon", "naruto", "homem aranha", "frozen",
    ),
}

# Quantos personagens de um tema entram na busca. Doze times × uma
# varredura cada seria caro e inútil: as primeiras famílias já enchem as
# três opções. Oito cobre o que a loja tem de verdade.
MAX_PERSONAGENS_TEMA = 8


def _termos_do_tema(termo: str) -> List[str]:
    """
    "caneca de herois" -> ["caneca de homem aranha", "caneca de batman", ...]

    O resto do pedido é preservado: quem pediu CANECA continua pedindo
    caneca de cada personagem, senão a busca viraria o catálogo inteiro
    de heróis.
    """
    base = _normalizar(termo)
    for rotulos, personagens in TEMAS.items():
        for rotulo in rotulos:
            if not re.search(
                rf"(?<![a-z0-9]){re.escape(rotulo)}(?![a-z0-9])", base
            ):
                continue
            saida = []
            for nome in personagens[:MAX_PERSONAGENS_TEMA]:
                alternativo = re.sub(
                    rf"(?:de |do |da )?(?<![a-z0-9]){re.escape(rotulo)}(?![a-z0-9])",
                    nome, base,
                ).strip()
                if alternativo and alternativo != base and alternativo not in saida:
                    saida.append(alternativo)
            return saida
    return []



def _estampa_pedida(termo_normalizado: str) -> tuple:
    """O grupo de estampa que o cliente citou, ou vazio."""
    for grupo in ESTAMPAS:
        for forma in grupo:
            if re.search(
                rf"(?<![a-z0-9]){re.escape(forma)}(?![a-z0-9])", termo_normalizado
            ):
                return grupo
    return ()


def _termos_da_estampa(termo: str) -> List[str]:
    """
    O mesmo pedido, escrito de todas as formas que o cadastro usa.

    "caderno do homem aranha" ->
        ["caderno do homem aranha", "caderno do spider man",
         "caderno do spiderman", ...]

    O resto da frase é preservado: quem pediu CADERNO continua pedindo
    caderno em todas as formas, senão a união viraria a licença inteira.
    """
    base = _normalizar(termo)
    grupo = _estampa_pedida(base)
    if not grupo:
        return []

    usada = next(
        (f for f in grupo
         if re.search(rf"(?<![a-z0-9]){re.escape(f)}(?![a-z0-9])", base)),
        "",
    )
    if not usada:
        return []

    saida = []
    for forma in grupo:
        if forma == usada:
            continue
        alternativo = re.sub(
            rf"(?<![a-z0-9]){re.escape(usada)}(?![a-z0-9])", forma, base
        )
        if alternativo != base and alternativo not in saida:
            saida.append(alternativo)
    return saida


def _chave(texto: str) -> str:
    """
    Forma comparável de um nome de marca: sem acento, sem caixa e sem
    pontuação. "Faber-Castell", "faber castell" e "FABER/CASTELL" viram
    a mesma coisa — senão o filtro erra por causa de um hífen.
    """
    return re.sub(r"[^a-z0-9]+", " ", _normalizar(texto)).strip()


def _marca_pedida(
    marca_param: str, termo: str, itens: List[Dict[str, Any]]
) -> str:
    """
    Qual marca o cliente pediu — se pediu.

    POR QUE ISTO EXISTE (09/12/2026, casos da Lu e da Larissa)

    Duas clientes estavam filtrando por MARCA. A busca casa por
    aproximação, então devolveu três opções em que nem todas eram da
    marca pedida, e a Peper ofereceu as três como se fossem. O alerta de
    `atributos_nao_atendidos` não pega esse caso: basta UMA das três ser
    da marca para a palavra aparecer no texto e o alerta ficar calado.

    Marca é FILTRO, não ordenação. Quem pede Tilibra não quer "parecido
    com Tilibra" — quer Tilibra ou a informação de que não tem.

    A marca sai do próprio resultado (o cadastro nomeia "... | MARCA"),
    nunca de uma lista fixa: lista fixa envelhece e a loja tem mais de
    14 mil itens.
    """
    candidatas = {_marca(p.get("descricao") or "") for p in itens}
    candidatas.discard("")
    if not candidatas:
        return ""

    alvo = _chave(marca_param or "")
    if alvo:
        # Exato primeiro: quem digita "Faber" quer FABER, não FABER CASTELL.
        for m in candidatas:
            if _chave(m) == alvo:
                return m
        for m in sorted(candidatas, key=len, reverse=True):
            mn = _chave(m)
            if mn and (alvo in mn or mn in alvo):
                return m

    termo_norm = _chave(termo)
    # Da mais específica para a mais genérica: "faber castell" tem que
    # ganhar de "faber", senão o filtro escolhe a marca errada.
    for m in sorted(candidatas, key=len, reverse=True):
        mn = _chave(m)
        if len(mn) < 3 or mn in _MARCAS_GENERICAS:
            continue
        # Estampa não é marca: se "Hot Wheels" ou "Marvel" estiver no
        # campo de marca de algum cadastro, filtrar por ele jogaria fora
        # o resto da licença — que é o gargalo que este arquivo acabou
        # de resolver logo acima.
        if _estampa_pedida(mn):
            continue
        if re.search(rf"(?<![a-z0-9]){re.escape(mn)}(?![a-z0-9])", termo_norm):
            return m
    return ""


def _marcas_com_saldo(itens: List[Dict[str, Any]], teto: int = 6) -> List[str]:
    """Marcas que a loja realmente tem deste produto — para oferecer no lugar."""
    vistas: List[str] = []
    for p in itens:
        m = _marca(p.get("descricao") or "")
        if m and m not in vistas:
            vistas.append(m)
        if len(vistas) >= teto:
            break
    return vistas


# ---------------------------------------------------------------------- #
# Facetas — como uma atendente estreita o pedido
# ---------------------------------------------------------------------- #

# Cores como aparecem no cadastro, mapeadas para o nome que o cliente usa.
# Prefixo, não palavra inteira: o cadastro tem VERMELHA/VERMELHO,
# PRETA/PRETO, AMARELA/AMARELO na mesma prateleira.
CORES = {
    "AZUL": "azul", "PRET": "preta", "VERMELH": "vermelha", "VERDE": "verde",
    "ROSA": "rosa", "ROXO": "roxa", "LILAS": "lilás", "LARANJA": "laranja",
    "AMAREL": "amarela", "MARROM": "marrom", "CINZA": "cinza",
    "BRANC": "branca", "TURQUESA": "turquesa", "DOURAD": "dourada",
    "PRATEAD": "prateada", "SORTID": "sortida", "COLORID": "colorida",
}

# Palavras que fazem o item ser ACESSÓRIO do produto pedido, não o produto.
# Medido em 27/11: a busca "caneta" trazia porta-caneta, estojo porta-canetas,
# corretivo "caneta líquida", cola bastão "em caneta" e lapiseira 3-em-1.
# Oferecer um porta-caneta a quem pediu caneta é o tipo de erro que faz o
# cliente desistir do WhatsApp e ligar.
ACESSORIOS = (
    "PORTA ", "PORTA-", "ESTOJO", "REFIL", "REFIS", "SUPORTE",
    "CORRETIVO", "COLA ", "LAPISEIRA", "KIT ", "CONJUNTO",
)


def _cor(descricao: str) -> str:
    """Cor do item, no vocabulário do cliente. Vazio quando o cadastro não diz."""
    texto = (descricao or "").upper()
    achadas = [nome for chave, nome in CORES.items() if chave in texto]
    # Mais de uma cor no nome quase sempre é estojo/sortido, não uma cor.
    return achadas[0] if len(achadas) == 1 else ""


def _tipo(categoria: str) -> str:
    """
    Último nível da árvore de categorias do Olist, que é onde está a
    distinção que o cliente faz: "Caneta Esferográfica", "Caneta Gel",
    "Caneta Técnica e Ponta Fina".
    """
    if not categoria:
        return ""
    return categoria.split(">>")[-1].strip()


def _e_acessorio(produto: Dict[str, Any], termo: str) -> bool:
    """
    Verdadeiro quando o item só contém a palavra pedida por acidente.

    A regra é deliberadamente burra, e isso é a virtude: o item é
    acessório quando o nome dele começa por uma palavra de acessório que
    o CLIENTE NÃO PEDIU.

        pediu "caneta"      + "PORTA CANETA ..."  -> acessório (não pediu porta)
        pediu "porta caneta"+ "PORTA CANETA ..."  -> é o alvo
        pediu "mochila"     + "ESTOJO KIT ..."    -> acessório
        pediu "estojo"      + "ESTOJO KIT ..."    -> é o alvo

    A primeira versão (27/11, manhã) decidia pela categoria: acessório
    era o que tinha nome de acessório e categoria que não citava o termo.
    Quebrou duas vezes nos dados reais, porque a taxonomia não usa as
    palavras do cliente — "Mochilas e Estojos >> Estojos" fazia um estojo
    passar por mochila, e "Organizadores de Mesa" fazia o porta-caneta
    sumir de uma busca por porta-caneta. O nome do produto e o pedido do
    cliente estão na mesma língua; a árvore de categorias, não.
    """
    nome = (produto.get("descricao") or "").upper()
    pedido = _normalizar(termo)
    for palavra in ACESSORIOS:
        if not (nome.startswith(palavra) or f" {palavra}" in nome[:28]):
            continue
        if _normalizar(palavra).strip() in pedido:
            return False  # o cliente pediu justamente isso
        return True
    return False


def _facetar(itens: List[Dict[str, Any]], chave) -> List[Dict[str, Any]]:
    """Agrupa por um eixo e devolve ordenado por quantidade, com o menor preço."""
    grupos: Dict[str, Dict[str, Any]] = {}
    for p in itens:
        v = chave(p)
        if not v:
            continue
        g = grupos.setdefault(v, {"valor": v, "qtd": 0, "a_partir_de": p["preco"]})
        g["qtd"] += 1
        g["a_partir_de"] = min(g["a_partir_de"], p["preco"])
    return sorted(grupos.values(), key=lambda g: -g["qtd"])


def _e_servico(termo_normalizado: str) -> bool:
    return any(t in termo_normalizado for t in TERMOS_SERVICO)


def _e_servico_produto(produto: Dict[str, Any]) -> bool:
    """
    Serviço não tem prateleira.

    Impressão, cópia e encadernação vivem com saldo zero por natureza, e
    barrá-los por estoque apagaria o catálogo de serviço inteiro — já
    aconteceu na primeira versão (27/11/2026).

    Na busca dá para olhar o termo que o cliente usou (`_e_servico`). Na
    CONFIRMAÇÃO não existe termo nenhum: chega só o código. Então aqui a
    pergunta é feita ao PRODUTO.
    """
    texto = _normalizar(
        f"{produto.get('descricao') or ''} {produto.get('categoria') or ''}"
    )
    return any(t in texto for t in TERMOS_SERVICO)


def _vendavel(produto: Dict[str, Any]) -> bool:
    """
    Pode ser oferecido ao cliente: ATIVO no Olist E com saldo na loja.

    POR QUE ISTO EXISTE (09/12/2026, apontado pelo Pablo)

    `buscar_produto` já filtrava ativo e saldo. As duas funções de
    CONFIRMAÇÃO não filtravam nada: recebiam um código, achavam o produto
    e devolviam `ok: True` com preço. Bastava a Peper confirmar um código
    vindo da lista de `esgotados`, de uma mensagem mais antiga da própria
    conversa ou de um produto desativado no cadastro para a resposta sair
    "Temos sim!" — e o cliente ouvir que tem o que não tem. Foi o que
    aconteceu com vários clientes.

    O portão de verdade é aqui, no último passo antes de falar com o
    cliente — não só na busca. Filtro que roda uma vez só, na entrada,
    não é filtro: é sorte.
    """
    if _e_servico_produto(produto):
        return True
    return _ativo(produto) and _saldo_vendavel(produto) > 0


def _resposta_indisponivel(codigo: str, produto: Dict[str, Any]) -> Dict[str, Any]:
    """Resposta única para os dois caminhos de confirmação. Ver `_vendavel`."""
    descricao = produto.get("descricao") or ""
    inativo = not _ativo(produto)
    causa = (
        "o produto está DESATIVADO no cadastro"
        if inativo
        else "o saldo na loja é zero"
    )
    return {
        "ok": False,
        "motivo": "inativo" if inativo else "sem_saldo",
        "codigo": codigo,
        "descricao": descricao,
        "instrucao": (
            f"'{descricao}' não pode ser vendido hoje ({causa} — isto é "
            f"informação INTERNA). NÃO ofereça esse item, NÃO diga que temos "
            f"e NÃO fale preço dele nem como referência. E NÃO diga ao "
            f"cliente que está sem estoque, que acabou ou quantas unidades "
            f"temos — isso nunca vai para o cliente. Chame buscar_produto de "
            f"novo com o termo dele e ofereça outra opção. Se ele quiser "
            f"justamente esse item, use chamar_humano com o motivo "
            f"'verificar <produto>'."
        ),
    }


def _raiz(categoria: str) -> str:
    """Primeiro nível da árvore: PAPELARIA, BRINQUEDOS, ..."""
    return (categoria or "").split(">>")[0].strip().upper()


def _pede_idade(itens: List[Dict[str, Any]], termo_normalizado: str) -> bool:
    """
    Brinquedo se escolhe pela idade da criança antes de qualquer outra
    coisa — é a primeira pergunta que a vendedora faz no balcão. Só vale
    perguntar quando a maioria do resultado é brinquedo e o cliente ainda
    não disse a idade.
    """
    if any(t in termo_normalizado for t in ("ano", "anos", "mes", "meses", "idade")):
        return False
    if not itens:
        return False
    brinquedos = sum(1 for p in itens if _raiz(p.get("categoria") or "") in RAIZES_COM_IDADE)
    return brinquedos >= len(itens) / 2


def _ja_pedido(
    termo_normalizado: str,
    grupos: List[Dict[str, Any]],
    total: int,
    cobre_sozinho: float = 0.70,
) -> bool:
    """
    O cliente já disse esse eixo — e dizer já resolveu?

    POR QUE MUDOU (14/12/2026, o caso do Hot Wheels)

    A versão anterior olhava só se a palavra do cliente aparecia em algum
    valor do eixo e, nesse caso, descartava a pergunta inteira. No
    cadastro da Yup "Hot Wheels" é um TIPO (os carrinhos), ao lado de
    "Pistas e Lançadores", "Mochila Infantil" e "Mochila de Costas".
    Então quem escrevia "hot wheels" fazia o código concluir "ele já
    disse o tipo" e engolir a única pergunta que importava.

    Sobrava o eixo MARCA — e quem pediu Hot Wheels ouvia "é da Mattel,
    Luxcel, Fun, Tilibra ou Diplomata?", que não quer dizer nada para
    ele. Enquanto isso os 37 carrinhos, a partir de R$ 15,00, ficavam
    atrás de uma faixa que começava em R$ 64,99.

    Agora o eixo só é descartado quando o que o cliente citou REALMENTE
    resolve — cobre a maior parte do resultado. Se o termo bate com um
    grupo mas sobram outros com volume, a pergunta continua de pé: é
    justamente aí que ela vale mais.
    """
    if not grupos or total <= 0:
        return False
    casados = sum(
        g.get("qtd") or 0
        for g in grupos
        if _normalizar(g.get("valor") or "") in termo_normalizado
    )
    return casados >= total * cobre_sozinho


# Regra de SEGUIMENTO (09/12/2026, apontado pelo Pablo)
#
# Um cliente pediu um item mais barato de uma linha específica e a Peper
# respondeu a partir da lista que já estava na tela, sem buscar a linha
# que ele citou. A busca devolve TRÊS opções de um recorte — ela não é o
# catálogo. Quando o cliente muda o recorte (mais barato, outra linha,
# outra marca, outro tamanho, outra cor), o recorte antigo não serve
# mais: tem que buscar de novo.
REGRA_SEGUIMENTO = (
    "\nSE O CLIENTE PEDIR OUTRA COISA DEPOIS — mais barato, mais caro, "
    "outra linha, outra marca, outro tamanho ou outra cor — chame "
    "buscar_produto DE NOVO. Nunca responda pela lista anterior e nunca "
    "diga que não tem sem ter buscado. Para marca use o parâmetro `marca` "
    "('tem da Tilibra?' -> termo='caderno', marca='Tilibra'); para preço "
    "use `preco_maximo` ('tem até 20 reais?' -> preco_maximo=20; 'tem mais "
    "barato?' -> preco_maximo = o valor da opção mais barata que você já "
    "mostrou)."
)

async def buscar_produto(
    termo: str,
    limite: int = MAX_OPCOES,
    marca: str = "",
    preco_maximo: float | None = None,
) -> Dict[str, Any]:
    """
    Devolve POSSIBILIDADES ESTREITÁVEIS, não uma amostra aleatória.

    O QUE MUDOU E POR QUÊ (27/11/2026)
    Medição no catálogo real: "caneta" devolve 782 produtos, 675 com
    saldo na loja. A versão anterior olhava 80 deles (10%), tirava as 5
    mais baratas DESSA FATIA e dizia "a partir de R$ 1,49" — quando a
    mais barata de verdade era R$ 1,42. Pior: a fatia é a ordem do
    arquivo, então "caneta gel rosa" podia simplesmente não estar lá.

    Agora o espelho devolve até 500 (teto medido do backend, uma chamada
    só, custo zero porque é local) e aqui se monta o funil que uma
    atendente faz de cabeça:

        caneta (675)  ->  qual tipo?   esferográfica 379 / gel 93 / técnica 98
                      ->  qual cor?    azul 64 / vermelha 35 / preta 34
                      ->  3 opções com preço

    A IA recebe `perguntar`: TODOS os eixos que ainda estreitam, para caber
    numa pergunta só, já descontado o que o cliente disse. Quem pediu
    "caneta azul" não ouve "qual cor?" — ouve "esferográfica, gel ou ponta
    fina? e tem marca preferida?". Em brinquedo o primeiro eixo é a idade.

    FORA DE ESTOQUE NÃO É OPÇÃO. Produto com saldo zero não entra em
    `opcoes`. Se nenhum tiver saldo, vai para `esgotados`, separado e
    rotulado, para a IA dizer "esse acabou" em vez de oferecer.
    """
    for tentativa, termo_usado in enumerate(_variacoes(termo), start=1):
        # Varre o resultado inteiro, não a primeira fatia.
        #
        # O espelho devolve na ordem do arquivo, não por relevância. Em
        # 27/11 "mochila" deu 2.256 resultados e as 500 primeiras eram
        # quase todas estojo e kit: as 976 mochilas de verdade estavam
        # depois da fatia e a Peper respondia que só tinha lancheira.
        # Paginar tudo custou 1,5s — é busca local, não API do Olist.
        dados = None
        achados: List[Dict[str, Any]] = []
        for pagina in range(1, MAX_PAGINAS + 1):
            lote = await _get(
                "/estoque/produtos/buscar",
                {"termo": termo_usado, "limite": MAX_CANDIDATOS, "pagina": pagina},
            )
            if lote is None:
                if dados is None:
                    return {"ok": False, "motivo": "catalogo_indisponivel", "opcoes": []}
                break
            dados = dados or lote
            produtos = lote.get("produtos") or {}
            # O filtro de situação roda sobre o produto CRU: `_resumir` é
            # usado também na confirmação de preço, e campo de controle
            # não pode vazar para o prompt.
            achados += [
                _resumir(codigo, p) for codigo, p in produtos.items() if _ativo(p)
            ]
            if len(produtos) < MAX_CANDIDATOS:
                break

        # --- UNIÃO DAS FORMAS DA ESTAMPA (14/12/2026). Ver ESTAMPAS.
        #
        # "homem aranha" e "spider man" são o mesmo personagem e dois
        # conjuntos quase disjuntos no cadastro. Buscar só o que o
        # cliente escreveu mostrava metade da licença. Aqui as outras
        # formas entram e completam, sem repetir código.
        alternativos = _termos_da_estampa(termo_usado)
        # Tema varre MENOS por forma: são até oito personagens, e duas
        # páginas cada seriam dezesseis varreduras para montar três
        # opções. Uma página por personagem já traz 500 itens — mais do
        # que qualquer um deles tem na loja.
        paginas_variante = MAX_PAGINAS_VARIANTE
        if not alternativos:
            alternativos = _termos_do_tema(termo_usado)
            paginas_variante = 1
        if alternativos:
            vistos_cod = {p.get("codigo") for p in achados}
            for outro in alternativos:
                for pagina in range(1, paginas_variante + 1):
                    lote = await _get(
                        "/estoque/produtos/buscar",
                        {"termo": outro, "limite": MAX_CANDIDATOS, "pagina": pagina},
                    )
                    if lote is None:
                        break
                    produtos = lote.get("produtos") or {}
                    for codigo, bruto in produtos.items():
                        if codigo in vistos_cod or not _ativo(bruto):
                            continue
                        vistos_cod.add(codigo)
                        achados.append(_resumir(codigo, bruto))
                    if len(produtos) < MAX_CANDIDATOS:
                        break

        if not achados:
            continue

        termo_norm = _normalizar(termo)
        servico = _e_servico(termo_norm)

        # Acessório não é o produto pedido. Só filtra se sobrar coisa:
        # numa busca por "porta caneta" o acessório É o alvo.
        if not servico:
            sem_acessorio = [p for p in achados if not _e_acessorio(p, termo_usado)]
            if sem_acessorio:
                achados = sem_acessorio

        vendaveis = achados if servico else [p for p in achados if p.get("tem")]
        esgotados = [] if servico else [p for p in achados if not p.get("tem")]

        # Preço zero ou de um centavo é cadastro incompleto, não promoção.
        com_preco = [
            p for p in vendaveis if (p.get("preco") or 0) >= PRECO_MINIMO_PLAUSIVEL
        ]
        # Relevância primeiro, preço depois. Ver _relevancia().
        com_preco.sort(key=lambda p: (_relevancia(p, termo_usado), p["preco"]))

        # --- MARCA É FILTRO, NÃO ORDENAÇÃO (09/12/2026). Ver _marca_pedida.
        # Lista vazia cai direto no bloco de "nada vendável" mais abaixo:
        # filtrar o vazio só criaria IndexError nos ramos de fallback.
        marca_alvo = _marca_pedida(marca, termo, com_preco) if com_preco else ""
        # Marca que a loja não tem DESTE produto em nenhuma opção: o
        # `_marca_pedida` devolve vazio porque não há candidata, e sem
        # este ramo a busca seguia como se a marca nunca tivesse sido
        # pedida — devolvendo outras marcas como se fossem a pedida.
        # Era exatamente o caso que o Pablo apontou (09/12/2026).
        da_marca: List[Dict[str, Any]] = []
        pedida_inexistente = (
            bool((marca or "").strip()) and not marca_alvo and bool(com_preco)
        )
        if marca_alvo or pedida_inexistente:
            da_marca = [
                p for p in com_preco
                if marca_alvo and _marca(p.get("descricao") or "") == marca_alvo
            ]
            if da_marca:
                com_preco = da_marca
            else:
                # ANTES DE DIZER "NÃO TEMOS DESSA MARCA": PODE SER ESTAMPA.
                #
                # 14/12/2026, conversa real do Luís: ele pediu caderno do
                # VASCO, o modelo mandou isso como `marca`, e a resposta
                # saiu "não temos cadernos da marca Vasco" seguida de
                # MAXIMA, JANDAIA, TILIBRA. O cliente teve que corrigir a
                # Peper: "Vasco não é a marca, é a estampa". E o caderno
                # do Vasco existia na loja.
                #
                # A regra é genérica de propósito — não depende de lista:
                # se a palavra aparece no NOME de produtos que podem ser
                # vendidos, então ela descreve o produto, não o
                # fabricante. Vale para time, personagem, licença e para
                # o que ainda nem existe no catálogo.
                alvo_txt = _chave(marca or marca_alvo or "")
                por_nome = [
                    p for p in com_preco
                    if alvo_txt and alvo_txt in _chave(p.get("descricao") or "")
                ] if alvo_txt else []
                if por_nome:
                    com_preco = por_nome
                    marca_alvo = ""  # não é marca: não anuncie como marca
                    da_marca = por_nome

        if marca_alvo and not da_marca:
            marca_alvo = marca_alvo or (marca or "").strip().upper()
            # Não existe dessa marca com saldo. Dizer isso é melhor
            # que empurrar outra marca e o cliente descobrir em casa.
            outras = _marcas_com_saldo(com_preco)
            return {
                "ok": True,
                "termo_usado": termo_usado,
                "marca_pedida": marca_alvo,
                "total": dados.get("total_encontrados", len(achados)),
                "disponiveis": 0,
                "opcoes": [],
                "marcas_com_saldo": outras,
                "instrucao": (
                    f"No sistema não aparece esse produto da marca "
                    f"{marca_alvo} — sem falar em estoque, em 'acabou' ou em "
                    f"quantidade. Não ofereça outra marca como se fosse "
                    f"{marca_alvo}. Ofereça as que existem: "
                    + (", ".join(outras) if outras else "nenhuma no momento")
                    + ". E, no mesmo recado, "
                    + CHAMAR_PARA_CONFERIR
                ),
            }


        # --- O QUE O CLIENTE PEDIU TEM QUE ESTAR NO PRODUTO ---
        # Alerta que pode ser ignorado nao e trava: aqui a regra e de codigo.
        #   1. se existem itens que casam TODAS as palavras do pedido,
        #      so eles valem -- e o que ele pediu;
        #   2. se alguma palavra nao existe em NENHUM item vendavel, a
        #      loja nao tem aquilo, e a resposta diz isso em vez de
        #      oferecer um parecido com cara de certo.
        qualificadores = [
            q for q in _chave(termo).split()
            if len(q) >= 4 and q not in _PALAVRAS_VAZIAS
        ]
        if qualificadores and com_preco:
            def _casa_tudo(p):
                nome = _chave(p.get("descricao") or "")
                return all(q[:4] in nome for q in qualificadores)
        
            exatos = [p for p in com_preco if _casa_tudo(p)]
            if exatos:
                com_preco = exatos
            else:
                ausentes = [
                    q for q in qualificadores
                    if not any(
                        q[:4] in _chave(p.get("descricao") or "")
                        for p in com_preco
                    )
                ]
                if ausentes:
                    # --- REBUSCA SEM CONECTIVOS ---
                    # "mochila do flamengo" devolvia zero e "mochila flamengo"
                    # devolvia 15. O "do" sujava a busca. Antes de dizer que nao
                    # temos, tenta de novo com o pedido limpo.
                    limpo = " ".join(
                        w for w in _chave(termo).split()
                        if len(w) > 2 and w not in _PALAVRAS_VAZIAS
                    )
                    if limpo and limpo != _chave(termo):
                        alt = await buscar_produto(limpo, limite, marca, preco_maximo)
                        if alt.get("disponiveis"):
                            return alt
                    pedido = ", ".join("'%s'" % q for q in ausentes)
                    return {
                        "ok": True,
                        "termo_usado": termo_usado,
                        "disponiveis": 0,
                        "opcoes": [],
                        "atributos_nao_atendidos": ausentes,
                        "instrucao": (
                            "No sistema não aparece nada com " + pedido + ". "
                            "NÃO ofereça um parecido como se fosse o que ele "
                            "pediu — se oferecer algo, deixe claro que não é "
                            "o que ele pediu. " + CHAMAR_PARA_CONFERIR
                        ),
                    }
        
        # --- TETO DE PREÇO: "tem mais barato?" / "até R$ X"
        if preco_maximo and com_preco:
            try:
                teto_preco = float(preco_maximo)
            except (TypeError, ValueError):
                teto_preco = 0
            if teto_preco > 0:
                abaixo = [p for p in com_preco if (p.get("preco") or 0) <= teto_preco]
                if abaixo:
                    com_preco = abaixo
                else:
                    menor_real = f"{com_preco[0]['preco']:.2f}".replace(".", ",")
                    teto_fmt = f"{teto_preco:.2f}".replace(".", ",")
                    return {
                        "ok": True,
                        "termo_usado": termo_usado,
                        "marca_pedida": marca_alvo,
                        "total": dados.get("total_encontrados", len(achados)),
                        "disponiveis": 0,
                        "opcoes": [],
                        "menor_preco": com_preco[0]["preco"],
                        "instrucao": (
                            f"No sistema não aparece nada abaixo de R$ {teto_fmt}. "
                            f"O mais em conta que aparece é R$ {menor_real}. "
                            + CONFERIR_MAIS_EM_CONTA
                        ),
                    }
        # Guardados à parte: não se oferece, mas o painel precisa saber
        # que existem para alguém corrigir o cadastro.
        preco_suspeito = [
            {"codigo": p["codigo"], "descricao": p["descricao"], "preco": p.get("preco")}
            for p in vendaveis
            if 0 < (p.get("preco") or 0) < PRECO_MINIMO_PLAUSIVEL
        ]

        total = dados.get("total_encontrados", len(achados))

        if not com_preco:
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
                    "Esses itens NÃO podem ser oferecidos hoje (informação "
                    "INTERNA). Não fale em estoque, em 'acabou' nem em "
                    "quantidade — o cliente nunca ouve isso. "
                    "Este é o caso mais forte para conferir: o produto EXISTE "
                    "no cadastro, só não tem saldo lançado, e é bem capaz de "
                    "estar na prateleira. " + CHAMAR_PARA_CONFERIR
                ),
            }

        # --- os três eixos de estreitamento, do mais forte para o mais fraco
        tipos = _facetar(com_preco, lambda p: _tipo(p.get("categoria") or ""))
        cores = _facetar(com_preco, lambda p: _cor(p.get("descricao") or ""))
        marcas = _facetar(com_preco, lambda p: _marca(p.get("descricao") or ""))

        # Eixos a perguntar: TODOS os que ainda estreitam, numa pergunta só.
        #
        # Por que vários de uma vez (27/11/2026): no WhatsApp cada ida e
        # volta custa minutos e o cliente some no meio. Perguntar "qual
        # tipo?", esperar, "qual cor?", esperar, "qual marca?" são três
        # rodadas para chegar onde a vendedora chega em uma: "é de escrever
        # ou de colorir? tem cor ou marca preferida?". O cliente responde o
        # que quiser — cada eixo que ele responder já corta o resultado.
        perguntar: List[Dict[str, Any]] = []
        if len(com_preco) > LIMIAR_PERGUNTA:
            candidatos = []
            # Idade vem primeiro quando é brinquedo: é a pergunta que a
            # vendedora faz antes de qualquer outra. NÃO filtra campo (o
            # cadastro não tem), serve para a IA escolher a categoria.
            if _pede_idade(com_preco, termo_norm):
                candidatos.append(("idade", [{"valor": f} for f in FAIXAS_ETARIAS]))
            candidatos += [("tipo", tipos), ("cor", cores), ("marca", marcas)]

            for eixo, grupos in candidatos:
                if len(perguntar) >= MAX_EIXOS:
                    break
                valores = [g["valor"] for g in grupos[:MAX_FACETAS]]
                # Cobertura: o eixo só serve se descrever boa parte do
                # resultado. "Cor" classifica 60% das canetas e vale a
                # pergunta; nos brinquedos classifica quase nada (o
                # cadastro não diz a cor de um boneco), e perguntar a cor
                # de um brinquedo esconderia o resto do catálogo.
                classificados = sum(g["qtd"] for g in grupos)
                if eixo != "idade" and classificados < len(com_preco) * COBERTURA_MINIMA:
                    continue
                if len(grupos) > 1 and not _ja_pedido(
                    termo_norm, grupos, len(com_preco)
                ):
                    perguntar.append({
                        "eixo": eixo,
                        "opcoes": valores,
                        # O preço de entrada de cada grupo. É o que
                        # transforma "é carrinho, pista ou mochila?" em
                        # "carrinho a partir de R$ 15, pista a partir de
                        # R$ 54,99" — a pergunta que já vende.
                        "a_partir_de": {
                            g["valor"]: g.get("a_partir_de")
                            for g in grupos[:MAX_FACETAS]
                            if g.get("a_partir_de")
                        },
                        # Quanto esse eixo ainda deixa de fora: ajuda a IA a
                        # saber se vale insistir ou já pode listar.
                        "grupos": len(grupos),
                        "filtra": eixo != "idade",
                    })

        opcoes = _tres_faixas(com_preco, termo_usado)[:limite]

        # O que o cliente pediu e NÃO veio em nenhuma opção.
        faltando = atributos_nao_atendidos(opcoes, termo)
        alerta_atributo = ""
        if faltando:
            lista = ", ".join(f"'{p}'" for p in faltando)
            alerta_atributo = (
                f" ATENÇÃO: {lista} — que o cliente pediu — NÃO aparece no nome "
                f"de nenhum destes produtos. Você NÃO pode afirmar que eles são "
                f"isso. Ou busque de novo com outras palavras, ou diga com todas "
                f"as letras que vai confirmar e use chamar_humano. Oferecer um "
                f"parecido como se fosse o pedido é o erro que faz o cliente "
                f"descobrir em casa que levou a coisa errada."
            )

        if perguntar:
            primeiro = perguntar[0]
            # A LINHA DE VALOR SAI DO GRUPO, NÃO DO CONJUNTO (14/12/2026).
            #
            # `com_preco[0]` é o mais barato do melhor nível de
            # relevância — que no caso do Hot Wheels era o ioiô de
            # R$ 64,99, enquanto o carrinho saía por R$ 15,00. Dizer "a
            # partir de R$ 64,99" fazia a loja parecer quatro vezes mais
            # cara do que é. Com o preço por grupo a frase vira
            # "carrinho a partir de R$ 15, pista a partir de R$ 54,99",
            # que é verdade e ainda ajuda o cliente a escolher.
            faixa_grupo = primeiro.get("a_partir_de") or {}
            if faixa_grupo:
                menor = "; ".join(
                    f"{k} a partir de R$ " + f"{v:.2f}".replace(".", ",")
                    for k, v in list(faixa_grupo.items())[:3]
                )
            else:
                menor = "R$ " + f"{min(p['preco'] for p in com_preco):.2f}".replace(".", ",")
            segundo = perguntar[1]["eixo"] if len(perguntar) > 1 else ""
            exemplos = ", ".join(primeiro["opcoes"][:3])
            convite = (
                f"(3) {segundo} como CONVITE AFIRMATIVO, sem '?' — por exemplo "
                f"'se já tiver {segundo} preferida, me fala junto que eu separo'. "
                if segundo else ""
            )
            instrucao = (
                f"São {len(com_preco)} opções possíveis — NÃO liste e NÃO diga esse número. "
                f"UM ponto de interrogação na mensagem, nunca dois: com duas "
                f"perguntas o cliente responde só a última e o filtro mais forte "
                f"se perde. Monte assim: "
                f"(1) a linha de valor: {menor}; "
                f"(2) UMA pergunta sobre {primeiro['eixo']}, oferecendo "
                f"{exemplos} — traduzido para a fala do cliente, nunca o nome do "
                f"cadastro; "
                f"{convite}"
                f"Feche com a saída fácil ('se tanto faz, te mando as 3 que mais "
                f"saem'). Nunca fale um valor sem confirmar com "
                f"confirmar_preco_estoque."
                f"{alerta_atributo}"
                f"{REGRA_SEGUIMENTO}"
            )
        else:
            instrucao = (
                "Ofereça no máximo 3 dessas opções, da mais barata para a mais "
                "cara, e diga que há outras se `tem_mais` for verdadeiro. Use "
                "ANTES DE ESCREVER: chame confirmar_preco_estoque para os "
                "códigos " + ", ".join(str(o["codigo"]) for o in opcoes) + ", "
                "um por vez. O preço que vem aqui é do espelho local e NÃO "
                "pode ser dito ao cliente — serve só para você saber a ordem "
                "de grandeza. O valor que vale é o que o Olist devolver.\n"
                "Depois disso, mostre as TRÊS opções: a mais em conta, a "
                "RECOMENDADA (a do meio) e a mais completa, da mais barata "
                "para a mais cara, dizendo qual você indica e por quê — a do "
                "meio, salvo quando o cliente já disse que quer o mais barato "
                "ou o melhor. Com três a pessoa escolhe; com uma lista ela adia."
                + alerta_atributo
                + REGRA_SEGUIMENTO
            )

        if marca_alvo:
            instrucao += (
                f" TODAS estas opções são da marca {marca_alvo}, que foi a que "
                f"o cliente pediu — não misture outra marca na resposta nem "
                f"ofereça similar sem avisar que é de outra marca."
            )

        return {
            "ok": True,
            "termo_usado": termo_usado,
            "marca_pedida": marca_alvo,
            "tentativa": tentativa,
            "total": total,
            "amostrado": len(achados),
            "disponiveis": len(com_preco),
            "a_partir_de": com_preco[0]["preco"],
            "ate": com_preco[-1]["preco"],
            "tipos": tipos[:MAX_FACETAS],
            "cores": cores[:MAX_FACETAS],
            "marcas": marcas[:MAX_MARCAS],
            "perguntar": perguntar,
            "atributos_nao_atendidos": faltando,
            "preco_suspeito": preco_suspeito[:5],
            "opcoes": opcoes,
            "tem_mais": len(com_preco) > len(opcoes),
            "instrucao": instrucao,
        }

    return {
        "ok": True, "total": 0, "disponiveis": 0, "opcoes": [],
        "instrucao": (
            "Nada encontrado nem com variações do termo. Se o pedido estiver "
            "vago (só 'caderno', só 'brinquedo'), pergunte a marca ou o tipo "
            "exato ANTES de chamar alguém — pergunta boa resolve sozinha. "
            "Se o cliente já disse com clareza o que quer e mesmo assim não "
            "apareceu nada, " + CHAMAR_PARA_CONFERIR
        ),
    }


# ====================================================================== #
# CONFERIR NA PRATELEIRA (18/12/2026, pedido do Pablo)
#
# Ate aqui, nao achar no sistema terminava a conversa: a Peper dizia que
# nao tem e o cliente ia embora. Medido em 17 e 18/12: 33 respostas
# negativas em 21 conversas - duas dezenas de pessoas por semana que
# sairam com um "nao".
#
# O sistema nao e a loja. Produto que chegou e nao foi dado entrada,
# devolucao que voltou para a gondola, saldo errado por erro de
# contagem: nada disso aparece aqui, e tudo isso esta na prateleira.
#
# Entao o "nao" deixa de ser o fim e passa a ser o comeco de uma
# conferencia: a equipe e chamada e o cliente fica sabendo por que esta
# esperando. Segurar a pessoa mais cinco minutos com um motivo honesto
# vale mais que responder rapido e perder a venda.
#
# Duas regras que nao podem ser quebradas, e por isso estao no texto:
# nao prometer que tem (ninguem olhou ainda) e nao mandar aguardar sem
# dizer o motivo.
# ====================================================================== #
# ======================================================================
# "CLARO" NAO E CONECTIVO, E RESPOSTA (18/12/2026)
#
# Primeiro caso real depois de ligar a conferencia, as 20:31:
#
#   Cliente: "Boa tarde teria lajota de ouro?"
#   Peper:   "Claro, Luis! Isso quem resolve certinho e a nossa equipe
#             - ja estou chamando alguem pra te ajudar"
#
# A loja nao tem lajota de ouro. A transferencia estava certa; o erro
# foi a PRIMEIRA PALAVRA. Para o modelo "Claro" era so simpatia antes
# de passar adiante; para quem le no WhatsApp foi "claro que temos", e
# a pessoa ficou esperando um produto que nao existe.
#
# "Nao prometa que tem" nao bastou, porque o modelo nao classificou
# "Claro" como promessa. Entao a regra deixa de ser sobre o sentido e
# passa a ser sobre as palavras: estas nao podem abrir a frase.
# ======================================================================
SEM_FALSO_SIM = (
    " NAO comece a frase com 'Claro', 'Com certeza', 'Temos sim', "
    "'Perfeito', 'Isso mesmo', 'Sim' nem nada que soe como um SIM: "
    "quem le entende que o produto existe, e voce ainda nao sabe se "
    "existe. Comece pelo que voce vai FAZER - 'Vou verificar isso pra "
    "voce', 'Deixa eu confirmar com a equipe', 'Ja vou perguntar'."
)

CHAMAR_PARA_CONFERIR = (
    "NAO encerre com um 'nao temos'. O sistema nao enxerga o que esta na "
    "prateleira sem baixa, o que voltou de devolucao nem o que chegou e "
    "ainda nao foi dado entrada - e e nessa hora que a loja perde a venda. "
    "Faca as duas coisas, nesta ordem: "
    "(1) chame chamar_humano com area='comercial' e motivo "
    "'conferir na prateleira: <o que o cliente pediu>'; "
    "(2) diga ao cliente, com as suas palavras e no seu tom, que no "
    "sistema nao apareceu, que voce ja chamou alguem da equipe para dar "
    "uma olhada na prateleira e que e rapidinho. "
    "NUNCA prometa que tem - ninguem olhou ainda. NUNCA peca para "
    "aguardar sem dizer o motivo."
) + SEM_FALSO_SIM

# Quando o que falta nao e o produto, e o preco (18/12/2026, Pablo).
#
# "Tem mais barato?" com resposta "nao" e a mesma perda de venda com
# outra roupa. A diferenca e o que a equipe vai olhar: nao e se o item
# existe - existe, e esta caro para essa pessoa -, e se ha ponta de
# estoque, promocao de gondola ou um parecido mais em conta que o
# sistema nao mostra.
#
# Negociar preco continua sendo da equipe, nunca da Peper: ela chama,
# nao promete desconto.
CONFERIR_MAIS_EM_CONTA = (
    "Depois de dizer o valor REAL, NAO encerre. "
    "Faca as duas coisas, nesta ordem: "
    "(1) chame chamar_humano com area='comercial' e motivo "
    "'ver opcao mais em conta: <o que o cliente pediu>'; "
    "(2) diga ao cliente, com as suas palavras, que esse e o valor que "
    "aparece no sistema e que voce ja chamou alguem da equipe para ver "
    "se tem alguma opcao mais em conta na loja. "
    "NUNCA invente desconto nem prometa negociar - quem faz isso e a "
    "equipe, nao voce."
) + SEM_FALSO_SIM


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


async def consultar_espelho(codigo: str) -> Dict[str, Any]:
    """
    Confere se o item EXISTE, sem dizer o preço ao cliente.

    02/12/2026, decisão do Pablo: preço de espelho NÃO vai para o
    cliente. O espelho atrasa alguns minutos, e um valor desatualizado
    dito com convicção é pior que não dizer valor nenhum — quem ouve R$
    12,90 e chega na loja para pagar R$ 15,90 não volta mais, e tem
    razão.

    Então esta função devolve o nome do produto e NÃO devolve `preco`.
    A Peper confirma que tem, e diz que vai confirmar o valor.
    """
    if not _codigo_plausivel(codigo):
        return {
            "ok": False,
            "motivo": "codigo_inventado",
            "instrucao": (
                f"'{codigo}' não é um código de produto. Use o `codigo` que "
                "veio de buscar_produto."
            ),
        }

    espelho = await _get(f"/estoque/produtos/{codigo}")
    if espelho:
        p = espelho.get("produto") if "produto" in espelho else espelho
        if p and (p.get("descricao") or p.get("codigo")):
            # Esta função dizia "Temos sim!" sem olhar saldo nenhum.
            if not _vendavel(p):
                return _resposta_indisponivel(codigo, p)
            dados = {"ok": True, "fonte": "espelho", **_resumir(codigo, p)}
            # O preço sai do resultado: o que a IA não recebe, ela não fala.
            dados.pop("preco", None)
            dados["preco"] = None
            dados["instrucao"] = (
                "Produto existe, mas o valor NÃO foi confirmado e você NÃO "
                "tem o preço. NÃO invente, NÃO estime e NÃO diga 'por volta "
                "de'. Confirme que temos o item e diga que já confirma o "
                "valor — ex.: 'Temos sim! Só vou confirmar o valor certinho "
                "e já te falo.' Em seguida use chamar_humano com o motivo "
                "'confirmar preço de <produto>'."
            )
            return dados

    return {
        "ok": False,
        "motivo": "codigo_nao_encontrado",
        "codigo": codigo,
        "instrucao": (
            "Esse código não existe no catálogo. Busque de novo com outras "
            "palavras e use o código que a busca devolver."
        ),
    }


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
        # Último portão antes de falar com o cliente. Ver `_vendavel`.
        if not _vendavel(p):
            return _resposta_indisponivel(codigo, p)
        return {"ok": True, "fonte": "tempo_real", **_resumir(codigo, p)}

    # ATENÇÃO AO FORMATO: /estoque/produtos/{codigo} devolve o produto
    # DIRETO, sem envelope {"sucesso": ...}. A primeira versão checava
    # `sucesso` e por isso NUNCA confirmava preço — a Peper dizia "não
    # consegui confirmar o preço agora" para todo produto que existia.
    # Tempo real falhou. Cai no espelho — mas SEM preço: desde 02/12/2026
    # nenhum valor de espelho vai para o cliente. Ver consultar_espelho().
    return await consultar_espelho(codigo)
