"""O que o Agente da Bee entende sem a IA (`src/bee/comandos.py`): código puro, sem banco e sem Bee. Portado do CRM
operacional, com as diferenças do Comercial (loja primeiro, "franquias", anotar na loja)."""
from __future__ import annotations

from datetime import date

import pytest

from src.bee import comandos, formato, leituras
from src.bee.comandos import Acao, Comando, Contexto, Esclarecer, interpretar

HOJE = date(2026, 11, 10)   # terça-feira
SOLTO = Contexto(hoje=HOJE)
NA_CONVERSA = Contexto(hoje=HOJE, na_conversa=True, tipo_contato="entregador", id_bee="123", pedido_em_foco="731904")
SEM_VINCULO = Contexto(hoje=HOJE, na_conversa=True, tipo_contato="entregador")
LOJA = Contexto(hoje=HOJE, na_conversa=True, tipo_contato="loja", id_bee="55")


def comando(texto, ctx=SOLTO) -> Comando:
    r = interpretar(texto, ctx)
    assert isinstance(r, Comando), f"{texto!r} virou {r!r}"
    return r


@pytest.mark.parametrize("texto, ferramenta, argumentos", [
    ("pedido 56087979", "bee_pedido", {"codigo": "56087979"}),
    ("Qual o status do pedido nº 56087979?", "bee_pedido", {"codigo": "56087979"}),
    ("pedido #56087979", "bee_pedido", {"codigo": "56087979"}),
    ("56087979", "bee_pedido", {"codigo": "56087979"}),
    ("quem é o entregador do pedido 56087979", "bee_pedido", {"codigo": "56087979"}),
    ("entregador 72", "bee_entregador", {"id": "72"}),
    ("cadastro do entregador nº 72", "bee_entregador", {"id": "72"}),
    ("loja 7144", "bee_loja", {"id": "7144"}),
    ("buscar entregador João da Silva", "bee_buscar_entregadores", {"nome": "João da Silva"}),
    ("procure a entregadora Maria Conceição", "bee_buscar_entregadores", {"nome": "Maria Conceição"}),
    ("entregador José Antônio", "bee_buscar_entregadores", {"nome": "José Antônio"}),
    ("cpf 529.982.247-25", "bee_buscar_entregadores", {"cpf": "52998224725"}),
    ("buscar loja Farmácia Vida", "bee_buscar_lojas", {"nome": "Farmácia Vida"}),
    ("cnpj 11.222.333/0001-81", "bee_buscar_lojas", {"documento": "11222333000181"}),
    ("anotações do entregador 72", "bee_anotacoes", {"alvo": "entregador", "id": "72", "pagina": 1}),
    ("anotações da loja 7144 página 2", "bee_anotacoes", {"alvo": "loja", "id": "7144", "pagina": 2}),
    ("colmeias", "bee_colmeias", {"loja_id": None, "pagina": 1}),
    ("colmeias da loja 7144", "bee_colmeias", {"loja_id": "7144", "pagina": 1}),
    ("como está o atendimento?", "crm_resumo", {}),
    ("quantas conversas estão sem atendente", "crm_resumo", {}),
    ("contato Maria", "crm_buscar_contato", {"q": "Maria"}),
    ("ajuda", "ajuda", {}),
    ("O que você faz?", "ajuda", {}),
])
def test_pedidos_diretos_viram_leitura(texto, ferramenta, argumentos):
    c = comando(texto)
    assert c.ferramenta == ferramenta
    assert c.argumentos == argumentos


