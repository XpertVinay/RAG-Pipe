"""Tests for hallucination detection, document evidence attribution, line provenance, and scoped retrieval."""

import pytest
from httpx import AsyncClient
from langchain_core.documents import Document as LCDocument
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from app.agent.grounding import (
    build_evidence_appendix,
    enrich_citations_with_evidence,
    format_grounded_context_chunks,
    verify_answer_grounding,
)
from app.agent.nodes import check_grounding, generate_grounded_answer, grade_documents, retrieve_documents
from app.agent.state import AgentState
from app.ingestion.chunker import DocumentChunker
from app.ingestion.parsers import ParsedPage
from app.models.document import Document, DocumentChunk
from app.schemas.chat import Citation
from app.services.evidence_service import evidence_extractor


def test_chunker_records_exact_line_numbers_and_section():
    """Verify DocumentChunker captures start_line, end_line, and section heading metadata."""
    text = "\n".join([
        "# Introduction",
        "Overview of the arithmetic module.",
        "",
        "## Addition Helper",
        "function add(a, b) {",
        "    return a + b;",
        "}",
    ])
    chunker = DocumentChunker(chunk_size=120, chunk_overlap=20)
    chunks = chunker.chunk_document(
        document_id="doc-lines-1",
        filename="math.md",
        file_type="md",
        pages=[ParsedPage(text=text, page_number=1)],
    )
    assert len(chunks) >= 1
    assert chunks[0].metadata["start_line"] == 1
    assert chunks[-1].metadata["end_line"] == 7
    assert any(c.metadata.get("section") in ("Introduction", "Addition Helper") for c in chunks)


def test_evidence_highlighter_handles_whitespace_and_short_code_lines():
    """Verify compute_highlights matches indented/short code lines and chunk line ranges."""
    raw_file = "function add(a, b) {\n    return a + b;\n}\nconsole.log(add(10, 2));"
    chunk_text = "function add(a, b) {\nreturn a + b;\n}"
    lines = evidence_extractor.compute_highlights(
        page_text=raw_file,
        chunk_content=chunk_text,
        query="add",
        start_line=1,
        end_line=3,
    )
    assert len(lines) == 4
    assert lines[0].is_match is True
    assert lines[1].is_match is True
    assert lines[2].is_match is True


def test_format_grounded_context_chunks_adds_numbered_locations():
    """Verify <retrieved_context> formats [1], [2] headers with page, lines, chunk, and section."""
    docs = [
        LCDocument(
            page_content="Refunds are processed within 7 business days.",
            metadata={
                "filename": "policy.pdf",
                "page": 3,
                "start_line": 14,
                "end_line": 19,
                "chunk_index": 2,
                "section": "Refund Policy",
            },
        )
    ]
    ctx, _ = format_grounded_context_chunks(docs, "refund policy", max_tokens=1000)
    assert "[1] Source: policy.pdf | Page 3 | Lines 14-19 | Chunk #3 | Section: Refund Policy" in ctx
    assert "Refunds are processed within 7 business days." in ctx


def test_verify_answer_grounding_detects_hallucinations():
    """Verify grounding audit flags fabricated errors/numbers/claims not in retrieved documents."""
    docs = [
        LCDocument(
            page_content="function add(a, b) {\n  return a + b;\n}\nconsole.log(add(10, 2)); // Output: 12",
            metadata={"filename": "math.js", "page": 1, "start_line": 1, "end_line": 4, "chunk_index": 0},
        )
    ]
    cits = [
        Citation(
            document_id="d1",
            filename="math.js",
            chunk_id="c0",
            page=1,
            start_line=1,
            end_line=4,
            excerpt=docs[0].page_content,
            relevance_score=0.9,
        )
    ]

    # Hallucinated answer inventing TypeError + JSON circular structure
    hallucinated = (
        "const result = add(10, '2'); will throw TypeError: Converting circular structure to JSON."
    )
    bad_audit = verify_answer_grounding(hallucinated, docs, cits, query="What does add do?")
    assert bad_audit["is_grounded"] is False
    assert "TypeError" in bad_audit["unsupported_claims"]

    # Faithful grounded answer
    faithful = "In math.js [1], add(a, b) returns a + b, and add(10, 2) outputs 12."
    good_audit = verify_answer_grounding(faithful, docs, cits, query="What does add do?")
    assert good_audit["is_grounded"] is True

    # Out-of-bounds citation detection
    bad_cite = "In math.js [3], add(a, b) returns a + b."
    cite_audit = verify_answer_grounding(bad_cite, docs, cits, query="What does add do?")
    assert cite_audit["is_grounded"] is False
    assert 3 in cite_audit["out_of_bounds_citations"]

    # Fabricated regex code identifiers not present in retrieved context
    fabricated_regex = (
        "const regex = /hello/;\nconsole.log(regex.test('Hello World')); // true\n"
        "const caseInsensitiveRegex = /hello/i;\nconsole.log(caseInsensitiveRegex.test('HELLO world')); // true"
    )
    regex_audit = verify_answer_grounding(fabricated_regex, docs, cits, query="How does matching work?")
    assert regex_audit["is_grounded"] is False
    assert "caseInsensitiveRegex" in regex_audit["unsupported_claims"]


