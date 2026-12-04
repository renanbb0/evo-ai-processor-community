"""O Agente da Bee pelas rotas: perguntas da equipe, leituras na Bee, o que vem do CRM, sessões e o fluxo.

A Bee é SEMPRE simulada (`ClienteBeeSimulado`) e a API do CRM é o `CrmFalso` (httpx.MockTransport)."""
from __future__ import annotations

import json

import pytest
from sqlalchemy import func, select

from src.bee.config import carregar
from src.bee.leituras import Execucao, Falha
from src.bee.modelos import AcaoBee, ChamadaBee, PerguntaAgente
from src.bee.simulado import FRANQUIA_B, bee_fora_do_ar

from .conftest import ADMIN, ANA, BIA, cab, configurar, dados, erro

pytestmark = pytest.mark.asyncio

URL = "/api/v1/bee/agente/perguntas"
CONVERSA = "aaaaaaaa-0000-4000-8000-000000000001"
CONVERSA_SEM_VINCULO = "aaaaaaaa-0000-4000-8000-000000000002"
CONTATO = "cccccccc-0000-4000-8000-000000000001"
CONTATO_SEM_VINCULO = "cccccccc-0000-4000-8000-000000000002"
SEGREDOS_DO_CLIENTE = ("Cliente Final Secreto", "85911112222", "Rua Secreta", "FIM-XQ7Z", "LIB-XQ7Z")
CHAVES_DA_PERGUNTA = ["id", "sessao_id", "texto", "conversation_id", "contato", "pedida_por", "pedida_em",
                      "entendimento", "situacao", "resposta", "blocos", "sugestoes", "acao", "enriquecimento",
                      "leituras_bee", "duracao_ms"]
CHAVES_DO_BLOCO = {"tipo", "titulo", "subtitulo", "selo", "campos", "colunas", "linhas", "rodape", "referencia"}


@pytest.fixture
def mundo(bee, crm, configurada):
    """Uma loja (55) e um entregador (123) na Bee, um pedido de hoje e a conversa com a loja vinculada no CRM."""
    bee.com_entregador("123")
    bee.com_loja("55")
    bee.com_pedido("73190412", status="25", created_at="2026-12-03T12:02:00.000000Z",
                   dates={"created_at": "2026-12-03T12:02:00.000000Z", "accepted_at": "2026-12-03T12:05:00.000000Z",
                          "arrival_at_origin": "2026-12-03T12:20:00.000000Z", "released_at": None},
                   total_merchant_value=1395, total_deliveryman_value=750, distance=3400,
                   waypoints=[{"position": 2, "type": "delivery", "client_name": "Cliente Final Secreto",
                               "client_phone": "85911112222", "description": "Rua Secreta, 99"},
                              {"position": 1, "type": "pickup", "arrival": "2026-12-03T12:20:00.000000Z"}],
                   customer_name="Cliente Final Secreto", customer_phone="85911112222",
                   codes={"finalization": "FIM-XQ7Z", "release": "LIB-XQ7Z"})
    crm.com_contato(CONTATO, "Farmácia Vida", custom={"bee_tipo": "loja", "bee_id": "55"})
    crm.com_conversa(CONVERSA, CONTATO, assignee_id=ANA["user_id"])
    crm.com_contato(CONTATO_SEM_VINCULO, "Mercadinho Sol", telefone="+5585999990000")
    crm.com_conversa(CONVERSA_SEM_VINCULO, CONTATO_SEM_VINCULO, ultima=1764760000)
    return bee


async def perguntar(api, texto, conversa=None, token="tok-ana", sessao=None, status=201):
    corpo = {"texto": texto, **({"conversation_id": conversa} if conversa else {}),
             **({"sessao_id": sessao} if sessao else {})}
    r = await api.post(URL, json=corpo, headers=cab(token))
    assert r.status_code == status, r.text
    return dados(r) if status == 201 else r


def leituras_feitas(bee, sem=("list_active_franchises", "list_available_franchises")):
    return [(f, a) for f, a in bee.chamadas if f not in sem]


def sem_dado_do_cliente(*objetos):
    bruto = json.dumps(objetos, ensure_ascii=False, default=str)
    for segredo in SEGREDOS_DO_CLIENTE:
        assert segredo not in bruto, f"vazou {segredo!r}"


# ====================================================================== leituras

