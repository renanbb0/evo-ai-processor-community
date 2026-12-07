"""Bee de mentira para os testes (portada do CRM operacional): guarda entregadores, lojas e pedidos na memória,
aplica as escritas e registra cada chamada. Nunca fala com a rede. Mesma interface assíncrona do `ClienteBeeMcp`
(`chamar`, `listar_ferramentas`, `fechar`). Os formatos imitam os do MCP real conferidos no operacional."""
from __future__ import annotations

from typing import Any

from src.bee.erros import BeeIndisponivel, BeeRecusou, ErroBee, NaoEncontradoNaBee
from src.bee.ferramentas import FERRAMENTAS_ESCRITA, FERRAMENTAS_LEITURA

FRANQUIA_A = {"id": 12, "name": "Bee Fortaleza", "city": "Fortaleza"}
FRANQUIA_B = {"id": 47, "name": "Bee Maracanaú", "city": "Maracanaú"}


class ClienteBeeSimulado:
    def __init__(self):
        self.entregadores: dict[str, dict] = {}
        self.lojas: dict[str, dict] = {}
        self.pedidos: dict[str, dict] = {}
        self.franquias: list[dict] = [dict(FRANQUIA_A)]   # as que o "token" atende
        self.notas: list[tuple[str, str, str]] = []        # (tipo, id, texto)
        self.anotacoes: list[dict] = []                    # as que já existem no cadastro (list_*_notes)
        self.colmeias: list[dict] = []                     # list_hives
        self.por_pagina = 10                               # como o MCP real
        self.bloqueios: set[tuple[str, str]] = set()
        self.chamadas: list[tuple[str, dict]] = []
        self.falhas: list[ErroBee] = []                    # consumidas uma por chamada
        self.falha_sempre: ErroBee | None = None
        self.antes_de_responder = None                     # função opcional chamada a cada chamada
        self.ferramentas = sorted(FERRAMENTAS_LEITURA | FERRAMENTAS_ESCRITA)  # o que `tools/list` devolve
        self.fechado = False

    # ------------------------------------------------------------ montagem de dados
    def com_entregador(self, id_: str, nome="Eduardo Nunes", status="active", franquia=FRANQUIA_A, **extra) -> dict:
        d = {"id": id_, "name": nome, "status": status, "vehicle": {"type": "Moto", "status": "aprovada"},
             "compartment": "Baú", "franchise": dict(franquia), "email": "edu@example.com", "phone": "8532220000",
             "cellphone": "85987654321", "city": "Fortaleza", **extra}
        self.entregadores[id_] = d
        return d

    def com_loja(self, id_: str, nome="Farmácia Vida", status="active", abertas=3, franquia=FRANQUIA_A,
                 **extra) -> dict:
        d = {"id": id_, "name": nome, "status": status, "open_deliveries": abertas, "franchise": dict(franquia),
             **extra}
        self.lojas[id_] = d
        return d

    def com_pedido(self, codigo: str, status="25", loja=("55", "Farmácia Vida"), entregador=("123", "Eduardo Nunes"),
                   franquia=FRANQUIA_A, **extra) -> dict:
        d = {"code": codigo, "status": status, "merchant": {"id": loja[0], "name": loja[1]} if loja else None,
             "deliveryman": {"id": entregador[0], "name": entregador[1]} if entregador else None,
             "arrived_at_origin_at": "2026-11-10T14:20:00-03:00", "url": f"https://painel.bee.example/pedidos/{codigo}",
             "franchise": dict(franquia), **extra}
        self.pedidos[codigo] = d
        return d

    def com_anotacao(self, alvo: str, id_: str, texto: str, quando="2026-11-09T18:05:00.000000Z", titulo="Anotação",
                     por="carla.souza") -> dict:
        """Uma anotação que JÁ existe no cadastro (o que `list_*_notes` devolve). `alvo`: entregador ou loja."""
        d = {"alvo": alvo, "dono": id_, "id": len(self.anotacoes) + 1, "type": "5", "title": titulo,
             "description": texto, "date": quando, "created_by_username": por, "status": "2"}
        self.anotacoes.append(d)
        return d

    def com_colmeia(self, id_: int, loja=("55", "Farmácia Vida"), inicio="2026-11-10T21:00:00.000000Z",
                    fim="2026-11-11T01:00:00.000000Z", vagas=3, encerrada_em=None, franquia=FRANQUIA_A) -> dict:
        d = {"id": id_, "closed_at": encerrada_em, "vacancy_count": vagas, "start_date": inicio, "finish_date": fim,
             "merchant_hourly_rate": 3000, "deliveryman_hourly_rate": 2400, "rate_per_vacancy": 100, "vehicle": "MB",
             "notes": "", "status": "01", "origin": "franchise", "franchise": dict(franquia),
             "merchant": {"id": loja[0], "name": loja[1], "phone": "8532220000"}}
        self.colmeias.append(d)
        return d

    # ------------------------------------------------------------ interface
    async def fechar(self) -> None:
        self.fechado = True

    async def listar_ferramentas(self) -> list[str]:
        self.chamadas.append(("tools/list", {}))
        if self.falha_sempre:
            raise self.falha_sempre
        if self.falhas:
            raise self.falhas.pop(0)
        return list(self.ferramentas)

    async def chamar(self, ferramenta: str, argumentos: dict[str, Any]) -> Any:
        self.chamadas.append((ferramenta, dict(argumentos)))
        if self.antes_de_responder:
            self.antes_de_responder(ferramenta, argumentos)
        if self.falha_sempre:
            raise self.falha_sempre
        if self.falhas:
            raise self.falhas.pop(0)
        # o MCP real tipa os ids como inteiros; aqui os dados ficam com chave em texto
        args = {k: (str(v) if k.endswith("_id") and isinstance(v, int) else v) for k, v in argumentos.items()}
        return getattr(self, "_" + ferramenta)(**args)

    @property
    def escritas(self) -> list[tuple[str, dict]]:
        return [c for c in self.chamadas if c[0] in FERRAMENTAS_ESCRITA]

    # ------------------------------------------------------------ leituras
    def _list_active_franchises(self):
        # como o MCP real: só os ids; os nomes vêm de list_available_franchises
        return {"franchise_ids": [f["id"] for f in self.franquias]}

    def _list_available_franchises(self, page=1):
        todas = {f["id"]: dict(f) for f in (FRANQUIA_A, FRANQUIA_B, *self.franquias)}
        return {"data": list(todas.values()), "meta": {"current_page": 1}}

    def _find_orders_by_external_id(self, external_id):
        achados = [{"id": int(c) if str(c).isdigit() else c, "status": p["status"], "merchant": p.get("merchant"),
                    "franchise": p.get("franchise")}
                   for c, p in self.pedidos.items() if str(p.get("external_id")) == str(external_id)]
        return {"data": achados}

    def _get_deliveryman(self, deliveryman_id):
        if deliveryman_id not in self.entregadores:
            raise NaoEncontradoNaBee("Entregador não encontrado.")
        # como a Bee real: o detalhe não traz a lista de veículos (só a busca traz)
        return {k: v for k, v in self.entregadores[deliveryman_id].items() if k != "vehicles"}

    def _search_deliverymen(self, cpf=None, name=None, page=1, status=None):
        """Formato do MCP real: {"data": [...]}, CPF em `document`, veículos em `vehicles` (o detalhe não os traz)."""
        def doc(e):
            return e.get("document") or e.get("cpf") or ""

        def veiculos(e):
            if "vehicles" in e:
                return e["vehicles"]
            v = e.get("vehicle")
            return [{"type": v["type"], "status": v["status"], "is_current": True}] if isinstance(v, dict) else []

        achados = [{"id": e["id"], "name": e["name"], "document": doc(e), "vehicles": veiculos(e)}
                   for e in self.entregadores.values()
                   if (cpf is None or cpf in doc(e)) and (name is None or name.lower() in e["name"].lower())]
        return {"data": achados, "meta": {"current_page": 1}}

    def _get_merchant(self, merchant_id):
        if merchant_id not in self.lojas:
            raise NaoEncontradoNaBee("Loja não encontrada.")
        return dict(self.lojas[merchant_id])

    def _get_order(self, order_id, include_events=False):
        if order_id not in self.pedidos:
            raise NaoEncontradoNaBee("Pedido não encontrado.")
        return dict(self.pedidos[order_id])

    # ---- listas no formato do MCP real (30/11/2026): {"data": [...], "meta": {"next_page"}}, 10 por página
    def _paginar(self, itens: list, page) -> dict:
        pagina = max(1, int(page or 1))
        ini = (pagina - 1) * self.por_pagina
        corte = itens[ini:ini + self.por_pagina]
        return {"data": corte, "meta": {
            "current_page": pagina, "per_page": self.por_pagina, "from": ini + 1 if corte else None,
            "to": ini + len(corte) if corte else None,
            "next_page": pagina + 1 if ini + self.por_pagina < len(itens) else None}}

    def _search_orders(self, deliveryman_id=None, merchant_id=None, created_from=None, created_to=None, status=None,
                       page=1):
        """Do mais novo para o mais antigo. `created_at` (UTC, com Z) e os valores em centavos vêm do `com_pedido`
        (`created_at=`, `price=`, `price_deliveryman=`); sem eles, valem os padrões abaixo."""
        achados = []
        for codigo, p in self.pedidos.items():
            criado = p.get("created_at", "2026-11-10T15:00:00.000000Z")
            ent, loja = p.get("deliveryman") or {}, p.get("merchant") or {}
            if deliveryman_id is not None and str(ent.get("id")) != str(deliveryman_id):
                continue
            if merchant_id is not None and str(loja.get("id")) != str(merchant_id):
                continue
            if status and p["status"] not in status:
                continue
            if (created_from and criado[:10] < created_from) or (created_to and criado[:10] > created_to):
                continue
            achados.append({
                "id": int(codigo) if str(codigo).isdigit() else codigo, "status": p["status"],
                "status_label": p.get("status_label", "Em andamento"), "merchant": p.get("merchant"),
                "deliveryman": p.get("deliveryman"), "franchise": p.get("franchise"), "created_at": criado,
                "dates": {"created_at": criado}, "price": p.get("price", 1395),
                "price_deliveryman": p.get("price_deliveryman", 750), "distance": p.get("distance", 1796),
                # o ponto de coleta (endereço da LOJA), como a Bee real devolve em `address_origin`
                **({"address_origin": p["address_origin"]} if p.get("address_origin") else {}),
                # o que o CRM NUNCA pode repassar (o teste confere que não aparece em lugar nenhum)
                "customer_name": "Cliente Final Secreto", "customer_phone": "85911112222",
                "address_destination": "Rua Secreta, 99", "codes": {"finalization": "FIM-XQ7Z", "release": "LIB-XQ7Z"}})
        achados.sort(key=lambda o: o["created_at"], reverse=True)
        return self._paginar(achados, page)

    def _notas_de(self, alvo: str, id_: str, page) -> dict:
        itens = [{k: v for k, v in n.items() if k not in ("alvo", "dono")} | {"deliveryman_id": n["dono"]}
                 for n in self.anotacoes if n["alvo"] == alvo and n["dono"] == id_]
        itens.sort(key=lambda n: n["date"], reverse=True)
        return self._paginar(itens, page)

    def _list_deliveryman_notes(self, deliveryman_id, page=1):
        self._get_deliveryman(deliveryman_id)
        return self._notas_de("entregador", deliveryman_id, page)

    def _list_merchant_notes(self, merchant_id, page=1):
        self._get_merchant(merchant_id)
        return self._notas_de("loja", merchant_id, page)

    def _search_merchants(self, name=None, document=None, page=1, status=None):
        achados = [{**m, "trade_name": m["name"]} for m in self.lojas.values()
                   if (name is None or name.lower() in m["name"].lower())
                   and (document is None or document == m.get("document"))]
        return self._paginar(achados, page)

    def _list_hives(self, merchant_id=None, page=1, status=None):
        achados = [h for h in self.colmeias if merchant_id is None or str(h["merchant"]["id"]) == str(merchant_id)]
        achados.sort(key=lambda h: h["start_date"], reverse=True)
        return self._paginar(achados, page)

    # ------------------------------------------------------------ escritas
    def _pedido(self, order_id) -> dict:
        if order_id not in self.pedidos:
            raise NaoEncontradoNaBee("Pedido não encontrado.")
        return self.pedidos[order_id]

    def _release_order(self, order_id):
        p = self._pedido(order_id)
        if p["status"] != "25":
            raise BeeRecusou("Só dá para liberar pedido que chegou na origem.")
        p["status"] = "28"
        return {"ok": True, "status": "28"}

    def _return_order_to_searching(self, order_id):
        p = self._pedido(order_id)
        p["status"], p["deliveryman"] = "10", None
        return {"ok": True, "status": "10"}

    def _start_order_delivery(self, order_id):
        p = self._pedido(order_id)
        if p["status"] != "28":
            raise BeeRecusou("Só dá para iniciar entrega de pedido liberado.")
        p["status"] = "30"
        return {"ok": True, "status": "30"}

    def _change_order_status(self, order_ids, status):
        if not isinstance(status, int) or not isinstance(order_ids, list):
            raise BeeRecusou("status deve ser número e order_ids uma lista.")
        for o in order_ids:
            self._pedido(str(o))["status"] = f"{status:02d}"
        return {"ok": True, "status": f"{status:02d}"}

    def _cancel_order(self, order_id, cancellation_reason):
        self._pedido(order_id)["status"] = "60"
        return {"ok": True, "status": "60"}

    def _finalize_order(self, order_id, receiver_type, receiver_name):
        if receiver_type not in ("cliente", "porteiro", "vizinho", "outro") or not receiver_name:
            raise BeeRecusou("receiver_type/receiver_name inválidos.")
        self._pedido(order_id)["status"] = "50"
        return {"ok": True, "status": "50"}

    def _add_deliveryman_note(self, deliveryman_id, description, title=None):
        self._get_deliveryman(deliveryman_id)
        self.notas.append(("entregador", deliveryman_id, description))
        return {"ok": True}

    def _add_merchant_note(self, merchant_id, description, title=None):
        if len(description) > 256:
            raise BeeRecusou("description tem no máximo 256 caracteres.")
        self._get_merchant(merchant_id)
        self.notas.append(("loja", merchant_id, description))
        return {"ok": True}

    def _update_deliveryman(self, deliveryman_id, **campos):
        self._get_deliveryman(deliveryman_id)
        self.entregadores[deliveryman_id].update(campos)
        return {"ok": True}

    def _block_deliveryman_for_merchant(self, deliveryman_id, merchant_id, reason):
        self.bloqueios.add((deliveryman_id, merchant_id))
        return {"ok": True}

    def _unblock_deliveryman_from_merchant(self, deliveryman_id, merchant_id):
        self.bloqueios.discard((deliveryman_id, merchant_id))
        return {"ok": True}


def bee_fora_do_ar() -> BeeIndisponivel:
    return BeeIndisponivel("A Bee não respondeu (simulado).")
