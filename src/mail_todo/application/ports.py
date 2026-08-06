"""Ports owned by the application layer."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Protocol

from mail_todo.domain import (
    ActionItem,
    AttachmentWarning,
    CombinedDigestRun,
    DigestCompletedEvent,
    DigestRun,
    EmailEnvelope,
    ExtractedAttachment,
    MailboxConnection,
    ProcessedEmail,
    RunStatus,
)

from .contracts import (
    ExtractedAction,
    ExtractionBatch,
    ExtractionLimits,
    GeneratedActionPlan,
    RetrievedKnowledgeChunk,
    SearchPage,
    ThreadContext,
)


class MailboxPort(Protocol):
    async def search_unread(
        self, connection_id: str, query: str, page_size: int, cursor: str | None = None
    ) -> SearchPage: ...

    async def get_thread(self, connection_id: str, thread_id: str) -> Sequence[EmailEnvelope]: ...

    def download_attachment(
        self, connection_id: str, message_id: str, attachment_id: str, max_bytes: int
    ) -> AsyncIterator[bytes]: ...


class MailboxConnectionRepository(Protocol):
    async def upsert(self, connection: MailboxConnection) -> MailboxConnection: ...
    async def get(self, connection_id: str) -> MailboxConnection | None: ...
    async def list_for_user(self, user_id: str) -> Sequence[MailboxConnection]: ...
    async def delete(self, connection_id: str, user_id: str) -> bool: ...


class CombinedRunRepository(Protocol):
    async def create(self, run: CombinedDigestRun) -> tuple[CombinedDigestRun, bool]: ...
    async def get(self, run_id: str) -> CombinedDigestRun | None: ...
    async def claim(self, run_id: str, started_at: datetime) -> CombinedDigestRun | None: ...
    async def save(self, run: CombinedDigestRun) -> None: ...


class AttachmentExtractorPort(Protocol):
    async def extract(
        self,
        attachment_id: str,
        filename: str,
        declared_mime_type: str,
        content: AsyncIterator[bytes],
        limits: ExtractionLimits,
    ) -> ExtractedAttachment: ...


class ActionExtractorPort(Protocol):
    async def extract(
        self, user_timezone: str, current_time: datetime, threads: Sequence[ThreadContext]
    ) -> ExtractionBatch: ...


class KnowledgeRetrieverPort(Protocol):
    async def retrieve(
        self,
        query: str,
        *,
        user_id: str,
        limit: int,
    ) -> Sequence[RetrievedKnowledgeChunk]: ...


class ActionPlanGeneratorPort(Protocol):
    async def generate(
        self,
        *,
        action: ExtractedAction,
        source: EmailEnvelope,
        thread: ThreadContext,
        knowledge: Sequence[RetrievedKnowledgeChunk],
    ) -> GeneratedActionPlan: ...


class QueuePort(Protocol):
    async def enqueue_digest_run(self, run_id: str) -> None: ...


class EventPublisherPort(Protocol):
    async def publish(self, event: DigestCompletedEvent) -> None: ...


class RunRepository(Protocol):
    async def create(self, run: DigestRun) -> tuple[DigestRun, bool]: ...
    async def get(self, run_id: str) -> DigestRun | None: ...
    async def claim(self, run_id: str, started_at: datetime) -> DigestRun | None: ...
    async def save(self, run: DigestRun) -> None: ...


class ResultRepository(Protocol):
    async def save_items(self, run_id: str, items: Sequence[ActionItem]) -> None: ...
    async def list_items(self, run_id: str) -> Sequence[ActionItem]: ...
    async def save_warning(self, run_id: str, warning: AttachmentWarning) -> None: ...
    async def list_warnings(self, run_id: str) -> Sequence[AttachmentWarning]: ...
    async def fingerprint_seen(self, mailbox_id: str, fingerprint: str) -> bool: ...
    async def save_processed_emails(
        self, run_id: str, emails: Sequence[ProcessedEmail]
    ) -> None: ...
    async def list_processed_emails(self, run_id: str) -> Sequence[ProcessedEmail]: ...


class CompletionOutboxPort(Protocol):
    async def add(self, event: DigestCompletedEvent) -> None: ...
    async def pending(self) -> Sequence[DigestCompletedEvent]: ...
    async def mark_published(self, run_id: str) -> None: ...


TERMINAL_STATUSES = frozenset({RunStatus.SUCCEEDED, RunStatus.PARTIAL, RunStatus.FAILED})
