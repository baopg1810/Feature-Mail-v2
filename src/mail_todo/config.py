"""Unified application configuration for the Module Mail runtime."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeVar, cast

from dotenv import load_dotenv

from mail_todo.infrastructure.config import (
    GeminiSettings,
    GmailSettings,
    GroqSettings,
    OutlookSettings,
)
from mail_todo.knowledge.config import Settings as KnowledgeSettings

ActionSettings = GeminiSettings | GroqSettings
MailboxSettings = GmailSettings | OutlookSettings
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class RuntimeSettings:
    """All configuration selected once at the application composition root."""

    environment: str
    gmail: GmailSettings | None
    outlook: OutlookSettings | None
    action_provider: str
    action: ActionSettings | None
    knowledge: KnowledgeSettings = field(repr=False)
    gmail_configuration_error: str | None = None
    outlook_configuration_error: str | None = None
    action_configuration_error: str | None = None

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        load_env_file: bool = True,
    ) -> RuntimeSettings:
        if environ is None:
            if load_env_file:
                load_dotenv(override=False)
            source: Mapping[str, str] = os.environ
            knowledge = KnowledgeSettings()
        else:
            source = environ
            knowledge = _knowledge_from_mapping(source)

        gmail, gmail_error = _optional_settings(GmailSettings, source)
        outlook, outlook_error = _optional_settings(OutlookSettings, source)
        action_provider = source.get("LLM_PROVIDER", "gemini").strip().lower()
        action: ActionSettings | None = None
        action_error: str | None = None
        try:
            if action_provider == "gemini":
                action = GeminiSettings.from_env(source, load_env_file=False)
            elif action_provider == "groq":
                action = GroqSettings.from_env(source, load_env_file=False)
            else:
                raise ValueError("LLM_PROVIDER must be either 'gemini' or 'groq'")
        except ValueError as exc:
            action_error = str(exc)

        settings = cls(
            environment=source.get("APP_ENV", "development").strip().lower() or "development",
            gmail=gmail,
            outlook=outlook,
            action_provider=action_provider,
            action=action,
            knowledge=knowledge,
            gmail_configuration_error=gmail_error,
            outlook_configuration_error=outlook_error,
            action_configuration_error=action_error,
        )
        settings.validate_shared_mailbox_storage()
        return settings

    @property
    def primary_mailbox(self) -> MailboxSettings | None:
        return self.gmail or self.outlook

    @property
    def connection_db_path(self) -> Path | None:
        mailbox = self.primary_mailbox
        return mailbox.connection_db_path if mailbox is not None else None

    def validate_shared_mailbox_storage(self) -> None:
        """A unified runtime must not silently split providers across databases."""
        if (
            self.gmail is not None
            and self.outlook is not None
            and self.gmail.connection_db_path != self.outlook.connection_db_path
        ):
            raise ValueError(
                "Gmail and Outlook must use the same MAILBOX_CONNECTION_DB_PATH "
                "in the unified runtime"
            )


def _optional_settings(
    settings_type: type[T],
    environ: Mapping[str, str],
) -> tuple[T | None, str | None]:
    try:
        value = settings_type.from_env(environ, load_env_file=False)  # type: ignore[attr-defined]
    except ValueError as exc:
        return None, str(exc)
    return value, None


def _knowledge_from_mapping(environ: Mapping[str, str]) -> KnowledgeSettings:
    """Support deterministic tests without mutating the process environment."""
    values = {
        name.lower(): value
        for key, value in environ.items()
        if key.startswith("RAG_") and (name := key.removeprefix("RAG_"))
    }
    values.setdefault("environment", environ.get("APP_ENV", "development"))
    settings_factory = cast(Any, KnowledgeSettings)
    return cast(
        KnowledgeSettings,
        settings_factory(
            _env_file=None,
            _env_prefix="__MODULE_MAIL_MAPPING_ONLY__",
            **values,
        ),
    )