async def test_pedido_le_a_bee_uma_vez_e_vira_o_pedido_em_foco_da_conversa(api, mundo, fabrica, crm):
    r = await perguntar(api, "pedido 73190412", CONVERSA)
    assert list(r) == CHAVES_DA_PERGUNTA
    assert (r["situacao"], r["entendimento"], r["leituras_bee"]) == ("respondida", "comando", 1)
    assert r["contato"] == {"id": CONTATO, "nome": "Farmácia Vida"} and r["conversation_id"] == CONVERSA
    assert r["pedida_por"] == {"id": ANA["user_id"], "nome": "Ana"} and r["acao"] is None
    assert r["resposta"].startswith("Pedido 73190412: Chegou na origem.")
    bloco = r["blocos"][0]
    assert set(bloco) == CHAVES_DO_BLOCO
    esperado = ("ficha", "Pedido 73190412", {"texto": "Chegou na origem", "tom": "azul"})
    assert (bloco["tipo"], bloco["titulo"], bloco["selo"]) == esperado
    campos = {c["rotulo"]: c["valor"] for c in bloco["campos"]}
    assert campos["Chegou na loja"] == "hoje 09:20"            # 12:20 UTC = 09:20 em Fortaleza
    assert campos["Valor para a loja"] == "R$ 13,95" and campos["Repasse ao entregador"] == "R$ 7,50"
    assert campos["Distância"] == "3,4 km" and campos["Franquia"] == "Bee Fortaleza"
    assert campos["Trajeto"] == "1. Coleta (entregador no local) · 2. Entrega (a fazer)"
    assert bloco["referencia"] == {"alvo": "pedido", "id_bee": "73190412"}
    sem_dado_do_cliente(r)
    assert leituras_feitas(mundo) == [("get_order", {"order_id": 73190412})]
    assert mundo.escritas == [] and crm.notas == []
    with fabrica() as s:
        chamada = s.execute(select(ChamadaBee).where(ChamadaBee.ferramenta == "get_order")).scalar_one()
        assert chamada.autor == {"id": ANA["user_id"], "nome": "Ana"} and chamada.natureza == "leitura"
    # outra pessoa, na mesma conversa, pergunta "o pedido" sem número: é o pedido em foco
    foco = await perguntar(api, "como está o pedido?", CONVERSA, token="tok-bia")
    assert foco["resposta"].startswith("Pedido 73190412") and foco["pedida_por"]["id"] == BIA["user_id"]
    # fora da conversa não há pedido em foco
    assert (await perguntar(api, "como está o pedido?"))["situacao"] == "precisa_de_mais"


async def test_lista_de_pedidos_pagina_e_nunca_traz_dado_do_cliente(api, mundo, fabrica):
    for n in range(12):
        mundo.com_pedido(str(80000000 + n), status="50" if n % 2 else "60", entregador=("123", "Eduardo Nunes"),
                         created_at=f"2026-12-02T{10 + n:02d}:00:00.000000Z", status_label="x")
    r = await perguntar(api, "pedidos do entregador 123")
    bloco = r["blocos"][0]
    assert bloco["tipo"] == "lista" and bloco["colunas"] == ["Pedido", "Status", "Loja", "Criado", "Valor"]
    assert len(bloco["linhas"]) == 10 and bloco["linhas"][0]["pergunta"] == "pedido 73190412"   # o mais novo
    assert "Há mais pedidos na próxima página." in r["resposta"]
    assert r["sugestoes"][0] == "pedidos do entregador 123 página 2"
    sem_dado_do_cliente(r)
    assert leituras_feitas(mundo) == [("search_orders", {"deliveryman_id": 123})]
    segunda = await perguntar(api, r["sugestoes"][0])
    assert len(segunda["blocos"][0]["linhas"]) == 3 and "próxima página" not in segunda["resposta"]
    assert leituras_feitas(mundo)[-1] == ("search_orders", {"deliveryman_id": 123, "page": 2})
    with fabrica() as s:
        sem_dado_do_cliente(s.execute(select(PerguntaAgente.blocos)).scalars().all())   # nem no que fica guardado


