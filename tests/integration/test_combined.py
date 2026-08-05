import asyncio
from datetime import UTC, datetime

from mail_todo.application.contracts import EmailExtraction, ExtractedAction, ExtractionBatch
from mail_todo.application.services import (
    CombinedDigestWorker,
    CreateCombinedDigestRun,
    CreateDigestRun,
    DigestWorker,
    GetCombinedDigestResult,
)
from mail_todo.domain import (
    ActionPlanStep,
    Confidence,
    DeadlineSource,
    EmailEnvelope,
    EvidenceRef,
    MailboxConnection,
    RunStatus,
)
from mail_todo.infrastructure.mailbox import MailboxTemporaryError, ProviderRoutingMailboxAdapter
from mail_todo.infrastructure.memory import (
    FakeMailbox,
    InMemoryCombinedRunRepository,
    InMemoryOutbox,
    InMemoryQueue,
    InMemoryResultRepository,
    InMemoryRunRepository,
    SafeTextAttachmentExtractor,
)


class ConnectionRepository:
    def __init__(self, connections: list[MailboxConnection]) -> None:
        self.connections = {item.id: item for item in connections}

    async def get(self, connection_id: str) -> MailboxConnection | None:
        return self.connections.get(connection_id)

    async def upsert(self, connection: MailboxConnection) -> MailboxConnection:
        self.connections[connection.id] = connection
        return connection

    async def list_for_user(self, user_id: str) -> tuple[MailboxConnection, ...]:
        return tuple(item for item in self.connections.values() if item.user_id == user_id)

    async def delete(self, connection_id: str, user_id: str) -> bool:
        item = self.connections.get(connection_id)
        if item is None or item.user_id != user_id:
            return False
        del self.connections[connection_id]
        return True


class ConcurrentMailbox(FakeMailbox):
    def __init__(self, message: EmailEnvelope, started: set[str], ready: asyncio.Event) -> None:
        super().__init__([message])
        self.started = started
        self.ready = ready
        self.page_sizes: list[int] = []

    async def search_unread(
        self, connection_id: str, query: str, page_size: int, cursor: str | None = None
    ):
        self.started.add(connection_id)
        self.page_sizes.append(page_size)
        if len(self.started) == 2:
            self.ready.set()
        await asyncio.wait_for(self.ready.wait(), timeout=1)
        return await super().search_unread(connection_id, query, page_size, cursor)


class EchoActionExtractor:
    async def extract(self, user_timezone, current_time, threads):
        del user_timezone, current_time
        emails = []
        for thread in threads:
            for message in thread.messages:
                action = ExtractedAction(
                    provider_message_id=message.provider_message_id,
                    title="Same requested task",
                    summary="Please complete it.",
                    deadline_at=None,
                    deadline_text=None,
                    deadline_source=DeadlineSource.NONE,
                    action_plan=(ActionPlanStep(1, "Complete the request", "email"),),
                    evidence=(EvidenceRef("email_body", None, None, "Please complete"),),
                    confidence=Confidence.HIGH,
                )
                emails.append(
                    EmailExtraction(message.provider_message_id, "actionable", "request", (action,))
                )
        return ExtractionBatch(tuple(emails))


class FailingMailbox(FakeMailbox):
    async def search_unread(
        self, connection_id: str, query: str, page_size: int, cursor: str | None = None
    ):
        raise MailboxTemporaryError("Provider unavailable")


def _connection(connection_id: str, provider: str, email: str) -> MailboxConnection:
    now = datetime.now(UTC)
    return MailboxConnection(
        connection_id,
        "u1",
        provider,
        email,
        email,
        "encrypted",
        ("read",),
        "active",
        now,
        now,
    )


def _message(message_id: str) -> EmailEnvelope:
    now = datetime.now(UTC)
    return EmailEnvelope(
        message_id,
        f"thread-{message_id}",
        f"https://mail.example/{message_id}",
        "Task",
        "Sender",
        "sender@example.com",
        now,
        now,
        "Please complete it",
    )


