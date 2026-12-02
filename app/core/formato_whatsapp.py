# app/core/formato_whatsapp.py
"""
Deixa o texto da IA no formato que o WhatsApp realmente entende.

POR QUE EXISTE (02/12/2026)

O modelo foi treinado em Markdown e escreve Markdown: `**negrito**`,
`## título`, `[texto](link)`. O WhatsApp não usa nada disso. Ele usa um
asterisco de cada lado — `*negrito*` — e o resto ele mostra cru.

No teste com o Luís, a Peper mandou `**Copo Americano**`. O cliente leu,
literalmente, dois asteriscos, a palavra e mais dois asteriscos. Parece
sistema quebrado, e parece em cima do nome do produto, que é justamente
onde a atenção está.

Pedir no prompt ajuda e não resolve: é hábito de escrita do modelo, e
hábito volta. Isto aqui é determinístico, roda depois da resposta pronta
e não depende de o modelo lembrar.

O QUE NÃO FAZ
Não inventa formatação nem tira a que está certa. `*assim*` passa
intacto; uma multiplicação em `2 * 3` também, porque não está colada em
palavra.
"""

import re

# Negrito, em qualquer quantidade de asteriscos -> texto limpo.
#
# 02/12/2026, decisão do Pablo: a Peper NÃO usa negrito. Primeiro o
# modelo escrevia `**assim**`, que o WhatsApp mostra cru e parece
# sistema quebrado. Corrigido para um asterisco, o resultado ficou
# gritado — uma lista de produtos toda em negrito lê como cobrança, não
# como alguém mostrando o que tem. A conversa de uma loja é texto
# normal: quem precisa de destaque é anúncio.
#
# A ordem importa: três asteriscos antes de dois, dois antes de um.
_TRIPLO = re.compile(r"\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*", re.DOTALL)
_DUPLO = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL)
_SIMPLES = re.compile(r"\*(?=\S)([^*\n]+?)(?<=\S)\*")

# __italico__ e _italico_ do Markdown: no WhatsApp o itálico é _assim_,
# então só o dobrado precisa virar simples.
_SUBLINHADO_DUPLO = re.compile(r"__(?=\S)(.+?)(?<=\S)__", re.DOTALL)

# ## Título  ->  *Título*  (cabeçalho não existe no WhatsApp)
_CABECALHO = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$", re.MULTILINE)

# [texto](http://...) -> texto (o link puro, quando houver, fica visível
# sozinho; o colchete só polui)
_LINK_MD = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")

# `código` -> código
_CRASE = re.compile(r"`([^`\n]+)`")


def normalizar(texto: str) -> str:
    """
    Tira a formatação que a Peper não usa. Idempotente.

    Negrito sai inteiro — ver o comentário em _TRIPLO. Cabeçalho vira
    linha comum, link de Markdown vira "texto: url", crase some.
    """
    if not texto:
        return texto

    t = _TRIPLO.sub(r"\1", texto)
    t = _DUPLO.sub(r"\1", t)
    t = _SIMPLES.sub(r"\1", t)
    t = _SUBLINHADO_DUPLO.sub(r"\1", t)
    t = _CABECALHO.sub(r"\1", t)
    t = _LINK_MD.sub(r"\1: \2", t)
    t = _CRASE.sub(r"\1", t)
    return t


# ------------------------------------------------------------- placeholder

# Texto de rascunho que NUNCA pode chegar ao cliente.
#
# No teste de 02/12/2026 a Peper mandou, como se fosse uma foto:
#     "Copo Americano (exemplo de foto, substitua pelo link real)"
# Ela não tem como mandar foto — isso é da equipe (POP, /2e) — e, em vez
# de passar a conversa, escreveu a instrução que daria a alguém. Para o
# cliente é um sistema pela metade.
_PLACEHOLDERS = (
    "substitua",
    "substituir pelo",
    "exemplo de foto",
    "link real",
    "inserir aqui",
    "insira aqui",
    "coloque aqui",
    "preencher",
    "[link",
    "[foto",
    "[imagem",
    "[inserir",
    "<link",
    "<foto",
    "url da foto",
    "url do produto",
    "lorem ipsum",
)


def tem_placeholder(texto: str) -> str:
    """
    Devolve o trecho de rascunho encontrado, ou "" quando o texto está
    limpo. Quem chama decide o que fazer — reescrever ou chamar a equipe.
    """
    baixo = (texto or "").lower()
    for marca in _PLACEHOLDERS:
        if marca in baixo:
            return marca
    return ""