async def test_pedidos_dela_hoje_usa_a_loja_da_conversa_e_o_dia_de_fortaleza(api, mundo):
    r = await perguntar(api, "pedidos dela hoje", CONVERSA)
    assert leituras_feitas(mundo) == [("search_orders", {"merchant_id": 55, "created_from": "2026-12-03",
                                                         "created_to": "2026-12-03"})]
    assert r["resposta"].startswith("Encontrei 1 pedido da loja 55 de hoje: 1 chegou na origem.")
    assert r["blocos"][0]["titulo"] == "Pedidos da loja 55 de hoje"


async def test_o_que_e_de_franquia_que_o_crm_nao_atende_nao_aparece(api, mundo):
    mundo.com_pedido("90000001", status="50", loja=("77", "Loja de Outra Franquia"), franquia=FRANQUIA_B)
    mundo.com_loja("77", nome="Loja de Outra Franquia", franquia=FRANQUIA_B)
    r = await perguntar(api, "pedidos do entregador 123")
    assert [linha["celulas"][0] for linha in r["blocos"][0]["linhas"]] == ["73190412"]
    assert "Outra Franquia" not in json.dumps(r, ensure_ascii=False)
    um = await perguntar(api, "pedido 90000001")
    assert um["resposta"].startswith("Não encontrei o pedido 90000001 na Bee.") and um["blocos"] == []
    loja = await perguntar(api, "loja 77")
    assert loja["resposta"].startswith("Não encontrei a loja nº 77") and "Outra" not in json.dumps(loja)


async def test_franquias_atendidas_cortam_a_lista_da_chave(api, mundo, fabrica):
    mundo.franquias.append(dict(FRANQUIA_B))
    r = await perguntar(api, "franquias")
    assert r["resposta"] == "O CRM atende 2 franquias: Bee Fortaleza e Bee Maracanaú."
    assert [linha["celulas"] for linha in r["blocos"][0]["linhas"]] == [["12", "Bee Fortaleza", "Fortaleza"],
                                                                        ["47", "Bee Maracanaú", "Maracanaú"]]
    configurar(fabrica, franquias_atendidas=[47])
    r = await perguntar(api, "franquias")
    assert r["leituras_bee"] == 1 and "Bee Maracanaú" in r["resposta"] and "Fortaleza" not in r["resposta"]
    # a lista da chave ficou guardada: a segunda pergunta não foi à Bee
    assert [f for f, _ in mundo.chamadas] == ["list_active_franchises", "list_available_franchises"]


async def test_entregador_loja_anotacoes_colmeias_e_busca(api, mundo):
    mundo.com_anotacao("loja", "55", "Combinou pagar a fatura na sexta")
    mundo.com_colmeia(9001, inicio="2026-12-03T21:00:00.000000Z", fim="2026-12-04T01:00:00.000000Z")
    mundo.com_colmeia(9000, inicio="2026-12-02T21:00:00.000000Z", fim="2026-12-03T01:00:00.000000Z")

    e = await perguntar(api, "entregador 123")
    assert e["resposta"].startswith("Eduardo Nunes (nº 123): cadastro ativo, Moto")
    assert e["blocos"][0]["selo"] == {"texto": "Ativo", "tom": "verde"}
    assert "85987654321" not in json.dumps(e) and "edu@example.com" not in json.dumps(e)   # contato não sai

    loja = await perguntar(api, "cadastro da loja", CONVERSA)
    assert loja["resposta"].startswith("Farmácia Vida (nº 55): cadastro ativo, franquia Bee Fortaleza")
    assert loja["blocos"][0]["referencia"] == {"alvo": "loja", "id_bee": "55"}

    notas = await perguntar(api, "anotações dela", CONVERSA)
    assert notas["blocos"][0]["linhas"][0]["celulas"][2] == "Combinou pagar a fatura na sexta"
    assert notas["resposta"].startswith("Há 1 anotação da loja 55.")

    col = await perguntar(api, "colmeias")
    assert [linha["celulas"][-1] for linha in col["blocos"][0]["linhas"]] == ["Agendada", "Terminada"]
    assert col["blocos"][0]["linhas"][0]["celulas"][-2] == "R$ 24,00"

    busca = await perguntar(api, "buscar loja farmácia")
    assert busca["blocos"][0]["linhas"][0]["pergunta"] == "loja 55"
    assert mundo.escritas == []


