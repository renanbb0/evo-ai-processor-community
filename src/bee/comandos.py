"""O que o Agente da Bee entende SEM a IA: pedidos escritos do jeito que a equipe fala (portado do CRM operacional).

"pedido 56087979", "pedidos da loja 7144 hoje", "anotações da loja 7144", "cadastro da loja", "liberar o pedido
731904"... Cada frase vira UMA destas três coisas:

- `Comando`: uma leitura (a ferramenta e os argumentos; quem executa é `servico.py`);
- `Acao`: um pedido para mudar algo na Bee. O agente nunca muda: a ação vira o cartão que espera a confirmação
  de uma pessoa (`acoes.py`);
- `Esclarecer`: faltou um dado ("qual pedido?"), com exemplos prontos para clicar.

`None` = não entendi por aqui; se houver IA configurada, ela tenta (ver `ia.py`). Tudo aqui é código puro: não
chama a Bee, não chama a IA, não inventa número.

Diferenças para o operacional (o CRM Comercial atende lojas): "anotar" sem dizer onde vai para a loja, a não ser
que o contato seja entregador; número solto de 7 dígitos é primeiro loja; "franquias" lista as franquias que a
chave atende; o vínculo do contato fica nos atributos dele (`bee_tipo`, `bee_id`).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, timedelta

from src.bee.leituras import GRUPOS_DE_STATUS


@dataclass
class Contexto:
    hoje: date
    na_conversa: bool = False
    tipo_contato: str | None = None     # "entregador" ou "loja" (custom_attributes.bee_tipo do contato)
    id_bee: str | None = None           # nº da Bee do contato da conversa (custom_attributes.bee_id)
    pedido_em_foco: str | None = None   # o último pedido lido pelo agente nesta conversa


@dataclass
class Comando:
    ferramenta: str
    argumentos: dict = field(default_factory=dict)


@dataclass
class Acao:
    tipo: str
    parametros: dict = field(default_factory=dict)


@dataclass
class Esclarecer:
    texto: str
    sugestoes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- texto

def _sem_acento(c: str) -> str:
    if c in "º°ª":
        return "o" if c != "ª" else "a"
    n = "".join(x for x in unicodedata.normalize("NFKD", c) if not unicodedata.combining(x)).lower()
    return n if len(n) == 1 else c.lower()[:1] or " "


def normalizar(texto: str | None) -> tuple[str, str]:
    """(original com espaços simples, o mesmo texto em minúsculas e sem acento). Os dois têm o MESMO tamanho:
    a posição achada num vale no outro (para devolver um nome com os acentos que a pessoa escreveu)."""
    original = " ".join((texto or "").split())
    return original, "".join(_sem_acento(c) for c in original)


_NUM = r"(?:n[o.]?\s*|id\s*|numero\s*|codigo\s*|cod\.?\s*|#\s*)?"
ENTREGADOR = re.compile(rf"\b(?:entregador(?:a|es)?|motoboy|motoqueiro)\s*{_NUM}(\d{{1,9}})\b")
LOJA = re.compile(rf"\b(?:loja|lojista|estabelecimento|comercio)\s*{_NUM}(\d{{1,9}})\b")
PEDIDO = re.compile(rf"\bpedido\s*{_NUM}(\d{{3,12}})\b")
PAGINA = re.compile(r"\bpag(?:ina)?\.?\s*(\d{1,3})\b")
DO_CONTATO = re.compile(r"\b(?:dele|dela|deles|delas|ele|ela|do contato|deste contato|desse contato|deste entregador|"
                        r"desse entregador|desta loja|dessa loja|do entregador|da entregadora|da loja)\b")
GERAL = re.compile(r"\b(?:todos|todas|geral|gerais|da franquia|da operacao|de todo mundo)\b")
_DATA = r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?"
_BUSCAR = r"(?:busca|buscar|busque|procura|procurar|procure|acha|achar|ache|encontra|encontrar|encontre|pesquisa|" \
          r"pesquisar|pesquise|localiza|localizar|localize|quem e)"
_NAO_E_NOME = {"dele", "dela", "do contato", "atual", "da conversa", "deste contato", "desse contato", "agora", "hoje"}


def _data(dia: str, mes: str, ano: str | None, hoje: date) -> date | None:
    try:
        a = int(ano) if ano else hoje.year
        if a < 100:
            a += 2000
        d = date(a, int(mes), int(dia))
    except ValueError:
        return None
    if not ano and d > hoje + timedelta(days=1):   # "28/12" dito em janeiro é do ano passado
        try:
            d = d.replace(year=d.year - 1)
        except ValueError:
            return None
    return d


def periodo(t: str, hoje: date) -> tuple[date | None, date | None] | None:
    """O período dito no texto (já sem acento), ou None se a pessoa não falou de data."""
    m = re.search(rf"\b(?:de|do dia|entre)\s+{_DATA}\s+(?:a|ate|e)\s+(?:o dia\s+)?{_DATA}", t)
    if m:
        de, ate = _data(m[1], m[2], m[3], hoje), _data(m[4], m[5], m[6], hoje)
        if de and ate:
            return (de, ate) if de <= ate else (ate, de)
    m = re.search(rf"\bdesde\s+(?:o dia\s+)?{_DATA}", t)
    if m and _data(m[1], m[2], m[3], hoje):
        return _data(m[1], m[2], m[3], hoje), hoje
    m = re.search(rf"\bate\s+(?:o dia\s+)?{_DATA}", t)
    if m and _data(m[1], m[2], m[3], hoje):
        return None, _data(m[1], m[2], m[3], hoje)
    m = re.search(_DATA, t)
    if m and _data(m[1], m[2], m[3], hoje):
        d = _data(m[1], m[2], m[3], hoje)
        return d, d
    if re.search(r"\banteontem\b", t):
        return hoje - timedelta(days=2), hoje - timedelta(days=2)
    if re.search(r"\bontem\b", t):
        return hoje - timedelta(days=1), hoje - timedelta(days=1)
    if re.search(r"\b(?:hoje|agora)\b", t):
        return hoje, hoje
    m = re.search(r"\bultim[oa]s\s+(\d{1,3})\s+dias\b", t)
    if m:
        return hoje - timedelta(days=max(1, min(366, int(m[1]))) - 1), hoje
    segunda = hoje - timedelta(days=hoje.weekday())
    if re.search(r"\bsemana passada\b", t):
        return segunda - timedelta(days=7), segunda - timedelta(days=1)
    if re.search(r"\b(?:esta|essa|nesta|nessa|da|na|ultima)\s+semana\b", t):
        return (hoje - timedelta(days=6), hoje) if "ultima semana" in t else (segunda, hoje)
    primeiro = hoje.replace(day=1)
    if re.search(r"\bmes passado\b", t):
        fim = primeiro - timedelta(days=1)
        return fim.replace(day=1), fim
    if re.search(r"\b(?:este|esse|neste|nesse|do|no|ultimo)\s+mes\b", t):
        return (hoje - timedelta(days=29), hoje) if "ultimo mes" in t else (primeiro, hoje)
    return None


def status_dos_pedidos(t: str) -> list[str] | None:
    if re.search(r"\b(?:cancelad[oa]s?)\b", t):
        return list(GRUPOS_DE_STATUS["cancelados"])
    if re.search(r"\b(?:finalizad[oa]s?|entregues?|concluid[oa]s?)\b", t):
        return list(GRUPOS_DE_STATUS["finalizados"])
    if re.search(r"\b(?:buscando|sem entregador|procurando entregador)\b", t):
        return list(GRUPOS_DE_STATUS["buscando entregador"])
    if re.search(r"\b(?:em andamento|em aberto|abert[oa]s?|ativ[oa]s?|em curso|em rota|rodando)\b", t):
        return list(GRUPOS_DE_STATUS["em andamento"])
    return None


def _pagina(t: str) -> int:
    m = PAGINA.search(t)
    return max(1, int(m[1])) if m else 1


# ---------------------------------------------------------------- ações (nunca executadas aqui)

_RECEBEU = re.compile(r"(?:recebid[oa]\s+por|entregue\s+(?:a|ao|para|pro|pra)|quem\s+recebeu(?:\s+foi)?)\s*:?\s*(.+)$")
_MOTIVO = re.compile(r"(?:motivo\s*(?:(?:e|foi)\s+)?[:\-]?\s*|porque\s+|pois\s+|por\s+causa\s+d[eoa]\s+|,\s*|\s-\s)"
                     r"(.+)$")
_TIPOS_RECEBEDOR = (("porteir", "porteiro"), ("vizinh", "vizinho"), ("cliente", "cliente"), ("outr", "outro"))


def _acao(o: str, t: str, ctx: Contexto) -> Acao | None:
    m = PEDIDO.search(t)
    if m:
        codigo, resto_t, resto_o = m[1], t[m.end():], o[m.end():]
        if re.search(r"\b(?:libera|libere|liberar|liberem)\b", t):
            return Acao("liberar_pedido", {"pedido_codigo": codigo})
        if (re.search(r"\b(?:volta|volte|voltar|devolve|devolva|devolver|retorna|retorne|retornar|joga|jogue|jogar|"
                      r"coloca|coloque|colocar|manda|mande|mandar)\b.*\b(?:busca|fila)\b", t)
                or re.search(r"\b(?:outro\s+|trocar?\s+(?:o\s+|de\s+)?)entregador\b", t)):
            return Acao("voltar_para_busca", {"pedido_codigo": codigo})
        if re.search(r"\b(?:inicia|inicie|iniciar|comeca|comece|comecar)\b.*\bentrega\b", t):
            return Acao("iniciar_entrega", {"pedido_codigo": codigo})
        if re.search(r"\b(?:cancela|cancele|cancelar|cancelem)\b", t):
            mm = _MOTIVO.search(resto_t)
            motivo = resto_o[mm.start(1):].strip(" .") if mm else ""
            return Acao("cancelar_pedido", {"pedido_codigo": codigo, **({"motivo": motivo} if motivo else {})})
        if re.search(r"\b(?:finaliza|finalize|finalizar|conclui|conclua|concluir|encerra|encerre|encerrar)\b", t):
            p: dict = {"pedido_codigo": codigo}
            mm = _RECEBEU.search(resto_t)
            if mm:
                quem_t, quem_o = resto_t[mm.start(1):], resto_o[mm.start(1):]
                for raiz, tipo in _TIPOS_RECEBEDOR:
                    achado = re.search(rf"\(?\b{raiz}\w*\)?", quem_t)
                    if achado:
                        p["recebedor_tipo"] = tipo
                        quem_o = (quem_o[:achado.start()] + quem_o[achado.end():])
                        break
                nome = re.sub(r"^\s*(?:o|a|um|uma)\s+", "", quem_o.strip(" .,()"), flags=re.IGNORECASE).strip(" .,()")
                if nome:
                    p["recebedor_nome"] = nome
            return Acao("finalizar_pedido", p)
    m = re.match(r"^(?:anota|anote|anotar|registra|registre|registrar)\b", t)
    if m:
        resto_t, resto_o = t[m.end():], o[m.end():]
        alvo = re.match(rf"\s+(?:na|no)\s+(entregador|loja)\s*{_NUM}(\d{{1,9}})\s*[:\-]?\s*", resto_t)
        if alvo:
            texto = resto_o[alvo.end():].strip()
            chave = "entregador_id_bee" if alvo[1] == "entregador" else "loja_id_bee"
            return Acao("anotar_entregador" if alvo[1] == "entregador" else "anotar_loja",
                        {chave: alvo[2], **({"texto": texto} if texto else {})})
        intro = re.match(r"\s*(?:(?:na|no)\s+(?:ficha|cadastro|loja|entregador)(?:\s+(?:dele|dela|do contato))?)?"
                         r"\s*(?:que\s+)?[:\-]?\s*", resto_t)
        texto = resto_o[intro.end():].strip() if intro else resto_o.strip()
        tipo = "anotar_entregador" if ctx.tipo_contato == "entregador" else "anotar_loja"
        return Acao(tipo, {"texto": texto} if texto else {})
    return None


# ---------------------------------------------------------------- leituras

AJUDA = re.compile(r"^(?:ajuda|help|\?+|exemplos?|oi|ola|bom dia|boa tarde|boa noite|"
                   r"o que (?:voce|vc|tu) (?:faz|sabe|pode|consegue)(?: fazer)?|"
                   r"o que (?:eu )?posso (?:pedir|perguntar)|"
                   r"como (?:te |eu )?(?:uso|usar|funciona))\??$")
LER_CONVERSA = re.compile(r"\b(?:ler|leia|le)\s+a\s+conversa\b|\benriquec\w+|"
                          r"\b(?:procur\w+|ach\w+|encontr\w+|descobr\w+|peg\w+|busc\w+)\b.*\b(?:id|numero|cadastro|cpf)\b"
                          r".*\b(?:conversa|mensage(?:m|ns))\b|"
                          r"\bvincul\w+\b.*\b(?:conversa|mensage(?:m|ns)|disse|falou|informou|mandou)\b")
# "vincular ao entregador 123", "vincule ao nº 123", "o ID dele é 123": a PESSOA diz qual é o cadastro do contato
VINCULAR = re.compile(rf"\b(?:vincul|associ)(?:a|e|ar|em)\b\D{{0,40}}?(\d{{1,9}})\b|"
                      rf"\b(?:id|numero|cadastro|codigo)\s+(?:dele|dela|do contato|deste contato|desse contato)"
                      rf"(?:\s+na bee)?\s*(?:e\b|:)?\s*(?:o\s+)?{_NUM}(\d{{1,9}})\b")
ANOTACOES = re.compile(r"\b(?:anotac(?:ao|oes)|observac(?:ao|oes))\b")
COLMEIAS = re.compile(r"\bcolmeias?\b")
VARIOS_PEDIDOS = re.compile(r"\b(?:pedidos|entregas|corridas)\b|\bultimos? pedidos?\b")
CADASTRO = re.compile(r"\b(?:cadastro|ficha|situacao|dados|ativ[oa]|inativ[oa]|bloquead[oa]|veiculo)\b")
RESUMO = re.compile(r"\b(?:resumo|panorama|numeros|como (?:esta|estao|anda|andam)|situacao)\s+(?:d?[oa]s?\s+)?"
                    r"(?:atendimentos?|dia|conversas|fila|operacao)\b|"
                    r"\b(?:conversas?|fila|atendimentos?)\b.*\b(?:sem atendente|esperando|aguardando|parad[oa]s?|"
                    r"sem resposta|abert[oa]s?|pendentes?)\b|\bquant[oa]s conversas\b")
SEM_VINCULO = ("Este contato ainda não está ligado a um cadastro da Bee. Diga o número (“loja 482193”) ou peça "
               "“procurar o ID na conversa”.")
FRANQUIAS = re.compile(r"^(?:quais\s+(?:sao\s+)?(?:as\s+)?)?franquias?(?:\s+(?:atendidas|da chave|do crm|"
                       r"que (?:o crm|a chave|nos) atende(?:mos)?))?\??$")

# O que a equipe pede e a chave do CRM NÃO pode fazer na Bee (o MCP não tem a ferramenta). Antes, "ativa ele" virava
# a leitura da ficha e "aloca esse pedido para ele" fazia a IA pedir dados para uma ação que não existe. Agora a
# resposta é direta, sem IA: não dá pelo CRM, faça no painel da Bee.
FORA_DO_ALCANCE = {
    "situacao_cadastro": "Ativar ou inativar um cadastro (entregador ou loja) não dá pelo CRM: a Bee não libera "
                         "essa mudança para a chave do CRM. Faça no painel da Bee.",
    "alocar_pedido": "Alocar um pedido para um entregador escolhido não dá pelo CRM: a Bee não oferece isso para a "
                     "chave do CRM. Faça no painel da Bee. Pelo CRM eu consigo voltar o pedido para a busca de "
                     "entregador (“voltar pedido 56087979 para a busca”).",
}
_MUDAR_SITUACAO = re.compile(
    r"^(?:(?:por favor|pf|pfv)\s+)?(?:re)?(?:ativ|desativ|inativ)(?:a|ar|e|em)\b|"
    r"\b(?:mud|alter|troc|coloc|deix|pass|bot|ponh|poe)\w*\b.{0,40}?\b(?:para|pra|como|em)\s+(?:o\s+)?"
    r"(?:status\s+)?(?:ativ|inativ)[oa]\b|"
    r"\b(?:deix|torn)\w*\s+(?:(?:ele|ela|o cadastro|a loja)\s+)?(?:ativ|inativ)[oa]\b")
_ALOCAR = re.compile(r"\b(?:aloc|atribu|design|direcion)\w*\b")
_ALGO_DE_PEDIDO = re.compile(r"\b(?:pedidos?|corridas?|entregas?|rotas?)\b")


def _fora_do_alcance(t: str) -> str | None:
    if _MUDAR_SITUACAO.search(t) and not _ALGO_DE_PEDIDO.search(t):
        return "situacao_cadastro"
    if _ALOCAR.search(t) and _ALGO_DE_PEDIDO.search(t):
        return "alocar_pedido"
    return None


def _alvo(t: str, ctx: Contexto) -> tuple[str, str] | None:
    """(alvo, nº na Bee) dito no texto; sem número, o contato da conversa (quando já está vinculado)."""
    m = ENTREGADOR.search(t)
    if m:
        return "entregador", m[1]
    m = LOJA.search(t)
    if m:
        return "loja", m[1]
    if ctx.id_bee and ctx.tipo_contato in ("entregador", "loja") and not GERAL.search(t):
        return ctx.tipo_contato, ctx.id_bee
    return None


def _leitura(o: str, t: str, ctx: Contexto) -> Comando | Esclarecer | None:
    if LER_CONVERSA.search(t):
        return Comando("crm_ler_conversa")
    m = VINCULAR.search(t)
    if m and not PEDIDO.search(t):
        return Comando("crm_vincular", {"id": m[1] or m[2]})
    if ANOTACOES.search(t):
        alvo = _alvo(t, ctx)
        if alvo is None:
            return Esclarecer(SEM_VINCULO if ctx.na_conversa else "De quem são as anotações? Diga o número.",
                              ["anotações da loja 456", "anotações do entregador 123"])
        return Comando("bee_anotacoes", {"alvo": alvo[0], "id": alvo[1], "pagina": _pagina(t)})
    if COLMEIAS.search(t):
        m = LOJA.search(t)
        loja = m[1] if m else (ctx.id_bee if ctx.tipo_contato == "loja" and not GERAL.search(t) else None)
        return Comando("bee_colmeias", {"loja_id": loja, "pagina": _pagina(t)})
    if VARIOS_PEDIDOS.search(t):
        alvo = _alvo(t, ctx)
        if alvo is None and ctx.na_conversa and DO_CONTATO.search(t):
            return Esclarecer(SEM_VINCULO, ["procurar o ID na conversa"])
        p = periodo(t, ctx.hoje)
        st = status_dos_pedidos(t)
        if p is None and alvo is None and st is None:
            p = (ctx.hoje, ctx.hoje)   # "pedidos" sem mais nada: os de hoje
        return Comando("bee_pedidos", {
            "entregador_id": alvo[1] if alvo and alvo[0] == "entregador" else None,
            "loja_id": alvo[1] if alvo and alvo[0] == "loja" else None,
            "de": p[0] if p else None, "ate": p[1] if p else None, "status": st, "pagina": _pagina(t)})
    m = PEDIDO.search(t)
    if m:
        return Comando("bee_pedido", {"codigo": m[1]})
    if re.search(r"\bpedido\b", t):
        if ctx.pedido_em_foco:
            return Comando("bee_pedido", {"codigo": ctx.pedido_em_foco})
        return Esclarecer("Qual pedido? Diga o código.", ["pedido 56087979"])

    m = re.search(r"\bcpf\b\D{0,12}(\d[\d.\-\s]{9,13}\d)", t)
    if m and len(re.sub(r"\D", "", m[1])) == 11:
        return Comando("bee_buscar_entregadores", {"cpf": re.sub(r"\D", "", m[1])})
    m = re.search(r"\bcnpj\b\D{0,12}(\d[\d./\-\s]{12,18}\d)", t)
    if m and len(re.sub(r"\D", "", m[1])) == 14:
        return Comando("bee_buscar_lojas", {"documento": re.sub(r"\D", "", m[1])})
    m = ENTREGADOR.search(t)
    if m:
        return Comando("bee_entregador", {"id": m[1]})
    m = LOJA.search(t)
    if m:
        return Comando("bee_loja", {"id": m[1]})
    for palavra, ferramenta in ((r"(?:entregador(?:a)?|motoboy|motoqueiro)", "bee_buscar_entregadores"),
                                (r"(?:loja|lojista|estabelecimento|restaurante)", "bee_buscar_lojas")):
        m = (re.search(rf"\b{_BUSCAR}\s+(?:(?:o|a|um|uma|pelo|pela)\s+)?{palavra}\s+"
                       r"(?:chamad[oa]\s+|de nome\s+|com (?:o )?nome\s+|por nome\s+)?(.{3,60})$", t)
             or re.search(rf"^{palavra}\s+(?:chamad[oa]\s+)?([a-z].{{2,60}})$", t))
        if m and m[1].strip() not in _NAO_E_NOME and not CADASTRO.search(m[1]):
            return Comando(ferramenta, {"nome": o[m.start(1):m.end(1)].strip(" ?.")})
    if RESUMO.search(t):
        return Comando("crm_resumo")
    if CADASTRO.search(t) or re.search(r"^(?:entregador(?:a)?|loja)(?:\s+(?:dele|dela|do contato|atual))?$", t):
        if ctx.id_bee and ctx.tipo_contato in ("entregador", "loja"):
            return Comando("bee_entregador" if ctx.tipo_contato == "entregador" else "bee_loja", {"id": ctx.id_bee})
        if ctx.na_conversa:
            return Esclarecer(SEM_VINCULO, ["procurar o ID na conversa"])
    m = (re.search(rf"\b{_BUSCAR}\s+(?:(?:o|a|um|uma)\s+)?contato\s+(.{{2,60}})$", t)
         or re.search(r"^contato\s+(.{2,60})$", t))
    if m:
        return Comando("crm_buscar_contato", {"q": o[m.start(1):m.end(1)].strip(" ?.")})
    m = re.fullmatch(r"(?:#|id|numero|n[o.]?)?\s*(\d{1,14})\??", t)
    if m:
        n = m[1]
        if len(n) >= 10:   # tamanho de telefone ou CPF: não vira consulta de pedido nem volta escrito na resposta
            return Esclarecer("Esse número parece um telefone ou um documento. Para achar um contato do CRM, "
                              "escreva “contato” e o nome ou o telefone; para um entregador pelo CPF, escreva "
                              "“cpf” e o número.")
        # Na Bee, os pedidos têm 8 dígitos (56137651) e os cadastros de entregador e loja, até 7 (1347888, 176305).
        if len(n) >= 8:
            return Comando("bee_pedido", {"codigo": n})
        if ctx.na_conversa and not ctx.id_bee and ctx.tipo_contato in ("entregador", "loja"):
            # o contato da conversa diz o que é (bee_tipo) mas ainda não tem o nº: o número solto quase sempre é o ID
            # dele. Mostra a ficha e oferece o vínculo (não vincula sozinho: quem confere o nome é a pessoa)
            return Comando("bee_entregador" if ctx.tipo_contato == "entregador" else "bee_loja",
                           {"id": n, "sugerir_vinculo": True})
        opcoes = [f"pedido {n}", f"loja {n}", f"entregador {n}"]
        if len(n) == 7:   # o CRM Comercial atende lojas: 7 dígitos é primeiro loja
            opcoes = [f"loja {n}", f"entregador {n}", f"pedido {n}"]
        return Esclarecer(f"O número {n} é de quê?", opcoes)
    return None


def interpretar(texto: str | None, ctx: Contexto) -> Comando | Acao | Esclarecer | None:
    o, t = normalizar(texto)
    if not t:
        return None
    limpo = t.strip(" .!")
    if AJUDA.fullmatch(limpo):
        return Comando("ajuda")
    if FRANQUIAS.fullmatch(limpo):
        return Comando("bee_franquias")
    assunto = _fora_do_alcance(t)
    if assunto:
        return Comando("fora_do_alcance", {"assunto": assunto})
    return _acao(o, t, ctx) or _leitura(o, t, ctx)


# ---------------------------------------------------------------- pedido direto ou frase livre?

# As palavras de um pedido direto ("pedidos finalizados da loja 7144 ontem"). O que sobra depois de tirar estas e
# os números é sinal de frase livre ("compara os pedidos desses sete entregadores"): o intérprete até acha a
# palavra "pedidos" ali, mas não entendeu a pergunta. A lista é curta de propósito: na dúvida, é frase livre.
_VOCABULARIO = frozenset((
    # artigos, preposições e jeitos de pedir
    "a o as os um uma de do da dos das no na nos nas em por para pra pro com e ou que se "
    "me mostra mostrar mostre ver veja lista listar liste traz trazer traga quero queria preciso consulta consultar "
    "consulte qual quais quanto quantos quanta quantas quem como esta estao ta tao foi foram fez fizeram tem teve ha "
    "favor pf pfv agora "
    # do que ele fala
    "pedido pedidos entrega entregas corrida corridas entregador entregadora entregadores motoboy motoqueiro "
    "loja lojas lojista estabelecimento comercio cadastro ficha situacao dados status veiculo "
    "anotacao anotacoes observacao observacoes colmeia colmeias atendimento atendimentos conversa conversas fila "
    "operacao franquia franquias numero n id codigo cod pagina pag "
    # de quem
    "dele dela deles delas ele ela contato este esse deste desse desta dessa todos todas geral gerais todo mundo "
    # quando
    "hoje ontem anteontem dia dias semana mes passada passado essa nesta nessa neste nesse ultima ultimo ultimos "
    "ultimas desde ate entre "
    # em que situação
    "cancelado cancelada cancelados canceladas finalizado finalizada finalizados finalizadas entregue entregues "
    "concluido concluida concluidos concluidas buscando sem procurando andamento aberto aberta abertos abertas "
    "ativo ativa ativos ativas inativo inativa bloqueado bloqueada curso rota rodando atendente esperando "
    "aguardando parado parada parados paradas resposta pendente pendentes resumo panorama numeros"
).split())
# Leituras em que o resto da frase é um nome, ou que só existem por um pedido com todas as letras: nunca são
# frase livre.
_SEMPRE_DIRETAS = frozenset({"ajuda", "fora_do_alcance", "crm_ler_conversa", "crm_vincular", "bee_buscar_entregadores",
                             "bee_buscar_lojas", "crm_buscar_contato", "bee_franquias"})


def frase_livre(texto: str | None, comando: Comando) -> bool:
    """A frase tem palavra que o pedido direto não explica? Aí o `comando` achado é um palpite: havendo IA, ela
    responde primeiro (`servico.perguntar`); sem IA, o palpite continua valendo."""
    if comando.ferramenta in _SEMPRE_DIRETAS:
        return False
    _, t = normalizar(texto)
    return any(p not in _VOCABULARIO for p in re.findall(r"[a-z]+", t))
