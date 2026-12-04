"""Renovação da chave: refresh de uso único, trava, 401 com uma repetição, renovação antecipada."""
from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select

from src.bee import chamadas, config
from src.bee.erros import BeeIndisponivel, CredencialRecusada
from src.bee.modelos import ChamadaBee, ConfiguracaoBee
from src.bee.renovacao import MSG_RECUSADA

from .conftest import CHAVE, REFRESH, configurar

pytestmark = pytest.mark.asyncio
AUTOR = {"id": "33333333-3333-3333-3333-333333333333", "nome": "Ana"}
NOVA = "chave-bee-renovada-0002-ghijkl"
NOVO_REFRESH = "refresh-bee-renovado-0002-mnopqr"


class ServidorDeRenovacao:
    def __init__(self, status=200, corpo=None):
        self.pedidos: list[dict] = []
        self.urls: list[str] = []
        self.status = status
        self.corpo = corpo if corpo is not None else {
            "data": {"access_token": NOVA, "refresh_token": NOVO_REFRESH,
                     "access_token_expires_at": "2026-12-10T13:00:00Z"}}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.urls.append(str(req.url))
        self.pedidos.append(json.loads(req.content))
        return httpx.Response(self.status, json=self.corpo)


def linha(fabrica) -> ConfiguracaoBee:
    with fabrica() as s:
        return s.get(ConfiguracaoBee, 1)


async def ler(fabrica, ctx):
    with fabrica() as s:
        cfg = config.carregar(s)
        return await chamadas.chamar(s, ctx, cfg, ferramenta="get_order", argumentos={"order_id": 1}, autor=AUTOR)


async def test_401_renova_com_o_refresh_grava_o_par_cifrado_e_repete_uma_vez(fabrica, ctx, configurada, bee,
                                                                             clientes):
    bee.com_pedido("1")
    srv = ServidorDeRenovacao()
    ctx.transporte_renovacao = httpx.MockTransport(srv)
    clientes.recusadas.add(CHAVE)
    assert (await ler(fabrica, ctx))["code"] == "1"
    assert srv.urls == ["https://mcp.bee.example/api/auth/api-token/refresh"]
    assert srv.pedidos == [{"refresh_token": REFRESH}]
    assert clientes.tokens_usados == [CHAVE, NOVA]
    gravada = linha(fabrica)
    assert NOVA not in (gravada.chave_cifrada or "") and NOVO_REFRESH not in (gravada.refresh_cifrado or "")
    assert config.decifrar(gravada.chave_cifrada) == NOVA and config.decifrar(gravada.refresh_cifrado) == NOVO_REFRESH
    assert gravada.chave_dica == "…" + NOVA[-4:] and gravada.chave_expira_em.isoformat().startswith("2026-12-10T13:00")
    with fabrica() as s:
        [c] = s.execute(select(ChamadaBee)).scalars().all()
    assert c.resultado == "ok"


async def test_401_sem_refresh_nao_renova(fabrica, ctx, bee, clientes):
    configurar(fabrica, refresh="")
    srv = ServidorDeRenovacao()
    ctx.transporte_renovacao = httpx.MockTransport(srv)
    clientes.recusadas.add(CHAVE)
    with pytest.raises(CredencialRecusada):
        await ler(fabrica, ctx)
    assert srv.pedidos == []


async def test_refresh_recusado_pela_bee_explica_e_nao_repete(fabrica, ctx, configurada, bee, clientes):
    srv = ServidorDeRenovacao(status=400, corpo={"message": f"refresh {REFRESH} inválido"})
    ctx.transporte_renovacao = httpx.MockTransport(srv)
    clientes.recusadas.add(CHAVE)
    with pytest.raises(BeeIndisponivel) as e:
        await ler(fabrica, ctx)
    assert str(e.value) == MSG_RECUSADA and len(srv.pedidos) == 1
    assert clientes.tokens_usados == [CHAVE]
    with fabrica() as s:
        [c] = s.execute(select(ChamadaBee)).scalars().all()
    assert c.resultado == "falha" and REFRESH not in c.erro


async def test_outro_processo_ja_renovou_usa_a_chave_nova_sem_gastar_o_refresh(fabrica, ctx, configurada, bee,
                                                                               clientes):
    bee.com_pedido("1")
    srv = ServidorDeRenovacao()
    ctx.transporte_renovacao = httpx.MockTransport(srv)
    with fabrica() as s:
        cfg = config.carregar(s)          # este pedido leu a chave antiga...
    configurar(fabrica, chave=NOVA, refresh=NOVO_REFRESH)   # ...e outro processo renovou no meio
    clientes.recusadas.add(CHAVE)
    with fabrica() as s:
        r = await chamadas.chamar(s, ctx, cfg, ferramenta="get_order", argumentos={"order_id": 1}, autor=AUTOR)
    assert r["code"] == "1" and srv.pedidos == [] and clientes.tokens_usados == [CHAVE, NOVA]


async def test_renova_antes_de_vencer_e_se_falhar_segue_com_a_atual_e_espera_30_min(fabrica, ctx, bee, relogio,
                                                                                    clientes):
    bee.com_pedido("1")
    configurar(fabrica, chave_expira_em=relogio() + timedelta(hours=20))
    srv = ServidorDeRenovacao(status=503, corpo={})
    ctx.transporte_renovacao = httpx.MockTransport(srv)
    assert (await ler(fabrica, ctx))["code"] == "1"      # a renovação falhou, mas a chave atual ainda vale
    assert len(srv.pedidos) == 1 and clientes.tokens_usados == [CHAVE]
    await ler(fabrica, ctx)
    assert len(srv.pedidos) == 1                           # não insiste antes de 30 min
    relogio.andar(minutes=31)
    srv.status, srv.corpo = 200, ServidorDeRenovacao().corpo
    await ler(fabrica, ctx)
    assert len(srv.pedidos) == 2 and clientes.tokens_usados[-1] == NOVA
    assert config.decifrar(linha(fabrica).chave_cifrada) == NOVA


async def test_chave_longe_de_vencer_nao_renova(fabrica, ctx, bee, relogio):
    bee.com_pedido("1")
    configurar(fabrica, chave_expira_em=relogio() + timedelta(days=3))
    srv = ServidorDeRenovacao()
    ctx.transporte_renovacao = httpx.MockTransport(srv)
    await ler(fabrica, ctx)
    assert srv.pedidos == []
