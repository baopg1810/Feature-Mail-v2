from __future__ import annotations

import argparse
from pathlib import Path

import uvicorn

from mail_todo.knowledge.config import Settings
from mail_todo.knowledge.runtime import build_runtime


def serve() -> None:
    """Compatibility command that now starts the single Module Mail API."""
    parser = argparse.ArgumentParser(description="Run the unified Module Mail API")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true")
    args = parser.parse_args()
    uvicorn.run(
        "mail_todo.api.server:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        reload=args.reload,
    )


def ingest() -> None:
    parser = argparse.ArgumentParser(description="Ingest a file or directory")
    parser.add_argument("path", type=Path)
    args = parser.parse_args()
    settings = Settings()
    runtime = build_runtime(settings)
    try:
        paths = sorted(args.path.iterdir()) if args.path.is_dir() else [args.path]
        for path in paths:
            if path.suffix.lower() not in {".md", ".txt", ".pdf", ".docx"}:
                continue
            document = runtime.ingestion.ingest_bytes(
                path.name,
                path.read_bytes(),
                {
                    "document_type": "procedure",
                    "workspace_id": getattr(settings, "workspace_id", "company"),
                },
            )
            print(f"{document.source_name}: {document.status} v{document.version} ({document.id})")
    except BaseException:
        try:
            runtime.flush()
        except BaseException:
            pass
        raise
    else:
        runtime.flush()
