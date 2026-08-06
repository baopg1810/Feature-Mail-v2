from mail_todo.knowledge.config import Settings, TraceMode
from mail_todo.knowledge.domain.schemas import Chunk, DocumentStatus, SourceCoordinates
from mail_todo.knowledge.generation.service import ChatService
from mail_todo.knowledge.retrieval.memory_store import MemoryChunkStore
from tests.knowledge.support.providers import CitedProvider
from tests.knowledge.support.tracing import RecordingTracer


def test_trace_metadata_is_updated_before_span_closes() -> None:
    class ActiveSpan:
        active = False

        def __enter__(self):
            self.active = True
            return self

        def __exit__(self, *args):
            self.active = False

    class StrictTracer:
        def span(self, name, metadata):
            return ActiveSpan()

        def safe_payload(self, payload):
            return payload

        def update(self, observation, metadata):
            assert observation.active, "trace updated after span closed"

    store = MemoryChunkStore()
    store.replace_document(
        "doc",
        [
            Chunk(
                id="chunk",
                document_id="doc",
                version=1,
                text="Nhân viên được nghỉ 15 ngày.",
                content_hash="hash",
                source_name="leave.md",
                mime_type="text/markdown",
                status=DocumentStatus.READY,
                coordinates=SourceCoordinates(doc_id="policy.md"),
            )
        ],
    )
    service = ChatService(store, CitedProvider(), StrictTracer(), retrieval_limit=5)  # type: ignore[arg-type]

    response = service.answer("Nghỉ phép?")

    assert response.citations[0].source_name == "leave.md"


def test_metadata_only_traces_redact_retrieval_content_and_final_answer() -> None:
    store = MemoryChunkStore()
    store.replace_document(
        "doc",
        [
            Chunk(
                id="chunk",
                document_id="doc",
                version=1,
                text="Leave policy permits fifteen days.",
                content_hash="hash",
                source_name="leave.md",
                mime_type="text/markdown",
                status=DocumentStatus.READY,
                coordinates=SourceCoordinates(
                    doc_id="policy.md",
                    chapter="Leave",
                    article="15 days",
                ),
                retrieval_text="Retrieval-only leave policy text.",
                summary="Summary of leave policy.",
                hypothesis_questions=["How many leave days?"],
                auto_metadata={"topic": "leave"},
            )
        ],
    )
    tracer = RecordingTracer(
        Settings(
            trace_mode=TraceMode.METADATA_ONLY,
            langfuse_public_key="",
            langfuse_secret_key="",
        )
    )
    service = ChatService(store, CitedProvider(), tracer, retrieval_limit=5)  # type: ignore[arg-type]

    response = service.answer("Leave policy?")

    retrieval = tracer.observation("retrieval")
    top_hit = retrieval.updates[0]["top_k"][0]
    assert not {
        "text",
        "retrieval_text",
        "summary",
        "hypothesis_questions",
        "auto_metadata",
    }.intersection(top_hit)
    assert top_hit == {
        "rank": 1,
        "score": 1.0,
        "chunk_id": "chunk",
        "document_id": "doc",
        "version": 1,
        "source_name": "leave.md",
        "mime_type": "text/markdown",
        "status": "ready",
        "section": None,
        "position": 0,
        "content_hash": "hash",
        "doc_id": "policy.md",
        "chapter": "Leave",
        "article": "15 days",
    }
    generation = tracer.observation("generation")
    assert "answer" not in generation.updates[0]
    assert response.citations[0].id == "C1"


def test_full_traces_include_raw_retrieval_text() -> None:
    raw_text = "Leave policy permits fifteen days."
    store = MemoryChunkStore()
    store.replace_document(
        "doc",
        [
            Chunk(
                id="chunk",
                document_id="doc",
                version=1,
                text=raw_text,
                content_hash="hash",
                source_name="leave.md",
                mime_type="text/markdown",
                status=DocumentStatus.READY,
                coordinates=SourceCoordinates(doc_id="policy.md"),
            )
        ],
    )
    tracer = RecordingTracer(TraceMode.FULL)
    service = ChatService(store, CitedProvider(), tracer, retrieval_limit=5)  # type: ignore[arg-type]

    service.answer("Leave policy?")

    top_hit = tracer.observation("retrieval").updates[0]["top_k"][0]
    assert top_hit["text"] == raw_text
    assert not {
        "retrieval_text",
        "summary",
        "hypothesis_questions",
        "auto_metadata",
    }.intersection(top_hit)
