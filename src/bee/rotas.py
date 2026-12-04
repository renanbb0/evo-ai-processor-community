"""Rotas `/api/v1/bee` (contrato: seção "18. Agente da Bee" do `docs/api.md` do front).

Envelope próprio, com as chaves nulas presentes: `{success: true, data, meta}`; erro `{success: false, error:
{code, message, details}}`. Por isso a montagem do JSON é feita aqui (o `success_response` do processador tira as
chaves nulas) e a classe `RotaBee` converte todo erro das rotas deste pacote para esse formato.

Quem pode: qualquer pessoa autenticada pergunta, vê o histórico e decide ações; só quem administra o CRM lê e grava
a configuração e o registro de chamadas. Agente de IA autenticado por chave de agente não usa estas rotas.
Nenhum GET chama a Bee.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import HTTPException, RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from src.bee import chamadas, config, contexto
from src.bee.contexto import Pessoa
from src.bee.erros import ErroApi

log = logging.getLogger("src.bee")


# ====================================================================== envelope

def resposta(data: Any, meta: dict | None = None, status: int = 200) -> JSONResponse:
    return JSONResponse({"success": True, "data": data, "meta": meta}, status_code=status)


def corpo_de_erro(e: ErroApi) -> dict:
    return {"success": False, "error": {"code": e.codigo, "message": e.mensagem, "details": e.details}}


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
