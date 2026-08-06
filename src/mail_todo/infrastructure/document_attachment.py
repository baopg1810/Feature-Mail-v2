"""In-process document attachment parser for local/MVP deployments."""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator

from mail_todo.application.contracts import ExtractionLimits
from mail_todo.domain import ExtractedAttachment, ExtractedUnit
from mail_todo.knowledge.ingestion.parser import UnsupportedDocumentError, parse_document


class DocumentAttachmentExtractor:
    """Parse text, PDF and DOCX bytes without adding them to the knowledge index."""

    async def extract(
        self,
        attachment_id: str,
        filename: str,
        declared_mime_type: str,
        content: AsyncIterator[bytes],
        limits: ExtractionLimits,
    ) -> ExtractedAttachment:
        chunks: list[bytes] = []
        size = 0
        async for chunk in content:
            size += len(chunk)
            if size > limits.max_bytes:
                return _warning(
                    attachment_id,
                    filename,
                    declared_mime_type,
                    "ATTACHMENT_TOO_LARGE",
                )
            chunks.append(chunk)
        raw = b"".join(chunks)
        try:
            if declared_mime_type in {"text/plain", "text/csv", "application/json"}:
                text, detected_mime = raw.decode("utf-8-sig"), declared_mime_type
            else:
                text, detected_mime = parse_document(filename, raw)
        except (UnicodeDecodeError, UnsupportedDocumentError):
            return _warning(
                attachment_id,
                filename,
                declared_mime_type,
                "ATTACHMENT_UNSUPPORTED",
            )
        if not text.strip():
            code = (
                "ATTACHMENT_NEEDS_OCR"
                if detected_mime == "application/pdf"
                else "ATTACHMENT_EXTRACTION_FAILED"
            )
            return _warning(attachment_id, filename, detected_mime, code)
        bounded = text[: limits.max_characters]
        return ExtractedAttachment(
            attachment_id=attachment_id,
            filename=filename,
            detected_mime_type=detected_mime,
            sha256=hashlib.sha256(raw).hexdigest(),
            status="extracted",
            text=bounded,
            units=(ExtractedUnit("section", "content", bounded),),
        )


def _warning(
    attachment_id: str,
    filename: str,
    mime_type: str,
    code: str,
) -> ExtractedAttachment:
    return ExtractedAttachment(
        attachment_id=attachment_id,
        filename=filename,
        detected_mime_type=mime_type,
        sha256="",
        status="skipped",
        text=None,
        warning_code=code,
    )
