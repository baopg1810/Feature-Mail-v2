"""Data contracts crossing application ports."""

from dataclasses import dataclass
from datetime import datetime

from mail_todo.domain import (
    ActionPlanStep,
    Confidence,
    DeadlineSource,
    EmailEnvelope,
    EvidenceRef,
    ExtractedAttachment,
    KnowledgeCitation,
)


@dataclass(frozen=True, slots=True)
class MessageRef:
    message_id: str
    thread_id: str


@dataclass(frozen=True, slots=True)
class SearchPage:
    messages: tuple[MessageRef, ...]
    next_cursor: str | None = None
    estimated_total: int | None = None


@dataclass(frozen=True, slots=True)
class ExtractionLimits:
    max_bytes: int = 20 * 1024 * 1024
    max_units: int = 100
    max_characters: int = 200_000
    timeout_seconds: int = 60


@dataclass(frozen=True, slots=True)
class ThreadContext:
    messages: tuple[EmailEnvelope, ...]
    attachments: tuple[ExtractedAttachment, ...]


@dataclass(frozen=True, slots=True)
class ExtractedAction:
    provider_message_id: str
    title: str
    summary: str
    deadline_at: datetime | None
    deadline_text: str | None
    deadline_source: DeadlineSource
    action_plan: tuple[ActionPlanStep, ...]
    evidence: tuple[EvidenceRef, ...]
    confidence: Confidence
    required: bool = True
    explicit_blocker: bool = False
    impact: str = "none"
    incident_key: str | None = None
    related_message_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class EmailExtraction:
    provider_message_id: str
    classification: str
    classification_reason: str
    action_items: tuple[ExtractedAction, ...]


@dataclass(frozen=True, slots=True)
class ExtractionBatch:
    emails: tuple[EmailExtraction, ...]


@dataclass(frozen=True, slots=True)
class RetrievedKnowledgeChunk:
    chunk_id: str
    document_id: str
    document_version: int
    source_name: str
    section: str | None
    text: str
    score: float


@dataclass(frozen=True, slots=True)
class GeneratedActionPlan:
    steps: tuple[ActionPlanStep, ...]
    citations: tuple[KnowledgeCitation, ...]
    retrieval_status: str = "succeeded"