async def test_o_que_nao_existe_vira_resposta_clara(api, mundo):
    r = await perguntar(api, "pedido 99999999")
    assert r["situacao"] == "respondida" and r["blocos"] == []
    assert r["resposta"].startswith("Não encontrei o pedido 99999999 na Bee.")
    assert (await perguntar(api, "pedidos do entregador 555"))["resposta"] == \
        "Não encontrei pedidos do entregador 555 na Bee."
    assert (await perguntar(api, "anotações da loja 55"))["resposta"] == "Não há anotações da loja 55 na Bee."


async def test_bee_fora_do_ar_vira_resposta_e_nao_erro(api, mundo):
    mundo.falha_sempre = bee_fora_do_ar()
    r = await perguntar(api, "pedido 73190412")
    assert r["situacao"] == "falhou" and "A Bee não respondeu" in r["resposta"] and r["blocos"] == []


async def test_sem_bee_configurada_o_agente_diz_onde_resolver(api, ctx, crm, fabrica, bee):
    crm.com_conversa(CONVERSA, crm.com_contato(CONTATO, "Farmácia Vida")["id"])
    r = await perguntar(api, "pedido 73190412")
    assert r["situacao"] == "falhou" and "Configurações › Integrações › Bee Delivery" in r["resposta"]
    with fabrica() as s:
        assert s.execute(select(ChamadaBee)).first() is None
    assert bee.chamadas == []
    assert (await perguntar(api, "como está o atendimento"))["situacao"] == "respondida"   # o do CRM segue


async def test_teto_de_leituras_por_pergunta(fabrica, ctx, mundo):
    from src.bee.contexto import Pessoa

    with fabrica() as s:
        x = Execucao(s=s, ctx=ctx, cfg=carregar(s), pessoa=Pessoa("u1", "Ana", "agent", "tok-ana", "bearer"),
                     limite=2)
        await x.chamar("search_orders", {})
        await x.chamar("search_orders", {})
        with pytest.raises(Falha, match="máximo por pergunta"):
            await x.chamar("search_orders", {})
    assert len(leituras_feitas(mundo)) == 2


async def test_o_teto_vem_da_configuracao(api, mundo, fabrica):
    configurar(fabrica, leituras_por_comando=1)
    mundo.entregadores["123"]["document"] = "52998224725"   # o detalhe traz o CPF: completa o veículo na busca
    del mundo.entregadores["123"]["vehicle"]
    mundo.entregadores["123"]["vehicles"] = [{"type": "Moto", "status": "aprovada", "is_current": True}]
    r = await perguntar(api, "entregador 123")
    # a leitura que completa o veículo conta, mas não esbarra no teto
    assert r["leituras_bee"] == 2 and "Moto" in r["resposta"]
    assert [f for f, _ in leituras_feitas(mundo)] == ["get_deliveryman", "search_deliverymen"]


# ====================================================================== o que é do CRM e as dúvidas

async def test_resumo_do_atendimento_e_busca_de_contato_nao_chamam_a_bee(api, mundo, crm):
    r = await perguntar(api, "como está o atendimento?")
    assert r["leituras_bee"] == 0 and mundo.chamadas == []
    assert r["resposta"] == ("Agora há 2 conversas abertas: 1 sem atendente e 1 com você. "
                             "0 conversas pendentes.")
    assert r["blocos"][1]["linhas"][0]["link"] == f"/conversas/{CONVERSA_SEM_VINCULO}"
    assert r["blocos"][1]["linhas"][0]["celulas"][0] == "Mercadinho Sol"
    c = await perguntar(api, "contato farmácia")
    assert c["blocos"][0]["linhas"][0]["link"] == f"/contatos/{CONTATO}" and mundo.chamadas == []
    assert c["blocos"][0]["linhas"][0]["celulas"] == ["Farmácia Vida", "Loja", "55", "—"]
    assert c["sugestoes"] == ["loja 55", "pedidos da loja 55 hoje"]
    # a API do CRM foi chamada com o token de quem perguntou
    assert {t for _, _, t in crm.pedidos} == {"tok-ana"}


async def test_busca_de_contato_por_telefone_nao_devolve_nem_guarda_o_telefone(api, mundo, fabrica):
    r = await perguntar(api, "contato 85999990000")
    assert r["blocos"][0]["linhas"][0]["celulas"][0] == "Mercadinho Sol"
    with fabrica() as s:
        guardada = s.execute(select(PerguntaAgente)).scalar_one()
    tudo = json.dumps([r, guardada.texto, guardada.blocos, guardada.resposta], ensure_ascii=False)
    assert "85999990000" not in tudo and guardada.texto == "contato •••"


