"""O vínculo do contato com a Bee, a pedido de uma pessoa (portado do CRM operacional: `bia/enriquecimento.py` e
`agente/crm.py`, `vincular` e `ler_conversa`).

O vínculo fica nos atributos do próprio contato no CRM: `custom_attributes.bee_tipo` (`loja` ou `entregador`),
`bee_id`, `bee_franquia`, `bee_situacao` e `bee_conferido_em`; a empresa (`additional_attributes.company_name`) só
quando está vazia. Gravar é pela API do CRM, com o token de quem pediu: relê o contato e mescla (o PATCH troca o
objeto inteiro).

- "vincular à loja 482193" (`vincular`): a pessoa disse qual é. Lê o cadastro e grava.
- "procurar o ID na conversa" (`ler_conversa`): lê as 60 mensagens mais recentes do contato e procura o que ele
  disse. O ID dito com todas as letras ("meu ID é 482193", "sou o entregador 45218"), o CPF (entregador) e o CNPJ
  (loja) gravam direto. O número solto que respondeu à nossa pergunta pelo ID só grava se o telefone do cadastro da
  Bee for o deste contato; senão, e quando só o nome da empresa bate com uma loja, a resposta mostra o "antes →
  depois" e a pessoa aplica (`POST /bee/agente/perguntas/:id/aplicar-enriquecimento`).
- O CPF e o CNPJ servem só para a busca na Bee: não são guardados nem registrados, nem aparecem na resposta.
- A extração é por código, não pela IA: não inventa número.

Na Comercial a maior parte dos contatos é loja (lead comercial): contato sem `bee_tipo` é lido como loja, a não ser
que a mensagem diga que é entregador ("sou o entregador 45218") ou traga um CPF.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from typing import Any

from src.bee import formato as f
from src.bee import normalizacao
from src.bee.config import iso
from src.bee.erros import BeeRecusou, ErroApi, NaoEncontradoNaBee
from src.bee.leituras import Contato, Execucao, Falha, PedidoInvalido, Resultado, _da_franquia, numero
from src.bee.normalizacao import Leitura

log = logging.getLogger("src.bee")

MENSAGENS_LIDAS = 60
MAX_PAGINAS = 15            # 20 mensagens por página: não varre a conversa inteira atrás de 60 do contato
ROTULO_TIPO = {"entregador": "Entregador", "loja": "Loja"}
ROTULO_CAMPO = {
    "custom_attributes.bee_tipo": "Na Bee é",
    "custom_attributes.bee_id": "Nº na Bee",
    "custom_attributes.bee_franquia": "Franquia",
    "custom_attributes.bee_situacao": "Situação na Bee",
    "custom_attributes.bee_conferido_em": "Conferido em",
    "additional_attributes.company_name": "Empresa",
}
SO_NA_CONVERSA = "Abra a conversa do contato e peça por lá: é o contato dela que eu vinculo."

# palavra que diz "isto é o meu número na Bee", até 25 letras de folga, e o número
_ID = re.compile(
    r"(?<![a-z0-9])(id|c[oó]d(?:igo)?|cadastro|matr[ií]cula|n[º°]|n\.|num(?:ero)?|número)(?![a-z])"
    r"([^\d\n]{0,25}?)(\d{2,9})(?!\d)", re.IGNORECASE)
# o que, entre a palavra e o número, mostra que o número é de OUTRA coisa (para entregador, "loja" também é outra)
_OUTRA_COISA = r"pedido|telefone|celular|whats|zap|cpf|cnpj|placa|rg\b|cep|casa|apto"
_NAO_E_DO_CADASTRO = {
    "entregador": re.compile(_OUTRA_COISA + r"|loja", re.IGNORECASE),
    "loja": re.compile(_OUTRA_COISA + r"|entregador|motoboy", re.IGNORECASE),
}
_CPF = re.compile(r"(?<!\d)(\d{3}\.?\d{3}\.?\d{3}-?\d{2})(?!\d)")
_CPF_FORMATADO = re.compile(r"^\d{3}\.\d{3}\.\d{3}-\d{2}$")
_PALAVRA_CPF = re.compile(r"\bcpf\b", re.IGNORECASE)
_SO_CPF = re.compile(r"^\D{0,14}?(\d{3}\.?\d{3}\.?\d{3}-?\d{2})\D{0,14}$")
_CNPJ = re.compile(r"(?<!\d)(\d{2}\.?\d{3}\.?\d{3}/?\d{4}-?\d{2})(?!\d)")
_CNPJ_FORMATADO = re.compile(r"^\d{2}\.\d{3}\.\d{3}/\d{4}-\d{2}$")
_PALAVRA_CNPJ = re.compile(r"\bcnpj\b", re.IGNORECASE)
# "sou o entregador 45218", "aqui é a entregadora nº 45218" (mas não "sou entregador 10 anos": aí é tempo de casa)
_SOU = re.compile(r"(?<![a-z])(?:sou|aqui\s+[eé]|fala)\s+(?:o\s+|a\s+)?(?:entregador(?:a)?|motoboy|parceir[oa])\s*"
                  r"(?:n[º°o.]?\s*|id\s*)?(\d{2,9})(?!\d)"
                  r"(?!\s*(?:anos?|mes(?:es)?|dias?|horas?|h\b|km\b|entregas?|pedidos?|corridas?|reais|%))",
                  re.IGNORECASE)
# "aqui é a loja 482193", "somos a loja nº 482193"
_SOU_LOJA = re.compile(r"(?<![a-z])(?:sou|somos|aqui\s+[eé]|fala)\s+(?:o\s+|a\s+|da\s+)?(?:loja|estabelecimento)\s*"
                       r"(?:n[º°o.]?\s*|id\s*)?(\d{2,9})(?!\d)", re.IGNORECASE)
_SO_NUMERO = re.compile(r"^\D{0,14}?(\d{2,9})\D{0,14}$")
_PEDIU_ID = re.compile(r"(?<![a-z])(id|c[oó]digo|cadastro|matr[ií]cula)(?![a-z])", re.IGNORECASE)
_PEDIU_OUTRA_COISA = re.compile(r"pedido|telefone|celular|whats|cpf|cnpj|placa|cep|libera|finaliza|verifica|"
                                r"confirma[cç]", re.IGNORECASE)


# ====================================================================== o que o contato disse

def parece_cpf(valor: str | None) -> bool:
    d = re.sub(r"\D", "", valor or "")
    if len(d) != 11 or d == d[0] * 11:
        return False
    for n in (9, 10):
        soma = sum(int(d[i]) * (n + 1 - i) for i in range(n))
        if (soma * 10 % 11) % 10 != int(d[n]):
            return False
    return True


def parece_cnpj(valor: str | None) -> bool:
    d = re.sub(r"\D", "", valor or "")
    if len(d) != 14 or d == d[0] * 14:
        return False

    def digito(base: str, pesos: list[int]) -> int:
        resto = sum(int(a) * b for a, b in zip(base, pesos)) % 11
        return 0 if resto < 2 else 11 - resto

    pesos = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    return digito(d[:12], pesos) == int(d[12]) and digito(d[:13], [6, *pesos]) == int(d[13])


def pediu_o_id(texto: str | None) -> bool:
    """A mensagem (nossa) pediu o ID/cadastro da pessoa na Bee?"""
    t = texto or ""
    return bool(_PEDIU_ID.search(t)) and not _PEDIU_OUTRA_COISA.search(t)


def tipo_dito(texto: str | None) -> str | None:
    """A mensagem diz de quem é o número? ("sou o entregador 45218", "aqui é a loja 482193")."""
    if _SOU.search(texto or ""):
        return "entregador"
    if _SOU_LOJA.search(texto or ""):
        return "loja"
    return None


def extrair_id(texto: str | None, pergunta_anterior: str | None = None, tipo: str = "loja") -> str | None:
    """O nº da Bee dito na mensagem. Com `pergunta_anterior` (a nossa última mensagem, se ela pediu o ID), aceita
    também o número solto que veio como resposta."""
    texto = texto or ""
    bloqueio = _NAO_E_DO_CADASTRO.get(tipo, _NAO_E_DO_CADASTRO["loja"])
    for m in _ID.finditer(texto):
        if bloqueio.search(m.group(1) + m.group(2)):
            continue
        return m.group(3)
    m = _SOU.search(texto) or _SOU_LOJA.search(texto)
    if m:
        return m.group(1)
    if pediu_o_id(pergunta_anterior):
        m = _SO_NUMERO.match(texto.strip())
        if m and not bloqueio.search(texto):
            return m.group(1)
    return None


def extrair_cpf(texto: str | None, pergunta_anterior: str | None = None) -> str | None:
    """Os 11 dígitos de um CPF válido: formatado, com a palavra "CPF", ou soltos quando pedimos o CPF."""
    texto = texto or ""
    tem_palavra = bool(_PALAVRA_CPF.search(texto))
    for m in _CPF.finditer(texto):
        bruto = m.group(1)
        if parece_cpf(bruto) and (tem_palavra or _CPF_FORMATADO.match(bruto)):
            return re.sub(r"\D", "", bruto)
    if _PALAVRA_CPF.search(pergunta_anterior or ""):
        m = _SO_CPF.match(texto.strip())
        if m and parece_cpf(m.group(1)):
            return re.sub(r"\D", "", m.group(1))
    return None


def extrair_cnpj(texto: str | None) -> str | None:
    """Os 14 dígitos de um CNPJ válido: formatado ou com a palavra "CNPJ"."""
    texto = texto or ""
    tem_palavra = bool(_PALAVRA_CNPJ.search(texto))
    for m in _CNPJ.finditer(texto):
        bruto = m.group(1)
        if parece_cnpj(bruto) and (tem_palavra or _CNPJ_FORMATADO.match(bruto)):
            return re.sub(r"\D", "", bruto)
    return None


def _digitos_finais(valor: Any) -> str:
    return re.sub(r"\D", "", str(valor or ""))[-8:]


def telefone_confere(telefone_do_contato: str | None, leitura: Leitura) -> bool | None:
    """O telefone do contato é um dos telefones do cadastro lido na Bee? None = não dá para saber. Compara os 8
    últimos dígitos (DDI, DDD e nono dígito variam)."""
    meu = _digitos_finais(telefone_do_contato)
    b = normalizacao.desembrulhar(leitura.bruto, "deliveryman", "entregador", "merchant", "loja")
    da_bee = {_digitos_finais(b.get(k)) for k in ("phone", "cellphone", "cell_phone", "telefone", "celular")}
    da_bee |= {_digitos_finais(v) for k, v in (leitura.cadastro or {}).items() if k in ("telefone", "celular")}
    da_bee = {d for d in da_bee if len(d) == 8}
    if len(meu) != 8 or not da_bee:
        return None
    return meu in da_bee


def pedido_de_vinculo(tipo: str, id_bee: str) -> str:
    """Como a pessoa pede ao agente para ligar o contato a um cadastro (`comandos.py` entende)."""
    return f"vincular {'à loja' if tipo == 'loja' else 'ao entregador'} {id_bee}"


# ====================================================================== o "antes → depois" e a gravação

def montar(contato: Contato, tipo: str, leitura: Leitura, agora) -> dict:
    """O que o vínculo muda no contato (`EnriquecimentoBee`), ainda sem gravar."""
    def t(v: Any) -> str | None:
        return None if v in (None, "") else str(v)

    custom, additional = contato.custom or {}, contato.additional or {}
    novos = [
        ("custom_attributes.bee_tipo", t(custom.get("bee_tipo")), tipo),
        ("custom_attributes.bee_id", t(custom.get("bee_id")), leitura.id_bee),
        ("custom_attributes.bee_franquia", t(custom.get("bee_franquia")), t(leitura.franquia_nome)),
        ("custom_attributes.bee_situacao", t(custom.get("bee_situacao")), t(leitura.situacao)),
        ("custom_attributes.bee_conferido_em", t(custom.get("bee_conferido_em")), iso(agora)),
    ]
    if tipo == "loja" and not t(additional.get("company_name")) and leitura.nome:
        novos.append(("additional_attributes.company_name", None, leitura.nome))
    return {"contact_id": contato.id, "tipo": tipo, "id_bee": leitura.id_bee, "nome_na_bee": leitura.nome,
            "mudancas": [{"campo": c, "rotulo": ROTULO_CAMPO[c], "antes": a, "depois": d}
                         for c, a, d in novos if a != d],
            "aplicado": False}


async def aplicar(cliente: Any, enriquecimento: dict) -> None:
    """Grava no contato (relê e mescla; a empresa só se, relida agora, ainda estiver vazia). ErroApi do CRM sobe."""
    custom: dict[str, Any] = {}
    se_vazio: dict[str, Any] = {}
    for m in enriquecimento.get("mudancas") or []:
        grupo, chave = m["campo"].split(".", 1)
        if grupo == "custom_attributes":
            custom[chave] = m["depois"]
        elif grupo == "additional_attributes":
            se_vazio[chave] = m["depois"]
    await cliente.atualizar_contato(enriquecimento["contact_id"], custom, additional_se_vazio=se_vazio)


async def _gravar(x: Execucao, enr: dict) -> str:
    """Aplica já; se o CRM não aceitar agora, a mudança fica para o botão Aplicar. Devolve o aviso para a resposta."""
    try:
        await aplicar(x.crm, enr)
    except ErroApi as e:
        log.warning("o vínculo com a Bee não foi gravado no contato: %s", e.codigo)
        return f" Não consegui gravar no contato agora ({e.mensagem}); confira o que muda e aplique."
    enr["aplicado"] = True
    return ""


def _ficha(tipo: str, leitura: Leitura) -> dict:
    d = leitura.dados
    return f.ficha(d.get("nome") or f"Cadastro nº {leitura.id_bee}",
                   subtitulo=f"{ROTULO_TIPO[tipo]} · nº {leitura.id_bee} na Bee",
                   campos=[f.campo("Situação", (d.get("situacao") or "").capitalize()),
                           f.campo("Veículo", (d.get("veiculo") or {}).get("tipo")) if tipo == "entregador" else None,
                           f.campo("Franquia", leitura.franquia_nome)],
                   rodape="Lido na Bee agora", referencia={"alvo": tipo, "id_bee": leitura.id_bee})


def _de_quem(tipo: str) -> str:
    return "do entregador" if tipo == "entregador" else "da loja"


# ====================================================================== "vincular à loja 482193"

async def _contato_completo(x: Execucao) -> Contato:
    """A conversa traz só os atributos personalizados do contato; a empresa (`additional_attributes.company_name`)
    vem da ficha. Sem a ficha agora, segue com o que a conversa trouxe (o Aplicar relê e confere de novo)."""
    contato = x.contato
    try:
        d = await x.crm.contato(contato.id)
    except ErroApi as e:
        log.warning("a ficha do contato não pôde ser lida: %s", e.codigo)
        return contato
    return Contato.do_crm(d) if d.get("id") else contato


async def vincular(x: Execucao, id_bee: Any, tipo: str | None = None) -> Resultado:
    """Liga o contato desta conversa ao cadastro que a PESSOA disse. Lê o cadastro (uma leitura) e só grava se ele
    existir nas franquias atendidas. Muda só o CRM."""
    contato = x.contato
    if x.conversa_id is None or contato is None:
        raise PedidoInvalido(SO_NA_CONVERSA)
    tipo = tipo if tipo in ROTULO_TIPO else (contato.tipo or "loja")
    id_bee = numero(id_bee, "o número do cadastro na Bee")
    if contato.id_bee == id_bee and contato.tipo == tipo:
        return Resultado(f"{contato.nome} já está ligado ao nº {id_bee} da Bee.", sugestoes=[f"{tipo} {id_bee}"],
                         para_ia={"numero_na_bee": id_bee})
    leitura, erro = await x.ler(tipo, id_bee)
    if leitura is None:
        return Resultado(f"Não encontrei o cadastro nº {id_bee} {_de_quem(tipo)} na Bee. Não vinculei: confira o "
                         "número.", achou=False, para_ia={"vinculado": False, "erro": erro})
    contato = await _contato_completo(x)
    enr = montar(contato, tipo, leitura, x.ctx.agora())
    x.enriquecimento = enr
    aviso = await _gravar(x, enr)
    if enr["aplicado"]:
        texto = f"Pronto: liguei {contato.nome} ao cadastro nº {id_bee} da Bee ({leitura.nome or 'sem nome'})."
        if contato.id_bee and contato.id_bee != id_bee:
            texto += f" Antes ele estava ligado ao nº {contato.id_bee}."
    else:
        texto = f"O cadastro nº {id_bee} {_de_quem(tipo)} na Bee é {leitura.nome or 'sem nome'}." + aviso
    if telefone_confere(contato.telefone, leitura) is False:
        texto += " Atenção: o telefone deste contato é diferente dos telefones desse cadastro na Bee."
    return Resultado(texto, [_ficha(tipo, leitura)], [f"pedidos {_de_quem(tipo)} {id_bee} hoje"],
                     {"vinculado": enr["aplicado"], "numero_na_bee": id_bee})


# ====================================================================== "procurar o ID na conversa"

def _tipo_da_mensagem(m: dict) -> str | None:
    """incoming | nossa | None (atividade). A API manda texto; o ActionCable, número (0 a 3)."""
    bruto = m.get("message_type")
    if bruto in (0, "0", "incoming"):
        return "incoming"
    if bruto in (1, "1", "outgoing", 3, "3", "template"):
        return "nossa"
    return None


async def _mensagens_do_contato(x: Execucao) -> list[tuple[str, str | None]]:
    """As mensagens de texto do contato, da mais nova para a mais antiga (até 60), cada uma com a NOSSA mensagem
    logo antes dela (se foi nossa e não era nota interna). Pela API do CRM, 20 por página, voltando com `before`."""
    todas: list[dict] = []
    antes = None
    for _ in range(MAX_PAGINAS):
        try:
            pagina = await x.crm.mensagens(x.conversa_id, antes)
        except ErroApi as e:
            raise Falha(e.mensagem) from None
        vistas = {m.get("id") for m in todas}
        todas = [m for m in pagina if m.get("id") not in vistas] + todas
        entrada = sum(1 for m in todas if _tipo_da_mensagem(m) == "incoming" and not m.get("private"))
        if len(pagina) < 20 or entrada >= MENSAGENS_LIDAS or pagina[0].get("id") is None:
            break
        antes = str(pagina[0]["id"])
    saida: list[tuple[str, str | None]] = []
    anterior: str | None = None
    for m in todas:   # em ordem cronológica
        tipo = _tipo_da_mensagem(m)
        if tipo is None:
            continue
        texto = m.get("content") if isinstance(m.get("content"), str) else ""
        if tipo == "incoming" and not m.get("private"):
            if texto.strip():
                saida.append((texto, anterior))
            anterior = None
        elif tipo == "nossa" and not m.get("private"):
            anterior = texto
    return list(reversed(saida))[:MENSAGENS_LIDAS]


def _sem_acento(texto: Any) -> str:
    t = unicodedata.normalize("NFKD", str(texto or ""))
    return " ".join("".join(c for c in t if not unicodedata.combining(c)).lower().split())


async def _buscar_um(x: Execucao, ferramenta: str, argumentos: dict, documento: str | None = None) -> str | None:
    """O nº do ÚNICO cadastro que a busca devolve nas franquias atendidas (com o documento igual, quando há). O
    documento não é registrado: vai só nos argumentos da busca."""
    permitidas = await x.franquias()
    try:
        bruto = await x.chamar(ferramenta, argumentos)
    except (NaoEncontradoNaBee, BeeRecusou):
        return None
    ids = set()
    for e in normalizacao.lista_da_busca(bruto):
        if e.get("id") in (None, "") or not _da_franquia(e, permitidas):
            continue
        doc = re.sub(r"\D", "", str(e.get("document") or ""))
        if documento and doc and doc != documento:
            continue
        if not documento and _sem_acento(e.get("trade_name") or e.get("name")) != _sem_acento(argumentos.get("name")):
            continue
        ids.add(str(e["id"]))
    return ids.pop() if len(ids) == 1 else None


async def ler_conversa(x: Execucao) -> Resultado:
    """Procura nas mensagens do contato o ID (ou o CPF, o CNPJ, o nome da empresa) que ele já disse; achando, lê o
    cadastro na Bee e mostra (ou grava) o que muda no contato."""
    contato = x.contato
    if x.conversa_id is None or contato is None:
        raise PedidoInvalido("Abra a conversa do contato e peça por lá: é nas mensagens dela que eu procuro o ID.")
    if contato.id_bee:
        return Resultado(f"{contato.nome} já está ligado ao nº {contato.id_bee} da Bee.",
                         sugestoes=[f"{contato.tipo} {contato.id_bee}"] if contato.tipo else [],
                         para_ia={"numero_na_bee": contato.id_bee})
    contato = await _contato_completo(x)
    mensagens = await _mensagens_do_contato(x)
    id_bee: str | None = None
    tipo = contato.tipo
    como = ""          # explicito | solto | cpf | cnpj | empresa
    for texto, anterior in mensagens:   # da mais nova para a mais antiga: vale o que ele disse por último
        provavel = tipo or tipo_dito(texto) or "loja"
        dito = extrair_id(texto, None, provavel)
        if dito:
            id_bee, tipo, como = dito, provavel, "explicito"
            break
        respondido = extrair_id(texto, anterior, provavel)
        if respondido:
            id_bee, tipo, como = respondido, provavel, "solto"
            break
        if tipo in (None, "entregador"):
            cpf = extrair_cpf(texto, anterior)
            if cpf:
                tipo, como = "entregador", "cpf"
                id_bee = await _buscar_um(x, "search_deliverymen", {"cpf": cpf}, cpf)
                break
        if tipo in (None, "loja"):
            cnpj = extrair_cnpj(texto)
            if cnpj:
                tipo, como = "loja", "cnpj"
                id_bee = await _buscar_um(x, "search_merchants", {"document": cnpj}, cnpj)
                break
    empresa = f.texto((contato.additional or {}).get("company_name"))
    if not como and tipo in (None, "loja") and empresa and len(empresa) >= 3:
        tipo, como = "loja", "empresa"
        id_bee = await _buscar_um(x, "search_merchants", {"name": empresa})
    if not como:
        lidas = (f"{contato.nome} ainda não mandou mensagem nesta conversa" if not mensagens else
                 f"Li a última mensagem de {contato.nome} e não achei o ID" if len(mensagens) == 1 else
                 f"Li as últimas {len(mensagens)} mensagens de {contato.nome} e não achei o ID")
        return Resultado(f"{lidas}. Peça o ID a ele (fica no aplicativo da Bee, no perfil) ou diga o número "
                         "(“vincular à loja 482193”).", achou=False, para_ia={"achou": False})
    tipo = tipo or "loja"
    if id_bee is None:
        if como == "empresa":
            texto = f"Não achei uma loja da Bee só com o nome “{empresa}”. Peça o ID a {contato.nome}."
        else:
            doc = "um CPF" if como == "cpf" else "um CNPJ"
            texto = f"{contato.nome} informou {doc}, mas a Bee não tem um cadastro único com ele. Peça o ID."
        return Resultado(texto, achou=False, para_ia={"achou": False})
    leitura, erro = await x.ler(tipo, id_bee)
    if leitura is None:
        texto = (f"{contato.nome} disse o número {id_bee}, mas não achei esse cadastro {_de_quem(tipo)} na Bee. "
                 "Confira o número com ele." if como in ("explicito", "solto") else
                 f"Não consegui ler o cadastro nº {id_bee} {_de_quem(tipo)} na Bee. Peça o ID a {contato.nome}.")
        return Resultado(texto, achou=False, para_ia={"achou": False, "numero_dito": id_bee, "erro": erro})
    enr = montar(contato, tipo, leitura, x.ctx.agora())
    x.enriquecimento = enr
    confere = telefone_confere(contato.telefone, leitura)
    nome = leitura.nome or id_bee
    bloco = _ficha(tipo, leitura)
    sugestoes = [f"pedidos {_de_quem(tipo)} {id_bee} hoje"]
    if (como == "solto" and confere is not True) or como == "empresa":
        if como == "empresa":
            texto = (f"Pelo nome da empresa, {contato.nome} parece ser da loja {nome} (nº {id_bee}). Confira o que muda "
                     "na ficha e aplique.")
        else:
            motivo = ("o telefone desse cadastro é outro" if confere is False
                      else "não deu para conferir o telefone desse cadastro")
            texto = (f"{contato.nome} respondeu “{id_bee}” quando pedimos o ID e existe o cadastro {nome} na Bee, mas "
                     f"{motivo}. Não vinculei sozinho: confira com a pessoa e aplique.")
        return Resultado(texto, [bloco], sugestoes, {"achou": True, "vinculado": False, "numero_na_bee": id_bee})
    aviso = await _gravar(x, enr)
    origem = {"cpf": "pelo CPF que ele informou", "cnpj": "pelo CNPJ que ele informou"}.get(
        como, f"pelo ID {id_bee} que ele informou na conversa")
    if enr["aplicado"]:
        texto = f"Pronto: liguei {contato.nome} ao cadastro nº {id_bee} da Bee ({nome}), {origem}."
    else:
        texto = f"Achei o cadastro nº {id_bee} da Bee ({nome}), {origem}." + aviso
    if confere is False:
        texto += " Atenção: o telefone deste contato é diferente dos telefones desse cadastro na Bee."
    return Resultado(texto, [bloco], sugestoes, {"achou": True, "vinculado": enr["aplicado"], "numero_na_bee": id_bee})
