"""O ÚNICO lugar que chama a Bee. Em toda chamada:

1. lista fechada: ferramenta fora de `ferramentas.py` não sai do CRM;
2. disjuntor: depois de N falhas seguidas, recusa por um tempo sem nem tentar (a Bee fora do ar não pode derrubar
   o CRM nem ser martelada). A recusa também fica no registro;
3. registro: toda chamada vira uma linha em `bee_chamadas` com autor e hora, sem token e sem corpo; o erro passa
   pelo filtro de segredos;
4. a chave: renovada antes de vencer, ou depois de um 401, com uma repetição só (`renovacao.executar`).

O estado do disjuntor sai do próprio registro (as últimas N chamadas que contam), então vale entre processos e
sobrevive a reinício. "Não encontrado", recusa de regra da Bee e 429 (`limite`) não abrem o disjuntor.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.bee import renovacao
from src.bee.config import ConfigBee
from src.bee.erros import (
    BeeIndisponivel,
    BeeNaoConfigurada,
    BeeRecusou,
    LimiteDaBee,
    NaoEncontradoNaBee,
    limpar,
)
from src.bee.ferramentas import LISTAR_FERRAMENTAS, natureza as natureza_de
from src.bee.modelos import ChamadaBee

log = logging.getLogger("src.bee")

RESULTADOS_QUE_CONTAM = ("ok", "nao_encontrado", "recusada_pela_bee", "falha")
MSG_NAO_CONFIGURADA = ("A ligação com a Bee não está configurada. Quem administra o CRM grava o endereço e a chave "
                       "do MCP em Configurações › Integrações › Bee Delivery.")


def _com_fuso(d: datetime) -> datetime:
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def segundos_para_reabrir(s: Session, cfg: ConfigBee, agora: datetime) -> int:
    """0 se o disjuntor está fechado; senão, quantos segundos faltam para deixar uma chamada de teste passar."""
    ultimas = s.execute(
        select(ChamadaBee.resultado, ChamadaBee.em).where(ChamadaBee.resultado.in_(RESULTADOS_QUE_CONTAM))
        .order_by(ChamadaBee.id.desc()).limit(cfg.disjuntor_falhas)
    ).all()
    if len(ultimas) < cfg.disjuntor_falhas or any(r != "falha" for r, _ in ultimas):
        return 0
    reabre_em = _com_fuso(ultimas[0][1]) + timedelta(seconds=cfg.disjuntor_segundos)
    falta = (reabre_em - agora).total_seconds()
    if falta <= 0:
        return 0
    return int(falta) + (1 if falta % 1 else 0)


def _registrar(s: Session, ctx, cfg: ConfigBee, *, ferramenta: str, natureza: str, resultado: str,
               duracao_ms: int, autor: dict, alvo_id: str | None, acao_id: str | None, erro: str | None) -> None:
    s.add(ChamadaBee(
        em=ctx.agora(), ferramenta=ferramenta, natureza=natureza, resultado=resultado, duracao_ms=duracao_ms,
        autor=autor, alvo_id=(str(alvo_id)[:80] if alvo_id is not None else None), acao_id=acao_id,
        erro=limpar(erro, cfg.segredos)[:300] if erro else None))
    s.commit()  # o registro não pode se perder se o pedido depois falhar


async def _executar(s: Session, ctx, cfg: ConfigBee, *, ferramenta: str, autor: dict, alvo_id: str | None,
                    acao_id: str | None, ignorar_disjuntor: bool, fazer: Callable[[Any], Awaitable[Any]]) -> Any:
    natureza = natureza_de(ferramenta)   # ValueError: fora da lista fechada, nem registra
    if not cfg.configurada:
        raise BeeNaoConfigurada(MSG_NAO_CONFIGURADA)
    comum = dict(ferramenta=ferramenta, natureza=natureza, autor=autor, alvo_id=alvo_id, acao_id=acao_id)

    if not ignorar_disjuntor:
        falta = segundos_para_reabrir(s, cfg, ctx.agora())
        if falta:
            msg = f"A Bee está com muitas falhas seguidas; o CRM vai parar de tentar por mais {falta} s."
            _registrar(s, ctx, cfg, resultado="disjuntor_aberto", duracao_ms=0, erro=msg, **comum)
            raise BeeIndisponivel(msg)

    inicio = time.monotonic()
    try:
        resposta = await renovacao.executar(ctx, cfg, fazer)
    except NaoEncontradoNaBee as e:
        _registrar(s, ctx, cfg, resultado="nao_encontrado", duracao_ms=_ms(inicio), erro=e.mensagem, **comum)
        raise
    except BeeRecusou as e:
        _registrar(s, ctx, cfg, resultado="recusada_pela_bee", duracao_ms=_ms(inicio), erro=e.mensagem, **comum)
        raise
    except LimiteDaBee as e:
        # a Bee está no ar, só pediu para ir mais devagar: não conta para o disjuntor
        _registrar(s, ctx, cfg, resultado="limite", duracao_ms=_ms(inicio), erro=e.mensagem, **comum)
        log.warning("a Bee limitou as chamadas em %s", ferramenta)
        raise
    except BeeIndisponivel as e:
        _registrar(s, ctx, cfg, resultado="falha", duracao_ms=_ms(inicio), erro=e.mensagem, **comum)
        log.warning("Bee indisponível em %s: %s", ferramenta, limpar(e.mensagem, cfg.segredos))
        raise
    except Exception as e:  # defeito do cliente: conta como falha e não vaza detalhe
        _registrar(s, ctx, cfg, resultado="falha", duracao_ms=_ms(inicio),
                   erro=f"erro inesperado ({type(e).__name__})", **comum)
        log.error("erro inesperado ao chamar a Bee (%s): %s", ferramenta, type(e).__name__)
        raise BeeIndisponivel("Erro inesperado ao falar com a Bee.") from None
    _registrar(s, ctx, cfg, resultado="ok", duracao_ms=_ms(inicio), erro=None, **comum)
    return resposta


async def chamar(s: Session, ctx, cfg: ConfigBee, *, ferramenta: str, argumentos: dict[str, Any], autor: dict,
                 alvo_id: str | None = None, acao_id: str | None = None, ignorar_disjuntor: bool = False) -> Any:
    """Chama uma ferramenta da Bee com disjuntor, renovação da chave e registro. `autor` é quem causou."""
    if ferramenta == LISTAR_FERRAMENTAS:
        raise ValueError("tools/list não é ferramenta: use listar_ferramentas")

    async def fazer(cliente: Any) -> Any:
        return await cliente.chamar(ferramenta, argumentos)

    return await _executar(s, ctx, cfg, ferramenta=ferramenta, autor=autor, alvo_id=alvo_id, acao_id=acao_id,
                           ignorar_disjuntor=ignorar_disjuntor, fazer=fazer)


async def listar_ferramentas(s: Session, ctx, cfg: ConfigBee, *, autor: dict,
                             ignorar_disjuntor: bool = False) -> list[str]:
    """Os nomes das ferramentas que a chave tem (`tools/list`). Só o teste da configuração usa."""

    async def fazer(cliente: Any) -> list[str]:
        return await cliente.listar_ferramentas()

    return await _executar(s, ctx, cfg, ferramenta=LISTAR_FERRAMENTAS, autor=autor, alvo_id=None, acao_id=None,
                           ignorar_disjuntor=ignorar_disjuntor, fazer=fazer)


def _ms(inicio: float) -> int:
    return int((time.monotonic() - inicio) * 1000)


# ====================================================================== estado e registro para as telas

def estado(s: Session, cfg: ConfigBee, agora: datetime) -> dict:
    """Só olha o registro. NÃO chama a Bee."""
    ultima = s.execute(select(ChamadaBee).order_by(ChamadaBee.id.desc()).limit(1)).scalar_one_or_none()
    que_conta = s.execute(select(ChamadaBee.resultado).where(ChamadaBee.resultado.in_(RESULTADOS_QUE_CONTAM))
                          .order_by(ChamadaBee.id.desc()).limit(1)).scalar_one_or_none()
    ultimo_erro = None
    if ultima is not None and ultima.resultado in ("falha", "limite", "disjuntor_aberto"):
        ultimo_erro = ultima.erro or "A Bee não respondeu."
    return {
        "configurada": cfg.configurada,
        "conectada": None if que_conta is None else que_conta != "falha",
        "disjuntor_segundos": segundos_para_reabrir(s, cfg, agora),
        "ultima_chamada_em": None if ultima is None else _com_fuso(ultima.em).isoformat(),
        "ultimo_erro": ultimo_erro,
    }


def serializar(c: ChamadaBee) -> dict:
    autor = c.autor if isinstance(c.autor, dict) else None
    return {
        "id": str(c.id), "em": _com_fuso(c.em).isoformat(), "ferramenta": c.ferramenta, "natureza": c.natureza,
        "resultado": c.resultado, "duracao_ms": int(c.duracao_ms or 0),
        "autor": {"id": str(autor.get("id") or ""), "nome": autor.get("nome") or ""} if autor else None,
        "alvo_id": c.alvo_id, "erro": c.erro,
    }


def listar(s: Session, *, pagina: int, por_pagina: int) -> tuple[list[dict], int]:
    from sqlalchemy import func  # noqa: PLC0415

    total = s.execute(select(func.count()).select_from(ChamadaBee)).scalar_one()
    linhas = s.execute(select(ChamadaBee).order_by(ChamadaBee.id.desc())
                       .limit(por_pagina).offset((pagina - 1) * por_pagina)).scalars().all()
    return [serializar(c) for c in linhas], total
