"""Rotas de configuração, teste da ligação e registro de chamadas: só administrador, segredo nunca sai."""
from __future__ import annotations

import logging

import pytest

from src.bee import config
from src.bee.modelos import ConfiguracaoBee
from src.bee.simulado import FRANQUIA_B, bee_fora_do_ar

from .conftest import CHAVE, REFRESH, cab, configurar, dados, erro, sem_segredo

pytestmark = pytest.mark.asyncio


async def test_so_administrador_le_e_grava(api, configurada):
    for rota, metodo in (("/api/v1/bee/configuracao", "GET"), ("/api/v1/bee/configuracao", "PUT"),
                         ("/api/v1/bee/configuracao/testar", "POST"), ("/api/v1/bee/chamadas", "GET")):
        r = await api.request(metodo, rota, headers=cab("tok-ana"), json={} if metodo == "PUT" else None)
        erro(r, 403, "FORBIDDEN")
        erro(await api.request(metodo, rota, headers=cab("tok-robo")), 403, "FORBIDDEN")
        erro(await api.request(metodo, rota), 401, "UNAUTHORIZED")
    assert (await api.get("/api/v1/bee/configuracao", headers=cab("tok-dona"))).status_code == 200


async def test_get_nunca_devolve_a_chave_nem_o_refresh_e_traz_as_chaves_nulas(api, fabrica, configurada):
    r = await api.get("/api/v1/bee/configuracao", headers=cab("tok-admin"))
    assert r.json()["meta"] is None and sem_segredo(r.text)
    d = dados(r)
    assert d == {
        "url": "https://mcp.bee.example/mcp/franchising",
        "chave": {"gravada": True, "dica": "…" + CHAVE[-4:]}, "refresh": {"gravado": True, "dica": "…" + REFRESH[-4:]},
        "chave_expira_em": None, "renovada_em": None, "timeout_segundos": 15, "disjuntor_falhas": 5,
        "disjuntor_segundos": 60, "leituras_por_comando": 3, "leituras_com_ia": 12, "franquias_atendidas": [],
        "acoes_liberadas": [], "ia_api_key_id": None, "ia_modelo": None, "teste": None}


async def test_sem_nada_gravado(api, ctx):
    d = dados(await api.get("/api/v1/bee/configuracao", headers=cab("tok-admin")))
    assert d["url"] == "" and d["chave"] == {"gravada": False, "dica": None} and d["acoes_liberadas"] == []


async def test_put_grava_cifrado_e_segredo_em_branco_mantem_o_gravado(api, fabrica, ctx, caplog):
    caplog.set_level(logging.DEBUG)
    r = await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"), json={
        "url": "https://mcp.bee.example/mcp/franchising", "chave": CHAVE, "refresh_token": REFRESH,
        "chave_expira_em": "2026-12-09T10:00:00Z", "timeout_segundos": 20, "franquias_atendidas": [31, 12, 12]})
    d = dados(r)
    assert sem_segredo(r.text)
    assert d["chave"]["gravada"] and d["chave_expira_em"].startswith("2026-12-09T10:00") and d["timeout_segundos"] == 20
    assert d["franquias_atendidas"] == [12, 31]
    with fabrica() as s:
        linha = s.get(ConfiguracaoBee, 1)
        assert CHAVE not in linha.chave_cifrada and config.decifrar(linha.chave_cifrada) == CHAVE
        assert config.decifrar(linha.refresh_cifrado) == REFRESH
    assert sem_segredo(caplog.text)

    d = dados(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"),
                            json={"chave": "  ", "refresh_token": "", "leituras_por_comando": 5}))
    assert d["chave"]["dica"] == "…" + CHAVE[-4:] and d["leituras_por_comando"] == 5
    assert d["chave_expira_em"] is not None and d["timeout_segundos"] == 20     # o resto ficou como estava

    nova = "chave-bee-nova-0003-zzzzzz"
    d = dados(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"), json={"chave": nova}))
    assert d["chave"]["dica"] == "…" + nova[-4:] and d["chave_expira_em"] is None   # vencimento era da chave antiga


async def test_limites_e_campos_invalidos_viram_422_com_o_campo(api, ctx):
    r = await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"), json={
        "timeout_segundos": 2, "disjuntor_falhas": 21, "disjuntor_segundos": 601, "leituras_com_ia": 0,
        "url": "http://mcp.bee.example/mcp", "acoes_liberadas": ["apagar_tudo"], "ia_api_key_id": "abc",
        "chave_expira_em": "amanhã"})
    e = erro(r, 422, "VALIDATION_ERROR")
    assert set(e["details"]) == {"timeout_segundos", "disjuntor_falhas", "disjuntor_segundos", "leituras_com_ia",
                                 "url", "acoes_liberadas", "ia_api_key_id", "chave_expira_em"}
    e = erro(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"),
                           json={"ia_modelo": "openai/gpt-4o-mini"}), 422, "VALIDATION_ERROR")
    assert "ia_api_key_id" in e["details"]
    erro(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"), content=b"{nao json"),
         422, "VALIDATION_ERROR")


async def test_acao_so_e_liberada_se_a_chave_tem_a_ferramenta_no_ultimo_teste(api, fabrica, configurada, bee):
    e = erro(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"),
                           json={"acoes_liberadas": ["liberar_pedido"]}), 422, "VALIDATION_ERROR")
    assert "teste a ligação" in e["details"]["acoes_liberadas"]
    bee.ferramentas = ["get_order", "list_active_franchises", "release_order"]
    assert dados(await api.post("/api/v1/bee/configuracao/testar", headers=cab("tok-admin")))["ok"] is True
    d = dados(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"),
                            json={"acoes_liberadas": ["liberar_pedido"]}))
    assert d["acoes_liberadas"] == ["liberar_pedido"]
    e = erro(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"),
                           json={"acoes_liberadas": ["liberar_pedido", "cancelar_pedido"]}), 422, "VALIDATION_ERROR")
    assert "cancelar_pedido" in e["details"]["acoes_liberadas"]
    # trocar a chave apaga o teste (era da chave antiga), mas não desliga o que já estava liberado
    d = dados(await api.put("/api/v1/bee/configuracao", headers=cab("tok-admin"),
                            json={"chave": "chave-bee-nova-0004-yyyyyy"}))
    assert d["teste"] is None and d["acoes_liberadas"] == ["liberar_pedido"]


