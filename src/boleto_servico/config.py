"""Configuração por variáveis de ambiente (ver .env.example)."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(env_ignore_empty=True, extra="ignore")

    database_url: str
    auditoria_chave: SecretStr = Field(min_length=16)
    api_key: SecretStr | None = Field(default=None, min_length=16)  # obrigatória só na API
    dados_dir: Path = Path("/dados")
    fuso: str = "America/Sao_Paulo"

    sessao_horas: int = Field(default=8, ge=1)
    cookie_seguro: bool = False  # True quando o painel for servido por HTTPS

    carencia_horas: int = Field(default=24, ge=0)  # conta recém-confirmada exige dois aprovadores
    dupla_aprovacao_acima: Decimal = Field(default=Decimal("5000"), ge=0)

    intervalo_segundos: float = 5.0
    max_tentativas: int = 3
    retencao_dias: int = Field(default=90, ge=1)

    pdf_senhas: SecretStr | None = None  # separadas por vírgula, testadas em ordem
    max_arquivo_mb: int = 15
    max_paginas: int = 10
    ocr_orcamento_segundos: float = 180.0
    ocr_idioma: str = "por"

    ia_url: str | None = None          # servidor da IA local; vazio = desligada
    ia_prazo_segundos: float = 90.0

    notificacao_max_tentativas: int = 8

    @property
    def entrada(self) -> Path:
        return self.dados_dir / "entrada"

    @property
    def processando(self) -> Path:
        return self.dados_dir / "processando"

    @property
    def processados(self) -> Path:
        return self.dados_dir / "processados"

    @property
    def erro(self) -> Path:
        return self.dados_dir / "erro"

    def criar_pastas(self) -> None:
        self.entrada.mkdir(parents=True, exist_ok=True)
        for p in (self.processando, self.processados, self.erro):
            p.mkdir(mode=0o700, parents=True, exist_ok=True)

    def dia(self, momento: datetime) -> date:
        momento = momento if momento.tzinfo else momento.replace(tzinfo=timezone.utc)  # o SQLite devolve sem fuso
        return momento.astimezone(ZoneInfo(self.fuso)).date()

    def hoje(self) -> date:
        """Data no Brasil: em UTC, um boleto 'venceria' às 21h."""
        return datetime.now(ZoneInfo(self.fuso)).date()
