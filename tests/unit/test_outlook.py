import asyncio
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from cryptography.fernet import Fernet

from mail_todo.domain import MailboxConnection
from mail_todo.infrastructure.config import MICROSOFT_DEFAULT_SCOPES, OutlookSettings
from mail_todo.infrastructure.connections import SQLiteMailboxConnectionRepository
from mail_todo.infrastructure.mailbox import MailboxPermissionDeniedError
from mail_todo.infrastructure.outlook import (
    MicrosoftOAuthDriver,
    OutlookConnectionService,
    OutlookMailboxAdapter,
    OutlookOAuthGrant,
)
from mail_todo.infrastructure.security import OAuthStateManager, TokenCipher


def outlook_environment(tmp_path: Path) -> dict[str, str]:
    return {
        "MICROSOFT_CLIENT_ID": "client-id",
        "MICROSOFT_CLIENT_SECRET": "client-secret",
        "MICROSOFT_TENANT": "common",
        "MICROSOFT_REDIRECT_URI": (
            "http://localhost:8000/v1/mail-todo/oauth/outlook/callback"
        ),
        "MICROSOFT_SCOPES": " ".join(MICROSOFT_DEFAULT_SCOPES),
        "MAILBOX_CONNECTION_DB_PATH": str(tmp_path / "connections.db"),
        "TOKEN_ENCRYPTION_KEY": Fernet.generate_key().decode(),
        "OAUTH_STATE_SECRET": "state-secret-that-is-at-least-32-characters",
    }


def test_outlook_settings_support_read_only_common_accounts(tmp_path: Path) -> None:
    settings = OutlookSettings.from_env(outlook_environment(tmp_path), load_env_file=False)
    assert settings.tenant == "common"
    assert "https://graph.microsoft.com/Mail.Read" in settings.scopes
    assert "offline_access" in settings.scopes


def test_outlook_settings_reject_write_scope(tmp_path: Path) -> None:
    values = outlook_environment(tmp_path)
    values["MICROSOFT_SCOPES"] += " https://graph.microsoft.com/Mail.ReadWrite"
    with pytest.raises(ValueError, match="Mail.Read"):
        OutlookSettings.from_env(values, load_env_file=False)


def test_microsoft_authorization_url_uses_pkce_and_read_only_scope(tmp_path: Path) -> None:
    settings = OutlookSettings.from_env(outlook_environment(tmp_path), load_env_file=False)
    url = MicrosoftOAuthDriver(settings).authorization_url("signed-state", "verifier-value")
    params = parse_qs(urlparse(url).query)
    assert params["code_challenge_method"] == ["S256"]
    assert params["state"] == ["signed-state"]
    assert "https://graph.microsoft.com/Mail.Read" in params["scope"][0]
    assert "Mail.ReadWrite" not in params["scope"][0]


def test_outlook_oauth_completion_encrypts_connection(tmp_path: Path) -> None:
    class FakeDriver:
        def authorization_url(self, state: str, code_verifier: str) -> str:
            del state, code_verifier
            return "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"

        async def exchange(self, code: str, code_verifier: str) -> OutlookOAuthGrant:
            assert code == "authorization-code"
            assert code_verifier
            return OutlookOAuthGrant(
                "stable-account-id",
                "user@outlook.com",
                "refresh-token",
                ("Mail.Read",),
            )

    async def scenario() -> None:
        values = outlook_environment(tmp_path)
        settings = OutlookSettings.from_env(values, load_env_file=False)
        cipher = TokenCipher(values["TOKEN_ENCRYPTION_KEY"])
        repository = SQLiteMailboxConnectionRepository(settings.connection_db_path)
        await repository.initialize()
        state_manager = OAuthStateManager(settings.oauth_state_secret, 600)
        service = OutlookConnectionService(
            settings, repository, cipher, state_manager, FakeDriver()
        )
        state = state_manager.issue("u1", context="pkce-verifier")
        connection = await service.complete(state, "authorization-code")
        assert connection.provider == "outlook"
        assert connection.external_account_id == "stable-account-id"
        assert cipher.decrypt(connection.encrypted_refresh_token) == "refresh-token"

    asyncio.run(scenario())


