"""Renovação da chave do MCP da Bee (portada do CRM operacional, `integracao_bee/renovacao.py`).

A Bee entrega um PAR: a chave (access token, vale 7 dias, vai no cabeçalho de toda chamada) e o refresh token
(vale 30 dias e é de USO ÚNICO). Renovar = `POST <origem do MCP>/api/auth/api-token/refresh` com
`{"refresh_token": ...}`; a resposta traz um par novo. Reusar um refresh velho faz a Bee REVOGAR o acesso. Por isso:

- um pedido de renovação por vez: `asyncio.Lock` no processo e `pg_advisory_xact_lock` entre processos. Quem pega a
  trava relê a linha: se outro já renovou, usa a chave nova e não gasta o refresh de novo;
- o par novo é gravado cifrado na mesma transação, antes de qualquer outra coisa;
- renova quando a chave vence em menos de 1 dia (antes da chamada) ou quando a Bee respondeu 401 (e então repete a
  chamada uma vez: com 401 a Bee não executou nada, então vale até numa escrita);
- se a renovação antecipada falhar, segue com a chave atual e só tenta de novo depois de 30 minutos;
- nada roda sozinho: a renovação só acontece junto de uma chamada à Bee que alguém fez.
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text

from src.bee.erros import BeeIndisponivel, CredencialRecusada

log = logging.getLogger("src.bee")

CAMINHO_RENOVACAO = "/api/auth/api-token/refresh"
ANTECEDENCIA = timedelta(days=1)
VALIDADE_PRESUMIDA = timedelta(days=7)
ESPERA_APOS_FALHA = timedelta(minutes=30)
CHAVE_TRAVA = 7_120_031_001                # pg_advisory_xact_lock: "renovando a chave da Bee"
ONDE = "Configurações › Integrações › Bee Delivery"

MSG_RECUSADA = ("A Bee recusou a renovação da chave (o refresh token venceu, já foi usado ou foi revogado). "
                f"Gere um novo par de tokens no painel da Bee e grave em {ONDE}.")
MSG_SEM_REFRESH = ("A chave da Bee venceu e não há refresh token gravado para renová-la. Grave o par de tokens "
                   f"em {ONDE}.")


def endereco_renovacao(url_mcp: str) -> str:
    partes = urlsplit(url_mcp or "")
    return f"{partes.scheme}://{partes.netloc}{CAMINHO_RENOVACAO}" if partes.scheme and partes.netloc else ""


def ler_data(v: Any) -> datetime | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00").replace(" ", "T", 1))
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _pegar(d: Any, *chaves: str) -> Any:
    if not isinstance(d, dict):
        return None
    for k in chaves:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def ler_par(corpo: Any, agora: datetime) -> tuple[str, str, datetime | None] | None:
    """(chave, refresh, vence_em) da resposta da Bee. Aceita o par na raiz ou dentro de "data"/"tokens"."""
    for bloco in (corpo, _pegar(corpo, "data"), _pegar(corpo, "tokens")):
        acesso = _pegar(bloco, "access_token", "token", "accessToken")
        renovacao = _pegar(bloco, "refresh_token", "refreshToken")
        if isinstance(acesso, str) and isinstance(renovacao, str) and acesso.strip() and renovacao.strip():
            vence = ler_data(_pegar(bloco, "access_token_expires_at", "expires_at", "expiresAt"))
            if vence is None:
                em = _pegar(bloco, "access_token_expires_in", "expires_in", "expiresIn")
                try:
                    vence = agora + timedelta(seconds=int(em)) if em is not None else None
                except (TypeError, ValueError):
                    vence = None
            return acesso.strip(), renovacao.strip(), vence
    return None


def precisa_renovar(ctx, cfg) -> bool:
    vence = cfg.chave_expira_em
    agora = ctx.agora()
    if not cfg.refresh or vence is None or vence - agora > ANTECEDENCIA:
        return False
    return ctx.nao_renovar_antes_de is None or agora >= ctx.nao_renovar_antes_de


async def executar(ctx, cfg, fazer: Callable[[Any], Awaitable[Any]]) -> Any:
    """Faz a chamada com o cliente da credencial em uso, renovando a chave quando precisa."""
    if precisa_renovar(ctx, cfg):
        try:
            await renovar(ctx, cfg, cfg.chave, antecipada=True)
        except BeeIndisponivel as e:
            # a chave atual ainda vale: segue com ela e tenta renovar de novo mais tarde
            log.warning("não consegui renovar a chave da Bee antes de vencer: %s", e.mensagem)
    try:
        return await fazer(ctx.cliente_para(cfg.url, cfg.chave, cfg.timeout_segundos))
    except CredencialRecusada:
        if not cfg.refresh:
            raise
        recusada = cfg.chave
        nova = await renovar(ctx, cfg, recusada)
        if nova == recusada:
            raise
        return await fazer(ctx.cliente_para(cfg.url, cfg.chave, cfg.timeout_segundos))


async def renovar(ctx, cfg, token_em_uso: str, *, antecipada: bool = False) -> str:
    """Renova se `token_em_uso` ainda é a chave gravada; se outro já renovou, devolve a nova. Atualiza `cfg` (a
    configuração em memória deste pedido). Levanta `BeeIndisponivel` com a explicação quando não dá."""
    async with ctx.trava_renovacao:
        try:
            return await _renovar(ctx, cfg, token_em_uso)
        except BeeIndisponivel:
            if antecipada:
                ctx.nao_renovar_antes_de = ctx.agora() + ESPERA_APOS_FALHA
            raise


async def _renovar(ctx, cfg, token_em_uso: str) -> str:
    from src.bee.config import cifrar, decifrar, dica  # noqa: PLC0415
    from src.bee.modelos import ConfiguracaoBee  # noqa: PLC0415

    s = ctx.fabrica()
    try:
        if s.get_bind().dialect.name == "postgresql":
            s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": CHAVE_TRAVA})
        linha = s.get(ConfiguracaoBee, 1, with_for_update=True)
        if linha is None:
            raise BeeIndisponivel("A ligação com a Bee não está configurada.")
        atual = decifrar(linha.chave_cifrada)
        if atual and atual != token_em_uso:
            log.info("a chave da Bee já tinha sido renovada por outro pedido")
            _aplicar(cfg, atual, decifrar(linha.refresh_cifrado), ler_data(linha.chave_expira_em),
                     ler_data(linha.renovada_em))
            s.rollback()
            return atual
        refresh = decifrar(linha.refresh_cifrado)
        if not refresh:
            raise BeeIndisponivel(MSG_SEM_REFRESH)
        url = endereco_renovacao(linha.url or "")
        if not url:
            raise BeeIndisponivel("Não sei o endereço de renovação da chave da Bee (confira o endereço do MCP).")
        acesso, novo_refresh, vence = await _pedir(ctx, url, refresh)
        agora = ctx.agora()
        vence = vence or agora + VALIDADE_PRESUMIDA
        # grava o par novo ANTES de tudo: o refresh antigo já não vale mais
        linha.chave_cifrada, linha.chave_dica = cifrar(acesso), dica(acesso)
        linha.refresh_cifrado, linha.refresh_dica = cifrar(novo_refresh), dica(novo_refresh)
        linha.chave_expira_em, linha.renovada_em = vence, agora
        try:
            s.commit()
        except Exception:
            log.critical("a Bee entregou uma chave nova, mas não consegui gravá-la: gere um novo par no painel da "
                         "Bee e grave em %s", ONDE)
            raise
    except BaseException:
        s.rollback()
        raise
    finally:
        s.close()
    _aplicar(cfg, acesso, novo_refresh, vence, agora)
    ctx.nao_renovar_antes_de = None
    log.info("chave da Bee renovada; a nova vence em %s", vence.isoformat())
    return acesso


def _aplicar(cfg, chave: str, refresh: str, vence: datetime | None, renovada: datetime | None) -> None:
    cfg.chave, cfg.refresh, cfg.chave_expira_em, cfg.renovada_em = chave, refresh, vence, renovada
    cfg.lembrar_segredos(chave, refresh)


async def _pedir(ctx, url: str, refresh: str) -> tuple[str, str, datetime | None]:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0), transport=ctx.transporte_renovacao,
                                     follow_redirects=False) as c:
            r = await c.post(url, json={"refresh_token": refresh}, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        # o pedido pode ter chegado e a resposta se perdido: o refresh pode ter sido gasto
        raise BeeIndisponivel(f"Não consegui renovar a chave da Bee ({type(e).__name__}). Se continuar falhando, "
                              "gere um novo par de tokens no painel da Bee.") from None
    if 300 <= r.status_code < 400:
        raise BeeIndisponivel(f"Não consegui renovar a chave da Bee: a rede desviou a chamada (HTTP {r.status_code}).")
    if r.status_code in (400, 401, 403, 404, 410, 422):
        raise BeeIndisponivel(MSG_RECUSADA)
    if r.status_code >= 300:
        raise BeeIndisponivel(f"A Bee respondeu com erro ao renovar a chave ({r.status_code}).")
    try:
        par = ler_par(r.json(), ctx.agora())
    except ValueError:
        par = None
    if par is None:
        raise BeeIndisponivel("A Bee respondeu à renovação da chave num formato que não consegui ler. Gere um novo "
                              "par de tokens no painel da Bee.")
    return par
