import asyncio
from datetime import UTC, datetime
from typing import Any

from mail_todo.application.contracts import (
    ExtractedAction,
    RetrievedKnowledgeChunk,
    ThreadContext,
)
from mail_todo.application.knowledge import build_action_retrieval_query
from mail_todo.domain import (
    Confidence,
    DeadlineSource,
    EmailEnvelope,
    EvidenceRef,
    ExtractedAttachment,
)
from mail_todo.infrastructure.knowledge import (
    GroundedActionPlanGenerator,
    KnowledgeRetrieverAdapter,
)
from mail_todo.knowledge.domain.schemas import Chunk, DocumentStatus, SourceCoordinates
from mail_todo.knowledge.providers.base import StructuredResult
from mail_todo.knowledge.providers.key_pool import ApiKeyPool
from mail_todo.knowledge.retrieval.memory_store import MemoryChunkStore


def _action() -> ExtractedAction:
    return ExtractedAction(
        provider_message_id="m1",
        title="Khắc phục lỗi deploy HR-Chatbot",
        summary="Build production thất bại do cấu hình volume.",
        deadline_at=None,
        deadline_text=None,
        deadline_source=DeadlineSource.NONE,
        action_plan=(),
        evidence=(
            EvidenceRef("email_body", None, None, "Build failed vì volume không hợp lệ", "m1"),
        ),
        confidence=Confidence.HIGH,
        impact="production_blocked",
        incident_key="railway:eloquent-victory:hr-chatbot",
    )


def _message() -> EmailEnvelope:
    now = datetime(2026, 8, 6, tzinfo=UTC)
    return EmailEnvelope(
        "m1",
        "t1",
        None,
        "Deploy failed",
        "Ops",
        "ops@example.com",
        now,
        now,
        "Build failed vì volume không hợp lệ.",
    )


def test_retrieval_query_is_bounded_and_contains_action_semantics() -> None:
    query = build_action_retrieval_query(_action(), max_characters=300)

    assert "Khắc phục lỗi deploy HR-Chatbot" in query
    assert "railway:eloquent-victory:hr-chatbot" in query
    assert len(query) <= 300


def test_rag_key_pool_reuses_numbered_mail_gemini_keys() -> None:
    pool = ApiKeyPool.from_environment(
        "GEMINI",
        {"GEMINI_API_KEY_1": "first", "GEMINI_API_KEY_2": "second"},
    )

    assert pool.key_count == 2


def test_memory_retrieval_isolated_by_workspace() -> None:
    store = MemoryChunkStore()
    common = {
        "version": 1,
        "content_hash": "hash",
        "source_name": "procedure.md",
        "mime_type": "text/markdown",
        "status": DocumentStatus.READY,
        "coordinates": SourceCoordinates(doc_id="procedure"),
    }
    store.all_chunks = [
        Chunk(
            id="allowed",
            document_id="doc-allowed",
            text="quy trình deploy production",
            auto_metadata={"workspace_id": "company-a"},
            **common,
        ),
        Chunk(
            id="blocked",
            document_id="doc-blocked",
            text="quy trình deploy production",
            auto_metadata={"workspace_id": "company-b"},
            **common,
        ),
    ]

    hits = store.search("deploy production", filters={"workspace_id": "company-a"})

    assert [hit.chunk.id for hit in hits] == ["allowed"]


def test_mail_knowledge_retrieval_does_not_filter_by_workspace() -> None:
    store = MemoryChunkStore()
    common = {
        "version": 1,
        "content_hash": "hash",
        "source_name": "procedure.md",
        "mime_type": "text/markdown",
        "status": DocumentStatus.READY,
        "coordinates": SourceCoordinates(doc_id="procedure"),
    }
    store.all_chunks = [
        Chunk(
            id="legacy-without-workspace",
            document_id="doc-legacy",
            text="quy trình cấp lại Căn cước bị mất qua VNeID",
            **common,
        ),
        Chunk(
            id="other-workspace",
            document_id="doc-other",
            text="quy trình cấp lại Căn cước bị mất qua VNeID",
            auto_metadata={"workspace_id": "company-b"},
            **common,
        ),
    ]
    retriever = KnowledgeRetrieverAdapter(store)

    hits = asyncio.run(
        retriever.retrieve(
            "cấp lại Căn cước bị mất qua VNeID",
            user_id="user-1",
            limit=5,
        )
    )

    assert {hit.chunk_id for hit in hits} == {
        "legacy-without-workspace",
        "other-workspace",
    }


def test_grounded_plan_drops_procedure_steps_with_invalid_citations() -> None:
    class FakeProvider:
        name = "fake"

        def generate_structured(self, request: Any, response_model: Any) -> Any:
            del request
            value = response_model.model_validate(
                {
                    "steps": [
                        {
                            "instruction": "Kiểm tra log theo quy trình.",
                            "basis": "procedure",
                            "source_ids": ["K1"],
                        },
                        {
                            "instruction": "Thực hiện bước không có nguồn.",
                            "basis": "procedure",
                            "source_ids": ["K99"],
                        },
                        {
                            "instruction": "Xác nhận lỗi trong email.",
                            "basis": "email",
                            "source_ids": ["M1"],
                        },
                    ]
                }
            )
            return StructuredResult(value, "fake", "fake-model")

    async def scenario() -> None:
        message = _message()
        attachment = ExtractedAttachment(
            "a1", "error.txt", "text/plain", "hash", "extracted", "volume invalid"
        )
        knowledge = (
            RetrievedKnowledgeChunk(
                "chunk-1",
                "doc-1",
                1,
                "deploy-procedure.md",
                "Deploy failure",
                "Kiểm tra log và cấu hình trước khi deploy lại.",
                0.9,
            ),
        )
        generated = await GroundedActionPlanGenerator(FakeProvider()).generate(
            action=_action(),
            source=message,
            thread=ThreadContext((message,), (attachment,)),
            knowledge=knowledge,
        )

        assert [step.instruction for step in generated.steps] == [
            "Kiểm tra log theo quy trình.",
            "Xác nhận lỗi trong email.",
        ]
        assert generated.steps[0].source_refs == ("K1",)
        assert generated.citations[0].chunk_id == "chunk-1"

    asyncio.run(scenario())
