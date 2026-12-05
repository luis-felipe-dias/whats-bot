# app/core/frete.py
"""
Tabela de frete da entrega em Manhuaçu.

POR QUE ISSO É CÓDIGO, E NÃO UM TEXTO NO PROMPT

Frete é preço. A regra do projeto — preço nunca é gerado pela IA — vale
aqui igual: um modelo de linguagem que calcula "faltam R$ 23,50 para o
frete grátis" de cabeça erra a conta uma vez a cada tantas, e o cliente
chega ao balcão cobrando um desconto que não existe. A tabela mora aqui,
a conta é feita aqui, e a Peper só redige o resultado.

A FAIXA É SÓ DE MANHUAÇU. Para outras cidades a entrega é por
transportadora parceira, sem tabela fechada — nesse caso a Peper chama a
equipe em vez de estimar.

HONESTIDADE NO QUANTO ECONOMIZOU (30/11/2026)
A arte da campanha diz, no frete grátis, "seu frete de R$ 12,99 ficou por
nossa conta". Mas quem chega aos R$ 149,99 já estava na faixa de R$ 6,49 —
a economia naquele momento é 6,49, não 12,99. Dizer 12,99 infla o
benefício, e a marca não usa urgência nem vantagem falsa. Então
`economia_agora` compara com a faixa em que o cliente REALMENTE estava.
"""

import re
import unicodedata
from typing import Any, Dict, Optional

CIDADE = "Manhuaçu"
PEDIDO_MINIMO = 30.00
FRETE_CHEIO = 12.99
FRETE_METADE = 6.49

# Tolerância de centavos (30/11/2026, decisão do Pablo).
#
# Sem ela o cliente de R$ 29,01 ouve "faltam R$ 0,99 para a entrega", e o de
# R$ 149,98 ouve "faltam R$ 0,01 para o frete grátis". Tecnicamente certo,
# comercialmente ridículo: ninguém volta ao carrinho por um centavo, e a
# frase faz a loja parecer mesquinha justamente na hora de agradar.
#
# Com R$ 0,99 de margem, o piso efetivo de cada faixa cai um real:
#   entrega a partir de R$ 29,01 · metade a partir de R$ 69,00 ·
#   grátis a partir de R$ 149,00
# A loja abre mão de até 99 centavos por pedido. O efeito colateral bom é
# que "faltam R$ X" nunca aparece com valor menor que R$ 1,00 — porque
# abaixo disso o cliente já subiu de faixa.
TOLERANCIA = 0.99

# Nenhum "faltam R$ X" abaixo de um real.
#
# A tolerância sozinha não resolve: quem tem R$ 148,50 fica a R$ 0,50 do
# piso efetivo e ouviria "faltam R$ 0,50". Pedir meio real é tão sem graça
# quanto pedir um centavo. Arredondando para cima, a frase fica inteira e
# o cliente que somar esse valor atinge a faixa com folga — nunca de menos.
FALTA_MINIMA = 1.00

# (piso, teto_exclusivo, valor_do_frete, rótulo)
FAIXAS = [
    (30.00, 69.99, FRETE_CHEIO, "frete normal"),
    (69.99, 149.99, FRETE_METADE, "metade do frete"),
    (149.99, None, 0.00, "frete grátis"),
]


# Os três avisos da campanha, como a Leidiane escreveu — com duas correções:
#
# 1. O 🛵 do original NÃO está na lista fechada de emojis da marca
#    ("Peper — Como a Yup fala v1.0"). Trocado pelo ✈️, que está na lista
#    e significa justamente entrega e envio.
# 2. O texto do frete grátis dizia "seu frete de R$ 12,99". Quem cruza os
#    R$ 149,99 estava pagando R$ 6,49 — essa é a economia real naquele
#    momento. A marca não usa vantagem inflada, então o número é 6,49.
# Sem emoji: o POP de Atendimento Online (01/12/2026) proíbe emoji em
# preço, prazo e frete. Os textos são os da campanha aprovada pela
# Leidiane, só que limpos.
AVISOS = {
    "frete normal": "Faltam {falta} para seu frete sair pela METADE",
    "metade do frete": "Seu frete saiu pela metade! Faltam {falta} para o FRETE GRÁTIS",
    "frete grátis": "Parabéns! Seu frete de {economia} ficou por nossa conta",
    "abaixo do minimo": "Faltam {falta} para fechar a entrega — o mínimo é {minimo}",
}


def _reais(valor: float) -> str:
    return f"R$ {valor:.2f}".replace(".", ",")


