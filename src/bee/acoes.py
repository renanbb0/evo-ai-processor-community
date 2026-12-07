"""Ações do Agente da Bee na Bee, sempre em dois tempos (portado do CRM operacional, `integracao_bee/servico.py`:
`pedir`, `confirmar` e `cancelar`).

1. `propor` (pela pergunta, dentro de uma conversa): confere os parâmetros, faz UMA leitura na Bee para montar o
   "antes → depois" e grava a ação em `aguardando_confirmacao`. Nada muda na Bee.
2. `confirmar` (rota com `Idempotency-Key`): toma a ação (vira `executando`; o commit fecha a porta para um segundo
   clique), relê a Bee, confere que ela ainda está como no resumo e só então escreve, UMA vez. Escrita que pode ter
   chegado à Bee nunca é repetida sozinha. A resposta fica guardada com a chave: a mesma chave devolve a mesma
   resposta, sem tocar na Bee.
3. `cancelar`: encerra a ação que ainda aguarda.

Cada mudança de estado deixa uma nota interna na conversa ("Agente da Bee: … · confirmado por Fulana"), pela API do
CRM com o token de quem decidiu. A nota é o histórico na linha do tempo: se o CRM não aceitar, a ação segue e o
problema fica no log.
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.bee import chamadas, config, crm
from src.bee.config import iso
from src.bee.contexto import ContextoBee, Pessoa
from src.bee.erros import (BeeIndisponivel, BeeRecusou, ErroApi, NaoEncontradoNaBee, corpo_de_erro, limpar,
                           validacao)
from src.bee.ferramentas import (CAMPOS_CADASTRO, DESTINO_DE_MUDANCA, FERRAMENTA_POR_TIPO, LIMITE_ANOTACAO_LOJA,
                                 RECEBEDORES, ROTULO_ACAO, ROTULO_CAMPO_CADASTRO, ROTULO_STATUS_PEDIDO,
                                 STATUS_ENCERRADOS, TIPOS_DE_PEDIDO, argumentos_de_escrita)
from src.bee.leituras import Contato, Execucao, Falha, PedidoInvalido, Resultado
from src.bee.modelos import AcaoBee
from src.bee.normalizacao import Leitura

log = logging.getLogger("src.bee")

SITUACOES = ("aguardando_confirmacao", "executando", "concluida", "falhou", "cancelada")
TRANSICOES = {
    "aguardando_confirmacao": {"executando", "cancelada"},
    "executando": {"concluida", "falhou", "aguardando_confirmacao"},
}
PARAMETROS_TEXTO = ("pedido_codigo", "loja_id_bee", "entregador_id_bee", "status_destino", "motivo", "texto",
                    "recebedor_tipo", "recebedor_nome")
LIMITE_CHAVE = 200
SO_NA_CONVERSA = ("Para mudar algo na Bee, abra a conversa do contato e peça por lá: a ação fica registrada na "
                  "conversa e só acontece depois que uma pessoa confirma.")
_UUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


class _Recusa(Exception):
    """O resumo não pôde ser montado (ex.: pedido já finalizado). Nada é criado e nada muda na Bee."""


def _rotulo_status(codigo: str | None) -> str | None:
    return ROTULO_STATUS_PEDIDO.get(codigo) if codigo else None


def _minuscula(titulo: str) -> str:
    return titulo[:1].lower() + titulo[1:]


# ====================================================================== parâmetros

def conferir(tipo: Any, parametros: Any) -> tuple[str, dict]:
    """O que veio do comando ou da IA é dado: só passa o que está no vocabulário e no formato do contrato."""
    if tipo not in FERRAMENTA_POR_TIPO:
        raise PedidoInvalido("Tipo de ação desconhecido.")
    if not isinstance(parametros, dict):
        raise PedidoInvalido("Os parâmetros da ação vieram fora do formato.")
    p: dict[str, Any] = {}
    for campo in PARAMETROS_TEXTO:
        v = parametros.get(campo)
        if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip():
            p[campo] = str(v).strip()
    cadastro = parametros.get("cadastro")
    if isinstance(cadastro, dict):
        fora = sorted(str(c) for c in cadastro if c not in CAMPOS_CADASTRO)
        if fora and tipo == "atualizar_cadastro_entregador":
            # "situacao", "status", "ativo"...: sumir calado faria a Bee responder "falta um campo"
            raise PedidoInvalido(f"Estes campos não mudam pelo CRM: {', '.join(fora)}. A situação do cadastro (ativo "
                                 "ou inativo) só muda no painel da Bee. Pelo CRM mudam só: "
                                 + ", ".join(CAMPOS_CADASTRO) + ".")
        limpo = {c: str(v).strip() for c, v in cadastro.items()
                 if c in CAMPOS_CADASTRO and isinstance(v, (str, int)) and not isinstance(v, bool) and str(v).strip()}
        if limpo:
            p["cadastro"] = limpo
    return tipo, p


def validar(tipo: str, p: dict[str, Any], contato: Contato) -> dict[str, Any]:
    """Confere e completa os parâmetros do tipo (o nº da Bee do contato da conversa entra quando falta)."""
    p = dict(p)
    erros: list[str] = []

    def exigir(campo: str, msg: str) -> None:
        v = p.get(campo)
        if v is None or (isinstance(v, str) and not v.strip()):
            erros.append(msg)

    if tipo in TIPOS_DE_PEDIDO:
        exigir("pedido_codigo", "diga o código do pedido")
        if tipo == "mudar_status_pedido" and p.get("status_destino") not in DESTINO_DE_MUDANCA:
            erros.append("diga um status que aceita mudança por aqui (10, 20, 25, 28, 30, 35 ou 40)")
        if tipo == "cancelar_pedido":
            exigir("motivo", "o cancelamento pede um motivo")
        if tipo == "finalizar_pedido":
            if isinstance(p.get("recebedor_tipo"), str):        # a IA pode mandar "Porteiro"
                p["recebedor_tipo"] = p["recebedor_tipo"].strip().lower()
            if p.get("recebedor_tipo") not in RECEBEDORES:
                erros.append("diga quem recebeu: cliente, porteiro, vizinho ou outro")
            exigir("recebedor_nome", "diga o nome de quem recebeu")
    else:
        if tipo in ("anotar_entregador", "atualizar_cadastro_entregador", "bloquear_entregador_loja",
                    "desbloquear_entregador_loja"):
            if not p.get("entregador_id_bee") and contato.tipo == "entregador" and contato.id_bee:
                p["entregador_id_bee"] = contato.id_bee
            exigir("entregador_id_bee", "o contato não tem nº da Bee vinculado; informe o entregador")
        if tipo == "anotar_loja":
            if not p.get("loja_id_bee") and contato.tipo == "loja" and contato.id_bee:
                p["loja_id_bee"] = contato.id_bee
            exigir("loja_id_bee", "o contato não tem nº da Bee vinculado; informe a loja")
        if tipo in ("anotar_entregador", "anotar_loja"):
            exigir("texto", "escreva a anotação")
        if tipo == "anotar_loja" and len(p.get("texto") or "") > LIMITE_ANOTACAO_LOJA:
            erros.append(f"a anotação da loja cabe em {LIMITE_ANOTACAO_LOJA} caracteres")
        if tipo in ("bloquear_entregador_loja", "desbloquear_entregador_loja"):
            exigir("loja_id_bee", "diga para qual loja")
        if tipo == "bloquear_entregador_loja":
            exigir("motivo", "o bloqueio pede um motivo")
        if tipo == "atualizar_cadastro_entregador" and not p.get("cadastro"):
            erros.append("diga ao menos um campo para mudar")
    if erros:
        raise PedidoInvalido("Os dados da ação estão incompletos: " + "; ".join(erros) + ".")
    return p


def alvo_da_leitura(tipo: str, p: dict) -> tuple[str, str]:
    if tipo in TIPOS_DE_PEDIDO:
        return "pedido", p["pedido_codigo"]
    if tipo == "anotar_loja":
        return "loja", p["loja_id_bee"]
    return "entregador", p["entregador_id_bee"]


def montar_resumo(tipo: str, p: dict, leitura: Leitura) -> tuple[str, dict, dict]:
    """(título, resumo "antes → depois", estado que a Bee tinha). O estado é conferido de novo ao confirmar."""
    nome = leitura.nome
    if tipo in TIPOS_DE_PEDIDO:
        codigo, antes = p["pedido_codigo"], leitura.status_pedido
        if antes in STATUS_ENCERRADOS:
            raise _Recusa(f"O pedido {codigo} já está {ROTULO_STATUS_PEDIDO[antes].lower()}.")
        loja = (leitura.dados.get("loja") or {}).get("nome")
        destino = {"liberar_pedido": "28", "voltar_para_busca": "10", "iniciar_entrega": "30",
                   "cancelar_pedido": "60", "finalizar_pedido": "50"}.get(tipo) or p.get("status_destino")
        titulo = {
            "liberar_pedido": f"Liberar o pedido {codigo}" + (f" na {loja}" if loja else ""),
            "voltar_para_busca": f"Voltar o pedido {codigo} para a busca de entregador",
            "iniciar_entrega": f"Iniciar a entrega do pedido {codigo}",
            "mudar_status_pedido": f"Mudar o status do pedido {codigo}",
            "cancelar_pedido": f"Cancelar o pedido {codigo}",
            "finalizar_pedido": f"Finalizar o pedido {codigo}",
        }[tipo]
        mudancas = [{"campo": "Status", "antes": _rotulo_status(antes), "depois": _rotulo_status(destino)}]
        entregador = leitura.dados.get("entregador")
        if tipo == "voltar_para_busca" and entregador:
            mudancas.append({"campo": "Entregador", "antes": entregador.get("nome") or entregador.get("id_bee"),
                             "depois": None})
        if tipo == "cancelar_pedido":
            mudancas.append({"campo": "Motivo", "antes": None, "depois": p["motivo"]})
        if tipo == "finalizar_pedido":
            mudancas.append({"campo": "Recebido por", "antes": None,
                             "depois": f'{p["recebedor_nome"]} ({p["recebedor_tipo"]})'})
        return (titulo, {"alvo": {"tipo": "pedido", "id_bee": codigo}, "mudancas": mudancas},
                {"status": antes, "entregador_id": leitura.entregador_id})
    if tipo == "anotar_loja":
        return (f"Anotar na ficha da loja {nome or p['loja_id_bee']}",
                {"alvo": {"tipo": "loja", "id_bee": p["loja_id_bee"]},
                 "mudancas": [{"campo": "Anotação", "antes": None, "depois": p["texto"]}]},
                {"situacao": leitura.situacao})
    id_ = p["entregador_id_bee"]
    alvo = {"tipo": "entregador", "id_bee": id_}
    quem = nome or id_
    if tipo == "anotar_entregador":
        return (f"Anotar na ficha de {quem}", {"alvo": alvo, "mudancas": [
            {"campo": "Anotação", "antes": None, "depois": p["texto"]}]}, {"situacao": leitura.situacao})
    if tipo == "atualizar_cadastro_entregador":
        mudancas, atuais = [], {}
        for campo, novo in p["cadastro"].items():
            antes = leitura.cadastro.get(campo)
            if antes == novo:
                continue
            atuais[campo] = antes
            mudancas.append({"campo": ROTULO_CAMPO_CADASTRO[campo], "antes": antes, "depois": novo})
        if not mudancas:
            raise _Recusa("Os dados enviados já são os que a Bee tem. Não há o que mudar.")
        return (f"Atualizar o cadastro de {quem}", {"alvo": alvo, "mudancas": mudancas},
                {"campos": atuais, "situacao": leitura.situacao})
    loja = p["loja_id_bee"]
    if tipo == "bloquear_entregador_loja":
        return (f"Bloquear {quem} para a loja {loja}", {"alvo": alvo, "mudancas": [
            {"campo": f"Acesso à loja {loja}", "antes": "liberado", "depois": "bloqueado"},
            {"campo": "Motivo", "antes": None, "depois": p["motivo"]}]}, {"situacao": leitura.situacao})
    mudancas = [{"campo": f"Acesso à loja {loja}", "antes": "bloqueado", "depois": "liberado"}]
    return f"Desbloquear {quem} para a loja {loja}", {"alvo": alvo, "mudancas": mudancas}, {"situacao": leitura.situacao}


def diferencas(tipo: str, esperado: dict, leitura: Leitura) -> list[dict]:
    """O que mudou na Bee entre o resumo e a confirmação. Lista vazia = pode executar."""
    d: list[dict] = []
    if tipo in TIPOS_DE_PEDIDO:
        if leitura.status_pedido != esperado.get("status"):
            d.append({"campo": "Status", "antes": _rotulo_status(esperado.get("status")),
                      "depois": _rotulo_status(leitura.status_pedido)})
        if leitura.entregador_id != esperado.get("entregador_id"):
            d.append({"campo": "Entregador", "antes": esperado.get("entregador_id"), "depois": leitura.entregador_id})
        return d
    if "situacao" in esperado and leitura.situacao != esperado["situacao"]:
        d.append({"campo": "Situação", "antes": esperado["situacao"], "depois": leitura.situacao})
    for campo, antes in (esperado.get("campos") or {}).items():
        if leitura.cadastro.get(campo) != antes:
            d.append({"campo": ROTULO_CAMPO_CADASTRO[campo], "antes": antes, "depois": leitura.cadastro.get(campo)})
    return d


# ====================================================================== estado e nota interna

def _mudar(a: AcaoBee, nova: str, agora, **campos: Any) -> None:
    """ÚNICO caminho que muda a situação de uma ação: confere a transição."""
    if nova not in TRANSICOES.get(a.situacao, set()):
        raise ErroApi("ACAO_INDISPONIVEL", "Esta ação não pode mais mudar de situação.",
                      {"acao_id": a.id, "situacao": a.situacao})
    a.situacao, a.atualizada_em = nova, agora
    for k, v in campos.items():
        setattr(a, k, v)


async def anotar(cliente: Any, conversation_id: str | None, texto: str) -> None:
    """Nota interna na conversa (só a equipe vê). Se o CRM não aceitar, a ação segue: o problema fica no log."""
    if not conversation_id or cliente is None:
        return
    try:
        await cliente.nota_interna(conversation_id, texto)
    except ErroApi as e:
        log.warning("a nota interna da ação do Agente da Bee não foi gravada: %s", e.codigo)


def serializar(a: AcaoBee) -> dict:
    return {
        "id": a.id, "tipo": a.tipo, "titulo": a.titulo, "situacao": a.situacao,
        "conversation_id": a.conversation_id, "contact_id": a.contact_id, "parametros": a.parametros or {},
        "resumo": a.resumo, "erro": a.erro, "pedida_por": a.pedida_por, "pedida_em": iso(a.pedida_em),
        "decidida_por": a.decidida_por, "decidida_em": iso(a.decidida_em),
    }


# ====================================================================== 1º tempo: propor (pela pergunta)

async def propor(x: Execucao, tipo: Any, parametros: Any) -> Resultado:
    """Cria o cartão da ação. A única chamada à Bee é UMA leitura, para o "antes → depois". Levanta
    `PedidoInvalido` (fora de conversa, dado faltando) ou `Falha` (Bee fora do ar)."""
    if x.conversa_id is None or x.contato is None:
        raise PedidoInvalido(SO_NA_CONVERSA)
    tipo, p = conferir(tipo, parametros)
    if tipo not in x.cfg.acoes_liberadas:
        return Resultado(f"A ação “{ROTULO_ACAO.get(tipo, tipo)}” está desligada neste CRM. Quem administra pode "
                         "ligá-la em Configurações › Integrações › Bee Delivery. Nada mudou na Bee.", [], [],
                         {"acao": None, "desligada": True})
    p = validar(tipo, p, x.contato)
    acao_id = str(uuid.uuid4())
    alvo, id_bee = alvo_da_leitura(tipo, p)
    try:
        leitura, erro = await x.ler(alvo, id_bee, acao_id=acao_id)
    except Falha as e:
        raise Falha(f"{e.mensagem} Nada mudou na Bee.") from None
    if leitura is None:
        return Resultado(f"Não preparei a ação. {erro} Nada mudou na Bee.", [], [], {"acao": None, "erro": erro},
                         achou=False)
    try:
        titulo, resumo, esperado = montar_resumo(tipo, p, leitura)
    except _Recusa as r:
        return Resultado(f"Não preparei a ação. {r} Nada mudou na Bee.", [], [], {"acao": None, "erro": str(r)},
                         achou=False)
    agora = x.ctx.agora()
    a = AcaoBee(id=acao_id, tipo=tipo, titulo=titulo, situacao="aguardando_confirmacao",
                conversation_id=x.conversa_id, contact_id=x.contato.id, parametros=p, resumo=resumo,
                estado_esperado=esperado, pedida_por=x.autor, pedida_em=agora, atualizada_em=agora)
    x.s.add(a)
    x.s.commit()
    x.acao = a
    await anotar(x.crm, a.conversation_id,
                 f"Agente da Bee: preparou “{titulo}” · pedido por {x.pessoa.nome}. Nada mudou na Bee ainda.")
    return Resultado(f"Preparei: {titulo}. Nada mudou na Bee ainda: confira o resumo e confirme.", [], [],
                     {"acao": titulo, "situacao": "aguardando a confirmação de uma pessoa"})


# ====================================================================== 2º tempo: confirmar e cancelar (rotas)

def _travar(s: Session, acao_id: str) -> AcaoBee:
    a = None
    if _UUID.match(acao_id or ""):
        a = s.execute(select(AcaoBee).where(AcaoBee.id == acao_id.lower()).with_for_update()
                      .execution_options(populate_existing=True)).scalar_one_or_none()
    if a is None:
        raise ErroApi("NOT_FOUND", "Ação não encontrada.")
    return a


def _indisponivel(a: AcaoBee) -> ErroApi:
    return ErroApi("ACAO_INDISPONIVEL", "Esta ação já foi decidida.", {"acao_id": a.id, "situacao": a.situacao})


async def confirmar(s: Session, ctx: ContextoBee, pessoa: Pessoa, acao_id: str,
                    chave: str | None) -> tuple[int, dict]:
    """A ÚNICA função que altera a Bee. Devolve (status HTTP, corpo) e guarda os dois com a chave: a mesma chave
    devolve a mesma resposta, sem tocar na Bee. Erros que não escrevem nada (409, 422, a Bee fora do ar na
    releitura) saem como `ErroApi` e não ficam guardados: dá para confirmar de novo."""
    chave = (chave or "").strip()
    if not chave:
        raise validacao("Falta a chave de idempotência.", {"Idempotency-Key": "obrigatório"})
    if len(chave) > LIMITE_CHAVE:
        raise validacao("A chave de idempotência é longa demais.", {"Idempotency-Key": f"até {LIMITE_CHAVE}"})
    cfg = config.carregar(s)
    a = _travar(s, acao_id)
    if a.chave_idempotencia == chave and a.resposta_confirmacao:
        s.rollback()
        guardada = a.resposta_confirmacao
        return int(guardada["status"]), guardada["corpo"]
    if a.situacao != "aguardando_confirmacao":
        s.rollback()
        raise _indisponivel(a)
    if a.tipo not in cfg.acoes_liberadas:
        s.rollback()
        raise ErroApi("ACAO_DESLIGADA", f"A ação “{ROTULO_ACAO.get(a.tipo, a.tipo)}” foi desligada neste CRM depois "
                      "de preparada. Nada mudou na Bee.", {"acao_id": a.id, "tipo": a.tipo})
    agora = ctx.agora()
    autor = pessoa.autor()
    _mudar(a, "executando", agora, decidida_por=autor, decidida_em=agora, chave_idempotencia=chave,
           resposta_confirmacao=None)
    s.commit()   # um segundo clique, com outra chave, agora recebe 409

    cliente = crm.criar(ctx, pessoa)

    def voltar_a_aguardar() -> None:
        _mudar(a, "aguardando_confirmacao", ctx.agora(), decidida_por=None, decidida_em=None, chave_idempotencia=None)
        s.commit()

    x = Execucao(s=s, ctx=ctx, cfg=cfg, pessoa=pessoa, crm=cliente, limite=1)
    alvo, id_bee = alvo_da_leitura(a.tipo, a.parametros or {})
    try:
        leitura, erro = await x.ler(alvo, id_bee, acao_id=a.id)
    except Falha as e:
        voltar_a_aguardar()   # não deu para conferir a Bee: nada foi enviado, dá para tentar de novo
        raise ErroApi("BEE_INDISPONIVEL", f"{e.mensagem} Nada foi enviado à Bee; dá para confirmar de novo.",
                      {"acao_id": a.id}) from None
    if leitura is None:
        return await _encerrar(s, ctx, cliente, pessoa, a, "falhou", 200, erro=f"{erro} Nada mudou na Bee.")
    dif = diferencas(a.tipo, a.estado_esperado or {}, leitura)
    if dif:
        voltar_a_aguardar()
        resumo = "; ".join(f"{d['campo']}: {d['antes'] or '—'} → {d['depois'] or '—'}" for d in dif)
        await anotar(cliente, a.conversation_id, f"Agente da Bee: {_minuscula(a.titulo)} · não foi feito: a Bee "
                     f"mudou depois do resumo ({resumo}). Nada mudou na Bee.")
        raise ErroApi("ESTADO_BEE_MUDOU", "A Bee já não está como no resumo. Nada foi feito. Cancele esta ação e "
                      "peça de novo.", {"acao_id": a.id, "diferencas": dif})
    try:
        await chamadas.chamar(s, ctx, cfg, ferramenta=FERRAMENTA_POR_TIPO[a.tipo],
                              argumentos=argumentos_de_escrita(a.tipo, a.parametros or {}), autor=autor,
                              alvo_id=id_bee, acao_id=a.id)
    except (BeeRecusou, NaoEncontradoNaBee) as e:
        return await _encerrar(s, ctx, cliente, pessoa, a, "falhou", 200,
                               erro=f"A Bee recusou: {limpar(e.mensagem, cfg.segredos)[:300]} Nada mudou.")
    except BeeIndisponivel as e:
        aviso = (" Não sei se a mudança chegou à Bee: confira lá antes de pedir de novo." if e.incerto
                 else " Nada mudou.")
        erro_bee = limpar(e.mensagem, cfg.segredos)[:300] + aviso
        return await _encerrar(s, ctx, cliente, pessoa, a, "falhou", 502, erro=erro_bee)
    return await _encerrar(s, ctx, cliente, pessoa, a, "concluida", 200, executada_em=ctx.agora())


async def _encerrar(s: Session, ctx: ContextoBee, cliente: Any, pessoa: Pessoa, a: AcaoBee, nova: str, status: int,
                    *, erro: str | None = None, executada_em=None) -> tuple[int, dict]:
    _mudar(a, nova, ctx.agora(), erro=erro, executada_em=executada_em)
    if status == 200:
        corpo = {"success": True, "data": serializar(a), "meta": None}
    else:
        corpo = corpo_de_erro(ErroApi("BEE_INDISPONIVEL", erro or "A Bee não respondeu.", {"acao_id": a.id}))
    a.resposta_confirmacao = {"status": status, "corpo": corpo}
    s.commit()
    if nova == "concluida":
        nota = f"Agente da Bee: {_minuscula(a.titulo)} · confirmado por {pessoa.nome}. Feito na Bee."
    else:
        nota = f"Agente da Bee: {_minuscula(a.titulo)} · confirmado por {pessoa.nome}, mas não deu certo: {erro}"
    await anotar(cliente, a.conversation_id, nota)
    return status, corpo


async def cancelar(s: Session, ctx: ContextoBee, pessoa: Pessoa, acao_id: str) -> dict:
    a = _travar(s, acao_id)
    if a.situacao != "aguardando_confirmacao":
        s.rollback()
        raise _indisponivel(a)
    agora = ctx.agora()
    _mudar(a, "cancelada", agora, decidida_por=pessoa.autor(), decidida_em=agora)
    s.commit()
    await anotar(crm.criar(ctx, pessoa), a.conversation_id,
                 f"Agente da Bee: {_minuscula(a.titulo)} · cancelado por {pessoa.nome}. Nada mudou na Bee.")
    return serializar(a)


# ====================================================================== leitura (nenhuma chama a Bee)

def obter(s: Session, acao_id: str) -> dict:
    a = s.get(AcaoBee, acao_id.lower()) if _UUID.match(acao_id or "") else None
    if a is None:
        raise ErroApi("NOT_FOUND", "Ação não encontrada.")
    return serializar(a)


def listar(s: Session, *, conversation_id: str | None, situacao: str | None, pagina: int,
           por_pagina: int) -> tuple[list[dict], int]:
    cond = []
    if conversation_id:
        cond.append(AcaoBee.conversation_id == conversation_id)
    if situacao:
        cond.append(AcaoBee.situacao == situacao)
    total = s.execute(select(func.count()).select_from(AcaoBee).where(*cond)).scalar_one()
    linhas = s.execute(select(AcaoBee).where(*cond).order_by(AcaoBee.pedida_em.desc(), AcaoBee.id)
                       .limit(por_pagina).offset((pagina - 1) * por_pagina)).scalars().all()
    return [serializar(a) for a in linhas], total
