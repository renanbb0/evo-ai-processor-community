"""As leituras da Bee que o Agente da Bee sabe fazer, cada uma já com a resposta pronta para a tela (portado do
CRM operacional, `agente/leituras.py`).

Regras:
- só LEITURA: nada aqui altera a Bee. Ação é outro caminho (cartão com confirmação de uma pessoa, `acoes.py`);
- só quando uma pessoa pergunta, com teto de leituras por pergunta (`Execucao.limite`, da configuração);
- toda chamada passa por `chamadas.chamar` (disjuntor e registro com quem perguntou);
- nada de franquia que a chave do CRM não atende: o item vira "não encontrado";
- o que a tela e a IA recebem NÃO leva telefone, CPF/CNPJ, e-mail, endereço e nome do cliente final, foto nem os
  códigos de liberação e finalização do pedido.

Diferença para o operacional: não há tabela de consultas. A leitura de um cadastro ou pedido (`Execucao.ler`) não
fica guardada fora da pergunta; o pedido lido numa conversa vira o "pedido em foco" dela pela `referencia` da
pergunta. Nada aqui vincula contato: vínculo é o enriquecimento (`enriquecimento.py`), que a pessoa aplica.

Formatos da Bee conferidos no MCP real em 30/11/2026 (no operacional): listas em `{"data": [...], "meta":
{"next_page"}}` com 10 por página; dinheiro de pedido e de colmeia em centavos; datas em UTC; status em texto.
"""
from __future__ import annotations

import logging
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sqlalchemy.orm import Session

from src.bee import chamadas, franquias, normalizacao
from src.bee import formato as f
from src.bee.config import ConfigBee
from src.bee.contexto import ContextoBee, Pessoa
from src.bee.erros import BeeIndisponivel, BeeRecusou, NaoEncontradoNaBee, limpar
from src.bee.ferramentas import ARGUMENTO_DE_LEITURA, LEITURA_POR_ALVO, ROTULO_STATUS_PEDIDO, id_para_mcp
from src.bee.formato import FUSO
from src.bee.normalizacao import Leitura

log = logging.getLogger("src.bee")

STATUS_EM_ANDAMENTO = ("05", "07", "10", "20", "25", "28", "30", "32", "35", "40")
GRUPOS_DE_STATUS = {          # como a pessoa fala -> códigos da Bee
    "em andamento": STATUS_EM_ANDAMENTO,
    "buscando entregador": ("10",),
    "finalizados": ("50",),
    "cancelados": ("60",),
}
TOM_STATUS = {"50": "verde", "60": "vermelho", "10": "amarelo", "05": "cinza", "07": "cinza"}
DATAS_DO_PEDIDO = (
    ("created_at", "Criado"), ("accepted_at", "Aceito pelo entregador"), ("arrival_at_origin", "Chegou na loja"),
    ("released_at", "Liberado pela loja"), ("departure_at_origin", "Saiu da loja"),
    ("arrival_at_destination", "Chegou no destino"), ("delivered_at", "Entregue"), ("finished_at", "Finalizado"),
    ("cancelled_at", "Cancelado"),
)
TIPO_DE_PARADA = {"pickup": "Coleta", "delivery": "Entrega", "return": "Volta à loja"}
CANAL = {"INTEGRATION": "Integração", "MERCHANT": "Painel da loja", "API": "API"}
MODALIDADE = {"motorcycle": "Moto", "bike": "Bicicleta", "car": "Carro", "van": "Van"}
ROTULO_SITUACAO = {"ativo": "Ativo", "inativo": "Inativo", "bloqueado": "Bloqueado"}
TOM_SITUACAO = {"ativo": "verde", "inativo": "cinza", "bloqueado": "vermelho"}
# Códigos de situação do entregador que a Bee usa (0 a 8, conferido em 02/12/2026 no operacional) e não cabem em
# ativo/inativo/bloqueado. O 8 é o cadastro novo. Os demais aparecem como "código N na Bee", sem palpite.
ROTULO_CODIGO_ENTREGADOR = {"8": "Em análise"}
NAO_ENCONTRADO = "Não encontrado na Bee."
LIMITE_ANOTACAO = 400


def situacao_do_entregador(situacao: str | None, codigo: Any) -> str | None:
    """O rótulo da situação do cadastro, ou None se a Bee não trouxe nada."""
    if situacao in ROTULO_SITUACAO:
        return ROTULO_SITUACAO[situacao]
    codigo = f.texto(codigo)
    if not codigo:
        return None
    return ROTULO_CODIGO_ENTREGADOR.get(codigo, f"Código {codigo} na Bee")


class Falha(Exception):
    """A pergunta não pôde ser respondida agora (Bee fora do ar, teto de leituras). A mensagem vai para a tela."""

    def __init__(self, mensagem: str):
        super().__init__(mensagem)
        self.mensagem = mensagem


class PedidoInvalido(Exception):
    """O que foi pedido não faz sentido (número que não é número...). A mensagem vai para a tela e para a IA."""

    def __init__(self, mensagem: str):
        super().__init__(mensagem)
        self.mensagem = mensagem


@dataclass
class Resultado:
    texto: str                                   # a resposta em uma ou duas frases
    blocos: list[dict] = field(default_factory=list)
    sugestoes: list[str] = field(default_factory=list)   # próximas perguntas, prontas para clicar
    para_ia: Any = None                          # o mesmo dado, enxuto, quando quem lê é a IA
    achou: bool = True


@dataclass
class Contato:
    """O contato da conversa, como a API do CRM devolve. O vínculo com a Bee fica nos atributos dele."""
    id: str
    nome: str
    tipo: str | None = None          # custom_attributes.bee_tipo: "loja" ou "entregador"
    id_bee: str | None = None        # custom_attributes.bee_id
    telefone: str | None = None      # só para conferir o cadastro da Bee; nunca vai para a resposta
    custom: dict = field(default_factory=dict)
    additional: dict = field(default_factory=dict)

    @classmethod
    def do_crm(cls, d: dict) -> "Contato":
        custom = d.get("custom_attributes") if isinstance(d.get("custom_attributes"), dict) else {}
        additional = d.get("additional_attributes") if isinstance(d.get("additional_attributes"), dict) else {}
        tipo = str(custom.get("bee_tipo") or "").strip().lower()
        id_bee = re.sub(r"\D", "", str(custom.get("bee_id") or ""))
        return cls(id=str(d.get("id")), nome=f.texto(d.get("name")) or "Contato sem nome",
                   tipo=tipo if tipo in ("loja", "entregador") else None, id_bee=id_bee or None,
                   telefone=f.texto(d.get("phone_number")), custom=dict(custom), additional=dict(additional))