async def test_sem_ia_o_que_nao_entende_vira_exemplos_e_duvida_vira_pergunta(api, mundo):
    r = await perguntar(api, "qual o sentido da vida?")
    assert (r["situacao"], r["entendimento"]) == ("nao_entendida", "nenhum")
    assert "Configurações › Integrações › Bee Delivery" in r["resposta"] and "ajuda" in r["sugestoes"]
    assert r["sugestoes"][:2] == ["pedidos em andamento", "franquias"]
    d = await perguntar(api, "45218")
    assert d["situacao"] == "precisa_de_mais" and d["sugestoes"] == ["pedido 45218", "loja 45218", "entregador 45218"]
    ajuda = await perguntar(api, "ajuda", CONVERSA)
    assert ajuda["blocos"][0]["titulo"] == "O que você pode me pedir" and mundo.chamadas == []
    assert len(ajuda["blocos"][0]["linhas"]) == 10      # na conversa, os exemplos de conversa também


async def test_cpf_serve_para_buscar_e_nao_fica_guardado(api, mundo, fabrica):
    mundo.entregadores["123"]["document"] = "52998224725"
    r = await perguntar(api, "cpf 529.982.247-25")
    assert leituras_feitas(mundo) == [("search_deliverymen", {"cpf": "52998224725"})]
    assert r["blocos"][0]["linhas"][0]["celulas"][:2] == ["123", "Eduardo Nunes"]
    with fabrica() as s:
        guardado = s.execute(select(PerguntaAgente)).scalar_one()
        alvo = s.execute(select(ChamadaBee.alvo_id).where(ChamadaBee.ferramenta == "search_deliverymen")).scalar_one()
    tudo = json.dumps([r, guardado.texto, guardado.blocos, guardado.resposta], ensure_ascii=False)
    assert "52998224725" not in tudo and "529.982.247-25" not in tudo and guardado.texto == "cpf •••"
    assert alvo is None


async def test_numero_solto_numa_conversa_de_loja_sem_numero_mostra_a_ficha_e_oferece_o_vinculo(api, mundo, crm):
    crm.contatos[CONTATO_SEM_VINCULO]["custom_attributes"] = {"bee_tipo": "loja"}
    r = await perguntar(api, "55", CONVERSA_SEM_VINCULO)
    assert r["resposta"].endswith("Se for o cadastro deste contato, confira o nome e vincule.")
    assert r["sugestoes"][0] == "vincular à loja 55" and crm.patches == []


# ====================================================================== ações (só o que não precisa da confirmação)

async def test_acao_desligada_responde_sem_criar_nada(api, mundo, fabrica, crm):
    r = await perguntar(api, "liberar o pedido 73190412", CONVERSA)
    assert r["situacao"] == "respondida" and r["acao"] is None
    assert "liberar pedido" in r["resposta"] and "desligada" in r["resposta"]
    with fabrica() as s:
        assert s.execute(select(func.count()).select_from(AcaoBee)).scalar_one() == 0
    assert mundo.chamadas == [] and crm.notas == []


async def test_mudanca_fora_de_conversa_nao_cria_nada(api, mundo, fabrica):
    configurar(fabrica, acoes_liberadas=["liberar_pedido"])
    r = await perguntar(api, "liberar o pedido 73190412")
    assert r["situacao"] == "precisa_de_mais" and "abra a conversa do contato" in r["resposta"]
    assert mundo.chamadas == []


# ====================================================================== histórico, sessões e estado

async def test_historico_por_conversa_e_so_as_minhas(api, mundo, relogio):
    await perguntar(api, "pedido 73190412", CONVERSA)
    relogio.andar(seconds=5)
    await perguntar(api, "colmeias", token="tok-bia")
    r = await api.get(URL, headers=cab("tok-ana"))
    corpo = r.json()
    assert corpo["meta"] == {"pagina": 1, "por_pagina": 20, "total": 2}
    assert [p["texto"] for p in corpo["data"]] == ["colmeias", "pedido 73190412"]
    minhas = dados(await api.get(URL, params={"minhas": "true"}, headers=cab("tok-ana")))
    assert [p["texto"] for p in minhas] == ["pedido 73190412"]
    da_conversa = dados(await api.get(URL, params={"conversation_id": CONVERSA}, headers=cab("tok-bia")))
    assert [p["texto"] for p in da_conversa] == ["pedido 73190412"]
    assert da_conversa[0]["contato"] == {"id": CONTATO, "nome": "Farmácia Vida"}
    erro(await api.get(URL, params={"por_pagina": 51}, headers=cab("tok-ana")), 422, "VALIDATION_ERROR")
    erro(await api.get(URL, params={"conversation_id": "x"}, headers=cab("tok-ana")), 422, "VALIDATION_ERROR")