@pytest.mark.parametrize("texto, esperado", [
    ("pedidos do entregador 72 hoje", {"entregador_id": "72", "de": HOJE, "ate": HOJE}),
    ("pedidos da loja 7144 ontem", {"loja_id": "7144", "de": date(2026, 11, 9), "ate": date(2026, 11, 9)}),
    ("quantos pedidos o entregador 72 fez esta semana?", {"entregador_id": "72", "de": date(2026, 11, 9), "ate": HOJE}),
    ("pedidos do entregador 72 nos últimos 7 dias", {"entregador_id": "72", "de": date(2026, 11, 4), "ate": HOJE}),
    ("pedidos da loja 7144 de 01/11 a 05/11", {"loja_id": "7144", "de": date(2026, 11, 1), "ate": date(2026, 11, 5)}),
    ("pedidos do entregador 72 em 28/10/2026", {"entregador_id": "72", "de": date(2026, 10, 28), "ate": date(2026, 10, 28)}),
    ("pedidos do entregador 72", {"entregador_id": "72", "de": None, "ate": None}),            # os mais recentes
    ("pedidos", {"entregador_id": None, "loja_id": None, "de": HOJE, "ate": HOJE}),            # sem nada: os de hoje
    ("pedidos em andamento", {"status": list(leituras.STATUS_EM_ANDAMENTO), "de": None}),
    ("pedidos cancelados hoje", {"status": ["60"], "de": HOJE}),
    ("pedidos finalizados da loja 7144 ontem", {"status": ["50"], "loja_id": "7144"}),
    ("pedidos do entregador 72 página 3", {"entregador_id": "72", "pagina": 3}),
])
def test_lista_de_pedidos_com_periodo_status_e_pagina(texto, esperado):
    c = comando(texto)
    assert c.ferramenta == "bee_pedidos"
    for chave, valor in esperado.items():
        assert c.argumentos[chave] == valor, (texto, chave)


def test_data_sem_ano_no_futuro_e_do_ano_passado():
    assert comandos.periodo("pedidos em 28/12", date(2027, 1, 5)) == (date(2026, 12, 28), date(2026, 12, 28))
    assert comandos.periodo("mes passado", HOJE) == (date(2026, 10, 1), date(2026, 10, 31))
    assert comandos.periodo("semana passada", HOJE) == (date(2026, 11, 2), date(2026, 11, 8))
    assert comandos.periodo("nada de data aqui", HOJE) is None


def test_dentro_da_conversa_ele_e_o_contato():
    assert comando("pedidos dele hoje", NA_CONVERSA).argumentos["entregador_id"] == "123"
    assert comando("pedidos de hoje", NA_CONVERSA).argumentos["entregador_id"] == "123"
    assert comando("todos os pedidos de hoje", NA_CONVERSA).argumentos["entregador_id"] is None
    assert comando("cadastro dele", NA_CONVERSA) == Comando("bee_entregador", {"id": "123"})
    assert comando("ele está ativo?", NA_CONVERSA) == Comando("bee_entregador", {"id": "123"})
    assert comando("situação do cadastro", LOJA) == Comando("bee_loja", {"id": "55"})
    assert comando("anotações dele", NA_CONVERSA).argumentos == {"alvo": "entregador", "id": "123", "pagina": 1}
    assert comando("colmeias", LOJA).argumentos["loja_id"] == "55"
    assert comando("como está o pedido?", NA_CONVERSA) == Comando("bee_pedido", {"codigo": "731904"})
    assert comando("procurar o ID na conversa", SEM_VINCULO) == Comando("crm_ler_conversa")
    # o número dito vence o contato da conversa
    assert comando("pedidos do entregador 999 hoje", NA_CONVERSA).argumentos["entregador_id"] == "999"


def test_a_pessoa_diz_qual_e_o_cadastro_do_contato():
    assert comando("vincular ao entregador 123", SEM_VINCULO) == Comando("crm_vincular", {"id": "123"})
    assert comando("Vincule esse contato ao nº 77", SEM_VINCULO) == Comando("crm_vincular", {"id": "77"})
    assert comando("o ID dele é 45218", SEM_VINCULO) == Comando("crm_vincular", {"id": "45218"})
    assert comando("vincular à loja 55", LOJA) == Comando("crm_vincular", {"id": "55"})
    # pergunta sobre o que já aconteceu não vincula nada; "pelo que ele disse" é ler a conversa
    assert comando("quem vinculou o entregador 123?", NA_CONVERSA) == Comando("bee_entregador", {"id": "123"})
    assert comando("vincular pelo ID que ele informou", SEM_VINCULO) == Comando("crm_ler_conversa")
    # número solto numa conversa de contato sem cadastro: é quase sempre o dele. Lê a ficha (o vínculo vira
    # sugestão, ver test_agente) e a sugestão "vincular ao entregador 45218" vincula
    assert comando("45218", SEM_VINCULO) == Comando("bee_entregador", {"id": "45218", "sugerir_vinculo": True})
    assert comando("vincular ao entregador 45218", SEM_VINCULO) == Comando("crm_vincular", {"id": "45218"})


