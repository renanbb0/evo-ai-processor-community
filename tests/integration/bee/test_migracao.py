"""A migração das tabelas bee_*: sobe, desce e deixa uma cabeça só no Alembic.

Usa um banco próprio (`<banco de teste>_migracao`), criado e apagado aqui. A migração anterior (26a14ac7025d) cria
tabelas com chave estrangeira para tabelas do evo-core; por isso ela é só carimbada (`stamp`) e o teste roda a
partir dela, como em produção."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url

from .conftest import URL_BANCO

RAIZ = Path(__file__).resolve().parents[3]
TABELAS = {"bee_configuracao", "bee_chamadas", "bee_acoes", "bee_agente_sessoes", "bee_agente_perguntas"}


def alembic(url: str, *args: str) -> str:
    env = {**os.environ, "POSTGRES_CONNECTION_STRING": url}
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=RAIZ, env=env, capture_output=True, text=True,
                       timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


@pytest.fixture
def banco_da_migracao():
    if not URL_BANCO:
        pytest.skip("defina BEE_TESTE_POSTGRES para testar a migração")
    base = make_url(URL_BANCO)
    nome = f"{base.database}_migracao"
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{nome}"'))
        c.execute(text(f'CREATE DATABASE "{nome}"'))
    yield base.set(database=nome).render_as_string(hide_password=False)
    with admin.connect() as c:
        c.execute(text(f'DROP DATABASE IF EXISTS "{nome}" WITH (FORCE)'))
    admin.dispose()


def test_uma_cabeca_so():
    saida = alembic(URL_BANCO or "postgresql://x:x@localhost:5432/x", "heads")
    linhas = [ln for ln in saida.splitlines() if ln.strip()]
    assert len(linhas) == 1 and linhas[0].startswith("b7e3a9c41d20"), saida


def test_sobe_e_desce(banco_da_migracao):
    url = banco_da_migracao
    alembic(url, "stamp", "26a14ac7025d")
    alembic(url, "upgrade", "head")
    motor = create_engine(url)
    try:
        assert TABELAS <= set(inspect(motor).get_table_names())
        with motor.begin() as c:
            c.execute(text("INSERT INTO bee_configuracao (id) VALUES (1)"))
            padrao = c.execute(text("SELECT timeout_segundos, disjuntor_falhas, acoes_liberadas FROM bee_configuracao"))
            assert tuple(padrao.one()) == (15, 5, [])
        with pytest.raises(Exception):
            with motor.begin() as c:
                c.execute(text("INSERT INTO bee_configuracao (id) VALUES (2)"))   # uma linha só
        alembic(url, "downgrade", "26a14ac7025d")
        inspect_depois = inspect(create_engine(url))
        assert not TABELAS & set(inspect_depois.get_table_names())
        assert "b7e3a9c41d20" not in alembic(url, "current")
    finally:
        motor.dispose()
