"""Run creation, execution and result use cases."""

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime
from uuid import uuid4

from mail_todo.domain import (
    ActionFreshness,
    ActionItem,
    AttachmentWarning,
    CombinedDigestRun,
    DigestCompletedEvent,
    DigestRun,
    EmailEnvelope,
    KnowledgeCitation,
    MailboxConnection,
    ProcessedEmail,
    RunStatus,
    RunTrigger,
)
from mail_todo.domain.policies import (
    action_fingerprint,
    calculate_priority,
    normalize_query,
    validate_max_emails,
)

from .contracts import ExtractionLimits, ThreadContext
from .knowledge import build_action_retrieval_query
from .ports import (
    TERMINAL_STATUSES,
    ActionExtractorPort,
    ActionPlanGeneratorPort,
    AttachmentExtractorPort,
    CombinedRunRepository,
    CompletionOutboxPort,
    KnowledgeRetrieverPort,
    MailboxConnectionRepository,
    MailboxPort,
    QueuePort,
    ResultRepository,
    RunRepository,
)

logger = logging.getLogger(__name__)


class RunNotFoundError(LookupError):
    pass


class RunNotCompleteError(RuntimeError):
    pass


class CreateDigestRun:
    def __init__(self, runs: RunRepository, queue: QueuePort) -> None:
        self._runs = runs
        self._queue = queue

    async def execute(
        self,
        *,
        user_id: str,
        mailbox_connection_id: str,
        idempotency_key: str,
        query: str | None = None,
        max_emails: int = 200,
        trigger: RunTrigger = RunTrigger.ON_DEMAND,
        schedule_id: str | None = None,
        parent_run_id: str | None = None,
        now: datetime | None = None,
    ) -> DigestRun:
        if not idempotency_key.strip():
            raise ValueError("idempotency_key is required")
        run = DigestRun(
            id=f"run_{uuid4().hex}",
            user_id=user_id,
            mailbox_connection_id=mailbox_connection_id,
            schedule_id=schedule_id,
            trigger=trigger,
            status=RunStatus.QUEUED,
            query=normalize_query(query),
            idempotency_key=idempotency_key,
            max_emails=validate_max_emails(max_emails),
            parent_run_id=parent_run_id,
            created_at=now or datetime.now(UTC),
        )
        stored, created = await self._runs.create(run)
        if created:
            await self._queue.enqueue_digest_run(stored.id)
        return stored