async def test_sessao_nova_continuacao_e_ordem_do_chat(api, mundo, relogio):
    primeira = await perguntar(api, "pedido 73190412", CONVERSA)
    sessao = primeira["sessao_id"]
    segunda = await perguntar(api, "cadastro da loja", CONVERSA, sessao=sessao)   # mesmo instante: não empata
    assert segunda["sessao_id"] == sessao and segunda["pedida_em"] > primeira["pedida_em"]
    relogio.andar(seconds=5)
    outra = await perguntar(api, "franquias")
    assert outra["sessao_id"] != sessao

    lista = await api.get("/api/v1/bee/agente/sessoes", headers=cab("tok-ana"))
    corpo = lista.json()
    assert corpo["meta"]["total"] == 2 and corpo["data"][0]["id"] == outra["sessao_id"]   # a mais recente primeiro
    s1 = corpo["data"][1]
    assert set(s1) == {"id", "titulo", "conversation_id", "contato", "criada_em", "atualizada_em", "perguntas"}
    assert (s1["titulo"], s1["perguntas"], s1["contato"]) == ("pedido 73190412", 2,
                                                              {"id": CONTATO, "nome": "Farmácia Vida"})
    da_conversa = dados(await api.get("/api/v1/bee/agente/sessoes", params={"conversation_id": CONVERSA},
                                      headers=cab("tok-ana")))
    assert [x["id"] for x in da_conversa] == [sessao]

    uma = dados(await api.get(f"/api/v1/bee/agente/sessoes/{sessao}", headers=cab("tok-ana")))
    assert [p["texto"] for p in uma["itens"]] == ["pedido 73190412", "cadastro da loja"]   # mais antiga primeiro
    assert uma["perguntas"] == 2
    # de outra pessoa: 404; e ela não aparece na lista dela
    erro(await api.get(f"/api/v1/bee/agente/sessoes/{sessao}", headers=cab("tok-bia")), 404, "NOT_FOUND")
    assert dados(await api.get("/api/v1/bee/agente/sessoes", headers=cab("tok-bia"))) == []
    erro(await api.get("/api/v1/bee/agente/sessoes/nao-existe", headers=cab("tok-ana")), 404, "NOT_FOUND")


async def test_sessao_de_outra_pessoa_ou_de_outra_conversa_nao_serve(api, mundo):
    sessao = (await perguntar(api, "pedido 73190412", CONVERSA))["sessao_id"]
    e = erro(await perguntar(api, "franquias", CONVERSA, token="tok-bia", sessao=sessao, status=422), 422,
             "VALIDATION_ERROR")
    assert e["details"] == {"sessao_id": "não existe"}
    e = erro(await perguntar(api, "franquias", CONVERSA_SEM_VINCULO, sessao=sessao, status=422), 422,
             "VALIDATION_ERROR")
    assert e["details"] == {"sessao_id": "outra conversa"}
    erro(await perguntar(api, "franquias", sessao=sessao, status=422), 422, "VALIDATION_ERROR")


async def test_corpo_invalido_conversa_que_nao_existe_e_crm_fora(api, mundo, crm):
    for corpo, campo in (({"texto": "  "}, "texto"), ({"texto": "x" * 1001}, "texto"), ({}, "texto"),
                         ({"texto": "oi", "conversation_id": "123"}, "conversation_id"),
                         ({"texto": "oi", "sessao_id": 5}, "sessao_id")):
        e = erro(await api.post(URL, json=corpo, headers=cab("tok-ana")), 422, "VALIDATION_ERROR")
        assert campo in e["details"], corpo
    e = erro(await perguntar(api, "franquias", "aaaaaaaa-0000-4000-8000-0000000000ff", status=422), 422,
             "VALIDATION_ERROR")
    assert e["details"] == {"conversation_id": "não existe"}
    crm.fora = True
    erro(await perguntar(api, "franquias", CONVERSA, status=502), 502, "CRM_INDISPONIVEL")
    assert mundo.chamadas == []


