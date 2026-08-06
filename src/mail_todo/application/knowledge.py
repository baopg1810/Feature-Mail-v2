"""Pure helpers for turning an action candidate into a bounded RAG query."""

from .contracts import ExtractedAction


def build_action_retrieval_query(action: ExtractedAction, *, max_characters: int = 2000) -> str:
    parts = [
        f"Nhiệm vụ: {_single_line(action.title)}",
        f"Tóm tắt: {_single_line(action.summary)}",
    ]
    if action.incident_key:
        parts.append(f"Hệ thống hoặc sự cố: {_single_line(action.incident_key)}")
    if action.impact != "none":
        parts.append(f"Mức ảnh hưởng: {_single_line(action.impact)}")
    excerpts = [
        _single_line(item.excerpt)
        for item in action.evidence
        if item.excerpt.strip()
    ][:3]
    if excerpts:
        parts.append("Bằng chứng: " + " | ".join(excerpts))
    return "\n".join(parts)[:max_characters].rstrip()


def _single_line(value: str) -> str:
    return " ".join(value.split())
