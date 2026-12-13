"""Grounding verification, numbered source formatting, and document evidence attribution helpers."""

import re
from typing import Any, Dict, List, Optional, Sequence, Tuple
from langchain_core.documents import Document as LCDocument

from app.agent.meaning import COMMON_STOPWORDS
from app.core.prompt_optimizer import prune_context_to_budget
from app.core.security import sanitize_retrieved_text
from app.schemas.chat import Citation

INSUFFICIENT_INFO_PHRASE = "do not contain sufficient information"

_EXCEPTION_OR_ERROR_RE = re.compile(r"\b([A-Z][a-zA-Z0-9]*(?:Error|Exception))\b")
_CAMEL_OR_SNAKE_RE = re.compile(r"\b([a-z]+_[a-z0-9_]+|[a-z]+[A-Z][a-zA-Z0-9]+)\b")
_DECLARED_IDENT_RE = re.compile(r"\b(?:const|let|var|function|def|class)\s+([A-Za-z_][A-Za-z0-9_]{2,})\b")
_SPECIFIC_NUMBER_RE = re.compile(r"(?<![\[`])\b(\d{2,}(?:\.\d+)?%?|\d+\.\d+%?)\b(?![\]`])")
_INLINE_CITE_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")
_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_EVIDENCE_SECTION_RE = re.compile(r"(?:###\s*📍\s*Document Evidence|Document Evidence\s*&?\s*Locations)", re.IGNORECASE)

# Generic technical/formatting terms that should not trigger false unsupported-claim flags
_BENIGN_CAMEL_SNAKE = {
    "document_id", "chunk_id", "page_number", "start_line", "end_line",
    "matched_quote", "relevance_score",
}


def format_source_header(index: int, meta: Optional[Dict[str, Any]]) -> str:
    """Build a numbered source header carrying document name, page, lines, chunk, and section."""
    m = meta or {}
    source_name = m.get("filename") or f"doc_{index}"
    page_num = m.get("page") or 1
    parts = [f"Source: {source_name}", f"Page {page_num}"]

    start_line = m.get("start_line")
    end_line = m.get("end_line")
    if start_line is not None and end_line is not None:
        line_str = f"Line {start_line}" if start_line == end_line else f"Lines {start_line}-{end_line}"
        parts.append(line_str)

    chunk_index = m.get("chunk_index")
    if chunk_index is not None:
        parts.append(f"Chunk #{int(chunk_index) + 1}")

    section = m.get("section")
    if section:
        parts.append(f"Section: {section}")

    return f"--- [{index}] {' | '.join(parts)} ---"


def format_grounded_context_chunks(
    documents: Sequence[LCDocument],
    query: str,
    max_tokens: int,
) -> Tuple[str, Dict[str, int]]:
    """Format retrieved chunks with numbered provenance headers and prune to token budget."""
    formatted_contexts: List[str] = []
    for i, doc in enumerate(documents, start=1):
        header = format_source_header(i, doc.metadata)
        cleaned_content = sanitize_retrieved_text(doc.page_content)
        formatted_contexts.append(f"{header}\n{cleaned_content}")

    return prune_context_to_budget(formatted_contexts, query, max_tokens=max_tokens)


def _salient_tokens(text: str) -> set[str]:
    """Extract lowercase salient non-stopword tokens of length >= 3."""
    return {
        t.lower()
        for t in re.findall(r"\w+", text or "")
        if len(t) >= 3 and t.lower() not in COMMON_STOPWORDS
    }


def extract_best_quote_from_chunk(
    chunk_text: str,
    query: str = "",
    answer: str = "",
    max_chars: int = 240,
) -> str:
    """Select the most relevant verbatim line or sentence from a retrieved chunk."""
    if not chunk_text:
        return ""

    # Strip evidence appendix from answer before scoring overlap
    clean_answer = _EVIDENCE_SECTION_RE.split(answer or "")[0]
    q_tokens = _salient_tokens(query)
    a_tokens = _salient_tokens(clean_answer)

    candidates: List[str] = []
    for raw_line in chunk_text.replace("\r\n", "\n").split("\n"):
        ln = re.sub(r"\s+", " ", raw_line).strip()
        if ln:
            candidates.append(ln)

    if not candidates:
        return chunk_text[:max_chars].strip()

    best_line = candidates[0]
    best_score = -1.0
    for idx, cand in enumerate(candidates):
        cand_tokens = _salient_tokens(cand)
        if not cand_tokens:
            continue
        score = (2.0 * len(cand_tokens & a_tokens)) + (1.5 * len(cand_tokens & q_tokens))
        # Slight tie-break for non-heading substantive lines
        if len(cand) >= 25 and not cand.startswith("#"):
            score += 0.25
        if score > best_score:
            best_score = score
            best_line = cand

    if len(best_line) > max_chars:
        return best_line[: max_chars - 3].rstrip() + "..."
    return best_line