def test_numero_com_tamanho_de_telefone_ou_cpf_nao_vira_consulta_de_pedido():
    for texto in ("85987654321", "52998224725", "5585987654321"):
        duvida = interpretar(texto, SOLTO)
        assert isinstance(duvida, Esclarecer) and texto not in duvida.texto and duvida.sugestoes == []


@pytest.mark.parametrize("texto, livre", [
    ("pedido 56087979", False),
    ("Qual o status do pedido nº 56087979?", False),
    ("quantos pedidos o entregador 72 fez esta semana?", False),
    ("pedidos em andamento do entregador 72 de 01/11/2026 a 05/11/2026 página 2", False),
    ("anotações da loja 7144 página 2", False),
    ("como está o atendimento?", False),
    ("buscar entregador João da Silva", False),            # o resto da frase é o nome
    ("compara os pedidos desses sete entregadores pra mim", True),
    ("por que cancelaram o pedido 731904", True),
    ("pedidos atrasados da loja 55", True),
])
def test_pedido_direto_ou_frase_livre(texto, livre):
    """Havendo IA, a frase que tem mais do que o pedido direto explica vai para ela (`servico.perguntar`)."""
    assert comandos.frase_livre(texto, comando(texto)) is livre


@pytest.mark.parametrize("texto, guardado", [
    ("cpf 529.982.247-25", "cpf •••"),
    ("cnpj 11.222.333/0001-81", "cnpj •••"),
    ("contato (85) 98765-4321", "contato •••"),
    ("contato 85 98765 4321", "contato •••"),
    ("contato 8532220000", "contato •••"),
    ("pedido 56087979", "pedido 56087979"),
    ("pedidos da loja 7144 01/11/2026", "pedidos da loja 7144 01/11/2026"),
    ("pedidos do entregador 72 de 01/11/2026 a 05/11/2026 página 2",
     "pedidos do entregador 72 de 01/11/2026 a 05/11/2026 página 2"),
])
def test_documento_e_telefone_nao_ficam_guardados_e_as_datas_ficam(texto, guardado):
    assert formato.mascarar(texto) == guardado


def test_quando_falta_um_dado_pede_em_vez_de_adivinhar():
    assert isinstance(interpretar("cadastro dele", SEM_VINCULO), Esclarecer)
    assert isinstance(interpretar("pedidos dele", SEM_VINCULO), Esclarecer)
    assert isinstance(interpretar("como está o pedido?", SOLTO), Esclarecer)
    duvida = interpretar("45218", SOLTO)
    assert isinstance(duvida, Esclarecer) and duvida.sugestoes == ["pedido 45218", "loja 45218", "entregador 45218"]
    assert interpretar("qual o sentido da vida", SOLTO) is None
    assert interpretar("", SOLTO) is None


@pytest.mark.parametrize("texto, tipo, parametros", [
    ("liberar o pedido 731904", "liberar_pedido", {"pedido_codigo": "731904"}),
    ("Libera o pedido nº 731904 por favor", "liberar_pedido", {"pedido_codigo": "731904"}),
    ("voltar o pedido 731904 para a busca", "voltar_para_busca", {"pedido_codigo": "731904"}),
    ("o pedido 731904 precisa de outro entregador", "voltar_para_busca", {"pedido_codigo": "731904"}),
    ("iniciar a entrega do pedido 731904", "iniciar_entrega", {"pedido_codigo": "731904"}),
    ("cancelar o pedido 731904 motivo: cliente desistiu", "cancelar_pedido",
     {"pedido_codigo": "731904", "motivo": "cliente desistiu"}),
    ("cancele o pedido 731904 porque o Endereço está errado", "cancelar_pedido",
     {"pedido_codigo": "731904", "motivo": "o Endereço está errado"}),
    ("cancelar o pedido 731904", "cancelar_pedido", {"pedido_codigo": "731904"}),
    ("finalizar o pedido 731904 recebido por Maria Souza (porteiro)", "finalizar_pedido",
     {"pedido_codigo": "731904", "recebedor_tipo": "porteiro", "recebedor_nome": "Maria Souza"}),
    ("finalize o pedido 731904, entregue ao cliente João", "finalizar_pedido",
     {"pedido_codigo": "731904", "recebedor_tipo": "cliente", "recebedor_nome": "João"}),
    ("finalizar o pedido 731904", "finalizar_pedido", {"pedido_codigo": "731904"}),
    ("anotar: combinou de mandar o documento até sexta", "anotar_entregador",
     {"texto": "combinou de mandar o documento até sexta"}),
    ("Anote na ficha dele que trocou de moto", "anotar_entregador", {"texto": "trocou de moto"}),
    ("anotar na loja 55: fecha às 22h", "anotar_loja", {"loja_id_bee": "55", "texto": "fecha às 22h"}),
])
def test_pedidos_de_mudanca_viram_acao_para_confirmar(texto, tipo, parametros):
    r = interpretar(texto, NA_CONVERSA)
    assert isinstance(r, Acao), f"{texto!r} virou {r!r}"
    assert (r.tipo, r.parametros) == (tipo, parametros)