class DigestWorker:
    def __init__(
        self,
        runs: RunRepository,
        results: ResultRepository,
        mailbox: MailboxPort,
        attachments: AttachmentExtractorPort,
        actions: ActionExtractorPort,
        outbox: CompletionOutboxPort,
        connections: MailboxConnectionRepository | None = None,
        *,
        extraction_limits: ExtractionLimits | None = None,
        knowledge_retriever: KnowledgeRetrieverPort | None = None,
        action_plan_generator: ActionPlanGeneratorPort | None = None,
        retrieval_limit: int = 5,
    ) -> None:
        self._runs, self._results, self._mailbox = runs, results, mailbox
        self._attachments, self._actions, self._outbox = attachments, actions, outbox
        self._connections = connections
        self._limits = extraction_limits or ExtractionLimits()
        self._knowledge_retriever = knowledge_retriever
        self._action_plan_generator = action_plan_generator
        self._retrieval_limit = retrieval_limit

    async def execute(
        self, run_id: str, *, user_timezone: str = "UTC", now: datetime | None = None
    ) -> DigestRun | None:
        clock = now or datetime.now(UTC)
        run = await self._runs.claim(run_id, clock)
        if run is None:
            return await self._runs.get(run_id)
        partial = False
        try:
            connection = (
                await self._connections.get(run.mailbox_connection_id)
                if self._connections is not None
                else None
            )
            source_provider = connection.provider if connection else "unknown"
            source_email = connection.email_address if connection else ""
            threads = await self._fetch_threads(run)
            await self._results.save_processed_emails(
                run.id,
                tuple(
                    ProcessedEmail(
                        provider_message_id=message.provider_message_id,
                        provider_thread_id=message.provider_thread_id,
                        subject=message.subject,
                        sender_address=message.sender_address,
                        received_at=message.received_at,
                        source_provider=source_provider,
                        source_email_address=source_email,
                    )
                    for thread in threads
                    for message in thread
                ),
            )
            contexts: list[ThreadContext] = []
            messages: dict[str, EmailEnvelope] = {}
            contexts_by_message: dict[str, ThreadContext] = {}
            for thread in threads:
                extracted = []
                for message in thread:
                    messages[message.provider_message_id] = message
                    run.attachments_found += len(message.attachments)
                    for ref in message.attachments:
                        if ref.size_bytes is not None and ref.size_bytes > self._limits.max_bytes:
                            partial = True
                            await self._warn(run, ref.filename, "ATTACHMENT_TOO_LARGE")
                            continue
                        try:
                            result = await self._attachments.extract(
                                ref.attachment_id,
                                ref.filename,
                                ref.declared_mime_type,
                                self._mailbox.download_attachment(
                                    run.mailbox_connection_id,
                                    message.provider_message_id,
                                    ref.attachment_id,
                                    self._limits.max_bytes,
                                ),
                                self._limits,
                            )
                            if result.warning_code:
                                partial = True
                                await self._warn(run, ref.filename, result.warning_code)
                            else:
                                run.attachments_extracted += 1
                                extracted.append(result)
                        except Exception:
                            partial = True
                            await self._warn(run, ref.filename, "ATTACHMENT_EXTRACTION_FAILED")
                context = ThreadContext(thread, tuple(extracted))
                contexts.append(context)
                for message in thread:
                    contexts_by_message[message.provider_message_id] = context

            batch = await self._actions.extract(user_timezone, clock, contexts)
            items: list[ActionItem] = []
            actionable: set[str] = set()
            fingerprints: set[str] = set()
            for email_result in batch.emails:
                source = messages.get(email_result.provider_message_id)
                if source is None or email_result.classification != "actionable":
                    continue
                actionable.add(source.provider_message_id)
                for candidate in email_result.action_items:
                    if not candidate.evidence or candidate.confidence.value == "low":
                        continue
                    actionable.update(
                        message_id
                        for message_id in candidate.related_message_ids
                        if message_id in messages
                    )
                    fingerprint = action_fingerprint(
                        run.mailbox_connection_id,
                        candidate.incident_key or source.provider_thread_id,
                        candidate.title,
                        candidate.deadline_at,
                    )
                    if fingerprint in fingerprints:
                        continue
                    fingerprints.add(fingerprint)
                    priority, reason = calculate_priority(
                        candidate.deadline_at,
                        clock,
                        required=candidate.required,
                        explicit_blocker=candidate.explicit_blocker,
                        impact=candidate.impact,
                    )
                    seen = await self._results.fingerprint_seen(
                        run.mailbox_connection_id, fingerprint
                    )
                    plan_steps = candidate.action_plan
                    knowledge_citations: tuple[KnowledgeCitation, ...] = ()
                    retrieval_status = "not_configured"
                    if self._knowledge_retriever and self._action_plan_generator:
                        try:
                            knowledge = await self._knowledge_retriever.retrieve(
                                build_action_retrieval_query(candidate),
                                user_id=run.user_id,
                                limit=self._retrieval_limit,
                            )
                            generated_plan = await self._action_plan_generator.generate(
                                action=candidate,
                                source=source,
                                thread=contexts_by_message[source.provider_message_id],
                                knowledge=knowledge,
                            )
                            plan_steps = generated_plan.steps
                            knowledge_citations = generated_plan.citations
                            retrieval_status = generated_plan.retrieval_status
                        except Exception:
                            logger.exception(
                                "Knowledge planning failed for action in run %s", run.id
                            )
                            partial = True
                            plan_steps = ()
                            retrieval_status = "plan_failed"
                    items.append(
                        ActionItem(
                            id=f"act_{uuid4().hex}",
                            run_id=run.id,
                            mailbox_connection_id=run.mailbox_connection_id,
                            provider_message_id=source.provider_message_id,
                            provider_thread_id=source.provider_thread_id,
                            fingerprint=fingerprint,
                            freshness=ActionFreshness.SEEN if seen else ActionFreshness.NEW,
                            title=candidate.title.strip(),
                            summary=candidate.summary.strip(),
                            sender_name=source.sender_name,
                            sender_address=source.sender_address,
                            email_subject=source.subject,
                            email_received_at=source.received_at,
                            email_deep_link=source.deep_link,
                            deadline_at=candidate.deadline_at,
                            deadline_source=candidate.deadline_source,
                            deadline_text=candidate.deadline_text,
                            priority=priority,
                            priority_reason=reason,
                            action_plan=tuple(
                                replace(
                                    step,
                                    source_provider=(
                                        source_provider
                                        if step.basis in {"email", "attachment"}
                                        else step.source_provider
                                    ),
                                    source_message_id=(
                                        source.provider_message_id
                                        if step.basis in {"email", "attachment"}
                                        else step.source_message_id
                                    ),
                                )
                                for step in plan_steps
                            ),
                            evidence=candidate.evidence,
                            confidence=candidate.confidence,
                            created_at=clock,
                            impact=candidate.impact,
                            incident_key=candidate.incident_key,
                            related_message_ids=tuple(
                                message_id
                                for message_id in candidate.related_message_ids
                                if message_id in messages
                            ),
                            source_provider=source_provider,
                            source_email_address=source_email,
                            source_connection_id=run.mailbox_connection_id,
                            knowledge_citations=knowledge_citations,
                            retrieval_status=retrieval_status,
                        )
                    )
            items.sort(key=lambda item: _action_item_sort_key(item, clock))
            await self._results.save_items(run.id, items)
            run.emails_actionable = len(actionable)
            run.action_items_count = len(items)
            run.ignored_emails_count = max(0, run.emails_processed - len(actionable))
            run.status = RunStatus.PARTIAL if partial else RunStatus.SUCCEEDED
        except Exception as exc:
            logger.exception("Digest run %s failed", run.id)
            run.status = RunStatus.FAILED
            run.error_code, run.error_message_safe = _safe_run_error(exc)
        run.completed_at = clock
        await self._runs.save(run)
        await self._outbox.add(DigestCompletedEvent(run.id, run.user_id, run.status, clock))
        return run


    async def _fetch_threads(self, run: DigestRun) -> list[tuple[EmailEnvelope, ...]]:
        threads: list[tuple[EmailEnvelope, ...]] = []
        message_ids: set[str] = set()
        messages_by_thread: dict[str, list[str]] = {}
        cursor: str | None = None
        while len(message_ids) < run.max_emails:
            page = await self._mailbox.search_unread(
                run.mailbox_connection_id,
                run.query,
                min(100, run.max_emails - len(message_ids)),
                cursor,
            )
            run.emails_matched = max(run.emails_matched, page.estimated_total or 0)
            for ref in page.messages:
                if ref.message_id in message_ids or len(message_ids) >= run.max_emails:
                    continue
                message_ids.add(ref.message_id)
                messages_by_thread.setdefault(ref.thread_id, []).append(ref.message_id)
            cursor = page.next_cursor
            if cursor is None or len(message_ids) >= run.max_emails:
                break

        for thread_id, selected_ids in messages_by_thread.items():
            thread = await self._mailbox.get_thread(run.mailbox_connection_id, thread_id)
            selected_id_set = set(selected_ids)
            selected = tuple(
                message for message in thread if message.provider_message_id in selected_id_set
            )
            run.emails_processed += len(selected)
            if selected:
                threads.append(selected)

        run.next_cursor = cursor
        run.truncated = cursor is not None or run.emails_matched > run.emails_processed
        if run.emails_matched == 0:
            run.emails_matched = run.emails_processed
        return threads

    async def _warn(self, run: DigestRun, filename: str, code: str) -> None:
        run.attachment_warnings_count += 1
        messages = {
            "ATTACHMENT_TOO_LARGE": "File vượt quá giới hạn kích thước.",
            "ATTACHMENT_UNSUPPORTED": "Định dạng file chưa được hỗ trợ.",
            "ATTACHMENT_TYPE_MISMATCH": "Loại file không khớp khai báo.",
            "ATTACHMENT_EXTRACTION_FAILED": "Không thể đọc nội dung file.",
            "ATTACHMENT_NEEDS_OCR": "File PDF không có lớp văn bản và cần OCR.",
        }
        await self._results.save_warning(
            run.id, AttachmentWarning(filename, code, messages.get(code, "File đã bị bỏ qua."))
        )


