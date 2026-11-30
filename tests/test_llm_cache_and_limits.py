"""Unit tests for LLM response cache, embedding cache, concurrency bulkhead, and fast grading."""

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.documents import Document as LCDocument

from app.agent.nodes import grade_documents
from app.core.llm_cache import (
    CachedLLMResponse,
    EmbeddingCache,
    LLMConcurrencyLimiter,
    LLMResponseCache,
)
from app.core.rate_limit import RateLimiter
from app.schemas.chat import Citation


def test_llm_response_cache_hit_miss_ttl_and_invalidation():
    cache = LLMResponseCache(max_items=4, max_bytes=1024 * 1024, ttl_seconds=60)
    key = cache.make_key("What is the refund policy?", "room-1", ["doc-a", "doc-b"], "ollama", "qwen2.5:3b", 4)
    key_reordered = cache.make_key("  what is the   refund policy? ", "room-1", ["doc-b", "doc-a"], "ollama", "qwen2.5:3b", 4)
    assert key == key_reordered

    assert cache.get(key) is None
    assert cache.misses == 1

    cache.put(
        CachedLLMResponse(
            cache_key=key,
            answer="Refunds are processed within 7 days.",
            citations=[],
            response_type="grounded",
            intent="qa",
            room_id="room-1",
            document_ids=("doc-a", "doc-b"),
        )
    )
    hit = cache.get(key)
    assert hit is not None
    assert hit.answer == "Refunds are processed within 7 days."
    assert cache.hits == 1

    # Document invalidation removes dependent entries
    removed = cache.invalidate_document("doc-b")
    assert removed == 1
    assert cache.get(key) is None

    # Expired entries are evicted lazily
    expired_key = cache.make_key("expired?", None, None, "ollama", "qwen2.5:3b", 4)
    cache.put(
        CachedLLMResponse(
            cache_key=expired_key,
            answer="old",
            citations=[],
            response_type="general",
            intent="qa",
            expires_at=time.time() - 5,
        )
    )
    assert cache.get(expired_key) is None


def test_embedding_cache_deduplicates_normalized_queries():
    emb_cache = EmbeddingCache(max_items=3, ttl_seconds=60)
    vec = [0.1, 0.2, 0.3]
    emb_cache.put("ollama", "nomic-embed-text", "Hello   World", vec)

    assert emb_cache.get("ollama", "nomic-embed-text", "Hello World") == vec
    assert emb_cache.hits == 1
    assert emb_cache.get("ollama", "nomic-embed-text", "Other query") is None
    assert emb_cache.misses == 1


@pytest.mark.asyncio
async def test_llm_concurrency_limiter_rejects_saturated_queue():
    limiter = LLMConcurrencyLimiter(max_concurrent=1, wait_timeout=0.1)

    async def hold_slot():
        async with limiter.acquire():
            await asyncio.sleep(0.25)

    task1 = asyncio.create_task(hold_slot())
    await asyncio.sleep(0.02)

    with pytest.raises(TimeoutError):
        async with limiter.acquire():
            pass

    await task1
    assert limiter.rejected_count >= 1


@pytest.mark.asyncio
async def test_grade_documents_fast_pass_skips_llm_calls():
    doc = LCDocument(
        page_content="Our enterprise SLA guarantees 99.9% uptime for all tenants.",
        metadata={"document_id": "d1"},
    )
    cit = Citation(
        document_id="d1",
        filename="sla.pdf",
        chunk_id="c1",
        page=1,
        excerpt="Our enterprise SLA guarantees 99.9% uptime",
        relevance_score=0.82,
    )
    state = {
        "original_query": "What uptime does the enterprise SLA guarantee?",
        "query": "What uptime does the enterprise SLA guarantee?",
        "documents": [doc],
        "citations": [cit],
        "semantic_intent": "qa",
    }

    with patch("app.agent.nodes.ModelFactory.get_chat_model") as mock_get_model:
        res = await grade_documents(state)
        mock_get_model.assert_not_called()

    assert res["is_relevant"] is True
    assert len(res["documents"]) == 1


@pytest.mark.asyncio
async def test_grade_documents_batches_low_confidence_chunks_in_single_call():
    docs = [
        LCDocument(page_content="Enterprise SLA details and uptime terms.", metadata={"document_id": "d1"}),
        LCDocument(page_content="Unrelated cafeteria menu items.", metadata={"document_id": "d1"}),
    ]
    cits = [
        Citation(document_id="d1", filename="doc.pdf", chunk_id="c1", page=1, excerpt="SLA", relevance_score=0.35),
        Citation(document_id="d1", filename="doc.pdf", chunk_id="c2", page=2, excerpt="menu", relevance_score=0.31),
    ]
    state = {
        "original_query": "What are the enterprise SLA terms?",
        "query": "What are the enterprise SLA terms?",
        "documents": docs,
        "citations": cits,
        "semantic_intent": "qa",
    }

    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(return_value=SimpleNamespace(content="0"))

    with patch("app.agent.nodes.ModelFactory.get_chat_model", return_value=fake_model):
        res = await grade_documents(state)

    assert fake_model.ainvoke.await_count == 1
    assert res["is_relevant"] is True
    assert len(res["documents"]) == 1
    assert res["documents"][0].page_content == docs[0].page_content


def test_rate_limiter_prunes_stale_buckets():
    limiter = RateLimiter(max_requests=5, window_seconds=1)
    limiter._clients["ip:1.2.3.4"] = [time.time() - 10]
    limiter._ip_buckets["1.2.3.4"] = [time.time() - 10]
    limiter._prune_stale_buckets(time.time() - 1)
    assert "ip:1.2.3.4" not in limiter._clients
    assert "1.2.3.4" not in limiter._ip_buckets
