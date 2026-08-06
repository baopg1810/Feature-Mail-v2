from pathlib import Path

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from mail_todo.api.server import create_app
from mail_todo.config import RuntimeSettings
from mail_todo.infrastructure.config import GMAIL_READONLY_SCOPE, GmailSettings
from mail_todo.knowledge.config import Settings
from tests.knowledge.support.providers import AnswerProvider, UnreachableProvider

PREFIX = "/v1/mail-todo/knowledge"


def _settings(tmp_path: Path) -> RuntimeSettings:
    gmail = GmailSettings(
        client_id="test.apps.googleusercontent.com",
        client_secret="test-secret",
        redirect_uri="http://localhost:8000/v1/mail-todo/oauth/gmail/callback",
        scopes=(GMAIL_READONLY_SCOPE,),
        connection_db_path=tmp_path / "connections.db",
        token_encryption_key=Fernet.generate_key().decode(),
        oauth_state_secret="state-secret-that-is-at-least-32-characters",
        oauth_state_ttl_seconds=600,
    )
    return RuntimeSettings(
        environment="development",
        gmail=gmail,
        outlook=None,
        action_provider="gemini",
        action=None,
        action_configuration_error="unused in knowledge API tests",
        knowledge=Settings(
            enabled=True,
            gemini_api_key="unused",
            registry_path=tmp_path / "registry.json",
            upload_dir=tmp_path / "uploads",
        ),
    )


def _app(tmp_path: Path, provider: object | None = None):
    return create_app(
        _settings(tmp_path),
        knowledge_provider=provider or AnswerProvider(),  # type: ignore[arg-type]
    )


def test_chat_uses_unified_api_namespace(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        response = client.post(f"{PREFIX}/chat", json={"question": "Nghỉ phép?"})
        legacy_response = client.post("/v1/chat", json={"question": "Nghỉ phép?"})

    assert response.status_code == 200
    assert legacy_response.status_code == 404


def test_single_health_endpoint_remains_available(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_development_docs_describe_the_unified_app(tmp_path: Path) -> None:
    app = _app(tmp_path)
    with TestClient(app) as client:
        response = client.get("/docs")

    assert response.status_code == 200
    paths = app.openapi()["paths"]
    assert "/v1/mail-todo/runs" in paths
    assert f"{PREFIX}/chat" in paths


def test_upload_then_chat_returns_source_citation(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        upload = client.post(
            f"{PREFIX}/documents",
            files={"file": ("policy.md", b"Nhan vien duoc nghi phep 15 ngay.", "text/markdown")},
        )
        response = client.post(f"{PREFIX}/chat", json={"question": "Nghỉ phép?"})

    assert upload.status_code == 201
    assert response.status_code == 200
    assert response.json()["citations"][0]["source_name"] == "policy.md"


def test_ready_reports_provider_and_store_state(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path)) as client:
        response = client.get(f"{PREFIX}/ready")

    assert response.status_code == 200
    assert response.json() == {"status": "ready", "probedModel": "stub-model"}


def test_ready_fails_when_the_live_probe_cannot_reach_the_model(tmp_path: Path) -> None:
    with TestClient(_app(tmp_path, UnreachableProvider())) as client:
        response = client.get(f"{PREFIX}/ready")

    assert response.status_code == 503
    assert "no allowed providers" in response.json()["detail"]


def test_ready_fails_when_provider_reports_not_ready(tmp_path: Path) -> None:
    class NotReadyProvider(AnswerProvider):
        def ready(self) -> bool:
            return False

    with TestClient(_app(tmp_path, NotReadyProvider())) as client:
        response = client.get(f"{PREFIX}/ready")

    assert response.status_code == 503
