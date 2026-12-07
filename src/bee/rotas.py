"""Rotas `/api/v1/bee` (contrato: seção "18. Agente da Bee" do `docs/api.md` do front).

Envelope próprio, com as chaves nulas presentes: `{success: true, data, meta}`; erro `{success: false, error:
{code, message, details}}`. Por isso a montagem do JSON é feita aqui (o `success_response` do processador tira as
chaves nulas) e a classe `RotaBee` converte todo erro das rotas deste pacote para esse formato.

Quem pode: qualquer pessoa autenticada pergunta, vê o histórico e decide ações; só quem administra o CRM lê e grava
a configuração e o registro de chamadas. Agente de IA autenticado por chave de agente não usa estas rotas.
Nenhum GET chama a Bee.
"""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from src.bee import acoes, chamadas, config, contexto, servico
from src.bee.contexto import Pessoa
from src.bee.erros import ErroApi, corpo_de_erro

log = logging.getLogger("src.bee")


# ====================================================================== envelope

def resposta(data: Any, meta: dict | None = None, status: int = 200) -> JSONResponse:
    return JSONResponse({"success": True, "data": data, "meta": meta}, status_code=status)


def resposta_de_erro(e: ErroApi) -> JSONResponse:
    return JSONResponse(corpo_de_erro(e), status_code=e.status)


def _de_http(e: HTTPException) -> ErroApi:
    codigos = {401: "UNAUTHORIZED", 403: "FORBIDDEN", 404: "NOT_FOUND", 422: "VALIDATION_ERROR"}
    mensagem = e.detail if isinstance(e.detail, str) else "Não deu para atender o pedido."
    return ErroApi(codigos.get(e.status_code, "ERRO"), mensagem, None, status=e.status_code)


def _de_validacao(e: RequestValidationError) -> ErroApi:
    campos: dict[str, str] = {}
    for erro in e.errors():
        local = [str(p) for p in erro.get("loc", ()) if p not in ("body", "query", "path", "header")]
        campos[".".join(local) or "corpo"] = str(erro.get("msg", "inválido"))
    return ErroApi("VALIDATION_ERROR", "Confira os campos do pedido.", campos)


class RotaBee(APIRoute):
    """Converte ErroApi, HTTPException e erro de validação do FastAPI no envelope do contrato."""

    def get_route_handler(self) -> Callable:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                return await original(request)
            except ErroApi as e:
                return resposta_de_erro(e)
            except RequestValidationError as e:
                return resposta_de_erro(_de_validacao(e))
            except HTTPException as e:
                return resposta_de_erro(_de_http(e))

        return handler


router = APIRouter(prefix="/bee", tags=["bee"], route_class=RotaBee)


# ====================================================================== dependências

def _papel(role: Any) -> str | None:
    if isinstance(role, dict):
        chave = role.get("key") or role.get("name")
        return str(chave).strip().lower() if chave else None
    if isinstance(role, str) and role.strip():
        return role.strip().lower()
    return None


def _token(request: Request) -> tuple[str, str]:
    auth = request.headers.get("authorization", "")
    if auth.startswith("Bearer ") and auth[7:].strip():
        return auth[7:].strip(), "bearer"
    token = request.headers.get("api_access_token") or request.headers.get("api-access-token")
    if token:
        return token.strip(), "api_access_token"
    return "", ""


def pessoa(request: Request) -> Pessoa:
    uc = getattr(request.state, "user_context", None)
    if not isinstance(uc, dict) or not uc:
        raise ErroApi("UNAUTHORIZED", "Entre no CRM para usar o Agente da Bee.")
    if uc.get("is_agent_bot"):
        raise ErroApi("FORBIDDEN", "O Agente da Bee é só para pessoas da equipe.")
    user_id = str(uc.get("user_id") or "").strip()
    token, tipo = _token(request)
    if not user_id or not token:
        raise ErroApi("FORBIDDEN", "Não consegui identificar quem fez o pedido.")
    nome = str(uc.get("display_name") or uc.get("name") or uc.get("email") or "").strip()
    return Pessoa(id=user_id, nome=nome or "Pessoa da equipe", papel=_papel(uc.get("role")), token=token,
                  tipo_token=tipo)


def administradora(p: Pessoa = Depends(pessoa)) -> Pessoa:
    if not p.administradora:
        raise ErroApi("FORBIDDEN", "Só quem administra o CRM pode ver e mudar isto.")
    return p


def sessao() -> Iterator[Session]:
    s = contexto.obter().fabrica()
    try:
        yield s
    finally:
        s.close()