async def test_estado_do_agente_nao_chama_a_bee(api, mundo, fabrica):
    configurar(fabrica, acoes_liberadas=["liberar_pedido", "anotar_loja"], leituras_por_comando=4)
    r = await api.get("/api/v1/bee/agente", headers=cab("tok-ana"))
    corpo = r.json()
    assert corpo["success"] is True and corpo["meta"] is None
    d = corpo["data"]
    assert list(d) == ["bee", "ia", "leituras_por_pergunta", "acoes_liberadas", "exemplos"]
    assert d["bee"] == {"configurada": True, "conectada": None, "disjuntor_segundos": 0, "ultima_chamada_em": None,
                        "ultimo_erro": None}
    assert d["ia"] == {"disponivel": False, "modelo": None} and d["leituras_por_pergunta"] == 4
    assert d["acoes_liberadas"] == ["liberar_pedido", "anotar_loja"]
    assert d["exemplos"][0] == {"pergunta": "pedido 73190412", "explicacao": d["exemplos"][0]["explicacao"],
                                "na_conversa": False, "pronta": False}
    assert len(d["exemplos"]) == 10 and mundo.chamadas == []


async def test_quem_pode_perguntar(api, mundo):
    erro(await api.post(URL, json={"texto": "pedido 1"}), 401, "UNAUTHORIZED")
    erro(await api.post(URL, json={"texto": "pedido 1"}, headers=cab("tok-robo")), 403, "FORBIDDEN")
    erro(await api.get("/api/v1/bee/agente"), 401, "UNAUTHORIZED")
    # qualquer pessoa autenticada pergunta (não precisa ser administradora)
    assert (await perguntar(api, "franquias", token="tok-bia"))["situacao"] == "respondida"
    assert (await perguntar(api, "franquias", token="tok-admin"))["pedida_por"]["nome"] == ADMIN["name"]


# ====================================================================== fluxo (text/event-stream)

def eventos(texto: str) -> list[tuple[str, object]]:
    saida = []
    for bloco in texto.replace("\r\n", "\n").split("\n\n"):
        nome, dado = None, None
        for linha in bloco.split("\n"):
            if linha.startswith("event:"):
                nome = linha[6:].strip()
            elif linha.startswith("data:"):
                dado = json.loads(linha[5:].strip())
        if nome:
            saida.append((nome, dado))
    return saida


async def test_fluxo_manda_os_passos_e_a_resposta(api, mundo, fabrica):
    r = await api.post(f"{URL}/fluxo", json={"texto": "pedido 73190412", "conversation_id": CONVERSA},
                       headers=cab("tok-ana"))
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    assert r.headers["cache-control"] == "no-cache" and r.headers["x-accel-buffering"] == "no"
    lista = eventos(r.text)
    assert lista[0] == ("passo", {"texto": "Lendo o pedido 73190412 na Bee"})
    nome, pergunta = lista[-1]
    assert nome == "resposta" and list(pergunta) == CHAVES_DA_PERGUNTA
    assert pergunta["resposta"].startswith("Pedido 73190412")
    with fabrica() as s:
        assert s.execute(select(func.count()).select_from(PerguntaAgente)).scalar_one() == 1


async def test_fluxo_com_sessao_alheia_responde_evento_de_erro_e_corpo_invalido_e_422(api, mundo):
    sessao = (await perguntar(api, "franquias"))["sessao_id"]
    r = await api.post(f"{URL}/fluxo", json={"texto": "franquias", "sessao_id": sessao}, headers=cab("tok-bia"))
    nome, corpo = eventos(r.text)[-1]
    assert nome == "erro" and corpo["success"] is False and corpo["error"]["code"] == "VALIDATION_ERROR"
    assert set(corpo["error"]) == {"code", "message", "details"}
    erro(await api.post(f"{URL}/fluxo", json={"texto": ""}, headers=cab("tok-ana")), 422, "VALIDATION_ERROR")
    erro(await api.post(f"{URL}/fluxo", json={"texto": "oi"}), 401, "UNAUTHORIZED")
