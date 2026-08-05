"""Runnable FastAPI entry point for multi-provider mailbox digests."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, cast

import uvicorn
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from mail_todo.application.ports import ActionExtractorPort
from mail_todo.application.services import (
    CombinedDigestWorker,
    CreateCombinedDigestRun,
    CreateDigestRun,
    DigestWorker,
    GetCombinedDigestResult,
    GetDigestResult,
)
from mail_todo.infrastructure.config import (
    GeminiSettings,
    GmailSettings,
    GroqSettings,
    OutlookSettings,
)
from mail_todo.infrastructure.connections import SQLiteMailboxConnectionRepository
from mail_todo.infrastructure.gemini import GeminiActionExtractor
from mail_todo.infrastructure.gmail import (
    GmailConnectionService,
    GmailMailboxAdapter,
)
from mail_todo.infrastructure.groq import GroqActionExtractor
from mail_todo.infrastructure.mailbox import (
    MailboxNotConnectedError,
    MailboxPermissionDeniedError,
    MailboxRateLimitedError,
    MailboxReauthRequiredError,
    MailboxTemporaryError,
    ProviderRoutingMailboxAdapter,
)
from mail_todo.infrastructure.memory import (
    InMemoryCombinedRunRepository,
    InMemoryOutbox,
    InMemoryQueue,
    InMemoryResultRepository,
    InMemoryRunRepository,
    SafeTextAttachmentExtractor,
)
from mail_todo.infrastructure.outlook import OutlookConnectionService, OutlookMailboxAdapter
from mail_todo.infrastructure.security import OAuthStateManager, TokenCipher

from .handlers import _jsonable


class CreateRunRequest(BaseModel):
    mailbox_connection_id: str | None = Field(default=None, alias="mailboxConnectionId")
    mailbox_connection_ids: list[str] | None = Field(
        default=None, alias="mailboxConnectionIds", min_length=1, max_length=2
    )
    mail_filter: str = Field(default="unread_inbox", alias="filter")
    query: str | None = None
    max_emails: int | None = Field(default=None, alias="maxEmails", ge=1, le=500)
    max_emails_per_mailbox: int | None = Field(
        default=None, alias="maxEmailsPerMailbox", ge=1, le=500
    )


def create_app() -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        gmail_settings: GmailSettings | None = None
        outlook_settings: OutlookSettings | None = None
        gmail_error: str | None = None
        outlook_error: str | None = None
        try:
            gmail_settings = GmailSettings.from_env()
        except ValueError as exc:
            gmail_error = str(exc)
        try:
            outlook_settings = OutlookSettings.from_env()
        except ValueError as exc:
            outlook_error = str(exc)
        settings = gmail_settings or outlook_settings
        if settings is None:
            raise RuntimeError(
                "No mailbox provider is configured "
                f"(Gmail: {gmail_error}; Outlook: {outlook_error})"
            )
        try:
            repository = SQLiteMailboxConnectionRepository(settings.connection_db_path)
            await repository.initialize()
            app.state.connection_repository = repository
            app.state.gmail_settings = gmail_settings
            app.state.outlook_settings = outlook_settings
            app.state.gmail_configuration_error = gmail_error
            app.state.outlook_configuration_error = outlook_error
            cipher = TokenCipher(settings.token_encryption_key)
            adapters: dict[str, Any] = {}
            if gmail_settings is not None:
                app.state.gmail_connections = GmailConnectionService(
                    gmail_settings,
                    repository,
                    cipher,
                    OAuthStateManager(
                        gmail_settings.oauth_state_secret,
                        gmail_settings.oauth_state_ttl_seconds,
                    ),
                )
                adapters["gmail"] = GmailMailboxAdapter(gmail_settings, repository, cipher)
            else:
                app.state.gmail_connections = None
            if outlook_settings is not None:
                app.state.outlook_connections = OutlookConnectionService(
                    outlook_settings,
                    repository,
                    cipher,
                    OAuthStateManager(
                        outlook_settings.oauth_state_secret,
                        outlook_settings.oauth_state_ttl_seconds,
                    ),
                )
                adapters["outlook"] = OutlookMailboxAdapter(outlook_settings, repository, cipher)
            else:
                app.state.outlook_connections = None
            mailbox = ProviderRoutingMailboxAdapter(repository, adapters)
            app.state.mailbox = mailbox
            run_repository = InMemoryRunRepository()
            combined_run_repository = InMemoryCombinedRunRepository()
            result_repository = InMemoryResultRepository()
            app.state.run_repository = run_repository
            app.state.combined_run_repository = combined_run_repository
            child_creator = CreateDigestRun(run_repository, InMemoryQueue())
            app.state.create_run = child_creator
            app.state.create_combined_run = CreateCombinedDigestRun(
                combined_run_repository, child_creator
            )
            app.state.get_result = GetDigestResult(run_repository, result_repository)
            app.state.get_combined_result = GetCombinedDigestResult(
                combined_run_repository, result_repository
            )
            app.state.result_repository = result_repository
            try:
                provider = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
                actions: ActionExtractorPort
                if provider == "gemini":
                    actions = GeminiActionExtractor(GeminiSettings.from_env())
                elif provider == "groq":
                    actions = GroqActionExtractor(GroqSettings.from_env())
                else:
                    raise ValueError("LLM_PROVIDER must be either 'gemini' or 'groq'")
                child_worker = DigestWorker(
                    run_repository,
                    result_repository,
                    mailbox,
                    SafeTextAttachmentExtractor(),
                    actions,
                    InMemoryOutbox(),
                    repository,
                )
                app.state.digest_worker = child_worker
                app.state.combined_worker = CombinedDigestWorker(
                    combined_run_repository, child_worker
                )
                app.state.gemini_configuration_error = None
            except ValueError as exc:
                app.state.digest_worker = None
                app.state.combined_worker = None
                app.state.gemini_configuration_error = str(exc)
        except ValueError as exc:
            raise RuntimeError(f"Invalid mailbox configuration: {exc}") from exc
        yield

    app = FastAPI(title="Module Mail", version="0.1.0", lifespan=lifespan)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/mail-todo/oauth/gmail/connect")
    async def connect_gmail(
        request: Request,
        user_id: str = Query(min_length=1, description="Local user identifier"),
    ) -> RedirectResponse:
        service = _connection_service(request)
        if service is None:
            raise HTTPException(
                status_code=503,
                detail=f"Gmail is not configured: {request.app.state.gmail_configuration_error}",
            )
        return RedirectResponse(service.begin(user_id), status_code=302)

    @app.get("/v1/mail-todo/oauth/gmail/callback")
    async def gmail_callback(
        request: Request,
        state: str,
        code: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        if error:
            raise HTTPException(status_code=400, detail=f"Google OAuth was denied: {error}")
        if not code:
            raise HTTPException(status_code=400, detail="Missing OAuth authorization code")
        settings = _gmail_settings(request)
        if settings is None:
            raise HTTPException(status_code=503, detail="Gmail is not configured")
        authorization_response = f"{settings.redirect_uri}?{request.url.query}"
        try:
            service = _connection_service(request)
            if service is None:
                raise HTTPException(status_code=503, detail="Gmail is not configured")
            connection = await service.complete(state, authorization_response)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "status": "connected",
            "connection": _public_connection(connection),
            "next": "Create a digest run with this mailbox connection ID.",
        }

    @app.get("/v1/mail-todo/oauth/outlook/connect")
    async def connect_outlook(
        request: Request,
        user_id: str = Query(min_length=1, description="Local user identifier"),
    ) -> RedirectResponse:
        service = _outlook_connection_service(request)
        if service is None:
            raise HTTPException(
                status_code=503,
                detail=(
                    "Outlook is not configured: "
                    f"{request.app.state.outlook_configuration_error}"
                ),
            )
        return RedirectResponse(service.begin(user_id), status_code=302)

    @app.get("/v1/mail-todo/oauth/outlook/callback")
    async def outlook_callback(
        request: Request,
        state: str,
        code: str | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        if error:
            raise HTTPException(status_code=400, detail=f"Microsoft OAuth was denied: {error}")
        if not code:
            raise HTTPException(status_code=400, detail="Missing OAuth authorization code")
        service = _outlook_connection_service(request)
        if service is None:
            raise HTTPException(status_code=503, detail="Outlook is not configured")
        try:
            connection = await service.complete(state, code)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except (MailboxReauthRequiredError, MailboxPermissionDeniedError) as exc:
            raise HTTPException(status_code=400, detail=exc.safe_message) from exc
        except MailboxRateLimitedError as exc:
            raise HTTPException(status_code=429, detail=exc.safe_message) from exc
        except MailboxTemporaryError as exc:
            raise HTTPException(status_code=503, detail=exc.safe_message) from exc
        return {
            "status": "connected",
            "connection": _public_connection(connection),
            "next": "Create a digest run with this mailbox connection ID.",
        }

    @app.get("/v1/mail-todo/connections")
    async def list_connections(
        request: Request, user_id: str = Query(min_length=1)
    ) -> dict[str, Any]:
        repository: SQLiteMailboxConnectionRepository = request.app.state.connection_repository
        connections = await repository.list_for_user(user_id)
        return {"connections": [_public_connection(item) for item in connections]}

    @app.delete("/v1/mail-todo/connections/{connection_id}")
    async def disconnect_mailbox(
        connection_id: str,
        request: Request,
        user_id: str = Query(min_length=1),
    ) -> dict[str, bool]:
        repository: SQLiteMailboxConnectionRepository = request.app.state.connection_repository
        deleted = await repository.delete(connection_id, user_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Mailbox connection not found")
        return {"disconnected": True}

    @app.get("/v1/mail-todo/connections/{connection_id}/unread-preview")
    async def unread_preview(
        connection_id: str,
        request: Request,
        user_id: str = Query(min_length=1),
        limit: int = Query(default=10, ge=1, le=20),
    ) -> dict[str, Any]:
        repository: SQLiteMailboxConnectionRepository = request.app.state.connection_repository
        connection = await repository.get(connection_id)
        if connection is None or connection.user_id != user_id:
            raise HTTPException(status_code=404, detail="Mailbox connection not found")
        try:
            mailbox = _mailbox(request)
            page = await mailbox.search_unread(connection_id, "unread_inbox", limit)
            messages = []
            seen_threads: set[str] = set()
            for reference in page.messages:
                if reference.thread_id in seen_threads:
                    continue
                seen_threads.add(reference.thread_id)
                thread = await mailbox.get_thread(connection_id, reference.thread_id)
                if not thread:
                    continue
                message = thread[-1]
                messages.append(
                    {
                        "messageId": message.provider_message_id,
                        "threadId": message.provider_thread_id,
                        "subject": message.subject,
                        "sender": message.sender_address,
                        "receivedAt": message.received_at.isoformat(),
                        "attachmentCount": len(message.attachments),
                        "deepLink": message.deep_link,
                    }
                )
            return {
                "emailsMatched": page.estimated_total or len(page.messages),
                "messages": messages,
                "nextCursor": page.next_cursor,
            }
        except MailboxNotConnectedError as exc:
            raise HTTPException(status_code=404, detail="Mailbox connection not found") from exc
        except MailboxReauthRequiredError as exc:
            raise HTTPException(status_code=409, detail=exc.safe_message) from exc
        except MailboxPermissionDeniedError as exc:
            raise HTTPException(status_code=403, detail=exc.safe_message) from exc
        except MailboxRateLimitedError as exc:
            raise HTTPException(status_code=429, detail=exc.safe_message) from exc
        except MailboxTemporaryError as exc:
            raise HTTPException(status_code=503, detail=exc.safe_message) from exc

    @app.post("/v1/mail-todo/runs", status_code=202)
    async def create_digest_run(
        payload: CreateRunRequest,
        request: Request,
        background_tasks: BackgroundTasks,
        user_id: str = Query(min_length=1),
        idempotency_key: str = Header(alias="Idempotency-Key", min_length=1),
    ) -> dict[str, str]:
        if payload.mailbox_connection_id and payload.mailbox_connection_ids:
            raise HTTPException(
                status_code=400,
                detail="Use either mailboxConnectionId or mailboxConnectionIds, not both",
            )
        connection_ids = payload.mailbox_connection_ids or (
            [payload.mailbox_connection_id] if payload.mailbox_connection_id else []
        )
        if not connection_ids:
            raise HTTPException(status_code=400, detail="At least one mailbox is required")
        if len(set(connection_ids)) != len(connection_ids):
            raise HTTPException(status_code=400, detail="Mailbox connection IDs must be unique")
        if payload.mail_filter != "unread_inbox":
            raise HTTPException(status_code=400, detail="Only filter=unread_inbox is supported")
        if payload.query and payload.query.strip().lower() != "is:unread in:inbox":
            raise HTTPException(
                status_code=400,
                detail="Legacy query supports only is:unread in:inbox",
            )
        connection_repository: SQLiteMailboxConnectionRepository = (
            request.app.state.connection_repository
        )
        connections = []
        for connection_id in connection_ids:
            connection = await connection_repository.get(connection_id)
            if connection is None or connection.user_id != user_id:
                raise HTTPException(status_code=404, detail="Mailbox connection not found")
            connections.append(connection)
        providers = [item.provider for item in connections]
        if len(set(providers)) != len(providers):
            raise HTTPException(
                status_code=400, detail="Only one mailbox connection per provider is allowed"
            )
        if any(provider not in {"gmail", "outlook"} for provider in providers):
            raise HTTPException(status_code=400, detail="Unsupported mailbox provider")
        worker = _combined_worker(request)
        if worker is None:
            raise HTTPException(
                status_code=503,
                detail=f"LLM is not configured: {request.app.state.gemini_configuration_error}",
            )
        creator = cast(CreateCombinedDigestRun, request.app.state.create_combined_run)
        max_emails = payload.max_emails_per_mailbox or payload.max_emails or 200
        run = await creator.execute(
            user_id=user_id,
            connections=connections,
            idempotency_key=idempotency_key,
            max_emails_per_mailbox=max_emails,
            missing_providers=tuple(sorted({"gmail", "outlook"} - set(providers))),
        )
        background_tasks.add_task(worker.execute, run.id)
        return {
            "id": run.id,
            "status": run.status.value,
            "statusUrl": f"/v1/mail-todo/runs/{run.id}?user_id={user_id}",
        }

    @app.get("/v1/mail-todo/runs/{run_id}")
    async def get_digest_run(
        run_id: str, request: Request, user_id: str = Query(min_length=1)
    ) -> dict[str, Any]:
        combined_repository = cast(
            InMemoryCombinedRunRepository, request.app.state.combined_run_repository
        )
        run = await combined_repository.get(run_id)
        if run is None or run.user_id != user_id:
            raise HTTPException(status_code=404, detail="Digest run not found")
        child_repository = cast(InMemoryRunRepository, request.app.state.run_repository)
        connection_repository: SQLiteMailboxConnectionRepository = (
            request.app.state.connection_repository
        )
        provider_runs = []
        child_runs = []
        for child_id in run.child_run_ids:
            child = await child_repository.get(child_id)
            if child is None:
                continue
            child_runs.append(child)
            connection = await connection_repository.get(child.mailbox_connection_id)
            if connection is None:
                continue
            provider_runs.append(
                {
                    "provider": connection.provider,
                    "emailAddress": connection.email_address,
                    "status": child.status.value,
                    "emailsProcessed": child.emails_processed,
                    "emailsMatched": child.emails_matched,
                    "actionItemsCount": child.action_items_count,
                    "error": (
                        {"code": child.error_code, "message": child.error_message_safe}
                        if child.error_code
                        else None
                    ),
                }
            )
        response: dict[str, Any] = {
            "id": run.id,
            "status": run.status.value,
            "missingProviders": list(run.missing_providers),
            "progress": {
                "emailsMatched": sum(child.emails_matched for child in child_runs),
                "emailsProcessed": sum(child.emails_processed for child in child_runs),
                "actionItemsCount": sum(child.action_items_count for child in child_runs),
                "maxEmailsPerMailbox": run.max_emails_per_mailbox,
            },
            "providers": provider_runs,
            "error": _combined_error(child_runs),
        }
        if _is_development():
            results = cast(InMemoryResultRepository, request.app.state.result_repository)
            processed = [
                item
                for child in child_runs
                for item in await results.list_processed_emails(child.id)
            ]
            response["processedEmails"] = [
                {
                    "messageId": item.provider_message_id,
                    "threadId": item.provider_thread_id,
                    "subject": item.subject,
                    "sender": item.sender_address,
                    "receivedAt": item.received_at.isoformat(),
                    "sourceProvider": item.source_provider,
                    "sourceEmailAddress": item.source_email_address,
                }
                for item in processed
            ]
        return response

    @app.get("/v1/mail-todo/runs/{run_id}/result")
    async def get_digest_result(
        run_id: str, request: Request, user_id: str = Query(min_length=1)
    ) -> dict[str, Any]:
        repository = cast(
            InMemoryCombinedRunRepository, request.app.state.combined_run_repository
        )
        run = await repository.get(run_id)
        if run is None or run.user_id != user_id:
            raise HTTPException(status_code=404, detail="Digest run not found")
        if run.status.value in {"queued", "running"}:
            raise HTTPException(status_code=409, detail="RUN_NOT_COMPLETE")
        result_service = cast(GetCombinedDigestResult, request.app.state.get_combined_result)
        payload = cast(dict[str, Any], _jsonable(await result_service.execute(run_id)))
        _add_public_sources(payload)
        if not _is_development():
            payload.pop("processedEmails", None)
        return payload

    return app


def _connection_service(request: Request) -> GmailConnectionService | None:
    return cast(GmailConnectionService | None, request.app.state.gmail_connections)


def _gmail_settings(request: Request) -> GmailSettings | None:
    return cast(GmailSettings | None, request.app.state.gmail_settings)


def _outlook_connection_service(request: Request) -> OutlookConnectionService | None:
    return cast(OutlookConnectionService | None, request.app.state.outlook_connections)


def _mailbox(request: Request) -> ProviderRoutingMailboxAdapter:
    return cast(ProviderRoutingMailboxAdapter, request.app.state.mailbox)


def _digest_worker(request: Request) -> DigestWorker | None:
    return cast(DigestWorker | None, request.app.state.digest_worker)


def _combined_worker(request: Request) -> CombinedDigestWorker | None:
    return cast(CombinedDigestWorker | None, request.app.state.combined_worker)


def _combined_error(child_runs: list[Any]) -> dict[str, str | None] | None:
    failed = [child for child in child_runs if child.error_code]
    if not child_runs or len(failed) != len(child_runs):
        return None
    first = failed[0]
    return {"code": first.error_code, "message": first.error_message_safe}


def _add_public_sources(payload: dict[str, Any]) -> None:
    for collection_name in ("actionItems", "nextActions"):
        for item in payload.get(collection_name, []):
            item["source"] = {
                "provider": item.get("source_provider"),
                "emailAddress": item.get("source_email_address"),
                "connectionId": item.get("source_connection_id"),
                "messageId": item.get("provider_message_id"),
            }
            for step in item.get("action_plan", []):
                step["sourceProvider"] = step.get("source_provider")
                step["sourceMessageId"] = step.get("source_message_id")


def _is_development() -> bool:
    return os.getenv("APP_ENV", "development").lower() in {"development", "dev", "local"}


def _public_connection(connection: Any) -> dict[str, Any]:
    return {
        "id": connection.id,
        "provider": connection.provider,
        "emailAddress": connection.email_address,
        "scopes": list(connection.scopes),
        "status": connection.status,
        "createdAt": connection.created_at.isoformat(),
    }


def main() -> None:
    uvicorn.run(
        "mail_todo.api.server:create_app",
        factory=True,
        host=os.getenv("APP_HOST", "127.0.0.1"),
        port=int(os.getenv("APP_PORT", "8000")),
    )


if __name__ == "__main__":
    main()
