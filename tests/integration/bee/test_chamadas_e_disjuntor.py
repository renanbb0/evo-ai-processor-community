"""Registro de chamadas, disjuntor (estado tirado da tabela), lista fechada e franquias da chave."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from src.bee import chamadas, config, franquias
from src.bee.contexto import ContextoBee
from src.bee.erros import BeeIndisponivel, BeeNaoConfigurada, LimiteDaBee, NaoEncontradoNaBee
from src.bee.modelos import ChamadaBee
from src.bee.simulado import FRANQUIA_B, bee_fora_do_ar

from .conftest import CHAVE, REFRESH, configurar

pytestmark = pytest.mark.asyncio
AUTOR = {"id": "33333333-3333-3333-3333-333333333333", "nome": "Ana"}


def registro(fabrica) -> list[ChamadaBee]:
    with fabrica() as s:
        return list(s.execute(select(ChamadaBee).order_by(ChamadaBee.id)).scalars())


async def ler(fabrica, ctx, ferramenta="get_order", argumentos=None, **kw):
    with fabrica() as s:
        cfg = config.carregar(s)
        return await chamadas.chamar(s, ctx, cfg, ferramenta=ferramenta, argumentos=argumentos or {"order_id": 1},
                                     autor=AUTOR, **kw)


async def test_chamada_fica_no_registro_com_autor_e_sem_token(fabrica, ctx, configurada, bee):
    bee.com_pedido("1")
    assert (await ler(fabrica, ctx, alvo_id="1"))["code"] == "1"
    [c] = registro(fabrica)
    assert (c.ferramenta, c.natureza, c.resultado, c.autor, c.alvo_id) == ("get_order", "leitura", "ok", AUTOR, "1")
    with pytest.raises(NaoEncontradoNaBee):
        await ler(fabrica, ctx, argumentos={"order_id": 999})
    assert registro(fabrica)[-1].resultado == "nao_encontrado"


async def test_sem_configuracao_nada_e_chamado_nem_registrado(fabrica, ctx, bee):
    with pytest.raises(BeeNaoConfigurada):
        await ler(fabrica, ctx)
    configurar(fabrica, chave="")
    with pytest.raises(BeeNaoConfigurada):
        await ler(fabrica, ctx)
    assert registro(fabrica) == [] and bee.chamadas == []


async def test_ferramenta_fora_da_lista_nao_sai(fabrica, ctx, configurada, bee):
    for fora in ("set_active_franchises", "list_payables"):
        with pytest.raises(ValueError):
            await ler(fabrica, ctx, ferramenta=fora, argumentos={})
    assert bee.chamadas == [] and registro(fabrica) == []


async def test_erro_da_bee_e_filtrado_antes_de_gravar(fabrica, ctx, configurada, bee):
    bee.falhas.append(BeeIndisponivel(f"caiu com a chave {CHAVE} e o refresh {REFRESH}"))
    with pytest.raises(BeeIndisponivel):
        await ler(fabrica, ctx)
    [c] = registro(fabrica)
    assert c.resultado == "falha" and CHAVE not in c.erro and REFRESH not in c.erro


async def test_disjuntor_abre_com_5_falhas_recusa_sem_chamar_e_reabre_depois_do_tempo(
        fabrica, ctx, configurada, bee, relogio):
    bee.com_pedido("1")
    bee.falha_sempre = bee_fora_do_ar()
    for _ in range(5):
        with pytest.raises(BeeIndisponivel):
            await ler(fabrica, ctx)
    assert len(bee.chamadas) == 5
    with pytest.raises(BeeIndisponivel, match="parar de tentar por mais 60 s"):
        await ler(fabrica, ctx)
    assert len(bee.chamadas) == 5                       # recusou sem chamar a Bee
    assert registro(fabrica)[-1].resultado == "disjuntor_aberto"

    # o estado sai da tabela: outra instância (outro processo, reinício) vê o disjuntor aberto
    outro = ContextoBee(fabrica=fabrica, criar_cliente=ctx.criar_cliente, agora=relogio)
    with pytest.raises(BeeIndisponivel, match="parar de tentar"):
        await ler(fabrica, outro)
    with fabrica() as s:
        assert chamadas.estado(s, config.carregar(s), relogio())["disjuntor_segundos"] == 60

    relogio.andar(seconds=61)
    bee.falha_sempre = None
    assert (await ler(fabrica, ctx))["code"] == "1"   # a chamada de teste passou e fechou o disjuntor
    with fabrica() as s:
        e = chamadas.estado(s, config.carregar(s), relogio())
    assert e["disjuntor_segundos"] == 0 and e["conectada"] is True


async def test_limite_e_nao_encontrado_nao_contam_para_o_disjuntor(fabrica, ctx, configurada, bee):
    bee.com_pedido("1")
    for _ in range(4):
        bee.falhas.append(bee_fora_do_ar())
        with pytest.raises(BeeIndisponivel):
            await ler(fabrica, ctx)
    for _ in range(3):
        bee.falhas.append(LimiteDaBee("A Bee limitou as chamadas do CRM agora. Tente de novo em 3 s.", 3))
        with pytest.raises(LimiteDaBee):
            await ler(fabrica, ctx)
    with fabrica() as s:
        e = chamadas.estado(s, config.carregar(s), ctx.agora())
    assert e["disjuntor_segundos"] == 0 and e["ultimo_erro"].startswith("A Bee limitou")
    with pytest.raises(NaoEncontradoNaBee):
        await ler(fabrica, ctx, argumentos={"order_id": 404})
    bee.falhas.append(bee_fora_do_ar())
    with pytest.raises(BeeIndisponivel):
        await ler(fabrica, ctx)
    assert (await ler(fabrica, ctx))["code"] == "1"   # 4 falhas + não encontrado + 1 falha: ainda fechado
    assert [c.resultado for c in registro(fabrica)].count("limite") == 3


async def test_estado_sem_chamada_nenhuma(fabrica, ctx, configurada):
    with fabrica() as s:
        e = chamadas.estado(s, config.carregar(s), ctx.agora())
    assert e == {"configurada": True, "conectada": None, "disjuntor_segundos": 0, "ultima_chamada_em": None,
                 "ultimo_erro": None}


async def test_um_cliente_por_credencial_e_o_aperto_de_mao_nao_se_repete(fabrica, ctx, configurada, bee, clientes):
    bee.com_pedido("1")
    for _ in range(3):
        await ler(fabrica, ctx)
    assert clientes.criados == [("https://mcp.bee.example/mcp/franchising", CHAVE)]
    configurar(fabrica, chave="outra-chave-bee-0002-qwerty")
    await ler(fabrica, ctx)
    assert [t for _, t in clientes.criados] == [CHAVE, "outra-chave-bee-0002-qwerty"]


async def test_franquias_da_chave_ficam_10_minutos_em_memoria(fabrica, ctx, configurada, bee, relogio):
    bee.franquias.append(dict(FRANQUIA_B))
    with fabrica() as s:
        cfg = config.carregar(s)
        lista = await franquias.lista_da_chave(s, ctx, cfg, AUTOR)
        assert lista == [{"id": "12", "nome": "Bee Fortaleza", "cidade": "Fortaleza"},
                         {"id": "47", "nome": "Bee Maracanaú", "cidade": "Maracanaú"}]
        await franquias.lista_da_chave(s, ctx, cfg, AUTOR)
    assert [f for f, _ in bee.chamadas] == ["list_active_franchises", "list_available_franchises"]
    relogio.andar(minutes=11)
    with fabrica() as s:
        await franquias.lista_da_chave(s, ctx, config.carregar(s), AUTOR)
    assert [f for f, _ in bee.chamadas].count("list_active_franchises") == 2


async def test_franquias_atendidas_cortam_a_lista_da_chave(fabrica, ctx, bee):
    configurar(fabrica, franquias_atendidas=[47])
    bee.franquias.append(dict(FRANQUIA_B))
    with fabrica() as s:
        assert await franquias.permitidas(s, ctx, config.carregar(s), AUTOR) == {"47"}


async def test_lista_de_franquias_ilegivel_falha_fechado(fabrica, ctx, configurada, bee):
    bee.falhas.append(bee_fora_do_ar())
    with fabrica() as s:
        with pytest.raises(BeeIndisponivel):
            await franquias.permitidas(s, ctx, config.carregar(s), AUTOR)