def test_combined_run_is_concurrent_and_preserves_provider_sources() -> None:
    async def scenario() -> None:
        gmail = _connection("gmail-connection", "gmail", "user@gmail.com")
        outlook = _connection("outlook-connection", "outlook", "user@company.com")
        connections = ConnectionRepository([gmail, outlook])
        started: set[str] = set()
        ready = asyncio.Event()
        gmail_mailbox = ConcurrentMailbox(_message("gmail-message"), started, ready)
        outlook_mailbox = ConcurrentMailbox(_message("outlook-message"), started, ready)
        mailbox = ProviderRoutingMailboxAdapter(
            connections, {"gmail": gmail_mailbox, "outlook": outlook_mailbox}
        )
        child_runs = InMemoryRunRepository()
        combined_runs = InMemoryCombinedRunRepository()
        results = InMemoryResultRepository()
        child_creator = CreateDigestRun(child_runs, InMemoryQueue())
        creator = CreateCombinedDigestRun(combined_runs, child_creator)
        parent = await creator.execute(
            user_id="u1",
            connections=[gmail, outlook],
            idempotency_key="combined-request",
            max_emails_per_mailbox=7,
        )
        duplicate = await creator.execute(
            user_id="u1",
            connections=[gmail, outlook],
            idempotency_key="combined-request",
            max_emails_per_mailbox=7,
        )
        assert duplicate.id == parent.id
        worker = CombinedDigestWorker(
            combined_runs,
            DigestWorker(
                child_runs,
                results,
                mailbox,
                SafeTextAttachmentExtractor(),
                EchoActionExtractor(),
                InMemoryOutbox(),
                connections,
            ),
        )
        completed = await worker.execute(parent.id)
        assert completed is not None and completed.status is RunStatus.SUCCEEDED
        assert started == {gmail.id, outlook.id}
        assert gmail_mailbox.page_sizes == [7]
        assert outlook_mailbox.page_sizes == [7]
        result = await GetCombinedDigestResult(combined_runs, results).execute(parent.id)
        items = result["actionItems"]
        assert len(items) == 2
        assert {item.source_provider for item in items} == {"gmail", "outlook"}
        assert {item.title for item in items} == {"Same requested task"}
        assert all(item.action_plan[0].source_provider == item.source_provider for item in items)

    asyncio.run(scenario())


def test_single_connected_provider_succeeds_and_reports_missing_provider() -> None:
    async def scenario() -> None:
        gmail = _connection("gmail-connection", "gmail", "user@gmail.com")
        connections = ConnectionRepository([gmail])
        child_runs = InMemoryRunRepository()
        combined_runs = InMemoryCombinedRunRepository()
        results = InMemoryResultRepository()
        creator = CreateCombinedDigestRun(
            combined_runs, CreateDigestRun(child_runs, InMemoryQueue())
        )
        parent = await creator.execute(
            user_id="u1",
            connections=[gmail],
            idempotency_key="gmail-only",
            max_emails_per_mailbox=10,
            missing_providers=("outlook",),
        )
        worker = CombinedDigestWorker(
            combined_runs,
            DigestWorker(
                child_runs,
                results,
                ProviderRoutingMailboxAdapter(connections, {"gmail": FakeMailbox()}),
                SafeTextAttachmentExtractor(),
                EchoActionExtractor(),
                InMemoryOutbox(),
                connections,
            ),
        )
        completed = await worker.execute(parent.id)
        assert completed is not None and completed.status is RunStatus.SUCCEEDED
        assert completed.missing_providers == ("outlook",)

    asyncio.run(scenario())


def test_one_provider_failure_returns_partial_and_keeps_successful_items() -> None:
    async def scenario() -> None:
        gmail = _connection("gmail-connection", "gmail", "user@gmail.com")
        outlook = _connection("outlook-connection", "outlook", "user@company.com")
        connections = ConnectionRepository([gmail, outlook])
        child_runs = InMemoryRunRepository()
        combined_runs = InMemoryCombinedRunRepository()
        results = InMemoryResultRepository()
        parent = await CreateCombinedDigestRun(
            combined_runs, CreateDigestRun(child_runs, InMemoryQueue())
        ).execute(
            user_id="u1",
            connections=[gmail, outlook],
            idempotency_key="partial-providers",
            max_emails_per_mailbox=10,
        )
        worker = CombinedDigestWorker(
            combined_runs,
            DigestWorker(
                child_runs,
                results,
                ProviderRoutingMailboxAdapter(
                    connections,
                    {
                        "gmail": FakeMailbox([_message("gmail-message")]),
                        "outlook": FailingMailbox(),
                    },
                ),
                SafeTextAttachmentExtractor(),
                EchoActionExtractor(),
                InMemoryOutbox(),
                connections,
            ),
        )
        completed = await worker.execute(parent.id)
        assert completed is not None and completed.status is RunStatus.PARTIAL
        result = await GetCombinedDigestResult(combined_runs, results).execute(parent.id)
        items = result["actionItems"]
        assert len(items) == 1
        assert items[0].source_provider == "gmail"

    asyncio.run(scenario())
