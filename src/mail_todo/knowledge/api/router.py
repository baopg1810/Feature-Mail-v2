"""HTTP router for knowledge services in the unified Module Mail API."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status
from starlette.concurrency import run_in_threadpool

from mail_todo.knowledge.domain.schemas import ChatRequest, ChatResponse, Document
from mail_todo.knowledge.ingestion.parser import UnsupportedDocumentError
from mail_todo.knowledge.providers.base import ProviderError
from mail_todo.knowledge.providers.probe import probe_generation
from mail_todo.knowledge.runtime import KnowledgeRuntime

KNOWLEDGE_PREFIX = "/v1/mail-todo/knowledge"


def create_router() -> APIRouter:
    router = APIRouter(prefix=KNOWLEDGE_PREFIX, tags=["knowledge"])

    @router.get("/ready")
    async def ready(request: Request) -> dict[str, str]:
        runtime = _runtime(request)
        provider_ready = getattr(
            runtime.provider,
            "ready",
            lambda: runtime.provider is not None,
        )()
        store_ready = await run_in_threadpool(runtime.store.ready)
        if not store_ready or not provider_ready:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                "Knowledge RAG dependencies are unavailable",
            )
        try:
            probed_model = await run_in_threadpool(probe_generation, runtime.provider)
        except ProviderError as exc:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                f"Knowledge provider probe failed: {exc}",
            ) from exc
        return {"status": "ready", "probedModel": probed_model}

    @router.post(
        "/documents",
        response_model=Document,
        status_code=status.HTTP_201_CREATED,
    )
    async def upload_document(
        request: Request,
        file: UploadFile = File(...),
        metadata: str = Form("{}"),
    ) -> Document:
        runtime = _runtime(request)
        content = await file.read(runtime.settings.max_upload_bytes + 1)
        if len(content) > runtime.settings.max_upload_bytes:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "File is too large")
        try:
            raw_metadata = json.loads(metadata)
            if not isinstance(raw_metadata, dict):
                raise ValueError
            normalized_metadata = {str(key): str(value) for key, value in raw_metadata.items()}
            normalized_metadata.setdefault("document_type", "procedure")
            normalized_metadata.setdefault("workspace_id", runtime.settings.workspace_id)
            return cast(
                Document,
                await run_in_threadpool(
                    runtime.ingestion.ingest_bytes,
                    Path(file.filename or "upload").name,
                    content,
                    normalized_metadata,
                ),
            )
        except UnsupportedDocumentError as exc:
            raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, str(exc)) from exc
        except (json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "metadata must be an object",
            ) from exc

    @router.get("/documents")
    async def list_documents(request: Request) -> dict[str, Any]:
        runtime = _runtime(request)
        return {"documents": await run_in_threadpool(runtime.registry.list)}

    @router.get("/documents/{document_id}", response_model=Document)
    async def get_document(document_id: str, request: Request) -> Document:
        runtime = _runtime(request)
        document = await run_in_threadpool(runtime.registry.get, document_id)
        if document is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        return document

    @router.post("/documents/{document_id}/reindex", response_model=Document)
    async def reindex_document(document_id: str, request: Request) -> Document:
        runtime = _runtime(request)
        document = await run_in_threadpool(runtime.registry.get, document_id)
        if document is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
        source_path = runtime.settings.upload_dir / (
            f"{document.id}.v{document.version}{Path(document.source_name).suffix.lower()}"
        )
        if not source_path.exists():
            raise HTTPException(status.HTTP_409_CONFLICT, "Source file is unavailable")
        return cast(
            Document,
            await run_in_threadpool(
                runtime.ingestion.ingest_bytes,
                document.source_name,
                source_path.read_bytes(),
                document.metadata,
                force=True,
            ),
        )

    @router.post("/chat", response_model=ChatResponse)
    async def ask(body: ChatRequest, request: Request) -> ChatResponse:
        runtime = _runtime(request)
        try:
            return cast(
                ChatResponse,
                await run_in_threadpool(runtime.chat.answer, body.question),
            )
        except ProviderError as exc:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(exc)) from exc

    return router


def _runtime(request: Request) -> KnowledgeRuntime:
    runtime = getattr(request.app.state, "knowledge_runtime", None)
    if runtime is not None:
        return cast(KnowledgeRuntime, runtime)
    settings = getattr(request.app.state, "runtime_settings", None)
    if settings is not None and not settings.knowledge.enabled:
        detail = "Knowledge RAG is disabled"
    else:
        detail = "Knowledge RAG is unavailable"
    raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail)