class CreateCombinedDigestRun:
    def __init__(
        self,
        combined_runs: CombinedRunRepository,
        create_child: CreateDigestRun,
    ) -> None:
        self._combined_runs = combined_runs
        self._create_child = create_child

    async def execute(
        self,
        *,
        user_id: str,
        connections: Sequence[MailboxConnection],
        idempotency_key: str,
        max_emails_per_mailbox: int,
        missing_providers: Sequence[str] = (),
        now: datetime | None = None,
    ) -> CombinedDigestRun:
        if not connections:
            raise ValueError("At least one mailbox connection is required")
        providers = [item.provider for item in connections]
        if len(set(providers)) != len(providers):
            raise ValueError("Only one mailbox connection per provider is allowed")
        clock = now or datetime.now(UTC)
        parent = CombinedDigestRun(
            id=f"run_{uuid4().hex}",
            user_id=user_id,
            idempotency_key=idempotency_key,
            child_run_ids=(),
            max_emails_per_mailbox=validate_max_emails(max_emails_per_mailbox),
            missing_providers=tuple(sorted(set(missing_providers))),
            created_at=clock,
        )
        parent, created = await self._combined_runs.create(parent)
        if not created:
            return parent
        children = []
        for connection in sorted(connections, key=lambda item: item.provider):
            child = await self._create_child.execute(
                user_id=user_id,
                mailbox_connection_id=connection.id,
                idempotency_key=f"{parent.id}:{connection.provider}",
                query="unread_inbox",
                max_emails=parent.max_emails_per_mailbox,
                parent_run_id=parent.id,
                now=clock,
            )
            children.append(child.id)
        parent.child_run_ids = tuple(children)
        await self._combined_runs.save(parent)
        return parent