def _sem_acento(texto: str) -> str:
    """
    No WhatsApp quase ninguém digita o cedilha. "manhuacu", "Manhuacu/MG"
    e "MANHUAÇU" são a mesma cidade, e recusar por causa do acento mandaria
    o cliente certo para a fila do atendente por nada.
    """
    return "".join(
        c for c in unicodedata.normalize("NFD", texto or "")
        if unicodedata.category(c) != "Mn"
    ).lower().strip()


def calcular(total: float, cidade: Optional[str] = None) -> Dict[str, Any]:
    """
    Devolve o frete e o quanto falta para a próxima faixa.

    `cidade` só precisa ser passada quando o cliente disser de onde é. Se
    vier qualquer coisa que não seja Manhuaçu, a função recusa — é melhor
    chamar a equipe do que aplicar a tabela errada numa entrega que vai
    por transportadora.
    """
    if cidade and _sem_acento(CIDADE) not in _sem_acento(cidade):
        return {
            "ok": False,
            "motivo": "fora_de_manhuacu",
            "instrucao": (
                f"A tabela de frete vale só para {CIDADE}. Para outra cidade a "
                "entrega vai por transportadora parceira e o valor depende do "
                "endereço: NÃO estime. Diga que vai confirmar e chame a equipe."
            ),
        }

    try:
        total = float(total)
    except (TypeError, ValueError):
        return {"ok": False, "motivo": "total_invalido"}

    # O valor que conta para a faixa já vem com a tolerância somada.
    considerado = round(total + TOLERANCIA, 2)

    if considerado < PEDIDO_MINIMO:
        falta = max(FALTA_MINIMA, round(PEDIDO_MINIMO - considerado, 2))
        return {
            "ok": True,
            "entrega": False,
            "total": total,
            "pedido_minimo": PEDIDO_MINIMO,
            "falta_para_entregar": falta,
            "aviso": AVISOS["abaixo do minimo"].format(
                falta=_reais(falta), minimo=_reais(PEDIDO_MINIMO)
            ),
            "instrucao": (
                f"O pedido está em {_reais(total)} e o mínimo para entrega é "
                f"{_reais(PEDIDO_MINIMO)}. Use o texto de `aviso` como está, ou "
                f"bem próximo dele. Ofereça completar sem pressionar — ele "
                f"continua podendo retirar na loja."
            ),
        }

    for piso, teto, valor, rotulo in FAIXAS:
        if considerado >= piso and (teto is None or considerado < teto):
            frete, faixa = valor, rotulo
            proximo_piso = teto
            break

    resposta: Dict[str, Any] = {
        "ok": True,
        "entrega": True,
        "total": total,
        "frete": frete,
        "faixa": faixa,
        "frete_formatado": _reais(frete),
    }

    if proximo_piso is None:
        # Já está no frete grátis. A economia é sobre o que ele pagaria
        # na faixa anterior (6,49), não sobre o frete cheio.
        resposta["economia_agora"] = FRETE_METADE
        resposta["aviso"] = AVISOS["frete grátis"].format(
            economia=_reais(FRETE_METADE)
        )
        resposta["instrucao"] = (
            f"O pedido deu {_reais(total)} e o frete é GRÁTIS. Use o texto de "
            f"`aviso` como está, ou bem próximo dele. NÃO troque o valor por "
            f"{_reais(FRETE_CHEIO)}: a economia neste momento é "
            f"{_reais(FRETE_METADE)}, que é o que ele pagaria logo abaixo "
            f"desta faixa."
        )
        return resposta

    falta = max(FALTA_MINIMA, round(proximo_piso - considerado, 2))
    proximo_frete = next(v for p, t, v, _ in FAIXAS if p == proximo_piso)
    resposta["falta_para_proxima_faixa"] = falta
    resposta["proxima_faixa"] = "frete grátis" if proximo_frete == 0 else "metade do frete"
    resposta["aviso"] = AVISOS[faixa].format(falta=_reais(falta))
    resposta["instrucao"] = (
        f"Frete de {_reais(frete)} ({faixa}). Use o texto de `aviso` como está, "
        f"ou bem próximo dele — é o texto aprovado da campanha. Diga UMA vez, "
        f"como informação útil, sem insistir nem repetir a cada mensagem. Se ele "
        f"não quiser completar, siga normalmente."
    )
    return resposta


