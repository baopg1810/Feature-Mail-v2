from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from mail_todo.config import RuntimeSettings
from mail_todo.infrastructure.config import (
    GMAIL_READONLY_SCOPE,
    MICROSOFT_DEFAULT_SCOPES,
)


def _base_environment(tmp_path: Path) -> dict[str, str]:
    return {
        "APP_ENV": "test",
        "GMAIL_CLIENT_ID": "gmail-client",
        "GMAIL_CLIENT_SECRET": "gmail-secret",
        "GMAIL_SCOPES": GMAIL_READONLY_SCOPE,
        "GMAIL_CONNECTION_DB_PATH": str(tmp_path / "connections.db"),
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "OAUTH_STATE_SECRET": "state-secret-that-is-at-least-32-characters",
        "RAG_ENABLED": "false",
    }


def test_runtime_settings_load_every_component_from_one_snapshot(tmp_path: Path) -> None:
    settings = RuntimeSettings.from_env(_base_environment(tmp_path), load_env_file=False)

    assert settings.environment == "test"
    assert settings.gmail is not None
    assert settings.outlook is None
    assert settings.connection_db_path == tmp_path / "connections.db"
    assert settings.knowledge.enabled is False
    assert settings.action is None
    assert "GEMINI_API_KEY" in (settings.action_configuration_error or "")


def test_unified_runtime_rejects_split_mailbox_databases(tmp_path: Path) -> None:
    values = _base_environment(tmp_path)
    values.update(
        {
            "MICROSOFT_CLIENT_ID": "outlook-client",
            "MICROSOFT_CLIENT_SECRET": "outlook-secret",
            "MICROSOFT_SCOPES": " ".join(MICROSOFT_DEFAULT_SCOPES),
            "MICROSOFT_CONNECTION_DB_PATH": str(tmp_path / "outlook.db"),
        }
    )

    with pytest.raises(ValueError, match="same MAILBOX_CONNECTION_DB_PATH"):
        RuntimeSettings.from_env(values, load_env_file=False)