@dataclass
class Execucao:
    """Tudo que uma pergunta carrega: quem perguntou, de onde (conversa e contato) e quantas vezes já leu a Bee."""
    s: Session
    ctx: ContextoBee
    cfg: ConfigBee
    pessoa: Pessoa
    crm: Any = None                              # a API do CRM com o token de quem pergunta (`crm.CrmEvo`)
    conversa_id: str | None = None
    contato: Contato | None = None
    limite: int = 3
    leituras: int = 0
    instrucao: str = ""                          # o texto que a pessoa escreveu (vai junto na ação proposta)
    acao: Any = None                             # a ação que esta pergunta deixou esperando confirmação
    referencia: dict | None = None               # o pedido lido numa conversa: vira o pedido em foco dela
    enriquecimento: dict | None = None           # o que o vínculo com a Bee muda no contato (ver enriquecimento.py)

    @property
    def autor(self) -> dict:
        return self.pessoa.autor()

    @property
    def hoje(self) -> date:
        return self.ctx.agora().astimezone(FUSO).date()

    def contar(self) -> None:
        if self.leituras >= self.limite:
            raise Falha(f"Esta pergunta já leu a Bee {self.limite} vezes, o máximo por pergunta. "
                        "Pergunte de novo, uma coisa de cada vez.")
        self.leituras += 1

    def _falha(self, e: BeeIndisponivel) -> Falha:
        return Falha(limpar(e.mensagem, self.cfg.segredos)[:300])

    async def chamar(self, ferramenta: str, argumentos: dict[str, Any], alvo_id: str | None = None) -> Any:
        self.contar()
        try:
            return await chamadas.chamar(self.s, self.ctx, self.cfg, ferramenta=ferramenta, argumentos=argumentos,
                                         autor=self.autor, alvo_id=alvo_id)
        except BeeIndisponivel as e:
            raise self._falha(e) from None

    async def franquias(self) -> set[str]:
        try:
            return await franquias.permitidas(self.s, self.ctx, self.cfg, self.autor)
        except BeeIndisponivel as e:
            raise self._falha(e) from None

    async def ler(self, alvo: str, id_bee: str, *, acao_id: str | None = None) -> tuple[Leitura | None, str | None]:
        """Lê UM cadastro ou pedido na Bee (a mesma leitura do botão "Consultar" do operacional). Devolve (leitura,
        None) ou (None, o porquê). Cadastro de franquia que o CRM não atende vira "não encontrado"."""
        self.contar()
        try:
            bruto = await chamadas.chamar(self.s, self.ctx, self.cfg, ferramenta=LEITURA_POR_ALVO[alvo],
                                          argumentos={ARGUMENTO_DE_LEITURA[alvo]: id_para_mcp(id_bee)},
                                          autor=self.autor, alvo_id=id_bee, acao_id=acao_id)
        except NaoEncontradoNaBee:
            return None, NAO_ENCONTRADO
        except BeeRecusou as e:
            return None, f"A Bee recusou a consulta: {limpar(e.mensagem, self.cfg.segredos)[:200]}"
        except BeeIndisponivel as e:
            raise self._falha(e) from None
        try:
            leitura = normalizacao.normalizar(alvo, bruto, id_bee)
        except ValueError:
            log.warning("a Bee devolveu um %s num formato que o CRM não entende", alvo)
            return None, "A Bee devolveu um dado num formato que o CRM não entende."
        leitura.bruto = bruto
        if leitura.franquia_id is not None:
            if leitura.franquia_id not in await self.franquias():
                # franquia que a chave não atende NUNCA aparece, nem como "existe"
                log.warning("leitura descartada: %s de franquia fora das atendidas", alvo)
                return None, NAO_ENCONTRADO
            if not leitura.franquia_nome:
                leitura.franquia_nome = franquias.nome_de(self.ctx, self.cfg, leitura.franquia_id)
                if alvo == "entregador":
                    leitura.dados["franquia"] = leitura.franquia_nome
        if alvo == "entregador" and leitura.dados.get("veiculo") is None:
            await self._completar_veiculo(bruto, leitura, acao_id)
        if alvo == "pedido" and self.conversa_id:
            self.referencia = {"alvo": "pedido", "id_bee": leitura.id_bee}
        return leitura, None

    async def _completar_veiculo(self, bruto: Any, leitura: Leitura, acao_id: str | None) -> None:
        """O detalhe do entregador na Bee real (`get_deliveryman`) não traz os veículos; só a busca traz. Uma
        leitura a mais (`search_deliverymen` pelo CPF que o próprio detalhe trouxe) completa. O CPF não é guardado
        nem registrado. Conta nas leituras da pergunta, mas não esbarra no teto. Se falhar, o veículo fica null."""
        doc = normalizacao.documento_do_entregador(bruto)
        if not doc:
            return
        self.leituras += 1
        try:
            achados = await chamadas.chamar(self.s, self.ctx, self.cfg, ferramenta="search_deliverymen",
                                            argumentos={"cpf": doc}, autor=self.autor, alvo_id=leitura.id_bee,
                                            acao_id=acao_id)
        except (BeeIndisponivel, BeeRecusou, NaoEncontradoNaBee):
            return
        veiculo = normalizacao.veiculo_da_busca(achados, leitura.id_bee)
        if veiculo is not None:
            leitura.dados["veiculo"] = veiculo


# ====================================================================== ajudas

def numero(valor: Any, o_que: str) -> str:
    t = re.sub(r"[\s.#]", "", str(valor if valor is not None else ""))
    if not re.fullmatch(r"\d{1,12}", t):
        raise PedidoInvalido(f"Preciso de {o_que} em números.")
    return t