def paginacao(request: Request, *, padrao: int = 20, maximo: int = 50) -> tuple[int, int]:
    erros = {}
    valores = {}
    for campo, inicial, teto in (("pagina", 1, None), ("por_pagina", padrao, maximo)):
        bruto = request.query_params.get(campo)
        if bruto in (None, ""):
            valores[campo] = inicial
            continue
        try:
            v = int(bruto)
        except ValueError:
            erros[campo] = "número inteiro"
            continue
        if v < 1 or (teto is not None and v > teto):
            erros[campo] = f"de 1 a {teto}" if teto else "1 ou mais"
            continue
        valores[campo] = v
    if erros:
        raise ErroApi("VALIDATION_ERROR", "Confira a paginação.", erros)
    return valores["pagina"], valores["por_pagina"]


def meta_lista(pagina: int, por_pagina: int, total: int, **extra: Any) -> dict:
    return {"pagina": pagina, "por_pagina": por_pagina, "total": total, **extra}


async def corpo_json(request: Request) -> Any:
    bruto = await request.body()
    if not bruto.strip():
        return {}
    try:
        return await request.json()
    except ValueError:
        raise ErroApi("VALIDATION_ERROR", "O corpo do pedido não é um JSON válido.", {"corpo": "JSON"}) from None


# ====================================================================== configuração (só administrador)

@router.get("/configuracao")
async def ler_configuracao(p: Pessoa = Depends(administradora), s: Session = Depends(sessao)):
    return resposta(config.serializar(s))


@router.put("/configuracao")
async def gravar_configuracao(request: Request, p: Pessoa = Depends(administradora), s: Session = Depends(sessao)):
    corpo = await corpo_json(request)
    return resposta(config.gravar(s, corpo, p.autor(), contexto.obter().agora()))


@router.post("/configuracao/testar")
async def testar_configuracao(p: Pessoa = Depends(administradora), s: Session = Depends(sessao)):
    return resposta(await config.testar(s, contexto.obter(), p.autor()))


@router.get("/chamadas")
async def listar_chamadas(request: Request, p: Pessoa = Depends(administradora), s: Session = Depends(sessao)):
    pagina, por_pagina = paginacao(request, padrao=50, maximo=100)
    itens, total = chamadas.listar(s, pagina=pagina, por_pagina=por_pagina)
    cfg = config.carregar(s)
    falta = chamadas.segundos_para_reabrir(s, cfg, contexto.obter().agora())
    return resposta(itens, meta_lista(pagina, por_pagina, total, disjuntor_segundos=falta))


# ====================================================================== agente (qualquer pessoa autenticada)

INTERVALO_VIVO = 15.0   # segundos entre os ": ainda aqui" do fluxo (proxy e navegador não fecham a ligação)
_TAREFAS: set[asyncio.Task] = set()   # perguntas em andamento no fluxo (terminam mesmo se a tela fechar)


def _sim(valor: str | None) -> bool:
    return (valor or "").strip().lower() in ("1", "true", "sim", "yes")


def _uuid_ou_422(valor: str | None, campo: str) -> str | None:
    if valor in (None, ""):
        return None
    if not servico._UUID.match(valor.strip()):
        raise ErroApi("VALIDATION_ERROR", "Confira o filtro.", {campo: "UUID"})
    return valor.strip().lower()


