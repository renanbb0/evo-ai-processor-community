"""Transforma o que a Bee devolve num formato estável (entregador, loja, pedido), que o agente usa para montar a
resposta. Portado do CRM operacional (`integracao_bee/normalizacao.py`).

TUDO AQUI É A CONFERIR COM A BEE REAL: os nomes dos campos do MCP (`name`, `status`, `vehicle`…) são
suposições, aceitas em duas grafias (inglês e português) para dar folga. Campo que não aparecer vira null,
nunca erro. O mapa de status do cadastro para ativo/inativo/bloqueado também é suposição (item 8 do contrato:
"o mapa fica com o back"); código desconhecido vira `situacao: null` e o código bruto vai em `status_bee`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.bee.ferramentas import CAMPOS_CADASTRO, ROTULO_STATUS_PEDIDO

# outros nomes que o MCP real usa para os campos do cadastro (lidos em get_deliveryman)
ALIAS_CADASTRO = {"birth_date": ("birthdate",), "zip_code": ("zipcode",)}

MAPA_SITUACAO = {
    "active": "ativo", "ativo": "ativo", "ativa": "ativo", "1": "ativo", "approved": "ativo", "aprovado": "ativo",
    "inactive": "inativo", "inativo": "inativo", "inativa": "inativo", "0": "inativo",
    "blocked": "bloqueado", "bloqueado": "bloqueado", "bloqueada": "bloqueado", "banned": "bloqueado",
    "suspended": "bloqueado",
}


@dataclass
class Leitura:
    """O que uma consulta bem-sucedida trouxe, já em formato do contrato, mais o que o CRM usa por dentro."""
    alvo: str
    id_bee: str
    nome: str | None
    dados: dict[str, Any]            # vai em ConsultaBee.entregador / .loja / .pedido (sem acoes_disponiveis)
    franquia_id: str | None = None
    franquia_nome: str | None = None
    situacao: str | None = None
    status_pedido: str | None = None
    entregador_id: str | None = None  # do pedido
    cadastro: dict[str, Any] = field(default_factory=dict)  # só entregador; não vai para a resposta
    # O que a Bee devolveu, sem tratar. Só para uso na hora (o Agente do CRM monta a resposta com mais detalhe);
    # nunca é guardado nem devolvido por rota.
    bruto: Any = None


def _pegar(d: Any, *chaves: str) -> Any:
    if not isinstance(d, dict):
        return None
    for k in chaves:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def _texto(v: Any) -> str | None:
    return None if v is None else str(v)


def _situacao(bruto: Any) -> str | None:
    return None if bruto is None else MAPA_SITUACAO.get(str(bruto).strip().lower())


def _franquia(d: Any) -> tuple[str | None, str | None]:
    f = _pegar(d, "franchise", "franquia")
    if isinstance(f, dict):
        return _texto(_pegar(f, "id")), _texto(_pegar(f, "name", "nome"))
    return _texto(_pegar(d, "franchise_id", "franquia_id")), (_texto(f) if f is not None else None)


def _ref(d: Any) -> dict | None:
    if not isinstance(d, dict):
        return None
    id_ = _pegar(d, "id", "id_bee")
    return None if id_ is None else {"id_bee": str(id_), "nome": _texto(_pegar(d, "name", "nome")) or ""}


def _desembrulhar(bruto: Any, *chaves: str) -> dict:
    """O MCP real devolve a leitura embrulhada: {"order": {...}, "events": [...]}, {"deliveryman": {...}}…"""
    if not isinstance(bruto, dict):
        return {}
    for k in chaves:
        if isinstance(bruto.get(k), dict):
            return bruto[k]
    return bruto


desembrulhar = _desembrulhar   # para quem lê o detalhe da Bee fora deste arquivo (o Agente do CRM)


def entregador(bruto: Any, id_pedido: str) -> Leitura:
    b = _desembrulhar(bruto, "deliveryman", "entregador")
    # endereço vem aninhado em "address" (visto no MCP real): achata para os campos do cadastro
    endereco = b.get("address") if isinstance(b.get("address"), dict) else {}
    b = {**{k: v for k, v in endereco.items()}, **b}
    if b.get("vehicle") is None and isinstance(b.get("vehicles"), list):
        atual = next((v for v in b["vehicles"] if isinstance(v, dict) and v.get("is_current")), None)
        if atual:
            b["vehicle"] = atual
    id_bee = _texto(_pegar(b, "id", "id_bee")) or id_pedido
    fid, fnome = _franquia(b)
    status_bee = _texto(_pegar(b, "status", "situacao"))
    veic = _pegar(b, "vehicle", "veiculo")
    veiculo = None
    if isinstance(veic, dict):
        veiculo = {"tipo": _texto(_pegar(veic, "type", "tipo")) or "",
                   "situacao": _texto(_pegar(veic, "status", "situacao"))}
    elif veic is not None:
        veiculo = {"tipo": str(veic), "situacao": None}
    atual = _pegar(b, "current_order", "pedido_atual")
    pedido_atual = None
    if isinstance(atual, dict) and _pegar(atual, "code", "codigo") is not None:
        pedido_atual = {"codigo": str(_pegar(atual, "code", "codigo")),
                        "loja_nome": _texto(_pegar(atual, "merchant_name", "loja_nome"))}
    nome = _texto(_pegar(b, "name", "nome")) or ""
    dados = {
        "id_bee": id_bee, "nome": nome, "situacao": _situacao(status_bee), "status_bee": status_bee,
        "veiculo": veiculo, "compartimento": _texto(_pegar(b, "compartment", "compartimento")),
        "franquia": fnome, "pedido_atual": pedido_atual,
    }
    cadastro = {k: _texto(_pegar(b, en, *ALIAS_CADASTRO.get(en, ()), k)) for k, en in CAMPOS_CADASTRO.items()}
    return Leitura("entregador", id_bee, nome or None, dados, fid, fnome, dados["situacao"],
                   cadastro={k: v for k, v in cadastro.items() if v is not None})


def loja(bruto: Any, id_pedido: str) -> Leitura:
    b = _desembrulhar(bruto, "merchant", "loja")
    id_bee = _texto(_pegar(b, "id", "id_bee")) or id_pedido
    fid, fnome = _franquia(b)
    abertas = _pegar(b, "open_deliveries", "entregas_abertas")
    try:
        abertas = None if abertas is None else int(abertas)
    except (TypeError, ValueError):
        abertas = None
    nome = _texto(_pegar(b, "name", "trade_name", "company_name", "nome")) or ""
    dados = {"id_bee": id_bee, "nome": nome, "situacao": _situacao(_pegar(b, "status", "situacao")),
             "entregas_abertas": abertas}
    return Leitura("loja", id_bee, nome or None, dados, fid, fnome, dados["situacao"])


def pedido(bruto: Any, id_pedido: str) -> Leitura:
    b = _desembrulhar(bruto, "order", "pedido")
    datas = b.get("dates") if isinstance(b.get("dates"), dict) else {}
    codigo = _texto(_pegar(b, "code", "codigo", "id")) or id_pedido
    status = _texto(_pegar(b, "status"))
    if status is not None and status not in ROTULO_STATUS_PEDIDO:
        # status fora de 05..60: o contrato não admite; melhor falhar de forma clara do que mentir
        raise ValueError(f"status de pedido desconhecido: {status!r}")
    fid, fnome = _franquia(b)
    loja_ref = _ref(_pegar(b, "merchant", "loja"))
    ent_ref = _ref(_pegar(b, "deliveryman", "entregador"))
    dados = {
        "codigo": codigo, "status": status, "loja": loja_ref, "entregador": ent_ref,
        "chegada_na_origem_em": _texto(_pegar(b, "arrived_at_origin_at", "chegada_na_origem_em")
                                       or _pegar(datas, "arrival_at_origin")),
        "url_bee": _texto(_pegar(b, "url", "url_bee")),
    }
    return Leitura("pedido", codigo, (loja_ref or {}).get("nome"), dados, fid, fnome, None, status,
                   (ent_ref or {}).get("id_bee"))


def documento_do_entregador(bruto: Any) -> str | None:
    """Os dígitos do CPF que o detalhe do entregador traz (`document` no MCP real). Só para uso na hora."""
    b = _desembrulhar(bruto, "deliveryman", "entregador")
    doc = "".join(ch for ch in str(_pegar(b, "document", "cpf", "documento") or "") if ch.isdigit())
    return doc or None


def lista_da_busca(bruto: Any) -> list[dict]:
    """A lista de uma busca (`search_*`): `{"data": [...]}` no MCP real; aceita outras formas comuns."""
    if isinstance(bruto, list):
        return [x for x in bruto if isinstance(x, dict)]
    if isinstance(bruto, dict):
        for k in ("data", "deliverymen", "entregadores", "items", "results", "resultados"):
            if isinstance(bruto.get(k), list):
                return [x for x in bruto[k] if isinstance(x, dict)]
    return []


def veiculo_da_busca(bruto: Any, id_bee: str) -> dict | None:
    """O veículo atual do entregador `id_bee` numa resposta de `search_deliverymen`, no formato do contrato."""
    for e in lista_da_busca(bruto):
        if str(e.get("id")) != str(id_bee):
            continue
        veiculos = [v for v in e.get("vehicles") or [] if isinstance(v, dict)]
        atual = next((v for v in veiculos if v.get("is_current")), veiculos[0] if len(veiculos) == 1 else None)
        if atual is None:
            return None
        return {"tipo": _texto(_pegar(atual, "type", "tipo")) or "",
                "situacao": _texto(_pegar(atual, "status", "situacao"))}
    return None


def normalizar(alvo: str, bruto: Any, id_pedido: str) -> Leitura:
    return {"entregador": entregador, "loja": loja, "pedido": pedido}[alvo](bruto, id_pedido)


def franquias(bruto: Any) -> list[dict[str, str]]:
    """list_active_franchises / list_available_franchises -> [{id, nome, cidade}]. Aceita lista pura,
    {"franchises": [...]}, {"data": [...]} ou só ids ({"franchise_ids": [7, 220]}, o formato do MCP real para as
    ativas: aí o nome fica vazio e vem de `list_available_franchises`)."""
    itens = bruto
    if isinstance(bruto, dict):
        itens = _pegar(bruto, "franchises", "franquias", "data", "items", "itens", "franchise_ids") or []
    saida = []
    for f in itens if isinstance(itens, list) else []:
        if isinstance(f, dict) and _pegar(f, "id") is not None:
            cidade = _pegar(f, "city", "cidade")
            if isinstance(cidade, dict):
                cidade = _pegar(cidade, "name", "nome")
            saida.append({"id": str(f["id"]), "nome": _texto(_pegar(f, "name", "nome", "trade_name")) or "",
                          "cidade": _texto(cidade)})
        elif isinstance(f, (int, str)) and not isinstance(f, bool) and str(f).strip():
            saida.append({"id": str(f).strip(), "nome": "", "cidade": None})
    return saida