async def test_testar_le_franquias_e_ferramentas_sem_escrever_na_bee(api, fabrica, configurada, bee):
    bee.franquias.append(dict(FRANQUIA_B))
    r = await api.post("/api/v1/bee/configuracao/testar", headers=cab("tok-admin"))
    d = dados(r)
    assert d["ok"] is True and d["erro"] is None and isinstance(d["duracao_ms"], int)
    assert d["franquias"] == [{"id": 12, "nome": "Bee Fortaleza", "cidade": "Fortaleza"},
                              {"id": 47, "nome": "Bee Maracanaú", "cidade": "Maracanaú"}]
    assert "release_order" in d["ferramentas"] and bee.escritas == []
    guardado = dados(await api.get("/api/v1/bee/configuracao", headers=cab("tok-admin")))["teste"]
    assert guardado == {k: d[k] for k in ("em", "ok", "franquias", "ferramentas", "erro")}


async def test_testar_com_a_bee_fora_guarda_o_erro_e_passa_pelo_disjuntor_aberto(api, fabrica, configurada, bee):
    bee.falha_sempre = bee_fora_do_ar()
    for _ in range(6):
        d = dados(await api.post("/api/v1/bee/configuracao/testar", headers=cab("tok-admin")))
        assert d["ok"] is False and "não respondeu" in d["erro"]
    assert [f for f, _ in bee.chamadas].count("list_active_franchises") == 6   # o teste não para no disjuntor
    r = await api.get("/api/v1/bee/chamadas", headers=cab("tok-admin"))
    corpo = r.json()
    assert corpo["meta"] == {"pagina": 1, "por_pagina": 50, "total": 6, "disjuntor_segundos": 60}
    primeira = corpo["data"][0]
    assert set(primeira) == {"id", "em", "ferramenta", "natureza", "resultado", "duracao_ms", "autor", "alvo_id",
                             "erro"}
    assert primeira["autor"] == {"id": "11111111-1111-1111-1111-111111111111", "nome": "Renata Admin"}
    assert primeira["resultado"] == "falha" and isinstance(primeira["id"], str)


async def test_testar_sem_configuracao(api, ctx, bee):
    d = dados(await api.post("/api/v1/bee/configuracao/testar", headers=cab("tok-admin")))
    assert d["ok"] is False and "Grave o endereço" in d["erro"] and bee.chamadas == []


async def test_paginacao_invalida(api, configurada):
    erro(await api.get("/api/v1/bee/chamadas?por_pagina=500", headers=cab("tok-admin")), 422, "VALIDATION_ERROR")
    erro(await api.get("/api/v1/bee/chamadas?pagina=x", headers=cab("tok-admin")), 422, "VALIDATION_ERROR")


async def test_configurar_direto_no_banco_tambem_vale(fabrica, ctx):
    configurar(fabrica, url="https://outra.bee.example/mcp")
    with fabrica() as s:
        cfg = config.carregar(s)
    assert cfg.configurada and cfg.chave == CHAVE and CHAVE not in repr(cfg)