@pytest.mark.asyncio
async def test_evidence_followup_requires_docs_and_uses_history(test_db):
    """Verify 'Where is the evidence of this output' requires docs and enriches retrieval from chat history."""
    from app.agent.meaning import is_documentation_required
    assert is_documentation_required("Where is the evidence of this output") is True

    doc = Document(
        id="doc-ev-hist",
        filename="auth_guide.md",
        file_type="md",
        file_size=90,
        storage_path="/tmp/auth_guide.md",
        status="completed",
        chunk_count=1,
    )
    c0 = DocumentChunk(
        id="doc-ev-hist_c0",
        document_id="doc-ev-hist",
        chunk_index=0,
        content="RS256 asymmetric keys rotate every 90 days via JWKS endpoint.",
        chunk_metadata={"filename": "auth_guide.md", "page": 1, "start_line": 1, "end_line": 2},
    )
    test_db.add_all([doc, c0])
    await test_db.commit()

    ret = await retrieve_documents({
        "query": "Where is the evidence of this output",
        "meaning_query": "Where is the evidence of this output",
        "semantic_intent": "factual_inquiry",
        "top_k": 2,
        "document_ids": ["doc-ev-hist"],
        "chat_history": [
            {"role": "user", "content": "How often do RS256 keys rotate?"},
            {"role": "assistant", "content": "RS256 keys rotate every 90 days."},
        ],
    })
    assert len(ret["documents"]) == 1
    assert "JWKS" in ret["documents"][0].page_content


@pytest.mark.asyncio
async def test_check_grounding_appends_document_evidence_and_locations():
    """Verify check_grounding enriches citations and appends Document Evidence & Locations."""
    doc = LCDocument(
        page_content="Service uptime SLA is 99.95% for enterprise workspaces.",
        metadata={
            "document_id": "doc-sla",
            "filename": "sla_terms.md",
            "chunk_id": "doc-sla_c0",
            "chunk_index": 0,
            "page": 2,
            "start_line": 10,
            "end_line": 14,
            "section": "Availability",
        },
    )
    cit = Citation(
        document_id="doc-sla",
        filename="sla_terms.md",
        chunk_id="doc-sla_c0",
        page=2,
        excerpt=doc.page_content,
        relevance_score=0.91,
    )
    state: AgentState = {
        "query": "What is the uptime SLA?",
        "original_query": "What is the uptime SLA?",
        "answer": "The enterprise uptime SLA is 99.95% [1].",
        "documents": [doc],
        "citations": [cit],
    }
    res = await check_grounding(state)
    assert res["generation_grounded"] is True
    assert "Document Evidence & Locations" in res["answer"]
    assert "sla_terms.md" in res["answer"]
    assert "Page 2, Lines 10–14" in res["answer"]
    assert res["citations"][0].matched_quote is not None


@pytest.mark.asyncio
async def test_scoped_documents_never_silently_hallucinate_when_no_chunks_match():
    """Verify scoped documents return insufficient info instead of ungrounded guessing when nothing matches."""
    state: AgentState = {
        "query": "What does add(10, '2') return?",
        "original_query": "What does add(10, '2') return?",
        "intent": "qa",
        "semantic_intent": "factual_inquiry",
        "document_ids": ["scoped-doc-1"],
        "documents": [],
        "citations": [],
    }
    res = await generate_grounded_answer(state)
    assert "do not contain sufficient information" in res["answer"]
    assert res["generation_grounded"] is False


@pytest.mark.asyncio
async def test_grade_documents_rejects_irrelevant_docs_even_with_doc_keywords():
    """Verify queries mentioning 'according to the document' still filter irrelevant chunks."""
    irrelevant_doc = LCDocument(
        page_content="Cafeteria serves soup and sandwiches on Tuesdays.",
        metadata={"document_id": "d1", "filename": "menu.txt", "chunk_id": "c0", "page": 1},
    )
    state: AgentState = {
        "query": "According to the document, what is the Kubernetes ingress timeout?",
        "original_query": "According to the document, what is the Kubernetes ingress timeout?",
        "semantic_intent": "factual_inquiry",
        "documents": [irrelevant_doc],
        "citations": [
            Citation(
                document_id="d1",
                filename="menu.txt",
                chunk_id="c0",
                page=1,
                excerpt=irrelevant_doc.page_content,
                relevance_score=0.80,
            )
        ],
    }
    res = await grade_documents(state)
    assert res["is_relevant"] is False
    assert res["documents"] == []