class CombinedDigestWorker:
    def __init__(
        self,
        combined_runs: CombinedRunRepository,
        child_worker: DigestWorker,
    ) -> None:
        self._combined_runs = combined_runs
        self._child_worker = child_worker

    async def execute(
        self, run_id: str, *, user_timezone: str = "UTC", now: datetime | None = None
    ) -> CombinedDigestRun | None:
        clock = now or datetime.now(UTC)
        parent = await self._combined_runs.claim(run_id, clock)
        if parent is None:
            return await self._combined_runs.get(run_id)
        children = await asyncio.gather(
            *(
                self._child_worker.execute(child_id, user_timezone=user_timezone, now=clock)
                for child_id in parent.child_run_ids
            )
        )
        statuses = [child.status for child in children if child is not None]
        if statuses and all(status is RunStatus.SUCCEEDED for status in statuses):
            parent.status = RunStatus.SUCCEEDED
        elif statuses and all(status is RunStatus.FAILED for status in statuses):
            parent.status = RunStatus.FAILED
        else:
            parent.status = RunStatus.PARTIAL
        parent.completed_at = datetime.now(UTC) if now is None else clock
        await self._combined_runs.save(parent)
        return parent


class GetCombinedDigestResult:
    def __init__(
        self,
        combined_runs: CombinedRunRepository,
        results: ResultRepository,
    ) -> None:
        self._combined_runs = combined_runs
        self._results = results

    async def execute(self, run_id: str) -> dict[str, object]:
        parent = await self._combined_runs.get(run_id)
        if parent is None:
            raise RunNotFoundError(run_id)
        if parent.status not in TERMINAL_STATUSES:
            raise RunNotCompleteError("RUN_NOT_COMPLETE")
        items = [
            item
            for child_id in parent.child_run_ids
            for item in await self._results.list_items(child_id)
        ]
        clock = parent.completed_at or datetime.now(UTC)
        items.sort(key=lambda item: (*_action_item_sort_key(item, clock), item.id))
        warnings = [
            warning
            for child_id in parent.child_run_ids
            for warning in await self._results.list_warnings(child_id)
        ]
        processed = [
            email
            for child_id in parent.child_run_ids
            for email in await self._results.list_processed_emails(child_id)
        ]
        return {
            "run": parent,
            "actionItems": items,
            "nextActions": items[:3],
            "attachmentWarnings": warnings,
            "processedEmails": processed,
            "message": "Không có công việc cần xử lý" if not items else None,
        }


def _safe_run_error(exc: Exception) -> tuple[str, str]:
    """Return explicitly public error details without exposing secrets or email content."""
    error_code = getattr(exc, "error_code", None)
    safe_message = getattr(exc, "safe_message", None)
    if (
        isinstance(error_code, str)
        and error_code
        and isinstance(safe_message, str)
        and safe_message
    ):
        return error_code[:80], safe_message[:500]
    return "RUN_PROCESSING_FAILED", (
        "Xử lý email thất bại do lỗi nội bộ. Chi tiết kỹ thuật đã được ghi vào log backend."
    )


def _action_item_sort_key(item: ActionItem, clock: datetime) -> tuple[int, bool, datetime]:
    priority_order = {
        "urgent": 0,
        "high": 1,
        "medium": 2,
        "low": 3,
    }
    return (
        priority_order[item.priority.value],
        item.deadline_at is None,
        item.deadline_at or clock,
    )


class GetDigestResult:
    def __init__(self, runs: RunRepository, results: ResultRepository) -> None:
        self._runs, self._results = runs, results

    async def execute(self, run_id: str) -> dict[str, object]:
        run = await self._runs.get(run_id)
        if run is None:
            raise RunNotFoundError(run_id)
        if run.status not in TERMINAL_STATUSES:
            raise RunNotCompleteError("RUN_NOT_COMPLETE")
        items = list(await self._results.list_items(run_id))
        warnings = list(await self._results.list_warnings(run_id))
        processed_emails = list(await self._results.list_processed_emails(run_id))
        return {
            "run": run,
            "actionItems": items,
            "nextActions": items[:3],
            "attachmentWarnings": warnings,
            "processedEmails": processed_emails,
            "message": "Không có công việc cần xử lý" if not items else None,
        }
