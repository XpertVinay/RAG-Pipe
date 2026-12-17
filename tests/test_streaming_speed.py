"""Tests verifying SSE streaming performance fixes: zero artificial sleeps, Ollama URL caching,
fast-path greeting bypass, repetition loop fast-path, and Nginx SSE routing.
"""

import os
import re
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent.streaming import detect_repetition_loop, stream_rag_agent
from app.core.llm_cache import CachedLLMResponse, llm_response_cache
from app.providers.ollama import (
    OllamaChatProvider,
    OllamaEmbeddingProvider,
    get_effective_ollama_url,
    invalidate_effective_ollama_url,
)


def test_ollama_url_resolution_is_cached_across_provider_calls(monkeypatch):
    """Verify get_effective_ollama_url caches resolved URL even when base_url is passed."""
    invalidate_effective_ollama_url()
    probe_calls = []

    def fake_probe(url: str, timeout: float = 0.3) -> bool:
        probe_calls.append((url, timeout))
        return True

    monkeypatch.setattr("app.providers.ollama._probe_socket", fake_probe)
    monkeypatch.setattr("app.providers.ollama.ChatOllama", MagicMock())
    monkeypatch.setattr("app.providers.ollama.OllamaEmbeddings", MagicMock())

    chat_provider = OllamaChatProvider(base_url="http://localhost:11434")
    emb_provider = OllamaEmbeddingProvider(base_url="http://localhost:11434")

    for _ in range(5):
        chat_provider.get_chat_model(model_name="qwen2.5:3b")
        emb_provider.get_embeddings(model_name="nomic-embed-text")

    # Probed once on initial resolution, then served from cache on all subsequent calls
    assert len(probe_calls) == 1
    assert probe_calls[0][1] <= 0.5

    # Invalidating clears the cache and allows re-probing
    invalidate_effective_ollama_url()
    get_effective_ollama_url("http://localhost:11434")
    assert len(probe_calls) == 2
    invalidate_effective_ollama_url()


@pytest.mark.asyncio
async def test_cached_response_streams_immediately_without_sleep_throttle():
    """Verify cache-hit SSE streaming emits full response rapidly without per-chunk sleep throttling."""
    llm_response_cache.clear()
    long_answer = "Cached streaming performance answer. " * 80  # ~2880 chars
    query = "How fast is cached streaming?"
    c_key = llm_response_cache.make_key(query, None, None, "ollama", "qwen2.5:3b", 4)
    scope = llm_response_cache.make_scope_key(None, None, "ollama", "qwen2.5:3b", 4)

    llm_response_cache.put(
        CachedLLMResponse(
            cache_key=c_key,
            answer=long_answer,
            citations=[],
            response_type="grounded",
            intent="qa",
            scope_key=scope,
        )
    )

    t0 = time.perf_counter()
    frames = []
    async for frame in stream_rag_agent(
        query=query,
        conversation_id="",
        provider="ollama",
        model="qwen2.5:3b",
    ):
        frames.append(frame)
    elapsed = time.perf_counter() - t0

    joined = "".join(frames)
    assert "event: meta" in joined
    assert "event: token" in joined
    assert "event: done" in joined
    assert elapsed < 0.25, f"Cached stream took too long ({elapsed:.3f}s)"
    llm_response_cache.clear()


@pytest.mark.asyncio
async def test_fast_greeting_stream_skips_graph_and_model_instantiation():
    """Verify fast greeting streams immediately without LangGraph invocation, limiter, or model creation."""
    with (
        patch("app.agent.streaming.rag_agent_app.ainvoke", new_callable=AsyncMock) as mock_graph,
        patch("app.agent.streaming.ModelFactory.get_chat_model") as mock_get_model,
    ):
        t0 = time.perf_counter()
        frames = [
            frame
            async for frame in stream_rag_agent(
                query="hello",
                conversation_id="",
                provider="ollama",
                model="qwen2.5:3b",
            )
        ]
        elapsed = time.perf_counter() - t0

    mock_graph.assert_not_awaited()
    mock_get_model.assert_not_called()
    joined = "".join(frames)
    assert "event: meta" in joined
    assert "event: token" in joined
    assert "event: done" in joined
    assert elapsed < 0.2


def test_detect_repetition_loop_fast_path_accuracy():
    """Verify fast-path short-circuits normal text and still catches trailing repetition loops."""
    normal = "Streaming tokens efficiently improves user experience. " * 20
    # Add slight variation per sentence so it is non-repeating
    varied = "".join(f"Sentence #{i} with unique content.\n" for i in range(40))
    assert detect_repetition_loop(varied) is None
    assert detect_repetition_loop(normal) is not None

    repeating = "Introductory text.\n" + ("repeated_line_payload();\n" * 4)
    cut = detect_repetition_loop(repeating)
    assert cut is not None
    assert repeating[:cut].count("repeated_line_payload();") == 1


def test_nginx_sse_config_covers_all_stream_routes_and_chunked_encoding():
    """Verify nginx.conf and template disable buffering for all SSE routes and enable chunked encoding."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    for rel_path in ("nginx/nginx.conf", "nginx/templates/nginx.conf.template"):
        content = open(os.path.join(root, rel_path), "r", encoding="utf-8").read()
        assert "proxy_buffering off;" in content
        assert "chunked_transfer_encoding on;" in content
        assert "chunked_transfer_encoding off;" not in content
        # Ensure location regex covers v1, chat, documents events, and agent workflow streams
        m = re.search(r"location\s+~\*\s+([^\s{]+)", content.split("Dedicated unbuffered location")[1])
        assert m is not None
        loc_regex = m.group(1)
        for endpoint in (
            "/api/chat/stream",
            "/api/v1/chat/stream",
            "/api/documents/events/stream",
            "/api/v1/documents/events/stream",
            "/api/v1/agents/workflows/stream",
        ):
            assert re.search(loc_regex, endpoint, re.IGNORECASE), f"{rel_path} SSE regex missed {endpoint}"