@pytest.mark.asyncio
async def test_db_fallback_lexical_matching_does_not_grab_unrelated_chunk_zero(test_db):
    """Verify DB fallback uses lexical matching and returns 0 chunks when scoped docs do not match."""
    doc = Document(
        id="doc-lex-1",
        filename="billing.txt",
        file_type="txt",
        file_size=120,
        storage_path="/tmp/billing.txt",
        status="completed",
        chunk_count=2,
    )
    c0 = DocumentChunk(
        id="doc-lex-1_c0",
        document_id="doc-lex-1",
        chunk_index=0,
        content="Company holiday calendar for January and February.",
        chunk_metadata={"filename": "billing.txt", "page": 1, "start_line": 1, "end_line": 2},
    )
    c1 = DocumentChunk(
        id="doc-lex-1_c1",
        document_id="doc-lex-1",
        chunk_index=1,
        content="Invoice late payment penalty is 2.5% per month.",
        chunk_metadata={"filename": "billing.txt", "page": 1, "start_line": 3, "end_line": 5},
    )
    test_db.add_all([doc, c0, c1])
    await test_db.commit()

    # Query matching c1 (not c0) should retrieve c1 via lexical fallback if vector store returns empty
    state_match: AgentState = {
        "query": "What is the invoice late payment penalty?",
        "meaning_query": "invoice late payment penalty",
        "semantic_intent": "factual_inquiry",
        "top_k": 2,
        "document_ids": ["doc-lex-1"],
    }
    res_match = await retrieve_documents(state_match)
    assert len(res_match["documents"]) >= 1
    assert any("2.5%" in d.page_content for d in res_match["documents"])

    # Unrelated query should NOT return c0 with a fake score
    state_miss: AgentState = {
        "query": "Explain quantum entanglement superconductors",
        "meaning_query": "quantum entanglement superconductors",
        "semantic_intent": "factual_inquiry",
        "top_k": 2,
        "document_ids": ["doc-lex-1"],
    }
    res_miss = await retrieve_documents(state_miss)
    assert res_miss["documents"] == []


@pytest.mark.asyncio
async def test_stream_endpoint_emits_evidence_locations_and_grounding_warning(
    client: AsyncClient, test_db, monkeypatch
):
    """Verify /api/chat/stream audits streamed output, flags hallucinations, and emits evidence locations."""
    from app.providers.factory import ModelFactory
    from langchain_core.language_models.chat_models import BaseChatModel

    class HallucinatingStreamModel(BaseChatModel):
        def _generate(self, messages, stop=None, **kwargs):
            raise NotImplementedError

        async def _agenerate(self, messages, stop=None, **kwargs):
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content="0"))])

        async def astream(self, messages, stop=None, **kwargs):
            for tok in ["const r = add(10, '2'); ", "throws TypeError: Converting circular structure to JSON."]:
                yield AIMessage(content=tok)

        @property
        def _llm_type(self) -> str:
            return "hallucinating-mock"

    monkeypatch.setattr(ModelFactory, "get_chat_model", lambda *args, **kwargs: HallucinatingStreamModel())

    doc = Document(
        id="doc-stream-ev",
        filename="utils.js",
        file_type="txt",
        file_size=80,
        storage_path="/tmp/utils.js",
        status="completed",
        chunk_count=1,
        is_shared=True,
    )
    chunk = DocumentChunk(
        id="doc-stream-ev_c0",
        document_id="doc-stream-ev",
        chunk_index=0,
        content="function add(a, b) { return a + b; }\nconsole.log(add(10, 2)); // 12",
        chunk_metadata={"filename": "utils.js", "page": 1, "start_line": 1, "end_line": 2, "section": "Math"},
    )
    test_db.add_all([doc, chunk])
    await test_db.commit()

    res = await client.post(
        "/api/chat/stream",
        json={"message": "What does function add do in utils.js?", "document_ids": ["doc-stream-ev"]},
    )
    assert res.status_code == 200
    body = res.text
    import json
    done_payload = {}
    for frame in body.split("\n\n"):
        if frame.startswith("event: done"):
            for ln in frame.splitlines():
                if ln.startswith("data:"):
                    done_payload = json.loads(ln[5:].strip())
    assert "Document Evidence & Locations" in done_payload["answer"]
    assert "utils.js" in done_payload["answer"]
    assert "Lines 1–2" in done_payload["answer"]
    assert "Grounding Verification Warning" in done_payload["answer"]
    assert done_payload["generation_grounded"] is False
    assert done_payload["response_type"] == "unverified"
