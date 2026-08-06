"""Adapters for Gmail, persistence, queue, attachments, and AI providers."""

from .config import GeminiSettings, GmailSettings, GroqSettings, OutlookSettings
from .connections import SQLiteMailboxConnectionRepository
from .document_attachment import DocumentAttachmentExtractor
from .gemini import GeminiActionExtractor, GeminiKeyRotator, GoogleGenAITransport
from .gmail import GmailConnectionService, GmailMailboxAdapter
from .groq import GroqActionExtractor
from .mailbox import ProviderRoutingMailboxAdapter
from .memory import (
    FakeActionExtractor,
    FakeMailbox,
    InMemoryCombinedRunRepository,
    InMemoryOutbox,
    InMemoryQueue,
    InMemoryResultRepository,
    InMemoryRunRepository,
    SafeTextAttachmentExtractor,
)
from .outlook import OutlookConnectionService, OutlookMailboxAdapter

__all__ = [
    "FakeActionExtractor",
    "FakeMailbox",
    "DocumentAttachmentExtractor",
    "GeminiActionExtractor",
    "GeminiKeyRotator",
    "GeminiSettings",
    "GroqActionExtractor",
    "GroqSettings",
    "GmailConnectionService",
    "GmailMailboxAdapter",
    "GmailSettings",
    "OutlookConnectionService",
    "OutlookMailboxAdapter",
    "OutlookSettings",
    "ProviderRoutingMailboxAdapter",
    "GoogleGenAITransport",
    "InMemoryOutbox",
    "InMemoryCombinedRunRepository",
    "InMemoryQueue",
    "InMemoryResultRepository",
    "InMemoryRunRepository",
    "SafeTextAttachmentExtractor",
    "SQLiteMailboxConnectionRepository",
]
