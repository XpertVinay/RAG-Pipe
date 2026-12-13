"""Tests for inferencing optimizations: utility model routing, prompt/context compaction,
prefix-cache ordering, semantic caching, /query cache integration, and validator fast-pass.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from langchain_core.documents import Document as LCDocument

from app.agent.meaning import (
    STATIC_GROUNDED_PREFIX,
    analyze_query_meaning,
    build_split_grounded_prompts,
)
from app.agent.multi_agent.agents.task_generator import TaskGeneratorAgent
from app.agent.multi_agent.agents.validator import ValidatorAgent
from app.agent.multi_agent.protocol import GeneratedSubTask
from app.core.llm_cache import CachedLLMResponse, LLMResponseCache, llm_response_cache
from app.core.prompt_optimizer import (
    deduplicate_chunk_overlaps,
    estimate_tokens,
    format_system_messages_for_cache,
    prune_context_to_budget,
    trim_chat_history_to_budget,
)
from app.providers.factory import ModelFactory


def test_utility_model_routing_and_intent_token_budgets(monkeypatch):
    """Verify utility model mapping per provider and dynamic intent token scaling."""
    assert ModelFactory.resolve_utility_model_spec("openai", "gpt-4o") == ("openai", "gpt-4o-mini")
    assert ModelFactory.resolve_utility_model_spec("gemini", "gemini-2.5-pro") == ("gemini", "gemini-2.5-flash")
    assert ModelFactory.resolve_utility_model_spec("anthropic", "claude-3-5-sonnet-20241022") == (
        "anthropic",
        "claude-3-5-haiku-20241022",
    )

    factual_budget = ModelFactory.get_intent_token_budget("factual_inquiry")
    summary_budget = ModelFactory.get_intent_token_budget("summarization_synthesis")
    greeting_budget = ModelFactory.get_intent_token_budget("general_qa", intent="greeting")
    assert greeting_budget < factual_budget < summary_budget


def test_prompt_optimizer_dedup_pruning_history_and_prefix_cache():
    """Verify overlap deduplication, context budget pruning, history trimming, and invariant prefix."""
    overlap = "This shared boundary sentence appears at the end of chunk one and start of chunk two."
    docs = [
        LCDocument(
            page_content=f"Opening section about FastAPI routers. {overlap}",
            metadata={"document_id": "doc-1", "chunk_index": 0},
        ),
        LCDocument(
            page_content=f"{overlap} Subsequent section covers PostgreSQL pooling.",
            metadata={"document_id": "doc-1", "chunk_index": 1},
        ),
    ]
    deduped = deduplicate_chunk_overlaps(docs)
    assert overlap not in deduped[1].page_content
    assert "PostgreSQL pooling" in deduped[1].page_content

    chunks = [
        "--- Source: a.pdf (Page 1) ---\n" + ("PostgreSQL pooling reduces latency significantly. " * 20),
        "--- Source: b.pdf (Page 2) ---\nUnrelated cafeteria menu. Redis semantic cache lowers token cost. More filler text.",
    ]
    pruned, stats = prune_context_to_budget(chunks, "PostgreSQL pooling Redis cache", max_tokens=160)
    assert stats["tokens_saved"] > 0
    assert estimate_tokens(pruned) <= 220
    assert "Redis semantic cache" in pruned

    history = [
        {"role": "user", "content": "First question about Docker."},
        {"role": "assistant", "content": "Docker answer. " * 80},
        {"role": "user", "content": "Second question about RabbitMQ."},
        {"role": "assistant", "content": "RabbitMQ handles async ingestion."},
        {"role": "user", "content": "Latest question"},
    ]
    msgs = trim_chat_history_to_budget(history, current_query="Latest question", max_turns=8, max_tokens=200)
    assert all(m.content != "Latest question" for m in msgs)
    assert any("RabbitMQ handles async ingestion." in m.content for m in msgs)

    p1 = analyze_query_meaning("What is the exact SLA percentage in section 2?")
    p2 = analyze_query_meaning("Write a Python function to parse CSV files")
    static1, dyn1 = build_split_grounded_prompts("What is the exact SLA percentage?", p1)
    static2, dyn2 = build_split_grounded_prompts("Write a Python function to parse CSV files", p2)
    assert static1 == static2 == STATIC_GROUNDED_PREFIX
    assert dyn1 != dyn2

    anth_msgs = format_system_messages_for_cache(static1, dyn1, provider_name="anthropic")
    assert isinstance(anth_msgs[0].content, list)
    assert anth_msgs[0].content[0]["cache_control"] == {"type": "ephemeral"}


def test_semantic_and_meaning_cache_isolation_and_hits():
    """Verify meaning-key hit, directional semantic hit, scope isolation, and degenerate vector rejection."""
    cache = LLMResponseCache(max_items=16, max_bytes=1024 * 1024, ttl_seconds=60)
    base_vec = (0.9, 0.1, 0.05, 0.0)
    near_vec = (0.89, 0.11, 0.06, 0.0)   # cosine > 0.99
    far_vec = (0.0, 0.1, 0.9, 0.2)      # low cosine

    q = "What is the database connection pool timeout?"
    m_key = cache.make_meaning_key("database connection pool timeout", "room-a", ["d1"], "openai", "gpt-4o", 4)
    c_key = cache.make_key(q, "room-a", ["d1"], "openai", "gpt-4o", 4)
    scope = cache.make_scope_key("room-a", ["d1"], "openai", "gpt-4o", 4)

    cache.put(
        CachedLLMResponse(
            cache_key=c_key,
            answer="Pool timeout is 20 seconds.",
            citations=[],
            response_type="grounded",
            intent="qa",
            semantic_intent="factual_inquiry",
            room_id="room-a",
            document_ids=("d1",),
            meaning_key=m_key,
            scope_key=scope,
            query_embedding=base_vec,
        )
    )

    # 1. Meaning-key hit for filler-padded query
    hit_m, kind_m = cache.get_with_semantic(
        query="Can you please tell me about database connection pool timeout?",
        meaning_query="database connection pool timeout",
        room_id="room-a",
        document_ids=["d1"],
        provider="openai",
        model="gpt-4o",
        top_k=4,
        semantic_intent="factual_inquiry",
    )
    assert hit_m is not None and kind_m == "meaning"

    # 2. Directional semantic cosine hit
    hit_s, kind_s = cache.get_with_semantic(
        query="Pool timeout setting?",
        meaning_query="Pool timeout setting",
        room_id="room-a",
        document_ids=["d1"],
        provider="openai",
        model="gpt-4o",
        top_k=4,
        query_vector=near_vec,
        similarity_threshold=0.94,
        semantic_intent="factual_inquiry",
    )
    assert hit_s is not None and kind_s == "semantic"

    # 3. Miss on different semantic_intent or room or far vector or constant degenerate vector
    miss_intent, _ = cache.get_with_semantic(
        query="Pool timeout setting?",
        meaning_query="Pool timeout setting",
        room_id="room-a",
        document_ids=["d1"],
        provider="openai",
        model="gpt-4o",
        top_k=4,
        query_vector=near_vec,
        semantic_intent="technical_code",
    )
    assert miss_intent is None

    miss_room, _ = cache.get_with_semantic(
        query="Pool timeout setting?",
        room_id="room-b",
        document_ids=["d1"],
        provider="openai",
        model="gpt-4o",
        top_k=4,
        query_vector=near_vec,
        semantic_intent="factual_inquiry",
    )
    assert miss_room is None

    miss_far, _ = cache.get_with_semantic(
        query="Unrelated topic",
        room_id="room-a",
        document_ids=["d1"],
        provider="openai",
        model="gpt-4o",
        top_k=4,
        query_vector=far_vec,
        semantic_intent="factual_inquiry",
    )
    assert miss_far is None

    miss_const, _ = cache.get_with_semantic(
        query="Constant vector mock",
        room_id="room-a",
        document_ids=["d1"],
        provider="openai",
        model="gpt-4o",
        top_k=4,
        query_vector=(0.5, 0.5, 0.5, 0.5),
        semantic_intent="factual_inquiry",
    )
    assert miss_const is None


@pytest.mark.asyncio
async def test_chat_query_endpoint_uses_cache_on_repeat(client: AsyncClient):
    """Verify /api/chat/query hits LLMResponseCache on repeat/meaning-equivalent queries."""
    llm_response_cache.clear()
    payload = {"message": "Tell me about distributed caching and database load."}

    res1 = await client.post("/api/chat/query", json=payload)
    assert res1.status_code == 200
    first_content = res1.json()["content"]

    with patch("app.api.chat.rag_agent_app.ainvoke", new_callable=AsyncMock) as mock_invoke:
        res2 = await client.post(
            "/api/chat/query",
            json={"message": "Can you please tell me about distributed caching and database load?"},
        )
        assert res2.status_code == 200
        assert res2.json()["content"] == first_content
        mock_invoke.assert_not_awaited()


@pytest.mark.asyncio
async def test_validator_fast_pass_and_task_generator_utility_routing():
    """Verify ValidatorAgent fast-passes clean tool outputs and TaskGenerator uses utility routing."""
    subtask = GeneratedSubTask(
        task_number=1,
        title="Verify DB Connectivity",
        description="Check database pool health",
        assigned_tools=["system_monitor"],
        acceptance_criteria=["DB pool responsive"],
    )
    validator = ValidatorAgent(provider="openai", model="gpt-4o")

    clean_exec = {
        "tool_results": {"system_monitor": {"is_error": False, "text": "DB pool healthy: 15 connections active."}},
        "output_data": {"summary": "DB pool healthy: 15 connections active and responding in 2ms."},
    }
    with patch("app.agent.multi_agent.agents.validator.ModelFactory.get_utility_chat_model") as mock_util:
        res = await validator.validate_subtask(subtask, clean_exec)
        mock_util.assert_not_called()
        assert res["passed"] is True

    short_exec = {
        "tool_results": {},
        "output_data": {"summary": "ok"},
    }
    fake_model = MagicMock()
    fake_model.ainvoke = AsyncMock(
        return_value=SimpleNamespace(content='{"passed": true, "score": 0.9, "feedback": "Verified", "checks": []}')
    )
    with patch("app.agent.multi_agent.agents.validator.ModelFactory.get_utility_chat_model", return_value=fake_model) as mock_util:
        res2 = await validator.validate_subtask(subtask, short_exec)
        mock_util.assert_called_once()
        assert res2["passed"] is True

    tg = TaskGeneratorAgent(provider="openai", model="gpt-4o")
    tg_model = MagicMock()
    tg_model.ainvoke = AsyncMock(
        return_value=SimpleNamespace(
            content='[{"task_number": 1, "title": "Check", "description": "Run check", "assigned_tools": ["system_monitor"], "dependencies": [], "can_run_parallel": true, "acceptance_criteria": ["OK"], "input_data": {}}]'
        )
    )
    with patch("app.agent.multi_agent.agents.task_generator.ModelFactory.get_utility_chat_model", return_value=tg_model) as mock_tg_util:
        tasks = await tg.generate_tasks("Check health", "Requirements spec", max_subtasks=2)
        mock_tg_util.assert_called_once()
        assert len(tasks) == 1