def enrich_citations_with_evidence(
    citations: Sequence[Any],
    documents: Sequence[LCDocument],
    query: str = "",
    answer: str = "",
) -> List[Citation]:
    """Populate line ranges, section headings, chunk index, and verbatim quotes on citations."""
    enriched: List[Citation] = []
    for idx, c in enumerate(citations):
        c_dict = c.model_dump() if isinstance(c, Citation) else dict(c)
        doc = documents[idx] if idx < len(documents) else None
        meta = (doc.metadata or {}) if doc else {}
        chunk_text = doc.page_content if doc else c_dict.get("excerpt", "")

        if c_dict.get("chunk_index") is None and meta.get("chunk_index") is not None:
            c_dict["chunk_index"] = meta.get("chunk_index")
        if c_dict.get("start_line") is None and meta.get("start_line") is not None:
            c_dict["start_line"] = meta.get("start_line")
        if c_dict.get("end_line") is None and meta.get("end_line") is not None:
            c_dict["end_line"] = meta.get("end_line")
        if not c_dict.get("section") and meta.get("section"):
            c_dict["section"] = meta.get("section")

        if not c_dict.get("matched_quote") and chunk_text:
            c_dict["matched_quote"] = extract_best_quote_from_chunk(
                chunk_text=chunk_text,
                query=query,
                answer=answer,
            )

        enriched.append(Citation(**c_dict))
    return enriched


def verify_answer_grounding(
    answer: str,
    documents: Sequence[LCDocument],
    citations: Sequence[Any],
    query: str = "",
) -> Dict[str, Any]:
    """Deterministically audit an answer against retrieved chunks to detect hallucinations."""
    if not answer or not answer.strip():
        return {
            "is_grounded": False,
            "grounding_score": 0.0,
            "unsupported_claims": [],
            "out_of_bounds_citations": [],
        }

    ans_lower = answer.lower()
    if INSUFFICIENT_INFO_PHRASE in ans_lower:
        return {
            "is_grounded": True,
            "grounding_score": 1.0,
            "unsupported_claims": [],
            "out_of_bounds_citations": [],
        }

    if not documents:
        return {
            "is_grounded": False,
            "grounding_score": 0.0,
            "unsupported_claims": [],
            "out_of_bounds_citations": [],
        }

    # Evaluate only the synthesized body (exclude appended Document Evidence section)
    body = _EVIDENCE_SECTION_RE.split(answer)[0].strip()
    if not body:
        body = answer.strip()

    context_text = "\n".join((doc.page_content or "") for doc in documents)
    context_lower = context_text.lower()
    query_lower = (query or "").lower()

    # 1. Check for fabricated/out-of-bounds inline citations like [5] when only 2 sources exist
    body_no_code = _CODE_FENCE_RE.sub(" ", body)
    out_of_bounds: List[int] = []
    max_cite = len(citations)
    for m in _INLINE_CITE_RE.finditer(body_no_code):
        for raw_num in m.group(1).split(","):
            num = int(raw_num.strip())
            if num < 1 or (max_cite > 0 and num > max_cite):
                if num not in out_of_bounds:
                    out_of_bounds.append(num)

    # 2. Check for fabricated Error/Exception names, code identifiers, or multi-digit/decimal numbers
    unsupported: List[str] = []

    for err_name in _EXCEPTION_OR_ERROR_RE.findall(body):
        if err_name.lower() not in context_lower and err_name.lower() not in query_lower:
            if err_name not in unsupported:
                unsupported.append(err_name)

    for ident in _CAMEL_OR_SNAKE_RE.findall(body) + _DECLARED_IDENT_RE.findall(body):
        if ident.lower() in _BENIGN_CAMEL_SNAKE:
            continue
        if ident.lower() not in context_lower and ident.lower() not in query_lower:
            if ident not in unsupported:
                unsupported.append(ident)

    for num_tok in _SPECIFIC_NUMBER_RE.findall(body_no_code):
        num_clean = num_tok.rstrip("%")
        if num_clean not in context_lower and num_clean not in query_lower:
            if num_tok not in unsupported:
                unsupported.append(num_tok)

    # 3. Compute substantive lexical grounding ratio against context + query
    ctx_tokens = _salient_tokens(context_text) | _salient_tokens(query)
    ctx_stems = {t[:5] for t in ctx_tokens if len(t) >= 5}
    ans_tokens = _salient_tokens(body)

    if ans_tokens:
        matched = sum(
            1
            for tok in ans_tokens
            if tok in ctx_tokens or (len(tok) >= 5 and tok[:5] in ctx_stems)
        )
        overlap_ratio = matched / len(ans_tokens)
    else:
        overlap_ratio = 1.0

    has_inline_cites = bool(_INLINE_CITE_RE.search(body_no_code))

    # Determine whether hallucination / unsupported claims are present
    has_fabricated_error = any(
        _EXCEPTION_OR_ERROR_RE.match(item) for item in unsupported
    )
    too_many_unsupported = len(unsupported) >= 2
    severely_ungrounded_body = len(ans_tokens) >= 8 and (
        overlap_ratio < 0.22 or (not has_inline_cites and overlap_ratio < 0.35)
    )

    is_grounded = not (
        bool(out_of_bounds)
        or has_fabricated_error
        or too_many_unsupported
        or severely_ungrounded_body
    )

    score = overlap_ratio
    if unsupported:
        score = max(0.0, score - 0.15 * len(unsupported))
    if out_of_bounds:
        score = max(0.0, score - 0.25)

    return {
        "is_grounded": is_grounded,
        "grounding_score": round(min(1.0, max(0.0, score)), 3),
        "unsupported_claims": unsupported[:8],
        "out_of_bounds_citations": out_of_bounds,
    }