def test_graph_adapter_maps_messages_attachments_and_rotates_token(tmp_path: Path) -> None:
    async def scenario() -> None:
        values = outlook_environment(tmp_path)
        settings = OutlookSettings.from_env(values, load_env_file=False)
        cipher = TokenCipher(values["TOKEN_ENCRYPTION_KEY"])
        repository = SQLiteMailboxConnectionRepository(settings.connection_db_path)
        await repository.initialize()
        now = datetime.now(UTC)
        connection = await repository.upsert(
            MailboxConnection(
                "mbx_outlook",
                "u1",
                "outlook",
                "account-id",
                "user@outlook.com",
                cipher.encrypt("refresh-old"),
                ("Mail.Read",),
                "active",
                now,
                now,
            )
        )
        graph_headers: list[httpx.Headers] = []

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(
                    200,
                    json={
                        "access_token": "access-token",
                        "refresh_token": "refresh-new",
                    },
                )
            graph_headers.append(request.headers)
            path = request.url.path
            if path.endswith("/mailFolders/inbox/messages"):
                return httpx.Response(
                    200,
                    json={
                        "@odata.count": 1,
                        "value": [{"id": "message-1", "conversationId": "conversation-1"}],
                        "@odata.nextLink": (
                            "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/"
                            "messages?$skip=1"
                        ),
                    },
                )
            if path.endswith("/me/messages"):
                return httpx.Response(
                    200,
                    json={
                        "value": [
                            {
                                "id": "message-1",
                                "conversationId": "conversation-1",
                                "subject": "Review proposal",
                                "from": {
                                    "emailAddress": {
                                        "name": "Alex",
                                        "address": "alex@example.com",
                                    }
                                },
                                "sentDateTime": "2026-08-04T01:00:00Z",
                                "receivedDateTime": "2026-08-04T01:01:00Z",
                                "body": {
                                    "contentType": "html",
                                    "content": '<p>Review <a href="https://example.com">here</a></p>',
                                },
                                "hasAttachments": True,
                                "webLink": "https://outlook.office.com/mail/deeplink/read/1",
                            }
                        ]
                    },
                )
            if path.endswith("/attachments"):
                return httpx.Response(
                    200,
                    json={
                        "value": [
                            {
                                "@odata.type": "#microsoft.graph.fileAttachment",
                                "id": "file-1",
                                "name": "notes.txt",
                                "contentType": "text/plain",
                                "size": 5,
                                "isInline": False,
                            },
                            {
                                "@odata.type": "#microsoft.graph.fileAttachment",
                                "id": "inline-1",
                                "name": "logo.png",
                                "isInline": True,
                            },
                            {
                                "@odata.type": "#microsoft.graph.referenceAttachment",
                                "id": "reference-1",
                                "name": "cloud.docx",
                                "size": 10,
                                "isInline": False,
                            },
                        ]
                    },
                )
            if path.endswith("/$value"):
                return httpx.Response(200, content=b"hello")
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = OutlookMailboxAdapter(settings, repository, cipher, client)
            page = await adapter.search_unread("mbx_outlook", "unread_inbox", 10)
            assert page.estimated_total == 1
            assert page.next_cursor and "$skip=1" in page.next_cursor
            thread = await adapter.get_thread("mbx_outlook", "conversation-1")
            assert thread[0].deep_link and "outlook.office.com" in thread[0].deep_link
            assert "here [https://example.com]" in thread[0].text_body
            assert [item.filename for item in thread[0].attachments] == [
                "notes.txt",
                "cloud.docx",
            ]
            assert thread[0].attachments[1].declared_mime_type == (
                "application/x-outlook-reference"
            )
            content = b"".join(
                [
                    chunk
                    async for chunk in adapter.download_attachment(
                        "mbx_outlook", "message-1", "file-1", 100
                    )
                ]
            )
            assert content == b"hello"
        stored = await repository.get(connection.id)
        assert stored is not None
        assert cipher.decrypt(stored.encrypted_refresh_token) == "refresh-new"
        assert graph_headers
        assert all('IdType="ImmutableId"' in item["Prefer"] for item in graph_headers)

    asyncio.run(scenario())


def test_graph_adapter_classifies_permission_denied(tmp_path: Path) -> None:
    async def scenario() -> None:
        values = outlook_environment(tmp_path)
        settings = OutlookSettings.from_env(values, load_env_file=False)
        cipher = TokenCipher(values["TOKEN_ENCRYPTION_KEY"])
        repository = SQLiteMailboxConnectionRepository(settings.connection_db_path)
        await repository.initialize()
        now = datetime.now(UTC)
        await repository.upsert(
            MailboxConnection(
                "mbx_outlook",
                "u1",
                "outlook",
                "account-id",
                "user@outlook.com",
                cipher.encrypt("refresh-token"),
                ("Mail.Read",),
                "active",
                now,
                now,
            )
        )

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.host == "login.microsoftonline.com":
                return httpx.Response(200, json={"access_token": "access-token"})
            return httpx.Response(403, json={"error": {"code": "ErrorAccessDenied"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = OutlookMailboxAdapter(settings, repository, cipher, client)
            with pytest.raises(MailboxPermissionDeniedError):
                await adapter.search_unread("mbx_outlook", "unread_inbox", 10)

    asyncio.run(scenario())
