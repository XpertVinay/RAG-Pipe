"""Prompt optimization, chunk overlap deduplication, token-budget pruning, and prefix-cache formatting."""

import re
from typing import Any, Dict, List, Optional, Tuple
from langchain_core.documents import Document as LCDocument
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from app.agent.meaning import COMMON_STOPWORDS
from app.config import get_settings


def estimate_tokens(text: str) -> int:
    """Fast heuristic token estimator (~4 chars per token)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def _normalize_whitespace(text: str) -> str:
    """Collapse excessive newlines and trailing spaces without altering markdown structure."""
    if not text:
        return ""
    cleaned = re.sub(r"[ \t]+\n", "\n", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def deduplicate_chunk_overlaps(
    docs: List[LCDocument],
    max_overlap_chars: int = 240,
    min_overlap_chars: int = 24,
) -> List[LCDocument]:
    """Strip overlapping boundary text across chunks from the same document and normalize whitespace."""
    if not docs:
        return []

    last_text_by_doc: Dict[str, str] = {}
    deduped: List[LCDocument] = []

    for doc in docs:
        meta = dict(doc.metadata or {})
        doc_id = str(meta.get("document_id", ""))
        text = _normalize_whitespace(doc.page_content or "")

        if doc_id and doc_id in last_text_by_doc and text:
            prev = last_text_by_doc[doc_id]
            search_limit = min(max_overlap_chars, len(prev), len(text))
            overlap_len = 0
            # Find longest suffix of prev that matches prefix of text
            prev_tail = prev[-search_limit:]
            for k in range(search_limit, min_overlap_chars - 1, -1):
                if text.startswith(prev_tail[-k:]):
                    overlap_len = k
                    break
            if overlap_len >= min_overlap_chars:
                trimmed = text[overlap_len:].lstrip(" \t\r\n.,;:-")
                if trimmed:
                    text = trimmed

        if doc_id and text:
            last_text_by_doc[doc_id] = text

        deduped.append(LCDocument(page_content=text, metadata=meta))

    return deduped


def _score_sentence(sentence: str, query_terms: set[str]) -> float:
    if not query_terms:
        return 0.0
    words = set(re.findall(r"\w+", sentence.lower()))
    return float(len(words.intersection(query_terms)))


def prune_context_to_budget(
    formatted_chunks: List[str],
    query: str,
    max_tokens: int,
) -> Tuple[str, Dict[str, int]]:
    """Trim formatted context chunks to fit within max_tokens while preserving high-signal sentences."""
    if not formatted_chunks:
        return "", {"original_tokens": 0, "compressed_tokens": 0, "tokens_saved": 0}

    full_text = "\n\n".join(formatted_chunks)
    original_tokens = estimate_tokens(full_text)
    if max_tokens <= 0 or original_tokens <= max_tokens:
        return full_text, {
            "original_tokens": original_tokens,
            "compressed_tokens": original_tokens,
            "tokens_saved": 0,
        }

    query_terms = {
        t.lower()
        for t in re.findall(r"\w+", query or "")
        if len(t) > 2 and t.lower() not in COMMON_STOPWORDS
    }

    selected_parts: List[str] = []
    used_tokens = 0

    for idx, chunk in enumerate(formatted_chunks):
        chunk_tokens = estimate_tokens(chunk)
        remaining = max_tokens - used_tokens
        if remaining <= 24:
            break

        if chunk_tokens <= remaining:
            selected_parts.append(chunk)
            used_tokens += chunk_tokens
            continue

        # Split header line from body if present
        lines = chunk.splitlines()
        header = lines[0] if lines and (lines[0].startswith("--- Source:") or lines[0].startswith("--- [")) else ""
        body = "\n".join(lines[1:]) if header else chunk

        # For the top-ranked chunk (idx == 0) or when no query terms exist, keep leading slice within budget
        if idx == 0 or not query_terms:
            # Reserve ~40% of budget for secondary chunks when multiple chunks exist
            alloc_tokens = int(max_tokens * 0.6) if (idx == 0 and len(formatted_chunks) > 1) else remaining
            alloc_tokens = min(remaining, max(32, alloc_tokens))
            char_budget = max(120, (alloc_tokens * 4) - len(header) - 8)
            snippet = body[:char_budget].rstrip()
            part = f"{header}\n{snippet}..." if header else f"{snippet}..."
            selected_parts.append(part)
            used_tokens += estimate_tokens(part)
            continue

        # Extractive sentence selection for secondary chunks
        sentences = re.split(r"(?<=[.!?])\s+|\n+", body)
        scored = [
            (s_idx, _score_sentence(sent, query_terms), sent.strip())
            for s_idx, sent in enumerate(sentences)
            if sent.strip()
        ]
        # Keep highest-scoring sentences in original order
        scored.sort(key=lambda x: x[1], reverse=True)
        picked: List[Tuple[int, str]] = []
        avail_chars = max(80, (remaining * 4) - len(header) - 8)
        cur_chars = 0
        for s_idx, score, sent in scored:
            if score <= 0 and picked:
                continue
            if cur_chars + len(sent) + 1 <= avail_chars:
                picked.append((s_idx, sent))
                cur_chars += len(sent) + 1
        if not picked and sentences:
            first_s = sentences[0].strip()[:avail_chars]
            if first_s:
                picked.append((0, first_s))

        picked.sort(key=lambda x: x[0])
        compressed_body = " ".join(s for _, s in picked).strip()
        if compressed_body:
            part = f"{header}\n{compressed_body}" if header else compressed_body
            selected_parts.append(part)
            used_tokens += estimate_tokens(part)

    compressed_text = "\n\n".join(selected_parts)
    compressed_tokens = estimate_tokens(compressed_text)
    tokens_saved = max(0, original_tokens - compressed_tokens)
    return compressed_text, {
        "original_tokens": original_tokens,
        "compressed_tokens": compressed_tokens,
        "tokens_saved": tokens_saved,
    }


def trim_chat_history_to_budget(
    chat_history: Optional[List[Dict[str, str]]],
    current_query: str,
    max_turns: int = 8,
    max_tokens: int = 600,
) -> List[Any]:
    """Build LangChain chat history messages bounded by both turn count and token budget."""
    if not chat_history:
        return []

    history_items = list(chat_history)
    if (
        history_items
        and history_items[-1].get("role") == "user"
        and history_items[-1].get("content", "").strip() == (current_query or "").strip()
    ):
        history_items = history_items[:-1]

    recent = history_items[-max_turns:]
    selected_reversed: List[Any] = []
    used_tokens = 0

    for offset, item in enumerate(reversed(recent)):
        role = item.get("role")
        content = (item.get("content") or "").strip()
        if not content:
            continue

        # Compress older assistant turns beyond the most recent pair
        if offset >= 2 and role == "assistant" and len(content) > 360:
            content = content[:320].rstrip() + "..."

        msg_tokens = estimate_tokens(content)
        if max_tokens > 0 and used_tokens + msg_tokens > max_tokens:
            if not selected_reversed and max_tokens >= 40:
                char_cap = max_tokens * 4
                content = content[:char_cap].rstrip() + "..."
                msg_tokens = estimate_tokens(content)
            else:
                break

        if role == "user":
            selected_reversed.append(HumanMessage(content=content))
        elif role == "assistant":
            selected_reversed.append(AIMessage(content=content))
        else:
            continue
        used_tokens += msg_tokens

    selected_reversed.reverse()
    return selected_reversed


def format_system_messages_for_cache(
    static_prefix: str,
    dynamic_suffix: str,
    provider_name: Optional[str] = None,
) -> List[SystemMessage]:
    """Assemble SystemMessage placing invariant prefix first for provider KV/prefix caching."""
    s = get_settings()
    prov = (provider_name or s.DEFAULT_CHAT_PROVIDER or "").lower()

    if prov == "anthropic" and getattr(s, "ANTHROPIC_PROMPT_CACHING_ENABLED", True):
        return [
            SystemMessage(
                content=[
                    {
                        "type": "text",
                        "text": static_prefix,
                        "cache_control": {"type": "ephemeral"},
                    },
                    {
                        "type": "text",
                        "text": dynamic_suffix,
                    },
                ]
            )
        ]

    return [SystemMessage(content=f"{static_prefix}\n\n{dynamic_suffix}")]
