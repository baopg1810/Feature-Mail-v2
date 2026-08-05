"""Microsoft OAuth and read-only Graph mail adapter."""

import asyncio
import base64
import binascii
import hashlib
import html
import json
import re
import secrets
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import quote, urlencode
from uuid import uuid4

import httpx

from mail_todo.application.contracts import MessageRef, SearchPage
from mail_todo.application.ports import MailboxConnectionRepository
from mail_todo.domain import AttachmentRef, EmailEnvelope, MailboxConnection

from .config import MICROSOFT_MAIL_READ_SCOPE, OutlookSettings
from .mailbox import (
    MailboxNotConnectedError,
    MailboxPermissionDeniedError,
    MailboxRateLimitedError,
    MailboxReauthRequiredError,
    MailboxTemporaryError,
)
from .security import OAuthStateManager, TokenCipher


@dataclass(frozen=True, slots=True)
class OutlookOAuthGrant:
    external_account_id: str
    email_address: str
    refresh_token: str
    scopes: tuple[str, ...]


class MicrosoftOAuthDriver:
    def __init__(self, settings: OutlookSettings, client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._client = client

    def authorization_url(self, state: str, code_verifier: str) -> str:
        challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode()).digest()
        ).rstrip(b"=").decode()
        params = {
            "client_id": self._settings.client_id,
            "response_type": "code",
            "redirect_uri": self._settings.redirect_uri,
            "response_mode": "query",
            "scope": " ".join(self._settings.scopes),
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{self._authority}/oauth2/v2.0/authorize?{urlencode(params)}"

    async def exchange(self, code: str, code_verifier: str) -> OutlookOAuthGrant:
        data = await self._post_token(
            {
                "client_id": self._settings.client_id,
                "client_secret": self._settings.client_secret,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.redirect_uri,
                "scope": " ".join(self._settings.scopes),
                "code_verifier": code_verifier,
            }
        )
        refresh_token = str(data.get("refresh_token", ""))
        if not refresh_token:
            raise MailboxReauthRequiredError("Microsoft did not return a refresh token")
        claims = _jwt_claims(str(data.get("id_token", "")))
        external_id = str(claims.get("oid") or claims.get("sub") or "").strip()
        email_address = str(
            claims.get("preferred_username") or claims.get("email") or claims.get("name") or ""
        ).strip()
        if not external_id or not email_address:
            raise MailboxTemporaryError("Microsoft account identity was incomplete")
        scopes = tuple(str(data.get("scope", "")).split())
        granted = {item.lower() for item in scopes}
        if not ({MICROSOFT_MAIL_READ_SCOPE.lower(), "mail.read"} & granted):
            raise MailboxPermissionDeniedError("Microsoft did not grant Mail.Read")
        return OutlookOAuthGrant(external_id, email_address, refresh_token, scopes)

    async def _post_token(self, form: Mapping[str, str]) -> Mapping[str, Any]:
        if self._client is not None:
            response = await self._client.post(self._token_url, data=form)
        else:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(self._token_url, data=form)
        _raise_token_error(response)
        return cast(Mapping[str, Any], response.json())

    @property
    def _authority(self) -> str:
        return f"https://login.microsoftonline.com/{quote(self._settings.tenant, safe='')}"

    @property
    def _token_url(self) -> str:
        return f"{self._authority}/oauth2/v2.0/token"


class OutlookConnectionService:
    def __init__(
        self,
        settings: OutlookSettings,
        repository: MailboxConnectionRepository,
        cipher: TokenCipher,
        state_manager: OAuthStateManager,
        driver: MicrosoftOAuthDriver | None = None,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._cipher = cipher
        self._state_manager = state_manager
        self._driver = driver or MicrosoftOAuthDriver(settings)

    def begin(self, user_id: str) -> str:
        code_verifier = secrets.token_urlsafe(96)
        state = self._state_manager.issue(user_id, context=code_verifier)
        return self._driver.authorization_url(state, code_verifier)

    async def complete(self, state: str, code: str) -> MailboxConnection:
        user_id, code_verifier = await self._state_manager.consume_with_context(state)
        if not code_verifier:
            raise ValueError("OAuth PKCE code verifier is missing")
        grant = await self._driver.exchange(code, code_verifier)
        now = datetime.now(UTC)
        return await self._repository.upsert(
            MailboxConnection(
                id=f"mbx_{uuid4().hex}",
                user_id=user_id,
                provider="outlook",
                external_account_id=grant.external_account_id,
                email_address=grant.email_address,
                encrypted_refresh_token=self._cipher.encrypt(grant.refresh_token),
                scopes=grant.scopes,
                status="active",
                created_at=now,
                updated_at=now,
            )
        )


class OutlookMailboxAdapter:
    """Read-only MailboxPort implementation backed by Microsoft Graph."""

    def __init__(
        self,
        settings: OutlookSettings,
        repository: MailboxConnectionRepository,
        cipher: TokenCipher,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._cipher = cipher
        self._client = client

    async def search_unread(
        self,
        connection_id: str,
        query: str,
        page_size: int,
        cursor: str | None = None,
    ) -> SearchPage:
        if query not in {"unread_inbox", "is:unread in:inbox"}:
            raise ValueError("Outlook supports only the unread inbox filter")
        if cursor and not cursor.startswith(f"{self._settings.graph_base_url}/"):
            raise ValueError("Invalid Outlook paging cursor")
        url = cursor or f"{self._settings.graph_base_url}/me/mailFolders/inbox/messages"
        params = None if cursor else {
            "$filter": "isRead eq false",
            "$orderby": "receivedDateTime desc",
            "$select": "id,conversationId",
            "$top": str(min(page_size, 1000)),
            "$count": "true",
        }
        response = await self._request_json(connection_id, "GET", url, params=params)
        messages = tuple(
            MessageRef(str(item["id"]), str(item.get("conversationId") or item["id"]))
            for item in response.get("value", ())
        )
        next_link = _optional_string(response.get("@odata.nextLink"))
        estimated = response.get("@odata.count")
        return SearchPage(
            messages,
            next_link,
            int(estimated) if estimated is not None else None,
        )

    async def get_thread(self, connection_id: str, thread_id: str) -> Sequence[EmailEnvelope]:
        url = f"{self._settings.graph_base_url}/me/messages"
        params = {
            "$filter": f"conversationId eq '{thread_id.replace(chr(39), chr(39) * 2)}'",
            "$select": (
                "id,conversationId,subject,from,sentDateTime,receivedDateTime,"
                "body,hasAttachments,webLink"
            ),
            "$top": "100",
        }
        response = await self._request_json(connection_id, "GET", url, params=params)
        messages = []
        for raw in response.get("value", ()):
            item = cast(Mapping[str, Any], raw)
            attachments = (
                await self._attachments(connection_id, str(item["id"]))
                if item.get("hasAttachments")
                else ()
            )
            messages.append(_parse_message(item, attachments))
        messages.sort(key=lambda item: item.received_at)
        return tuple(messages)

    async def download_attachment(
        self,
        connection_id: str,
        message_id: str,
        attachment_id: str,
        max_bytes: int,
    ) -> AsyncIterator[bytes]:
        token = await self._access_token(connection_id)
        url = (
            f"{self._settings.graph_base_url}/me/messages/{quote(message_id, safe='')}"
            f"/attachments/{quote(attachment_id, safe='')}/$value"
        )
        headers = self._headers(token)
        if self._client is not None:
            async with self._client.stream("GET", url, headers=headers) as response:
                self._raise_graph_error(response)
                total = 0
                async for chunk in response.aiter_bytes(64 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ValueError("ATTACHMENT_TOO_LARGE")
                    yield chunk
        else:
            async with httpx.AsyncClient(timeout=60) as client:
                async with client.stream("GET", url, headers=headers) as response:
                    self._raise_graph_error(response)
                    total = 0
                    async for chunk in response.aiter_bytes(64 * 1024):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError("ATTACHMENT_TOO_LARGE")
                        yield chunk

    async def _attachments(
        self, connection_id: str, message_id: str
    ) -> tuple[AttachmentRef, ...]:
        url = (
            f"{self._settings.graph_base_url}/me/messages/{quote(message_id, safe='')}"
            "/attachments"
        )
        response = await self._request_json(connection_id, "GET", url)
        result = []
        for raw in response.get("value", ()):
            item = cast(Mapping[str, Any], raw)
            if item.get("isInline"):
                continue
            attachment_type = str(item.get("@odata.type", ""))
            mime_type = str(item.get("contentType") or "application/octet-stream")
            if attachment_type.endswith("itemAttachment"):
                mime_type = str(item.get("contentType") or "message/rfc822")
            elif attachment_type.endswith("referenceAttachment"):
                mime_type = "application/x-outlook-reference"
            result.append(
                AttachmentRef(
                    attachment_id=str(item["id"]),
                    filename=str(item.get("name") or "attachment"),
                    declared_mime_type=mime_type,
                    size_bytes=int(item["size"]) if item.get("size") is not None else None,
                )
            )
        return tuple(result)

    async def _request_json(
        self,
        connection_id: str,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
    ) -> Mapping[str, Any]:
        token = await self._access_token(connection_id)
        for attempt in range(2):
            if self._client is not None:
                response = await self._client.request(
                    method, url, params=params, headers=self._headers(token)
                )
            else:
                async with httpx.AsyncClient(timeout=30) as client:
                    response = await client.request(
                        method, url, params=params, headers=self._headers(token)
                    )
            if response.status_code != 429 or attempt == 1:
                self._raise_graph_error(response)
                return cast(Mapping[str, Any], response.json())
            retry_after = min(float(response.headers.get("Retry-After", "1")), 5.0)
            await asyncio.sleep(max(retry_after, 0.0))
        raise MailboxRateLimitedError("Microsoft Graph rate limit exceeded")

    async def _access_token(self, connection_id: str) -> str:
        connection = await self._repository.get(connection_id)
        if connection is None or connection.status != "active" or connection.provider != "outlook":
            raise MailboxNotConnectedError(connection_id)
        form = {
            "client_id": self._settings.client_id,
            "client_secret": self._settings.client_secret,
            "grant_type": "refresh_token",
            "refresh_token": self._cipher.decrypt(connection.encrypted_refresh_token),
            "scope": " ".join(self._settings.scopes),
        }
        token_url = (
            f"https://login.microsoftonline.com/{quote(self._settings.tenant, safe='')}"
            "/oauth2/v2.0/token"
        )
        if self._client is not None:
            response = await self._client.post(token_url, data=form)
        else:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(token_url, data=form)
        _raise_token_error(response)
        data = cast(Mapping[str, Any], response.json())
        access_token = str(data.get("access_token", ""))
        if not access_token:
            raise MailboxReauthRequiredError("Microsoft did not return an access token")
        rotated = str(data.get("refresh_token", ""))
        if rotated and rotated != form["refresh_token"]:
            await self._repository.upsert(
                replace(
                    connection,
                    encrypted_refresh_token=self._cipher.encrypt(rotated),
                    updated_at=datetime.now(UTC),
                )
            )
        return access_token

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Prefer": 'IdType="ImmutableId", outlook.body-content-type="html"',
        }

    @staticmethod
    def _raise_graph_error(response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        if response.status_code == 401:
            raise MailboxReauthRequiredError("Microsoft Graph rejected the access token")
        if response.status_code == 403:
            raise MailboxPermissionDeniedError("Microsoft Graph denied Mail.Read access")
        if response.status_code == 429:
            raise MailboxRateLimitedError("Microsoft Graph rate limit exceeded")
        raise MailboxTemporaryError(f"Microsoft Graph returned HTTP {response.status_code}")


def _parse_message(
    raw: Mapping[str, Any], attachments: tuple[AttachmentRef, ...]
) -> EmailEnvelope:
    sender = cast(Mapping[str, Any], raw.get("from") or {})
    address = cast(Mapping[str, Any], sender.get("emailAddress") or {})
    received = _parse_datetime(str(raw.get("receivedDateTime") or raw.get("sentDateTime") or ""))
    sent = _parse_datetime(str(raw.get("sentDateTime") or raw.get("receivedDateTime") or ""))
    body = cast(Mapping[str, Any], raw.get("body") or {})
    content = str(body.get("content") or "")
    if str(body.get("contentType", "")).lower() == "html":
        content = _html_to_text(content)
    message_id = str(raw["id"])
    return EmailEnvelope(
        provider_message_id=message_id,
        provider_thread_id=str(raw.get("conversationId") or message_id),
        deep_link=_optional_string(raw.get("webLink")),
        subject=str(raw.get("subject") or "(Không có chủ đề)"),
        sender_name=_optional_string(address.get("name")),
        sender_address=str(address.get("address") or ""),
        sent_at=sent,
        received_at=received,
        text_body=content.strip(),
        attachments=attachments,
    )


def _parse_datetime(value: str) -> datetime:
    if not value:
        return datetime.fromtimestamp(0, tz=UTC)
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _html_to_text(value: str) -> str:
    without_tags = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value)
    without_tags = re.sub(
        r"(?is)<a\b[^>]*?href\s*=\s*(['\"])(.*?)\1[^>]*>(.*?)</a>",
        lambda match: f" {re.sub(r'(?s)<[^>]+>', ' ', match.group(3)).strip()} [{match.group(2)}] ",
        without_tags,
    )
    without_tags = re.sub(r"(?s)<[^>]+>", " ", without_tags)
    return re.sub(r"\s+", " ", html.unescape(without_tags)).strip()


def _jwt_claims(token: str) -> Mapping[str, Any]:
    try:
        payload = token.split(".")[1]
        decoded = base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        return cast(Mapping[str, Any], json.loads(decoded))
    except (
        IndexError,
        ValueError,
        UnicodeDecodeError,
        binascii.Error,
        json.JSONDecodeError,
    ) as exc:
        raise MailboxTemporaryError("Microsoft ID token was invalid") from exc


def _optional_string(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _raise_token_error(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    if response.status_code in {400, 401}:
        raise MailboxReauthRequiredError("Microsoft OAuth credential was rejected")
    if response.status_code == 403:
        raise MailboxPermissionDeniedError("Microsoft OAuth permission was denied")
    if response.status_code == 429:
        raise MailboxRateLimitedError("Microsoft OAuth is rate limited")
    raise MailboxTemporaryError(f"Microsoft OAuth returned HTTP {response.status_code}")