def build_evidence_appendix(
    citations: Sequence[Any],
    answer: str = "",
    is_grounded: bool = True,
    unsupported_claims: Optional[List[str]] = None,
) -> str:
    """Build a verifiable Document Evidence & Locations markdown block for grounded responses."""
    if not citations:
        return ""
    if answer and INSUFFICIENT_INFO_PHRASE in answer.lower():
        return ""
    if answer and _EVIDENCE_SECTION_RE.search(answer):
        return ""

    lines: List[str] = ["\n\n---"]
    if not is_grounded:
        details = ""
        if unsupported_claims:
            joined = ", ".join(f"`{t}`" for t in unsupported_claims[:4])
            details = f" (unverified references: {joined})"
        lines.append(
            f"> ⚠️ **Grounding Verification Warning:** Parts of the response above could not be verified "
            f"in the retrieved document passages{details}. Rely strictly on the verified document evidence below."
        )
        lines.append("")

    lines.append("### 📍 Document Evidence & Locations")
    for idx, c in enumerate(citations, start=1):
        c_dict = c.model_dump() if isinstance(c, Citation) else dict(c)
        filename = c_dict.get("filename") or "Source Document"
        page = c_dict.get("page") or 1
        loc_parts = [f"Page {page}"]
        s_line = c_dict.get("start_line")
        e_line = c_dict.get("end_line")
        if s_line is not None and e_line is not None:
            loc_parts.append(f"Line {s_line}" if s_line == e_line else f"Lines {s_line}–{e_line}")
        c_idx = c_dict.get("chunk_index")
        if c_idx is not None:
            loc_parts.append(f"Chunk #{int(c_idx) + 1}")
        if c_dict.get("section"):
            loc_parts.append(f"Section: *{c_dict['section']}*")
        score = c_dict.get("relevance_score")
        if score is not None and float(score) > 0:
            loc_parts.append(f"{round(float(score) * 100)}% match")

        quote = (c_dict.get("matched_quote") or c_dict.get("excerpt") or "").strip()
        quote = re.sub(r"\s+", " ", quote)
        if len(quote) > 220:
            quote = quote[:217].rstrip() + "..."

        lines.append(f"- **[{idx}] `{filename}`** ({', '.join(loc_parts)})")
        if quote:
            lines.append(f'  > "{quote}"')

    return "\n".join(lines)