def _dic(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _da_franquia(item: dict, permitidas: set[str]) -> bool:
    fid = _dic(item.get("franchise")).get("id")
    return fid is None or str(fid) in permitidas


def _sem_acento(texto: Any) -> str:
    t = unicodedata.normalize("NFKD", str(texto or ""))
    return " ".join("".join(c for c in t if not unicodedata.combining(c)).lower().split())


def _bate(procurado: str | None, onde: Any) -> bool:
    """`procurado` aparece em `onde`, sem ligar para acento, maiúscula ou espaço a mais. Vazio = não filtra."""
    alvo = _sem_acento(procurado)
    return not alvo or alvo in _sem_acento(onde)


def _proxima(bruto: Any) -> int | None:
    p = _dic(_dic(bruto).get("meta")).get("next_page")
    return p if isinstance(p, int) and not isinstance(p, bool) else None


def _rotulo_status(p: dict) -> str:
    codigo = f.texto(p.get("status")) or ""
    return ROTULO_STATUS_PEDIDO.get(codigo) or f.texto(p.get("status_label")) or codigo or "Sem status"


def _selo_status(p: dict) -> dict | None:
    return f.selo(_rotulo_status(p), TOM_STATUS.get(f.texto(p.get("status")) or "", "azul"))


def _veiculo(v: Any) -> str | None:
    return f.texto(_dic(v).get("type") or _dic(v).get("tipo")) if isinstance(v, dict) else f.texto(v)


def _quem(d: Any, sem: str = "—") -> str:
    d = _dic(d)
    nome, id_ = f.texto(d.get("name") or d.get("trade_name") or d.get("nome")), f.texto(d.get("id"))
    if nome and id_:
        return f"{nome} · nº {id_}"
    return nome or (f"nº {id_}" if id_ else sem)


def _sim_nao(v: Any) -> str | None:
    return None if not isinstance(v, bool) else ("Sim" if v else "Não")


def _situacao(status_bruto: Any) -> str | None:
    return normalizacao.MAPA_SITUACAO.get(str(status_bruto).strip().lower()) if status_bruto is not None else None


def _pagina(pagina: Any) -> int:
    try:
        return min(200, max(1, int(pagina or 1)))
    except (TypeError, ValueError):
        return 1


def _rodape(pagina: int, proxima: int | None) -> str:
    return f"Página {pagina}" + (" · há mais na próxima" if proxima else "") + " · lido na Bee agora"


def frase_do_periodo(de: date | None, ate: date | None, hoje: date) -> str:
    """Como a tela escreve o período ('de hoje', 'de 28/11/2026 a 30/11/2026'). Vazio quando não há período."""
    if de is None and ate is None:
        return ""
    if de == ate:
        dias = (hoje - de).days if de else None
        return "de hoje" if dias == 0 else "de ontem" if dias == 1 else f"de {f.dia(de)}"
    if de and ate:
        return f"de {f.dia(de)} a {f.dia(ate)}"
    return f"desde {f.dia(de)}" if de else f"até {f.dia(ate)}"


def comando_pedidos(*, entregador_id: str | None, loja_id: str | None, de: date | None, ate: date | None,
                    status: list[str] | None, pagina: int = 1) -> str:
    """A mesma busca escrita como pergunta (o intérprete de `comandos.py` entende de volta). Serve para o botão
    'próxima página' e para as sugestões."""
    partes = ["pedidos"]
    grupo = next((nome for nome, cods in GRUPOS_DE_STATUS.items() if status and tuple(status) == cods), None)
    if grupo:
        partes.append(grupo)
    if entregador_id:
        partes.append(f"do entregador {entregador_id}")
    if loja_id:
        partes.append(f"da loja {loja_id}")
    if de and ate and de == ate:
        partes.append(f"em {f.dia(de)}")
    elif de and ate:
        partes.append(f"de {f.dia(de)} a {f.dia(ate)}")
    elif de:
        partes.append(f"desde {f.dia(de)}")
    elif ate:
        partes.append(f"até {f.dia(ate)}")
    if pagina > 1:
        partes.append(f"página {pagina}")
    return " ".join(partes)


# ====================================================================== pedidos

async def pedido(x: Execucao, codigo: Any) -> Resultado:
    """Um pedido pelo código. Quando a pergunta nasce numa conversa, o pedido passa a ser o pedido em foco dela."""
    codigo = numero(codigo, "o código do pedido")
    leitura, erro = await x.ler("pedido", codigo)
    if leitura is None:
        if erro == NAO_ENCONTRADO:
            return Resultado(f"Não encontrei o pedido {codigo} na Bee. Confira o número: o CRM só enxerga os "
                             "pedidos das franquias que ele atende.", achou=False, para_ia={"erro": erro})
        return Resultado(f"Não consegui ler o pedido {codigo}. {erro}", achou=False, para_ia={"erro": erro})
    o = normalizacao.desembrulhar(leitura.bruto, "order", "pedido")
    hoje = x.hoje
    loja, ent, datas = _dic(o.get("merchant")), _dic(o.get("deliveryman")), _dic(o.get("dates"))
    rotulo = _rotulo_status(o)
    marcos = [(rot, f.dia_hora(datas.get(chave), hoje)) for chave, rot in DATAS_DO_PEDIDO]
    marcos = [(rot, quando) for rot, quando in marcos if quando]
    paradas = sorted((w for w in o.get("waypoints") or [] if isinstance(w, dict)),
                     key=lambda w: w.get("position") if isinstance(w.get("position"), int) else 0)

    def estado(w: dict) -> str:
        if w.get("delivered") or w.get("departure"):
            return "feita"
        return "entregador no local" if w.get("arrival") else "a fazer"

    trajeto = " · ".join(f"{n}. {TIPO_DE_PARADA.get(str(w.get('type')), 'Parada')} ({estado(w)})"
                         for n, w in enumerate(paradas, 1))
    valor_loja = o.get("total_merchant_value", o.get("price_with_administrative_fee", o.get("price")))
    repasse = o.get("total_deliveryman_value", o.get("price_deliveryman"))
    ent_texto = None
    if ent:
        ent_texto = _quem(ent)
        if _veiculo(ent.get("vehicle")):
            ent_texto += f" · {_veiculo(ent.get('vehicle'))}"
    bloco = f.ficha(
        f"Pedido {codigo}", subtitulo=f.texto(loja.get("name")), selo=_selo_status(o),
        campos=[
            f.campo("Loja", _quem(loja) if loja else None),
            f.campo("Entregador", ent_texto or "Ainda sem entregador"),
            *[f.campo(rot, quando) for rot, quando in marcos],
            f.campo("Motivo do cancelamento", o.get("cancellation_reason")),
            f.campo("Problema informado", o.get("problem_description")),
            f.campo("Trajeto", trajeto),
            f.campo("Distância", f.distancia(o.get("distance"))),
            f.campo("Valor para a loja", f.reais(valor_loja)),
            f.campo("Repasse ao entregador", f.reais(repasse)),
            f.campo("Tem volta à loja", _sim_nao(o.get("return"))),
            f.campo("Pedido feito por", CANAL.get(str(o.get("channel")), f.texto(o.get("channel")))),
            f.campo("Franquia", _dic(o.get("franchise")).get("name") or leitura.franquia_nome),
        ],
        rodape="Lido na Bee agora", referencia={"alvo": "pedido", "id_bee": codigo})
    frases = [f"Pedido {codigo}: {rotulo}."]
    if loja.get("name"):
        frases.append(f"Loja {loja['name']}.")
    if ent:
        nome_ent, id_ent = f.texto(ent.get("name")), f.texto(ent.get("id"))
        quem_entrega = f"{nome_ent} (nº {id_ent})" if nome_ent and id_ent else nome_ent or f"nº {id_ent}"
        frases.append(f"Entregador {quem_entrega}.")
    else:
        frases.append("Ainda sem entregador.")
    if len(marcos) > 1:
        frases.append(f"{marcos[-1][0]} {marcos[-1][1]}.")
    sugestoes = []
    if ent.get("id") is not None:
        sugestoes += [f"entregador {ent['id']}", f"pedidos do entregador {ent['id']} hoje"]
    if loja.get("id") is not None:
        sugestoes.append(f"pedidos da loja {loja['id']} hoje")
    para_ia = {
        "pedido": codigo, "status": rotulo,
        "loja": {"id": loja.get("id"), "nome": loja.get("name")} if loja else None,
        "entregador": ({"id": ent.get("id"), "nome": ent.get("name"), "veiculo": _veiculo(ent.get("vehicle"))}
                       if ent else None),
        "marcos": {rot: quando for rot, quando in marcos}, "trajeto": trajeto or None,
        "distancia": f.distancia(o.get("distance")), "valor_para_a_loja": f.reais(valor_loja),
        "repasse_ao_entregador": f.reais(repasse), "motivo_do_cancelamento": f.texto(o.get("cancellation_reason")),
        "problema_informado": f.texto(o.get("problem_description")),
    }
    return Resultado(" ".join(frases), [bloco], sugestoes, para_ia)


async def pedidos(x: Execucao, *, entregador_id: Any = None, loja_id: Any = None, de: date | None = None,
                  ate: date | None = None, status: list[str] | None = None, pagina: Any = 1,
                  franquia: Any = None, bairro_da_loja: Any = None) -> Resultado:
    """Lista de pedidos (10 por página, do mais novo para o mais antigo), por entregador, loja, período e status.

    `franquia` (parte do nome: "fortaleza") e `bairro_da_loja` (parte do endereço da loja: "Cocó") filtram AQUI,
    depois da leitura: a Bee não tem esses filtros, então eles valem só para a página lida. O endereço da loja é
    o ponto de coleta (não é dado do cliente final) e vai para a IA; o de entrega nunca vai."""
    franquia = f.texto(franquia) or None
    bairro_da_loja = f.texto(bairro_da_loja) or None
    entregador_id = numero(entregador_id, "o número do entregador") if entregador_id not in (None, "") else None
    loja_id = numero(loja_id, "o número da loja") if loja_id not in (None, "") else None
    status = [c for c in (status or []) if c in ROTULO_STATUS_PEDIDO] or None
    pagina = _pagina(pagina)
    if de and ate and de > ate:
        de, ate = ate, de
    argumentos: dict[str, Any] = {}
    if entregador_id:
        argumentos["deliveryman_id"] = id_para_mcp(entregador_id)
    if loja_id:
        argumentos["merchant_id"] = id_para_mcp(loja_id)
    if de:
        argumentos["created_from"] = de.isoformat()
    if ate:
        argumentos["created_to"] = ate.isoformat()
    if status:
        argumentos["status"] = list(status)
    if pagina > 1:
        argumentos["page"] = pagina
    permitidas = await x.franquias()
    try:
        bruto = await x.chamar("search_orders", argumentos, alvo_id=entregador_id or loja_id)
    except (NaoEncontradoNaBee, BeeRecusou) as e:
        return Resultado(f"A Bee não aceitou esta busca de pedidos: {e.mensagem[:200]}", achou=False,
                         para_ia={"erro": e.mensagem[:200]})
    lidos = [p for p in normalizacao.lista_da_busca(bruto) if _da_franquia(p, permitidas)]
    itens = [p for p in lidos if _bate(franquia, _dic(p.get("franchise")).get("name"))
             and _bate(bairro_da_loja, p.get("address_origin"))]
    filtrado = bool(franquia or bairro_da_loja)
    proxima = _proxima(bruto)
    hoje = x.hoje
    grupo = next((nome for nome, cods in GRUPOS_DE_STATUS.items() if status and tuple(status) == cods), None)
    de_quem = " ".join(p for p in (
        grupo, f"do entregador {entregador_id}" if entregador_id else None, f"da loja {loja_id}" if loja_id else None,
        f"da franquia {franquia}" if franquia else None,
        f"com loja em {bairro_da_loja}" if bairro_da_loja else None,
        frase_do_periodo(de, ate, hoje)) if p)
    mesma = dict(entregador_id=entregador_id, loja_id=loja_id, de=de, ate=ate, status=status)
    if not itens:
        sugestoes = []
        if de or ate:
            sugestoes.append(comando_pedidos(**{**mesma, "de": None, "ate": None}))
        if status:
            sugestoes.append(comando_pedidos(**{**mesma, "status": None}))
        fim = "nesta página" if pagina > 1 else "na Bee"
        if filtrado and lidos:
            # o filtro é feito aqui, sobre a página lida: dizer o que havia nela evita um "não tem" falso
            franquias = sorted({f.texto(_dic(p.get("franchise")).get("name")) for p in lidos} - {""})
            texto = (f"Nenhum dos {len(lidos)} pedidos desta página é {de_quem}.".replace("  ", " ")
                     + (f" As franquias nesta página: {f.juntar(franquias)}." if franquias else "")
                     + (" Há mais pedidos na próxima página." if proxima else ""))
            return Resultado(texto, [], sugestoes, {
                "pedidos": [], "proxima_pagina": proxima, "lidos_nesta_pagina": len(lidos),
                "franquias_nesta_pagina": franquias,
                "enderecos_das_lojas_nesta_pagina": sorted({f.texto(p.get("address_origin")) for p in lidos} - {""}),
            }, achou=False)
        return Resultado(f"Não encontrei pedidos {de_quem} {fim}.".replace("  ", " "), [], sugestoes,
                         {"pedidos": [], "proxima_pagina": None}, achou=False)

    # A chave do CRM pode atender mais de uma franquia (cidade): quando a página mistura, a coluna aparece.
    varias_franquias = len({_dic(p.get("franchise")).get("id") for p in itens}) > 1
    colunas = ["Pedido", "Status"] + ([] if loja_id else ["Loja"]) + ([] if entregador_id else ["Entregador"]) \
        + (["Franquia"] if varias_franquias else []) + ["Criado", "Valor"]
    linhas, contagem, para_ia = [], {}, []
    for p in itens:
        rotulo = _rotulo_status(p)
        contagem[rotulo] = contagem.get(rotulo, 0) + 1
        loja, ent = _dic(p.get("merchant")), _dic(p.get("deliveryman"))
        criado = f.dia_hora(p.get("created_at") or _dic(p.get("dates")).get("created_at"), hoje)
        # o mesmo valor que a ficha do pedido mostra (com a taxa administrativa): antes a lista mostrava `price`
        valor = p.get("total_merchant_value", p.get("price_with_administrative_fee", p.get("price")))
        franquia_do_pedido = f.texto(_dic(p.get("franchise")).get("name")) or None
        celulas = [p.get("id"), rotulo] + ([] if loja_id else [loja.get("name")]) \
            + ([] if entregador_id else [ent.get("name") or "Sem entregador"]) \
            + ([franquia_do_pedido or "—"] if varias_franquias else []) + [criado, f.reais(valor)]
        linhas.append(f.linha(celulas, pergunta=f"pedido {p.get('id')}"))
        para_ia.append({"pedido": p.get("id"), "status": rotulo, "loja": loja.get("name"), "loja_id": loja.get("id"),
                        "entregador": ent.get("name"), "entregador_id": ent.get("id"), "criado": criado,
                        "franquia": franquia_do_pedido, "endereco_da_loja": f.texto(p.get("address_origin")) or None,
                        "valor_para_a_loja": f.reais(valor),
                        "repasse_ao_entregador": f.reais(p.get("price_deliveryman"))})
    resumo = f.juntar([f"{n} {rot.lower()}" for rot, n in sorted(contagem.items(), key=lambda kv: -kv[1])])
    texto = f"Encontrei {f.plural(len(itens), 'pedido', 'pedidos')} {de_quem}".rstrip() + f": {resumo}."
    completos = pagina == 1 and not proxima
    repasses = [p.get("price_deliveryman") for p in itens if f.texto(p.get("status")) == "50"
                and isinstance(p.get("price_deliveryman"), int)]
    if completos and entregador_id and repasses:
        texto += f" Repasse dos finalizados: {f.reais(sum(repasses))}."
    sugestoes = []
    if proxima:
        texto += " Há mais pedidos na próxima página."
        sugestoes.append(comando_pedidos(**mesma, pagina=proxima))
    sugestoes.append(f"pedido {itens[0].get('id')}")
    rodape = _rodape(pagina, proxima)
    if filtrado:
        texto += f" O filtro vale para os {len(lidos)} pedidos lidos nesta página."
        rodape = f"{len(itens)} de {len(lidos)} pedidos desta página · {rodape}"
    bloco = f.lista(f"Pedidos {de_quem}".strip(), colunas, linhas, rodape=rodape)
    return Resultado(texto, [bloco], sugestoes, {"pedidos": para_ia, "proxima_pagina": proxima,
                                                 **({"lidos_nesta_pagina": len(lidos)} if filtrado else {})})


# ====================================================================== entregadores

async def entregador(x: Execucao, id_bee: Any) -> Resultado:
    """O cadastro de um entregador pelo número dele na Bee."""
    id_bee = numero(id_bee, "o número do entregador")
    leitura, erro = await x.ler("entregador", id_bee)
    if leitura is None:
        motivo = "" if erro == NAO_ENCONTRADO else f" {erro}"
        return Resultado(f"Não encontrei o entregador nº {id_bee} na Bee.{motivo}", achou=False,
                         para_ia={"erro": erro})
    d, cad = leitura.dados, leitura.cadastro
    b = normalizacao.desembrulhar(leitura.bruto, "deliveryman", "entregador")
    situacao = d.get("situacao")
    rotulo = situacao_do_entregador(situacao, d.get("status_bee"))
    veiculo = d.get("veiculo") or {}
    cidade = " / ".join(p for p in (cad.get("cidade"), cad.get("uf")) if p)
    bloco = f.ficha(
        d.get("nome") or f"Entregador nº {id_bee}", subtitulo=f"Entregador · nº {id_bee} na Bee",
        selo=f.selo(rotulo, TOM_SITUACAO.get(situacao or "", "cinza")),
        campos=[
            f.campo("Veículo", " · ".join(p for p in (veiculo.get("tipo"), veiculo.get("situacao")) if p)),
            f.campo("Compartimento", d.get("compartimento")),
            f.campo("Franquia", d.get("franquia")),
            f.campo("Cidade", cidade),
            f.campo("Bairro", cad.get("bairro")),
            f.campo("Pedido em andamento", (d.get("pedido_atual") or {}).get("codigo")),
            f.campo("Pendência financeira em aberto", _sim_nao(b.get("has_open_payables_or_receivables"))),
            f.campo("Com restrição para receber pedidos", "Sim" if b.get("is_shadow_banned") is True else None),
        ],
        rodape="Lido na Bee agora", referencia={"alvo": "entregador", "id_bee": id_bee})
    if rotulo is None:
        situacao_texto = None
    elif rotulo.startswith("Código"):
        situacao_texto = f"situação do cadastro: {rotulo.lower()}"
    else:
        situacao_texto = f"cadastro {rotulo.lower()}"
    partes = [situacao_texto, veiculo.get("tipo"), d.get("compartimento"),
              f"franquia {d['franquia']}" if d.get("franquia") else None]
    texto = f"{d.get('nome') or 'Entregador'} (nº {id_bee}): " + ", ".join(p for p in partes if p) + "."
    para_ia = {"entregador_id": id_bee, "nome": d.get("nome"),
               "situacao": situacao or (rotulo.lower() if rotulo else None),
               "codigo_da_situacao_na_bee": f.texto(d.get("status_bee")) or None, "veiculo": veiculo.get("tipo"),
               "compartimento": d.get("compartimento"), "franquia": d.get("franquia"), "cidade": cidade or None,
               "pendencia_financeira_em_aberto": b.get("has_open_payables_or_receivables"),
               "com_restricao_para_receber_pedidos": b.get("is_shadow_banned")}
    return Resultado(texto, [bloco], [f"pedidos do entregador {id_bee} hoje", f"anotações do entregador {id_bee}"],
                     para_ia)


async def buscar_entregadores(x: Execucao, *, nome: Any = None, cpf: Any = None, pagina: Any = 1) -> Resultado:
    """Procura entregadores pelo nome ou pelo CPF. O CPF serve só para a busca: não é guardado nem mostrado."""
    nome = f.texto(nome)
    digitos = re.sub(r"\D", "", str(cpf or ""))
    pagina = _pagina(pagina)
    if digitos:
        if len(digitos) != 11:
            raise PedidoInvalido("O CPF precisa ter 11 números.")
        argumentos: dict[str, Any] = {"cpf": digitos}
        por = "com este CPF"
    elif nome and len(nome) >= 3:
        argumentos = {"name": nome}
        por = f"com o nome “{nome}”"
    else:
        raise PedidoInvalido("Diga o nome (pelo menos 3 letras) ou o CPF do entregador.")
    if pagina > 1:
        argumentos["page"] = pagina
    permitidas = await x.franquias()
    try:
        bruto = await x.chamar("search_deliverymen", argumentos)
    except (NaoEncontradoNaBee, BeeRecusou) as e:
        return Resultado(f"A Bee não aceitou esta busca: {e.mensagem[:200]}", achou=False,
                         para_ia={"erro": e.mensagem[:200]})
    itens = [e for e in normalizacao.lista_da_busca(bruto) if _da_franquia(e, permitidas)]
    if not itens:
        return Resultado(f"Não encontrei entregador {por} na Bee.", achou=False, para_ia={"entregadores": []})
    proxima = _proxima(bruto)
    linhas, para_ia = [], []
    for e in itens:
        sit = _situacao(e.get("status"))
        atual = next((v for v in e.get("vehicles") or [] if isinstance(v, dict) and v.get("is_current")), None)
        veic = _veiculo(atual) if atual else None
        linhas.append(f.linha([e.get("id"), e.get("name"), ROTULO_SITUACAO.get(sit or "", "—"), veic,
                               _dic(e.get("franchise")).get("name")], pergunta=f"entregador {e.get('id')}"))
        para_ia.append({"entregador_id": e.get("id"), "nome": e.get("name"), "situacao": sit, "veiculo": veic})
    bloco = f.lista(f"Entregadores {por}", ["Nº na Bee", "Nome", "Situação", "Veículo", "Franquia"], linhas,
                    rodape=_rodape(pagina, proxima))
    if len(itens) == 1:
        e = itens[0]
        texto = f"Encontrei um entregador {por}: {e.get('name')}, nº {e.get('id')}."
        sugestoes = [f"entregador {e.get('id')}", f"pedidos do entregador {e.get('id')} hoje"]
    else:
        texto = f"Encontrei {len(itens)} entregadores {por}. Clique em um para ver o cadastro."
        sugestoes = []
    return Resultado(texto, [bloco], sugestoes, {"entregadores": para_ia, "proxima_pagina": proxima})


# ====================================================================== lojas

async def loja(x: Execucao, id_bee: Any) -> Resultado:
    """O cadastro de uma loja pelo número dela na Bee."""
    id_bee = numero(id_bee, "o número da loja")
    leitura, erro = await x.ler("loja", id_bee)
    if leitura is None:
        motivo = "" if erro == NAO_ENCONTRADO else f" {erro}"
        return Resultado(f"Não encontrei a loja nº {id_bee} na Bee.{motivo}", achou=False,
                         para_ia={"erro": erro})
    d = leitura.dados
    b = normalizacao.desembrulhar(leitura.bruto, "merchant", "loja")
    situacao = d.get("situacao")
    modalidades = f.juntar([MODALIDADE.get(str(m), str(m)) for m in b.get("modalities") or []])
    bloco = f.ficha(
        d.get("nome") or f"Loja nº {id_bee}", subtitulo=f"Loja · nº {id_bee} na Bee",
        selo=f.selo(ROTULO_SITUACAO.get(situacao or "", None), TOM_SITUACAO.get(situacao or "", "cinza")),
        campos=[
            f.campo("Franquia", leitura.franquia_nome),
            f.campo("Pode pedir entrega", _sim_nao(b.get("can_request_delivery"))),
            f.campo("Entregas em aberto", d.get("entregas_abertas")),
            f.campo("Pagamento", {True: "Pré-pago", False: "Pós-pago"}.get(b.get("is_prepaid"))),
            f.campo("Veículos aceitos", modalidades),
            f.campo("Aceita colmeia", _sim_nao(b.get("accepts_hive"))),
            f.campo("Pede código para liberar o pedido", _sim_nao(b.get("requires_order_release_code"))),
            f.campo("Pede código para finalizar", _sim_nao(b.get("has_finish_code"))),
            f.campo("Rede", _dic(b.get("key_account")).get("name")),
            f.campo("Consultor comercial", _dic(b.get("commercial_consultant")).get("name")),
        ],
        rodape="Lido na Bee agora", referencia={"alvo": "loja", "id_bee": id_bee})
    partes = [f"cadastro {ROTULO_SITUACAO[situacao].lower()}" if situacao in ROTULO_SITUACAO else None,
              f"franquia {leitura.franquia_nome}" if leitura.franquia_nome else None,
              {True: "pode pedir entrega", False: "NÃO pode pedir entrega agora"}.get(b.get("can_request_delivery"))]
    texto = f"{d.get('nome') or 'Loja'} (nº {id_bee}): " + ", ".join(p for p in partes if p) + "."
    para_ia = {"loja_id": id_bee, "nome": d.get("nome"), "situacao": situacao, "franquia": leitura.franquia_nome,
               "pode_pedir_entrega": b.get("can_request_delivery"), "pre_pago": b.get("is_prepaid"),
               "aceita_colmeia": b.get("accepts_hive"), "veiculos_aceitos": modalidades or None}
    return Resultado(texto, [bloco], [f"pedidos da loja {id_bee} hoje", f"anotações da loja {id_bee}",
                                      f"colmeias da loja {id_bee}"], para_ia)


async def buscar_lojas(x: Execucao, *, nome: Any = None, documento: Any = None, pagina: Any = 1) -> Resultado:
    """Procura lojas pelo nome ou pelo CNPJ/CPF. O documento serve só para a busca."""
    nome = f.texto(nome)
    digitos = re.sub(r"\D", "", str(documento or ""))
    pagina = _pagina(pagina)
    if digitos:
        if len(digitos) not in (11, 14):
            raise PedidoInvalido("O CNPJ precisa ter 14 números (ou 11, se for CPF).")
        argumentos: dict[str, Any] = {"document": digitos}
        por = "com este documento"
    elif nome and len(nome) >= 3:
        argumentos = {"name": nome}
        por = f"com o nome “{nome}”"
    else:
        raise PedidoInvalido("Diga o nome (pelo menos 3 letras) ou o CNPJ da loja.")
    if pagina > 1:
        argumentos["page"] = pagina
    permitidas = await x.franquias()
    try:
        bruto = await x.chamar("search_merchants", argumentos)
    except (NaoEncontradoNaBee, BeeRecusou) as e:
        return Resultado(f"A Bee não aceitou esta busca: {e.mensagem[:200]}", achou=False,
                         para_ia={"erro": e.mensagem[:200]})
    itens = [m for m in normalizacao.lista_da_busca(bruto) if _da_franquia(m, permitidas)]
    if not itens:
        return Resultado(f"Não encontrei loja {por} na Bee.", achou=False, para_ia={"lojas": []})
    proxima = _proxima(bruto)
    linhas, para_ia = [], []
    for m in itens:
        nome_loja = m.get("trade_name") or m.get("name") or m.get("company_name")
        sit = _situacao(m.get("status"))
        linhas.append(f.linha([m.get("id"), nome_loja, ROTULO_SITUACAO.get(sit or "", "—"),
                               _dic(m.get("franchise")).get("name")], pergunta=f"loja {m.get('id')}"))
        para_ia.append({"loja_id": m.get("id"), "nome": nome_loja, "situacao": sit})
    bloco = f.lista(f"Lojas {por}", ["Nº na Bee", "Nome", "Situação", "Franquia"], linhas,
                    rodape=_rodape(pagina, proxima))
    if len(itens) == 1:
        texto = f"Encontrei uma loja {por}: {para_ia[0]['nome']}, nº {para_ia[0]['loja_id']}."
        sugestoes = [f"loja {para_ia[0]['loja_id']}", f"pedidos da loja {para_ia[0]['loja_id']} hoje"]
    else:
        texto = f"Encontrei {len(itens)} lojas {por}. Clique em uma para ver o cadastro."
        sugestoes = []
    return Resultado(texto, [bloco], sugestoes, {"lojas": para_ia, "proxima_pagina": proxima})


# ====================================================================== anotações e colmeias

async def anotacoes(x: Execucao, alvo: str, id_bee: Any, pagina: Any = 1) -> Resultado:
    """As anotações que a equipe da Bee deixou no cadastro de um entregador ou de uma loja."""
    if alvo not in ("entregador", "loja"):
        raise PedidoInvalido("As anotações são de um entregador ou de uma loja.")
    id_bee = numero(id_bee, "o número do entregador" if alvo == "entregador" else "o número da loja")
    pagina = _pagina(pagina)
    ferramenta, chave = (("list_deliveryman_notes", "deliveryman_id") if alvo == "entregador"
                         else ("list_merchant_notes", "merchant_id"))
    argumentos: dict[str, Any] = {chave: id_para_mcp(id_bee)}
    if pagina > 1:
        argumentos["page"] = pagina
    de_quem = f"do entregador {id_bee}" if alvo == "entregador" else f"da loja {id_bee}"
    try:
        bruto = await x.chamar(ferramenta, argumentos, alvo_id=id_bee)
    except NaoEncontradoNaBee:
        return Resultado(f"Não encontrei {'o entregador' if alvo == 'entregador' else 'a loja'} nº {id_bee} na Bee.",
                         achou=False, para_ia={"erro": "não encontrado"})
    except BeeRecusou as e:
        return Resultado(f"A Bee não deixou ler as anotações {de_quem}: {e.mensagem[:200]}", achou=False,
                         para_ia={"erro": e.mensagem[:200]})
    itens = normalizacao.lista_da_busca(bruto)
    if not itens:
        return Resultado(f"Não há anotações {de_quem} na Bee" + (" nesta página." if pagina > 1 else "."),
                         achou=False, para_ia={"anotacoes": []})
    proxima = _proxima(bruto)
    hoje = x.hoje
    linhas, para_ia = [], []
    for n in itens:
        corpo = (f.texto(n.get("description")) or "")[:LIMITE_ANOTACAO]
        quando = f.dia_hora(n.get("date") or n.get("created_at"), hoje)
        linhas.append(f.linha([quando, n.get("title"), corpo, n.get("created_by_username")]))
        para_ia.append({"quando": quando, "titulo": n.get("title"), "texto": corpo})
    bloco = f.lista(f"Anotações {de_quem}", ["Quando", "Tipo", "Anotação", "Quem escreveu"], linhas,
                    rodape=_rodape(pagina, proxima))
    onde = " nesta página" if proxima or pagina > 1 else ""
    texto = (f"Há {f.plural(len(itens), 'anotação', 'anotações')} {de_quem}{onde}. A mais recente, de "
             f"{linhas[0]['celulas'][0]}: {linhas[0]['celulas'][2][:160]}")
    sugestoes = [f"anotações {de_quem} página {proxima}"] if proxima else []
    return Resultado(texto, [bloco], sugestoes, {"anotacoes": para_ia, "proxima_pagina": proxima})


async def colmeias(x: Execucao, *, loja_id: Any = None, pagina: Any = 1) -> Resultado:
    """Colmeias (turnos de entregadores reservados para uma loja), da mais nova para a mais antiga."""
    loja_id = numero(loja_id, "o número da loja") if loja_id not in (None, "") else None
    pagina = _pagina(pagina)
    argumentos: dict[str, Any] = {}
    if loja_id:
        argumentos["merchant_id"] = id_para_mcp(loja_id)
    if pagina > 1:
        argumentos["page"] = pagina
    permitidas = await x.franquias()
    try:
        bruto = await x.chamar("list_hives", argumentos, alvo_id=loja_id)
    except (NaoEncontradoNaBee, BeeRecusou) as e:
        return Resultado(f"A Bee não deixou ler as colmeias: {e.mensagem[:200]}", achou=False,
                         para_ia={"erro": e.mensagem[:200]})
    itens = [h for h in normalizacao.lista_da_busca(bruto) if _da_franquia(h, permitidas)]
    de_quem = f" da loja {loja_id}" if loja_id else ""
    if not itens:
        return Resultado(f"Não encontrei colmeias{de_quem} na Bee" + (" nesta página." if pagina > 1 else "."),
                         achou=False, para_ia={"colmeias": []})
    proxima = _proxima(bruto)
    agora, hoje = x.ctx.agora(), x.hoje

    def situacao(h: dict) -> str:
        inicio, fim = f.instante(h.get("start_date")), f.instante(h.get("finish_date"))
        if h.get("closed_at"):
            return "Encerrada"
        if inicio and inicio > agora:
            return "Agendada"
        if fim and fim < agora:
            return "Terminada"
        return "Em andamento" if inicio else "—"

    linhas, para_ia, contagem = [], [], {}
    for h in itens:
        sit = situacao(h)
        contagem[sit] = contagem.get(sit, 0) + 1
        nome_loja = _dic(h.get("merchant")).get("name")
        celulas = [h.get("id")] + ([] if loja_id else [nome_loja]) + [
            f.dia_hora(h.get("start_date"), hoje), f.dia_hora(h.get("finish_date"), hoje), h.get("vacancy_count"),
            f.reais(h.get("deliveryman_hourly_rate")), sit]
        linhas.append(f.linha(celulas))
        para_ia.append({"colmeia": h.get("id"), "loja": nome_loja, "inicio": celulas[-5], "fim": celulas[-4],
                        "vagas": h.get("vacancy_count"), "valor_hora_do_entregador": celulas[-2], "situacao": sit})
    colunas = (["Colmeia"] + ([] if loja_id else ["Loja"])
               + ["Início", "Fim", "Vagas", "Entregador por hora", "Situação"])
    bloco = f.lista(f"Colmeias{de_quem}", colunas, linhas, rodape=_rodape(pagina, proxima))
    resumo = f.juntar([f"{n} {rot.lower()}" for rot, n in sorted(contagem.items(), key=lambda kv: -kv[1])])
    texto = f"Encontrei {f.plural(len(itens), 'colmeia', 'colmeias')}{de_quem}: {resumo}."
    sugestoes = [("colmeias" + de_quem + f" página {proxima}")] if proxima else []
    return Resultado(texto, [bloco], sugestoes, {"colmeias": para_ia, "proxima_pagina": proxima})


# ====================================================================== franquias

async def franquias_atendidas(x: Execucao) -> Resultado:
    """As franquias que o CRM atende: as da chave da Bee, cortadas pelas atendidas da configuração. A lista fica
    guardada por até 10 minutos (`franquias.py`)."""
    x.contar()
    try:
        lista = await franquias.atendidas(x.s, x.ctx, x.cfg, x.autor)
    except BeeIndisponivel as e:
        raise x._falha(e) from None
    if not lista:
        return Resultado("A chave do CRM não atende nenhuma das franquias configuradas. Quem administra confere em "
                         "Configurações › Integrações › Bee Delivery.", achou=False, para_ia={"franquias": []})
    linhas = [f.linha([fr["id"], fr.get("nome") or None, fr.get("cidade")]) for fr in lista]
    bloco = f.lista("Franquias atendidas", ["Nº", "Franquia", "Cidade"], linhas,
                    rodape="Lido na Bee (guardado por até 10 minutos)")
    nomes = f.juntar([fr.get("nome") or f"nº {fr['id']}" for fr in lista])
    texto = f"O CRM atende {f.plural(len(lista), 'franquia', 'franquias')}: {nomes}."
    return Resultado(texto, [bloco], ["pedidos em andamento"],
                     {"franquias": [{"id": fr["id"], "nome": fr.get("nome"), "cidade": fr.get("cidade")}
                                    for fr in lista]})