@router.get("/agente")
async def estado_do_agente(p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    return resposta(servico.estado(s, contexto.obter()))


@router.post("/agente/perguntas")
async def perguntar(request: Request, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    texto, conversation_id, sessao_id = servico.validar_pergunta(await corpo_json(request))
    pergunta = await servico.perguntar(s, contexto.obter(), p, texto=texto, conversation_id=conversation_id,
                                       sessao_id=sessao_id)
    return resposta(servico.serializar(s, pergunta), status=201)


def _evento(nome: str, dados: Any) -> str:
    return f"event: {nome}\ndata: {json.dumps(dados, ensure_ascii=False)}\n\n"


@router.post("/agente/perguntas/fluxo")
async def perguntar_em_fluxo(request: Request, p: Pessoa = Depends(pessoa)):
    """A mesma pergunta, com os passos chegando enquanto a resposta não fica pronta. O corpo inválido volta como
    422 comum; o que der errado depois de começar vem no `event: erro`, com o corpo de erro do contrato."""
    texto, conversation_id, sessao_id = servico.validar_pergunta(await corpo_json(request))
    ctx = contexto.obter()
    fila: asyncio.Queue = asyncio.Queue()

    async def trabalhar() -> None:
        s = ctx.fabrica()
        try:
            pergunta = await servico.perguntar(
                s, ctx, p, texto=texto, conversation_id=conversation_id, sessao_id=sessao_id,
                aviso=lambda t: fila.put_nowait(("passo", {"texto": t})))
            fila.put_nowait(("resposta", servico.serializar(s, pergunta)))
        except ErroApi as e:
            fila.put_nowait(("erro", corpo_de_erro(e)))
        except Exception as e:  # defeito: a tela recebe um erro em vez de ficar esperando
            log.error("o Agente da Bee falhou numa pergunta em fluxo: %s", type(e).__name__)
            fila.put_nowait(("erro", corpo_de_erro(ErroApi(
                "ERRO_INTERNO", "O agente não conseguiu responder. Tente de novo.", status=500))))
        finally:
            s.close()

    tarefa = asyncio.create_task(trabalhar())
    _TAREFAS.add(tarefa)
    tarefa.add_done_callback(_TAREFAS.discard)

    async def eventos() -> AsyncIterator[str]:
        while True:
            try:
                nome, dados = await asyncio.wait_for(fila.get(), timeout=INTERVALO_VIVO)
            except asyncio.TimeoutError:
                yield ": ainda aqui\n\n"
                continue
            yield _evento(nome, dados)
            if nome in ("resposta", "erro"):
                return

    return StreamingResponse(eventos(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/agente/perguntas")
async def historico(request: Request, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    pagina, por_pagina = paginacao(request, padrao=20, maximo=50)
    conversation_id = _uuid_ou_422(request.query_params.get("conversation_id"), "conversation_id")
    itens, total = servico.listar(s, conversation_id=conversation_id,
                                  user_id=p.id if _sim(request.query_params.get("minhas")) else None,
                                  pagina=pagina, por_pagina=por_pagina)
    return resposta(itens, meta_lista(pagina, por_pagina, total))


@router.get("/agente/sessoes")
async def sessoes(request: Request, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    pagina, por_pagina = paginacao(request, padrao=20, maximo=50)
    conversation_id = _uuid_ou_422(request.query_params.get("conversation_id"), "conversation_id")
    itens, total = servico.listar_sessoes(s, user_id=p.id, conversation_id=conversation_id, pagina=pagina,
                                          por_pagina=por_pagina)
    return resposta(itens, meta_lista(pagina, por_pagina, total))


@router.get("/agente/sessoes/{sessao_id}")
async def uma_sessao(sessao_id: str, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    return resposta(servico.obter_sessao(s, user_id=p.id, sessao_id=sessao_id.strip().lower()))


@router.post("/agente/perguntas/{pergunta_id}/aplicar-enriquecimento")
async def aplicar_enriquecimento(pergunta_id: str, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    return resposta(await servico.aplicar_enriquecimento(s, contexto.obter(), p, pergunta_id.strip()))


# ====================================================================== ações (qualquer pessoa autenticada)

@router.get("/acoes")
async def listar_acoes(request: Request, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    pagina, por_pagina = paginacao(request, padrao=20, maximo=50)
    conversation_id = _uuid_ou_422(request.query_params.get("conversation_id"), "conversation_id")
    situacao = (request.query_params.get("situacao") or "").strip() or None
    if situacao is not None and situacao not in acoes.SITUACOES:
        raise ErroApi("VALIDATION_ERROR", "Confira o filtro.", {"situacao": " | ".join(acoes.SITUACOES)})
    itens, total = acoes.listar(s, conversation_id=conversation_id, situacao=situacao, pagina=pagina,
                                por_pagina=por_pagina)
    return resposta(itens, meta_lista(pagina, por_pagina, total))


@router.get("/acoes/{acao_id}")
async def uma_acao(acao_id: str, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    return resposta(acoes.obter(s, acao_id.strip()))


@router.post("/acoes/{acao_id}/confirmar")
async def confirmar_acao(acao_id: str, request: Request, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    """A única rota que escreve na Bee. A mesma `Idempotency-Key` devolve a mesma resposta, sem tocar na Bee."""
    status, corpo = await acoes.confirmar(s, contexto.obter(), p, acao_id.strip(),
                                          request.headers.get("idempotency-key"))
    return JSONResponse(corpo, status_code=status)


@router.post("/acoes/{acao_id}/cancelar")
async def cancelar_acao(acao_id: str, p: Pessoa = Depends(pessoa), s: Session = Depends(sessao)):
    return resposta(await acoes.cancelar(s, contexto.obter(), p, acao_id.strip()))
