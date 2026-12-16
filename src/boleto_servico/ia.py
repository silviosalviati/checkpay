"""Cliente da IA local (llama.cpp, API compatível com a da OpenAI).

O modelo roda nesta máquina, numa rede sem internet. Ele lê, classifica e explica.
Nunca aprova, paga ou muda o veredito, e tudo o que devolve é conferido por quem chama.
"""
from __future__ import annotations

import re
from typing import Any, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from .config import Config

T = TypeVar("T", bound=BaseModel)
VAGA_CONVERSA, VAGA_EXPLICACAO, VAGA_LEITURA = 0, 1, 2  # cada uma guarda em cache o próprio roteiro, que é longo


class IAIndisponivel(Exception):
    """Desligada, lenta demais ou com resposta inútil. O resto do sistema segue sem ela."""


def _chamar(cfg: Config, roteiro: str, pedido: str, vaga: int, limite: int, formato: dict | None) -> str:
    if not cfg.ia_url:
        raise IAIndisponivel("IA desligada")
    corpo: dict[str, Any] = {
        "messages": [{"role": "system", "content": roteiro}, {"role": "user", "content": pedido}],
        "temperature": 0, "max_tokens": limite, "cache_prompt": True, "id_slot": vaga,
        "chat_template_kwargs": {"enable_thinking": False}}
    if formato:
        corpo["response_format"] = {"type": "json_schema", "json_schema": {"name": "resposta", "strict": True, "schema": formato}}
    try:
        r = httpx.post(f"{cfg.ia_url.rstrip('/')}/v1/chat/completions", json=corpo, timeout=cfg.ia_prazo_segundos)
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"] or ""
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        raise IAIndisponivel(type(exc).__name__) from exc


def estruturado(cfg: Config, modelo: type[T], roteiro: str, pedido: str, vaga: int, limite: int = 220) -> T:
    """O servidor só deixa o modelo gerar JSON neste formato; a validação aqui é a garantia."""
    try:
        return modelo.model_validate_json(_chamar(cfg, roteiro, pedido, vaga, limite, modelo.model_json_schema()))
    except ValidationError as exc:
        raise IAIndisponivel("resposta fora do formato") from exc


def texto(cfg: Config, roteiro: str, pedido: str, limite: int = 170) -> str:
    """Resposta livre. Números que não estavam no pedido são invenção: a resposta inteira é descartada."""
    saida = _chamar(cfg, roteiro, pedido, VAGA_EXPLICACAO, limite, None).strip()
    if not saida or inventados(saida, roteiro + pedido):
        raise IAIndisponivel("resposta sem apoio nos dados")
    return saida


_NUMERO = re.compile(r"\d[\d.,/\-]*\d|\d")


def inventados(saida: str, fonte: str) -> set[str]:
    """Números da resposta que não aparecem na fonte."""
    conhecidos = set(_NUMERO.findall(fonte))
    return {n for n in _NUMERO.findall(saida) if n not in conhecidos and f"{n},00" not in conhecidos}


def aquecer(cfg: Config, roteiro: str, vaga: int) -> None:
    """Processa o roteiro antes da primeira pergunta, que sem isto levaria perto de um minuto."""
    _chamar(cfg, roteiro, "oi", vaga, 1, None)


def no_ar(cfg: Config) -> bool:
    if not cfg.ia_url:
        return False
    try:
        return httpx.get(f"{cfg.ia_url.rstrip('/')}/health", timeout=2).status_code == 200
    except httpx.HTTPError:
        return False