def test_anotar_numa_conversa_de_loja_anota_na_loja():
    assert interpretar("anotar: paga na sexta", LOJA) == Acao("anotar_loja", {"texto": "paga na sexta"})


@pytest.mark.parametrize("texto", [
    "o pedido 731904 foi cancelado?", "por que cancelaram o pedido 731904", "o pedido 731904 já foi liberado?",
    "quem finalizou o pedido 731904", "anotações do entregador 72",
])
def test_pergunta_sobre_o_que_ja_aconteceu_nao_vira_acao(texto):
    assert isinstance(interpretar(texto, NA_CONVERSA), Comando)


@pytest.mark.parametrize("argumentos", [
    dict(entregador_id="72", loja_id=None, de=HOJE, ate=HOJE, status=None, pagina=2),
    dict(entregador_id=None, loja_id="7144", de=date(2026, 11, 1), ate=date(2026, 11, 5), status=["60"], pagina=1),
    dict(entregador_id=None, loja_id=None, de=None, ate=None, status=list(leituras.STATUS_EM_ANDAMENTO), pagina=4),
    dict(entregador_id="72", loja_id=None, de=None, ate=None, status=["50"], pagina=1),
])
def test_a_proxima_pagina_escrita_como_pergunta_e_entendida_de_volta(argumentos):
    """O botão 'próxima página' manda uma frase; ela tem de voltar a ser a mesma busca."""
    frase = leituras.comando_pedidos(**argumentos)
    assert comando(frase).argumentos == argumentos, frase


# ====================================================================== casos reais da produção do operacional (02/12/2026)

@pytest.mark.parametrize("texto, ctx, esperado", [
    # a cecília mandou o ID do entregador numa conversa sem vínculo e ouviu "não encontrei o pedido 1347888"
    ("1347888", SEM_VINCULO, Comando("bee_entregador", {"id": "1347888", "sugerir_vinculo": True})),
    ("709200", SEM_VINCULO, Comando("bee_entregador", {"id": "709200", "sugerir_vinculo": True})),
    ("id 1388548", SEM_VINCULO, Comando("bee_entregador", {"id": "1388548", "sugerir_vinculo": True})),
    ("176305", Contexto(hoje=HOJE, na_conversa=True, tipo_contato="loja"),
     Comando("bee_loja", {"id": "176305", "sugerir_vinculo": True})),
    # pedido da Bee tem 8 dígitos: continua sendo pedido, com ou sem conversa
    ("56137651", SEM_VINCULO, Comando("bee_pedido", {"codigo": "56137651"})),
    ("56137651", SOLTO, Comando("bee_pedido", {"codigo": "56137651"})),
])
def test_numero_solto_na_conversa_sem_vinculo_e_o_id_do_contato(texto, ctx, esperado):
    assert interpretar(texto, ctx) == esperado


def test_numero_de_sete_digitos_fora_da_conversa_pergunta_comecando_pela_loja():
    r = interpretar("1347888", SOLTO)
    assert isinstance(r, Esclarecer)
    assert r.sugestoes == ["loja 1347888", "entregador 1347888", "pedido 1347888"]
    # contato já vinculado: o número pode ser de outra coisa, então pergunta
    assert isinstance(interpretar("1347888", NA_CONVERSA), Esclarecer)


@pytest.mark.parametrize("texto", [
    "ativa ele", "Ativa ele por favor", "ativar o cadastro dele", "reativa ele", "desativa ele", "inativar ele",
    "alterar status para ativo", "muda a situação dele pra inativo", "deixa ele ativo", "coloca como ativo",
])
def test_mudar_situacao_do_cadastro_nao_da_pelo_crm(texto):
    r = interpretar(texto, NA_CONVERSA)
    assert r == Comando("fora_do_alcance", {"assunto": "situacao_cadastro"}), f"{texto!r} virou {r!r}"
    assert not comandos.frase_livre(texto, r)