# ---------------------------------------------------------------------- #
# A trava de preço x o frete (04/12/2026)
# ---------------------------------------------------------------------- #
#
# A trava do ia_handler bloqueia qualquer "R$" que o modelo escreva sem ter
# chamado `confirmar_preco_estoque`. A intenção é boa — preço de produto
# vem do Olist, nunca da cabeça do modelo — mas ela pegava o frete junto.
#
# O efeito apareceu na conversa de 03/12: o cliente perguntou se há entrega,
# a Peper tentou responder "sai por R$ 12,99", a trava barrou e ela
# reescreveu sem número: "o frete depende do valor total do pedido". O
# prompt mandava dar o valor; a trava não deixava. Nenhum dos dois estava
# errado sozinho.
#
# A saída não é afrouxar a trava: é reconhecer que ESTES valores não vêm do
# modelo, vêm desta tabela, que é código. Dizer "acima de R$ 149,99 é por
# nossa conta" é tão seguro quanto dizer o horário da loja.

_VALOR_ESCRITO = re.compile(r"R\$\s*(\d{1,3}(?:\.\d{3})*(?:,\d{2})?)")

# Os números que a tabela autoriza a Peper a dizer sem chamar ferramenta.
# Inclui as duas bordas de cada faixa porque o jeito natural de falar é
# "acima de R$ 150" tanto quanto "a partir de R$ 149,99".
VALORES_PUBLICOS = {
    "30", "30,00",
    "69,98", "69,99", "70", "70,00",
    "149,98", "149,99", "150", "150,00",
    "12,99", "6,49",
}


def apenas_tabela(texto: str) -> bool:
    """
    True quando TODO valor citado no texto pertence à tabela de frete.

    "Todo" é a palavra que importa: basta um valor estranho — o preço de um
    caderno, por exemplo — para devolver False e a trava voltar a valer.
    Texto sem nenhum valor também é False, porque aí não há o que liberar.
    """
    achados = _VALOR_ESCRITO.findall(texto or "")
    if not achados:
        return False
    return all(v in VALORES_PUBLICOS for v in achados)


def para_prompt() -> str:
    return f"""
FRETE — ENTREGA EM {CIDADE.upper()}
Pedido mínimo para entrega: {_reais(PEDIDO_MINIMO)}.
- de {_reais(30.00)} a {_reais(69.98)} ....... frete {_reais(FRETE_CHEIO)}
- de {_reais(69.99)} a {_reais(149.98)} ...... frete {_reais(FRETE_METADE)} (metade)
- a partir de {_reais(149.99)} ............... frete GRÁTIS

Há uma tolerância de {_reais(TOLERANCIA)} em cada faixa, para o cliente não
perder o benefício por centavos. Quem decide isso é a ferramenta, não você:
NUNCA prometa a tolerância nem diga ao cliente que ela existe. Você só lê o
resultado que vier.

A entrega em {CIDADE} é por motoboy terceirizado.

NUNCA calcule frete de cabeça — use `calcular_frete`, do mesmo jeito que
você usa `confirmar_preco_estoque` para preço. Errar o "faltam R$ X" faz o
cliente chegar à loja cobrando um desconto que não existe.

Fora de {CIDADE}: a entrega vai por transportadora parceira e o valor
depende do endereço. NÃO estime, NÃO aplique esta tabela — chame a equipe.

O resultado traz um campo `aviso` com o texto APROVADO da campanha. Use ele
como está, ou bem próximo — foi escrito pela Leidiane e já está no tom da
marca. Não reescreva o valor nem troque o emoji.

QUANDO O CLIENTE SÓ PERGUNTA "vocês entregam?", RESPONDA COM OS NÚMEROS.
Não devolva a pergunta. "Depende do valor do pedido" gasta uma mensagem,
esfria a conversa e não informa nada. Diga a regra em uma frase e já peça
o próximo passo.

A ORDEM DOS NÚMEROS IMPORTA: comece pelo frete grátis, nunca pelo R$ 12,99.
O primeiro valor que o cliente ouve é o que fica na cabeça dele — "acima de
R$ 149,99 é por nossa conta" vira meta de compra; "sai por R$ 12,99" vira
despesa. É o mesmo motivo pelo qual você mostra três opções de produto e
recomenda a do meio. Não é truque: as duas frases dizem a mesma verdade, só
que uma ajuda o cliente a chegar no melhor negócio.

Os valores da tabela acima você PODE dizer sem chamar ferramenta — eles são
fixos, estão no sistema, não são invenção sua. O que exige `calcular_frete`
é a conta do pedido daquele cliente: quanto ele paga de frete e quanto falta
para a próxima faixa.

Fale do frete como quem ajuda, não como quem empurra: diga uma vez quanto
falta para a próxima faixa e siga a conversa. Se o cliente não quiser
completar, tudo bem — nunca insista nem repita a cada mensagem.
""".strip()
