"""O par da IA do CRM: `ia_api_key_id` e `ia_modelo` nulos querem dizer a chave e o modelo comuns a todos os
agentes com IA (`llm` e `task`), com a mesma regra da tela /configuracoes/ia. As tabelas da Evo são criadas só
aqui, com as colunas que a consulta usa, e apagadas no fim."""
from __future__ import annotations

import sys
import types
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from src.bee import ia
from src.bee.config import ConfigBee

CHAVE_A, CHAVE_B = str(uuid.uuid4()), str(uuid.uuid4())
SEM_IA_INJETADA = SimpleNamespace(ia=None)


@pytest.fixture
def evo(motor, fabrica):
    def criar(c):
        c.execute(text("DROP TABLE IF EXISTS evo_core_agents"))
        c.execute(text("DROP TABLE IF EXISTS evo_core_api_keys"))
        c.execute(text("CREATE TABLE evo_core_api_keys (id uuid PRIMARY KEY, name text, provider text, key text, "
                       "is_active boolean)"))
        c.execute(text("CREATE TABLE evo_core_agents (id uuid PRIMARY KEY, name text, type text, model text, "
                       "api_key_id uuid REFERENCES evo_core_api_keys (id) ON DELETE SET NULL)"))
    with motor.begin() as c:
        criar(c)
    yield motor
    with motor.begin() as c:
        c.execute(text("DROP TABLE IF EXISTS evo_core_agents"))
        c.execute(text("DROP TABLE IF EXISTS evo_core_api_keys"))


def chave(motor, id_: str, ativa: bool | None = True) -> None:
    with motor.begin() as c:
        c.execute(text("INSERT INTO evo_core_api_keys (id, name, provider, key, is_active) "
                       "VALUES (:id, 'IA', 'openai', 'cifrada', :ativa)"), {"id": id_, "ativa": ativa})


def agente(motor, tipo: str, modelo: str | None, chave_id: str | None) -> None:
    with motor.begin() as c:
        c.execute(text("INSERT INTO evo_core_agents (id, name, type, model, api_key_id) "
                       "VALUES (:id, 'Agente', :tipo, :modelo, :chave)"),
                  {"id": str(uuid.uuid4()), "tipo": tipo, "modelo": modelo, "chave": chave_id})


def par(fabrica, cfg: ConfigBee | None = None):
    with fabrica() as s:
        return ia.par_da_ia(s, cfg or ConfigBee())


def test_nulos_usam_o_par_comum_dos_agentes_com_ia(evo, fabrica):
    chave(evo, CHAVE_A)
    chave(evo, CHAVE_B, ativa=False)
    agente(evo, "llm", "gpt-4o-mini", CHAVE_A)
    agente(evo, "task", "gpt-4o-mini", CHAVE_A)
    agente(evo, "llm", "outro-modelo", None)              # sem chave: não conta
    agente(evo, "llm", "outro-modelo", CHAVE_B)           # chave inativa: não conta
    agente(evo, "sequential", "outro-modelo", CHAVE_A)    # não conversa com a IA
    assert par(fabrica) == (CHAVE_A, "gpt-4o-mini")


def test_chave_com_ativa_nula_conta_como_ativa(evo, fabrica):
    chave(evo, CHAVE_A, ativa=None)
    agente(evo, "llm", "gpt-4o-mini", CHAVE_A)
    assert par(fabrica) == (CHAVE_A, "gpt-4o-mini")


def test_sem_par_comum_nao_ha_ia(evo, fabrica):
    assert par(fabrica) is None                            # nenhum agente
    chave(evo, CHAVE_A)
    chave(evo, CHAVE_B)
    agente(evo, "llm", "", CHAVE_A)
    assert par(fabrica) is None                            # modelo em branco
    agente(evo, "llm", "gpt-4o-mini", CHAVE_A)
    assert par(fabrica) is None                            # dois modelos
    with evo.begin() as c:
        c.execute(text("UPDATE evo_core_agents SET model = 'gpt-4o-mini'"))
    agente(evo, "task", "gpt-4o-mini", CHAVE_B)
    assert par(fabrica) is None                            # duas chaves


def test_par_proprio_da_configuracao_vence_e_um_so_dos_dois_nao_vale(evo, fabrica):
    chave(evo, CHAVE_A)
    agente(evo, "llm", "gpt-4o-mini", CHAVE_A)
    assert par(fabrica, ConfigBee(ia_api_key_id=CHAVE_B, ia_modelo="claude-x")) == (CHAVE_B, "claude-x")
    assert par(fabrica, ConfigBee(ia_api_key_id=CHAVE_B)) is None
    assert par(fabrica, ConfigBee(ia_modelo="claude-x")) is None


def test_sem_as_tabelas_da_evo_nao_ha_ia_e_a_sessao_continua(fabrica):
    with fabrica() as s:
        assert ia.par_da_ia(s, ConfigBee()) is None
        assert s.execute(text("SELECT 1")).scalar_one() == 1


def test_a_ia_padrao_usa_o_par_do_crm(evo, fabrica, monkeypatch):
    chave(evo, CHAVE_A)
    agente(evo, "llm", "gpt-4o-mini", CHAVE_A)
    pedidos = []
    mod = types.ModuleType("src.services.apikey_service")

    def get_api_key(db, key_id):
        pedidos.append(key_id)
        return SimpleNamespace(provider="openai", is_active=True)

    mod.get_api_key = get_api_key
    mod.get_decrypted_api_key = lambda db, key_id: "sk-chave-da-ia"
    monkeypatch.setitem(sys.modules, "src.services.apikey_service", mod)
    with fabrica() as s:
        modelo = ia.obter(s, SEM_IA_INJETADA, ConfigBee())
    assert isinstance(modelo, ia.IALiteLLM) and modelo.nome == "gpt-4o-mini"
    assert pedidos == [uuid.UUID(CHAVE_A)]
