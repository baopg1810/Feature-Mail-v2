import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
from cryptography.fernet import Fernet

from mail_todo.api.server import create_app
from mail_todo.config import RuntimeSettings
from mail_todo.domain import MailboxConnection
from mail_todo.infrastructure.config import GMAIL_READONLY_SCOPE


class NoopCombinedWorker:
    async def execute(self, run_id: str) -> None:
        del run_id


def test_combined_run_api_validates_connections_and_keeps_legacy_payload(
    tmp_path: Path, monkeypatch: object
) -> None:
    values = {
        "GMAIL_CLIENT_ID": "test.apps.googleusercontent.com",
        "GMAIL_CLIENT_SECRET": "test-secret",
        "GMAIL_REDIRECT_URI": "http://localhost:8000/v1/mail-todo/oauth/gmail/callback",
        "GMAIL_SCOPES": GMAIL_READONLY_SCOPE,
        "MAILBOX_CONNECTION_DB_PATH": str(tmp_path / "connections.db"),
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "OAUTH_STATE_SECRET": "state-secret-that-is-at-least-32-characters",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)  # type: ignore[attr-defined]

    async def scenario() -> None:
        app = create_app(RuntimeSettings.from_env(values, load_env_file=False))
        async with app.router.lifespan_context(app):
            app.state.combined_worker = NoopCombinedWorker()
            repository = app.state.connection_repository
            now = datetime.now(UTC)

            async def add(connection_id: str, user: str, provider: str, email: str) -> None:
                await repository.upsert(
                    MailboxConnection(
                        connection_id,
                        user,
                        provider,
                        email,
                        email,
                        "encrypted",
                        ("read",),
                        "active",
                        now,
                        now,
                    )
                )

            await add("gmail-1", "u1", "gmail", "user@gmail.com")
            await add("gmail-2", "u1", "gmail", "other@gmail.com")
            await add("outlook-1", "u1", "outlook", "user@company.com")
            await add("foreign", "u2", "outlook", "foreign@company.com")

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                headers = {"Idempotency-Key": "combined-1"}
                response = await client.post(
                    "/v1/mail-todo/runs?user_id=u1",
                    headers=headers,
                    json={
                        "mailboxConnectionIds": ["gmail-1", "outlook-1"],
                        "filter": "unread_inbox",
                        "maxEmailsPerMailbox": 25,
                    },
                )
                assert response.status_code == 202
                run_id = response.json()["id"]
                status = await client.get(f"/v1/mail-todo/runs/{run_id}?user_id=u1")
                assert status.status_code == 200
                assert status.json()["missingProviders"] == []
                assert {item["provider"] for item in status.json()["providers"]} == {
                    "gmail",
                    "outlook",
                }

                duplicate = await client.post(
                    "/v1/mail-todo/runs?user_id=u1",
                    headers={"Idempotency-Key": "duplicate"},
                    json={"mailboxConnectionIds": ["gmail-1", "gmail-2"]},
                )
                assert duplicate.status_code == 400

                foreign = await client.post(
                    "/v1/mail-todo/runs?user_id=u1",
                    headers={"Idempotency-Key": "foreign"},
                    json={"mailboxConnectionIds": ["gmail-1", "foreign"]},
                )
                assert foreign.status_code == 404

                legacy = await client.post(
                    "/v1/mail-todo/runs?user_id=u1",
                    headers={"Idempotency-Key": "legacy"},
                    json={
                        "mailboxConnectionId": "gmail-1",
                        "query": "is:unread in:inbox",
                        "maxEmails": 10,
                    },
                )
                assert legacy.status_code == 202
                legacy_status = await client.get(
                    f"/v1/mail-todo/runs/{legacy.json()['id']}?user_id=u1"
                )
                assert legacy_status.json()["missingProviders"] == ["outlook"]

    asyncio.run(scenario())
