from pathlib import Path

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from mail_todo.api.server import create_app
from mail_todo.config import RuntimeSettings
from mail_todo.infrastructure.config import (
    GMAIL_READONLY_SCOPE,
    GeminiSettings,
    GmailSettings,
)
from mail_todo.knowledge.config import Settings
from tests.knowledge.support.providers import AnswerProvider


def test_mail_and_http_share_one_knowledge_runtime(tmp_path: Path) -> None:
    settings = RuntimeSettings(
        environment="development",
        gmail=GmailSettings(
            "client-id",
            "client-secret",
            "http://localhost:8000/v1/mail-todo/oauth/gmail/callback",
            (GMAIL_READONLY_SCOPE,),
            tmp_path / "connections.db",
            Fernet.generate_key().decode(),
            "state-secret-that-is-at-least-32-characters",
            600,
        ),
        outlook=None,
        action_provider="gemini",
        action=GeminiSettings(("unused-action-key",), "stub-model", True, 1, 5, 1000, 10),
        knowledge=Settings(
            enabled=True,
            registry_path=tmp_path / "registry.json",
            upload_dir=tmp_path / "uploads",
        ),
    )
    app = create_app(settings, knowledge_provider=AnswerProvider())

    with TestClient(app):
        runtime = app.state.knowledge_runtime
        worker = app.state.digest_worker

        assert runtime.tracer is runtime.ingestion.tracer is runtime.chat.tracer
        assert worker._knowledge_retriever._store is runtime.store
        assert worker._action_plan_generator._provider is runtime.provider