@pytest.mark.parametrize("texto", [
    "aloca ai esse pedido para ele", "alocar o pedido 56137651 pro entregador 709200",
    "atribui a corrida pra ele", "direciona essa entrega para o João",
])
def test_alocar_pedido_nao_da_pelo_crm(texto):
    assert interpretar(texto, NA_CONVERSA) == Comando("fora_do_alcance", {"assunto": "alocar_pedido"})


@pytest.mark.parametrize("texto, ferramenta", [
    ("ele está ativo?", "bee_entregador"),        # pergunta sobre a situação continua sendo leitura
    ("cadastro dele", "bee_entregador"),
    ("pedidos ativos", "bee_pedidos"),           # "ativos" aqui é dos pedidos em andamento
    ("pedidos em andamento dele", "bee_pedidos"),
])
def test_ler_a_situacao_continua_sendo_leitura(texto, ferramenta):
    assert comando(texto, NA_CONVERSA).ferramenta == ferramenta


def test_situacao_do_entregador_traduz_o_codigo_da_bee():
    assert leituras.situacao_do_entregador("ativo", "1") == "Ativo"
    assert leituras.situacao_do_entregador(None, "8") == "Em análise"
    assert leituras.situacao_do_entregador(None, "5") == "Código 5 na Bee"
    assert leituras.situacao_do_entregador(None, None) is None


# ====================================================================== o que muda no Comercial

SEM_TIPO = Contexto(hoje=HOJE, na_conversa=True)   # contato do Comercial que ainda não diz o que é na Bee


def test_anotar_sem_dizer_onde_vai_para_a_loja_a_nao_ser_que_o_contato_seja_entregador():
    assert interpretar("anotar: liga depois das 14h", SEM_TIPO) == Acao("anotar_loja", {"texto": "liga depois das 14h"})
    assert interpretar("anotar: liga depois das 14h", LOJA) == Acao("anotar_loja", {"texto": "liga depois das 14h"})
    assert interpretar("anotar: troca de moto", NA_CONVERSA) == Acao("anotar_entregador", {"texto": "troca de moto"})


@pytest.mark.parametrize("texto", ["franquias", "Franquias?", "quais franquias", "quais são as franquias atendidas",
                                   "franquias que o CRM atende"])
def test_franquias_lista_o_que_a_chave_atende(texto):
    r = comando(texto)
    assert r == Comando("bee_franquias") and not comandos.frase_livre(texto, r)


def test_contato_sem_tipo_e_sem_numero_pede_o_vinculo_com_exemplo_de_loja():
    for texto in ("cadastro da loja", "pedidos dela hoje"):
        r = interpretar(texto, SEM_TIPO)
        assert isinstance(r, Esclarecer) and "loja 482193" in r.texto, texto
    # número solto num contato que não diz o que é: pergunta, começando pela loja
    r = interpretar("482193", SEM_TIPO)
    assert isinstance(r, Esclarecer) and r.sugestoes == ["pedido 482193", "loja 482193", "entregador 482193"]


def test_exemplos_do_estado_sao_entendidos():
    """Os exemplos que a tela mostra (iguais aos do mock do front) viram o que prometem."""
    from src.bee.servico import EXEMPLOS

    loja_ligada = Contexto(hoje=HOJE, na_conversa=True, tipo_contato="loja", id_bee="482193")
    esperado = {
        "pedido 73190412": "bee_pedido", "loja 482193": "bee_loja", "pedidos da loja 482193 hoje": "bee_pedidos",
        "pedidos em andamento": "bee_pedidos", "entregador 18342": "bee_entregador", "franquias": "bee_franquias",
        "cadastro da loja": "bee_loja", "pedidos dela hoje": "bee_pedidos",
        "procurar o ID na conversa": "crm_ler_conversa",
    }
    for pergunta, _, _, _ in EXEMPLOS:
        r = interpretar(pergunta, loja_ligada)
        if pergunta.startswith("liberar"):
            assert r == Acao("liberar_pedido", {"pedido_codigo": "73190477"})
        else:
            assert isinstance(r, Comando) and r.ferramenta == esperado[pergunta], pergunta
