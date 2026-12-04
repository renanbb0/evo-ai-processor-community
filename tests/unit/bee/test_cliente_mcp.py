"""O cliente do MCP da Bee contra um servidor de mentira (httpx.MockTransport): nenhuma rede.

Portado de `tests/test_integracao_bee_mcp.py` do CRM operacional, mais o que a Bee real ensinou lá: aperto de mão
uma vez (N leituras = 2 + N pedidos HTTP), 429 com e sem Retry-After, teto de 12 s e de 3 tentativas."""
from __future__ import annotations

import json

import httpx
import pytest

from src.bee import normalizacao
from src.bee.cliente_mcp import ClienteBeeMcp
from src.bee.erros import BeeIndisponivel, BeeRecusou, CredencialRecusada, LimiteDaBee, NaoEncontradoNaBee

pytestmark = pytest.mark.asyncio

TOKEN = "tok-bee-super-secreto-987654"
URL = "https://mcp.bee.example/mcp/franchising"


class ServidorMcp:
    """Um MCP mínimo: initialize, notifications/initialized, tools/call e tools/list."""

    def __init__(self, resposta_ferramenta=None, sse=False, com_sessao=False):
        self.pedidos: list[dict] = []
        self.cabecalhos: list[httpx.Headers] = []
        self.resposta_ferramenta = resposta_ferramenta or {
            "content": [{"type": "text", "text": '{"id": "123", "name": "Edu"}'}]}
        self.sse = sse
        self.com_sessao = com_sessao      # a Bee real NÃO manda Mcp-Session-Id
        self.derrubar_sessao_uma_vez = False
        self.paginas_de_ferramentas = [["get_order", "release_order"], ["get_merchant"]]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        corpo = json.loads(req.content)
        self.pedidos.append(corpo)
        self.cabecalhos.append(req.headers)
        metodo = corpo.get("method")
        if metodo == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": corpo["id"], "result": {"capabilities": {}}},
                                  headers={"Mcp-Session-Id": "sessao-1"} if self.com_sessao else {})
        if metodo == "notifications/initialized":
            return httpx.Response(202)
        if self.derrubar_sessao_uma_vez:
            self.derrubar_sessao_uma_vez = False
            return httpx.Response(404, json={"error": "sessão desconhecida"})
        if metodo == "tools/list":
            pagina = int((corpo.get("params") or {}).get("cursor") or 0)
            resultado = {"tools": [{"name": n} for n in self.paginas_de_ferramentas[pagina]]}
            if pagina + 1 < len(self.paginas_de_ferramentas):
                resultado["nextCursor"] = str(pagina + 1)
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": corpo["id"], "result": resultado})
        msg = {"jsonrpc": "2.0", "id": corpo["id"], "result": self.resposta_ferramenta}
        if self.sse:
            return httpx.Response(200, text=f"event: message\ndata: {json.dumps(msg)}\n\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=msg)


class Esperas(list):
    async def __call__(self, segundos: float) -> None:
        self.append(segundos)


def cliente(servidor, esperas: Esperas | None = None) -> ClienteBeeMcp:
    dormir = esperas if esperas is not None else Esperas()   # lista vazia é falsa: `or` trocaria a do teste
    return ClienteBeeMcp(URL, TOKEN, transporte=httpx.MockTransport(servidor), dormir=dormir)


async def test_aperto_de_mao_uma_vez_n_leituras_custam_2_mais_n_pedidos_e_o_token_so_vai_no_cabecalho():
    srv = ServidorMcp()
    c = cliente(srv)
    for _ in range(5):
        assert await c.chamar("get_deliveryman", {"deliveryman_id": 123}) == {"id": "123", "name": "Edu"}
    assert len(srv.pedidos) == 2 + 5
    assert [p.get("method") for p in srv.pedidos[:3]] == ["initialize", "notifications/initialized", "tools/call"]
    assert srv.pedidos[2]["params"] == {"name": "get_deliveryman", "arguments": {"deliveryman_id": 123}}
    assert all(h["authorization"] == f"Bearer {TOKEN}" for h in srv.cabecalhos)
    assert all(TOKEN not in json.dumps(p) for p in srv.pedidos)   # o token não viaja no corpo


async def test_aceita_event_stream_e_conteudo_estruturado_e_texto_que_nao_e_json():
    assert await cliente(ServidorMcp(sse=True)).chamar("get_order", {"order_id": 1}) == {"id": "123", "name": "Edu"}
    c = cliente(ServidorMcp({"structuredContent": {"code": "731904", "status": "25"}, "content": []}))
    assert await c.chamar("get_order", {"order_id": 1}) == {"code": "731904", "status": "25"}
    c = cliente(ServidorMcp({"content": [{"type": "text", "text": "ok, feito"}]}))
    assert await c.chamar("release_order", {"order_id": 1}) == {"texto": "ok, feito"}


async def test_erro_da_ferramenta_distingue_nao_encontrado_de_recusa():
    c = cliente(ServidorMcp({"isError": True, "content": [{"type": "text", "text": "Order not found"}]}))
    with pytest.raises(NaoEncontradoNaBee):
        await c.chamar("get_order", {"order_id": 1})
    c = cliente(ServidorMcp({"isError": True, "content": [{"type": "text", "text": "Status transition not allowed"}]}))
    with pytest.raises(BeeRecusou, match="not allowed"):
        await c.chamar("release_order", {"order_id": 1})


async def test_401_e_credencial_recusada_e_403_e_5xx_sao_indisponivel_sem_vazar_o_token():
    c = cliente(lambda req: httpx.Response(401, text=f"seu token {TOKEN} venceu"))
    with pytest.raises(CredencialRecusada) as e:
        await c.chamar("get_order", {"order_id": 1})
    assert TOKEN not in str(e.value)
    for status in (403, 500, 503):
        c = cliente(lambda req, st=status: httpx.Response(st, text=f"erro; seu token {TOKEN} é inválido"))
        with pytest.raises(BeeIndisponivel) as e:
            await c.chamar("get_order", {"order_id": 1})
        assert TOKEN not in str(e.value) and not isinstance(e.value, CredencialRecusada)


async def test_desvio_3xx_e_indisponivel():
    c = cliente(lambda req: httpx.Response(302, headers={"location": "https://filtro.example/bloqueado"}))
    with pytest.raises(BeeIndisponivel, match="desviou"):
        await c.chamar("get_order", {"order_id": 1})


async def test_429_com_retry_after_espera_o_pedido_e_tenta_de_novo():
    srv = ServidorMcp({"content": [{"type": "text", "text": '{"id": 1}'}]})
    recusas = [httpx.Response(429, headers={"Retry-After": "2", "X-RateLimit-Limit": "30"}, text="Too Many")]

    def uma_recusa(req):
        if b"tools/call" in req.content and recusas:
            return recusas.pop(0)
        return srv(req)

    esperas = Esperas()
    assert await cliente(uma_recusa, esperas).chamar("get_order", {"order_id": 1}) == {"id": 1}
    assert esperas == [2.0]


async def test_429_sem_retry_after_espera_3_s_e_desiste_na_terceira():
    srv = ServidorMcp()

    def sempre(req):
        if b"tools/call" in req.content:
            return httpx.Response(429, headers={"X-RateLimit-Limit": "30"})
        return srv(req)

    esperas = Esperas()
    with pytest.raises(LimiteDaBee, match="o limite é 30 por minuto") as e:
        await cliente(sempre, esperas).chamar("get_order", {"order_id": 1})
    assert esperas == [3.0, 3.0]           # 3 tentativas: espera entre elas, não depois da última
    assert e.value.espera == 3.0


async def test_429_pedindo_mais_de_12_s_nao_espera():
    srv = ServidorMcp()

    def longo(req):
        if b"tools/call" in req.content:
            return httpx.Response(429, headers={"Retry-After": "40"})
        return srv(req)

    esperas = Esperas()
    with pytest.raises(LimiteDaBee, match="40 s"):
        await cliente(longo, esperas).chamar("get_order", {"order_id": 1})
    assert esperas == []


async def test_queda_antes_de_enviar_nao_e_incerta_e_tempo_esgotado_na_escrita_e_e_nao_repete():
    def sem_rede(req):
        raise httpx.ConnectError(f"sem rede para {TOKEN}")

    with pytest.raises(BeeIndisponivel) as e:
        await cliente(sem_rede).chamar("release_order", {"order_id": 1})
    assert e.value.incerto is False and TOKEN not in str(e.value)

    srv = ServidorMcp()
    escritas = []

    def lento(req):
        corpo = json.loads(req.content)
        if corpo.get("method") == "tools/call":
            escritas.append(corpo)
            raise httpx.ReadTimeout("demorou")
        return srv(req)

    c = cliente(lento)
    with pytest.raises(BeeIndisponivel) as e:
        await c.chamar("release_order", {"order_id": 1})
    assert e.value.incerto is True            # pode ter chegado: nunca repetir sozinho
    assert len(escritas) == 1
    with pytest.raises(BeeIndisponivel) as e:
        await c.chamar("get_order", {"order_id": 1})
    assert e.value.incerto is False           # leitura repetida não faz mal


async def test_sessao_que_expirou_no_servidor_e_reaberta_uma_vez():
    srv = ServidorMcp(com_sessao=True)
    c = cliente(srv)
    await c.chamar("get_order", {"order_id": 1})
    srv.derrubar_sessao_uma_vez = True
    assert await c.chamar("get_order", {"order_id": 1}) == {"id": "123", "name": "Edu"}
    assert [p.get("method") for p in srv.pedidos].count("initialize") == 2
    assert srv.cabecalhos[2]["mcp-session-id"] == "sessao-1"


async def test_resposta_ilegivel_vira_indisponivel():
    c = cliente(lambda req: httpx.Response(200, text="<html>não é json</html>"))
    with pytest.raises(BeeIndisponivel, match="não consegui ler"):
        await c.chamar("get_order", {"order_id": 1})


async def test_lista_de_ferramentas_segue_o_cursor():
    srv = ServidorMcp()
    assert await cliente(srv).listar_ferramentas() == ["get_merchant", "get_order", "release_order"]
    assert [p.get("method") for p in srv.pedidos] == ["initialize", "notifications/initialized", "tools/list",
                                                      "tools/list"]


# ---------------------------------------------------------------- normalização (formatos do MCP real)

async def test_normalizacao_aceita_grafia_em_ingles_e_em_portugues_e_campo_ausente_vira_nulo():
    ingles = normalizacao.entregador({"id": 9, "name": "Zé", "status": "blocked", "franchise": {"id": 3, "name": "F"},
                                      "vehicle": "Bike"}, "9")
    assert ingles.dados["situacao"] == "bloqueado" and ingles.dados["status_bee"] == "blocked"
    assert ingles.dados["veiculo"] == {"tipo": "Bike", "situacao": None} and ingles.franquia_id == "3"
    vazio = normalizacao.entregador({}, "9")
    assert vazio.dados["nome"] == "" and vazio.dados["situacao"] is None
    with pytest.raises(ValueError):
        normalizacao.pedido({"code": "1", "status": "99"}, "1")
    assert normalizacao.franquias({"franchise_ids": [7, 220]}) == [{"id": "7", "nome": "", "cidade": None},
                                                                   {"id": "220", "nome": "", "cidade": None}]
    assert normalizacao.franquias({"data": [{"id": 7, "name": "FORTALEZA/CE", "city": "Fortaleza"}]}) == [
        {"id": "7", "nome": "FORTALEZA/CE", "cidade": "Fortaleza"}]
    assert normalizacao.franquias("lixo") == []
    p = normalizacao.pedido({"order": {"id": 55, "status": "25", "franchise": {"id": 7, "name": "F"},
                                       "merchant": {"id": 9, "name": "Loja X"}, "deliveryman": {"id": 3, "name": "Edu"},
                                       "dates": {"arrival_at_origin": "2026-11-14 10:00:00"}}, "events": []}, "55")
    assert (p.id_bee, p.status_pedido, p.franquia_id, p.entregador_id) == ("55", "25", "7", "3")
    lj = normalizacao.loja({"merchant": {"id": 451, "trade_name": "Padaria", "status": "1",
                                         "franchise": {"id": 7, "name": "F"}}}, "451")
    assert lj.nome == "Padaria" and lj.situacao == "ativo"
