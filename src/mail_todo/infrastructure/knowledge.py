"""Adapters connecting the mail application to the embedded knowledge RAG."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, Field

from mail_todo.application.contracts import (
    ExtractedAction,
    GeneratedActionPlan,
    RetrievedKnowledgeChunk,
    ThreadContext,
)
from mail_todo.domain import ActionPlanStep, EmailEnvelope, KnowledgeCitation
from mail_todo.knowledge.prompts.loader import load_prompt, render_user_template
from mail_todo.knowledge.providers.base import GenerationProvider, GenerationRequest
from mail_todo.knowledge.retrieval.base import ChunkStore

_PLAN_PROMPT = load_prompt("action_plan_v1.yaml")


class _GeneratedStep(BaseModel):
    instruction: str = Field(min_length=1, max_length=600)
    basis: Literal["email", "attachment", "procedure", "inference", "suggestion"]
    source_ids: list[str] = Field(default_factory=list)


class _GeneratedPlan(BaseModel):
    steps: list[_GeneratedStep] = Field(default_factory=list, max_length=7)
    missing_information: list[str] = Field(default_factory=list)


class KnowledgeRetrieverAdapter:
    def __init__(
        self,
        store: ChunkStore,
        *,
        max_parallel: int = 4,
    ) -> None:
        self._store = store
        self._semaphore = asyncio.Semaphore(max_parallel)

    async def retrieve(
        self,
        query: str,
        *,
        user_id: str,
        limit: int,
    ) -> Sequence[RetrievedKnowledgeChunk]:
        del user_id  # Company-wide corpus for the current MVP workspace.
        async with self._semaphore:
            hits = await asyncio.to_thread(
                self._store.search,
                query,
                limit,
                None,
            )
        return tuple(
            RetrievedKnowledgeChunk(
                chunk_id=hit.chunk.id,
                document_id=hit.chunk.document_id,
                document_version=hit.chunk.version,
                source_name=hit.chunk.source_name,
                section=hit.chunk.section,
                text=hit.chunk.text,
                score=hit.score,
            )
            for hit in hits
            if hit.score > 0
        )


class GroundedActionPlanGenerator:
    def __init__(
        self,
        provider: GenerationProvider,
        *,
        max_context_characters: int = 30_000,
    ) -> None:
        self._provider = provider
        self._max_context_characters = max_context_characters

    async def generate(
        self,
        *,
        action: ExtractedAction,
        source: EmailEnvelope,
        thread: ThreadContext,
        knowledge: Sequence[RetrievedKnowledgeChunk],
    ) -> GeneratedActionPlan:
        context = _render_plan_prompt(action, source, thread, knowledge)
        prompt = render_user_template(
            _PLAN_PROMPT.user_template,
            context=context,
            question=action.title,
        )
        prompt = prompt[: self._max_context_characters]
        result = await asyncio.to_thread(
            self._provider.generate_structured,
            GenerationRequest(
                _PLAN_PROMPT.system_instruction,
                prompt,
                max_output_tokens=1800,
            ),
            _GeneratedPlan,
        )
        valid_ids = {f"K{index}" for index in range(1, len(knowledge) + 1)}
        valid_mail_ids = {f"M{index}" for index in range(1, len(thread.messages) + 1)}
        valid_attachment_ids = {
            f"A{index}" for index in range(1, len(thread.attachments) + 1)
        }
        steps: list[ActionPlanStep] = []
        used_knowledge_ids: set[str] = set()
        for raw in result.value.steps:
            source_refs = tuple(dict.fromkeys(raw.source_ids))
            if raw.basis == "procedure":
                source_refs = tuple(ref for ref in source_refs if ref in valid_ids)
                if not source_refs:
                    continue
                used_knowledge_ids.update(source_refs)
            elif raw.basis == "email":
                source_refs = tuple(ref for ref in source_refs if ref in valid_mail_ids)
                if not source_refs:
                    continue
            elif raw.basis == "attachment":
                source_refs = tuple(ref for ref in source_refs if ref in valid_attachment_ids)
                if not source_refs:
                    continue
            else:
                source_refs = ()
            steps.append(
                ActionPlanStep(
                    order=len(steps) + 1,
                    instruction=raw.instruction.strip(),
                    basis=raw.basis,
                    source_refs=source_refs,
                )
            )

        citations = tuple(
            KnowledgeCitation(
                id=f"K{index}",
                document_id=chunk.document_id,
                chunk_id=chunk.chunk_id,
                source_name=chunk.source_name,
                document_version=chunk.document_version,
                section=chunk.section,
                excerpt=chunk.text[:300],
            )
            for index, chunk in enumerate(knowledge, start=1)
            if f"K{index}" in used_knowledge_ids
        )
        return GeneratedActionPlan(
            steps=tuple(steps),
            citations=citations,
            retrieval_status="succeeded" if knowledge else "no_relevant_knowledge",
        )


def _render_plan_prompt(
    action: ExtractedAction,
    source: EmailEnvelope,
    thread: ThreadContext,
    knowledge: Sequence[RetrievedKnowledgeChunk],
) -> str:
    sections = [
        "ACTION ITEM",
        f"Title: {action.title}",
        f"Summary: {action.summary}",
        f"Deadline: {action.deadline_text or 'không có'}",
        f"Impact: {action.impact}",
        "",
        "MAIL CONTEXT",
    ]
    for index, message in enumerate(thread.messages, start=1):
        sections.extend(
            [
                f"[M{index}] Subject: {message.subject}",
                f"Sender: {message.sender_address}",
                message.text_body,
            ]
        )
    if source.provider_message_id not in {
        message.provider_message_id for message in thread.messages
    }:
        sections.extend(["[M1]", source.text_body])
    sections.extend(["", "ATTACHMENT CONTEXT"])
    for index, attachment in enumerate(thread.attachments, start=1):
        text = attachment.text or "\n".join(unit.text for unit in attachment.units)
        sections.extend([f"[A{index}] {attachment.filename}", text])
    sections.extend(["", "PROCEDURE CONTEXT"])
    for index, chunk in enumerate(knowledge, start=1):
        sections.extend(
            [
                f"[K{index}] source={chunk.source_name} section={chunk.section or '-'}",
                chunk.text,
            ]
        )
    return "\n".join(sections)
