"""Factories and service container for the unified company-knowledge runtime."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mail_todo.knowledge.config import MainProvider, Settings
from mail_todo.knowledge.generation.service import ChatService
from mail_todo.knowledge.ingestion.enrichment import LLMChunkEnricher
from mail_todo.knowledge.ingestion.service import IngestionService
from mail_todo.knowledge.observability.tracing import Tracer
from mail_todo.knowledge.providers.base import GenerationProvider
from mail_todo.knowledge.storage.registry import DocumentRegistry

if TYPE_CHECKING:
    from mail_todo.knowledge.retrieval.base import ChunkStore


@dataclass(slots=True)
class KnowledgeRuntime:
    """One shared set of RAG services for mail planning, HTTP and CLI use."""

    settings: Settings
    provider: GenerationProvider
    store: ChunkStore
    registry: DocumentRegistry
    tracer: Tracer
    ingestion: IngestionService
    chat: ChatService

    def flush(self) -> None:
        self.tracer.flush()


def build_runtime(
    settings: Settings,
    provider: GenerationProvider | None = None,
    store: ChunkStore | None = None,
) -> KnowledgeRuntime:
    """Build every knowledge service once and share it across all consumers."""
    if store is None:
        if provider is not None:
            from mail_todo.knowledge.retrieval.memory_store import MemoryChunkStore

            store = MemoryChunkStore()
        else:
            store = build_store(settings)
    provider = provider or build_provider(settings)
    registry = DocumentRegistry(settings.registry_path)
    tracer = Tracer(settings)
    enricher = LLMChunkEnricher(provider) if settings.enable_enrichment else None
    ingestion = IngestionService(
        registry,
        store,
        settings.upload_dir,
        enricher,
        tracer,
    )
    chat = ChatService(store, provider, tracer, settings.retrieval_limit)
    return KnowledgeRuntime(
        settings=settings,
        provider=provider,
        store=store,
        registry=registry,
        tracer=tracer,
        ingestion=ingestion,
        chat=chat,
    )


def build_provider(settings: Settings) -> GenerationProvider:
    from mail_todo.knowledge.providers.router import ProviderRouter

    primary = _build_configured_provider(settings, settings.main_provider)
    fallback = _build_fallback_provider(settings)
    return ProviderRouter(primary, fallback, max_attempts=settings.provider_max_attempts)


def build_store(settings: Settings) -> ChunkStore:
    from mail_todo.knowledge.providers.gemini import GeminiEmbeddingProvider
    from mail_todo.knowledge.providers.jina import JinaEmbeddingProvider, JinaReranker
    from mail_todo.knowledge.retrieval.qdrant_store import QdrantChunkStore

    jina_pool = settings.build_jina_key_pool()
    if jina_pool.key_count > 0 and settings.embedding_model.startswith("jina-"):
        embedder: Any = JinaEmbeddingProvider(
            api_key=jina_pool,
            model=settings.embedding_model,
            output_dimension=settings.vector_size,
            timeout_seconds=settings.provider_timeout_seconds,
        )
    else:
        embedder = GeminiEmbeddingProvider(
            settings.build_gemini_key_pool(),
            settings.embedding_model,
            settings.vector_size,
            settings.provider_timeout_seconds,
        )
    reranker = (
        JinaReranker(
            api_key=jina_pool,
            model=settings.reranker_model,
            timeout_seconds=settings.provider_timeout_seconds,
        )
        if jina_pool.key_count > 0 and settings.reranker_model
        else None
    )
    return QdrantChunkStore(
        settings.qdrant_url,
        settings.qdrant_api_key,
        settings.qdrant_collection,
        settings.vector_size,
        embedder,
        settings.lexical_candidate_limit,
        settings.min_dense_score,
        reranker=reranker,
    )


def _build_configured_provider(
    settings: Settings, provider: MainProvider
) -> GenerationProvider:
    if provider is MainProvider.GEMINI:
        from mail_todo.knowledge.providers.gemini import GeminiProvider

        return GeminiProvider(
            settings.build_gemini_key_pool(),
            settings.gemini_model,
            settings.provider_timeout_seconds,
            settings.structured_max_retries,
        )
    if provider is MainProvider.OPENROUTER:
        from mail_todo.knowledge.providers.openrouter import OpenRouterProvider

        return OpenRouterProvider(
            settings.openrouter_api_key,
            settings.openrouter_model,
            settings.openrouter_allowed_models,
            settings.provider_timeout_seconds,
            settings.structured_max_retries,
        )
    if provider is MainProvider.OPENAI:
        from mail_todo.knowledge.providers.openai import OpenAIProvider

        return OpenAIProvider(
            settings.openai_api_key,
            settings.openai_model,
            settings.provider_timeout_seconds,
            settings.structured_max_retries,
        )
    raise AssertionError(f"Unsupported main provider: {provider}")


def _build_fallback_provider(settings: Settings) -> GenerationProvider | None:
    for provider in MainProvider:
        if provider is settings.main_provider:
            continue
        if provider is MainProvider.OPENROUTER and not settings.openrouter_api_key:
            continue
        if provider is MainProvider.OPENAI and not settings.openai_api_key:
            continue
        try:
            return _build_configured_provider(settings, provider)
        except ValueError:
            continue
    return None
