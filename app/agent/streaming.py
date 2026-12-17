"""Server-Sent Events streaming handler for real-time RAG responses."""

import asyncio
import json
import re
import time
from typing import Any, AsyncGenerator, Dict, List, Optional
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from app.services.guardrail_service import guardrail_service

from app.agent.graph import rag_agent_app
from app.agent.grounding import (
    build_evidence_appendix,
    enrich_citations_with_evidence,
    format_grounded_context_chunks,
    verify_answer_grounding,
)
from app.agent.meaning import resolve_meaning_profile
from app.agent.nodes import GREETING_PATTERNS, detect_visualization_need, format_chat_history_messages
from app.agent.prompts import (
    GREETING_SYSTEM_PROMPT,
    GROUNDED_RAG_SYSTEM_PROMPT,
    GROUNDED_RAG_USER_PROMPT,
    UNGROUNDED_SENSIBLE_SYSTEM_PROMPT,
    MeaningProfile,
    analyze_query_meaning,
    build_meaning_aligned_grounded_prompt,
    build_meaning_aligned_ungrounded_prompt,
    build_split_grounded_prompts,
    build_split_ungrounded_prompts,
    is_documentation_required,
    should_require_scoped_docs,
)
from app.agent.state import AgentState
from app.config import get_settings
from app.core.llm_cache import (
    CachedLLMResponse,
    llm_concurrency_limiter,
    llm_response_cache,
    lookup_cached_response,
    store_cached_response,
)
from app.core.logging import logger
from app.core.prompt_optimizer import (
    format_system_messages_for_cache,
    prune_context_to_budget,
)
from app.core.security import sanitize_retrieved_text
from app.memory.manager import memory_manager
from app.models.conversation import Message
from app.providers.factory import ModelFactory
from app.schemas.chat import Citation


def format_sse(event: str, data: Any) -> str:
    """Format data as a Server-Sent Event."""
    json_data = json.dumps(data)
    return f"event: {event}\ndata: {json_data}\n\n"


MAX_STREAMING_CHARS = 8192


def detect_repetition_loop(
    text: str,
    min_unit_len: int = 10,
    max_unit_len: int = 250,
    repeat_count: int = 3,
) -> Optional[int]:
    """Detect if the trailing part of text contains a degenerate repetition loop of a substring.

    Returns the truncation index (cut point where repetition starts) if detected, or None.
    """
    if len(text) < min_unit_len * repeat_count:
        return None

    tail_len = min(len(text), max_unit_len * repeat_count + 50)
    tail = text[-tail_len:]

    # Fast-path: any repeating trailing block of length >= min_unit_len must end with tail[-min_unit_len:],
    # so that suffix must also appear earlier in tail[:-min_unit_len].
    if tail[-min_unit_len:] not in tail[:-min_unit_len]:
        return None

    for unit_len in range(min_unit_len, min(max_unit_len, len(tail) // repeat_count) + 1):
        unit = tail[-unit_len:]
        if len(set(unit.strip())) <= 1:
            continue

        is_loop = True
        for r in range(1, repeat_count):
            start_idx = -(r + 1) * unit_len
            end_idx = -r * unit_len
            slice_to_check = tail[start_idx:end_idx]
            if slice_to_check != unit:
                is_loop = False
                break

        if is_loop:
            # Trailing repeat_count units are identical; scan backwards to find where repetition sequence started
            pos = len(text) - (unit_len * repeat_count)
            while pos >= unit_len and text[pos - unit_len : pos] == unit:
                pos -= unit_len
            return pos + unit_len

    return None


async def safe_stream_tokens(
    chat_model: Any,
    messages: List[Any],
    max_chars: int = MAX_STREAMING_CHARS,
) -> AsyncGenerator[str, None]:
    """Safely stream tokens from chat model, enforcing character bounds and detecting degenerate repetition loops."""
    accumulated = ""
    check_counter = 0

    try:
        async for chunk in chat_model.astream(messages):
            token = chunk.content if hasattr(chunk, "content") else str(chunk)
            if not token:
                continue

            accumulated += token
            check_counter += 1

            # Check for repetition loop periodically (every 3 tokens or after newline)
            if check_counter % 3 == 0 or "\n" in token:
                cut_idx = detect_repetition_loop(accumulated)
                if cut_idx is not None:
                    logger.warning(
                        f"Degenerate repetition loop detected during streaming at char {len(accumulated)}. "
                        f"Terminating stream to protect system resources."
                    )
                    break

            # Hard ceiling check to prevent runaway generation
            if len(accumulated) >= max_chars:
                logger.warning(
                    f"Maximum streaming character limit ({max_chars}) reached. Terminating stream."
                )
                yield token
                break

            yield token
    except Exception as stream_err:
        logger.error(f"Error during token streaming: {stream_err}")
        raise


async def stream_rag_agent(
    query: str,
    conversation_id: str,
    chat_history: Optional[List[Dict[str, str]]] = None,
    document_ids: Optional[List[str]] = None,
    user_id: Optional[str] = None,
    room_id: Optional[str] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    temperature: float = 0.2,
    top_k: int = 4,
    user_role: Optional[str] = None,
) -> AsyncGenerator[str, None]:
    """Execute LangGraph RAG workflow and yield Server-Sent Events."""
    t_stream_start = time.perf_counter()
    chat_history = chat_history or []
    yield format_sse("status", {"message": "Analyzing query meaning and semantic intent..."})

    pre_profile = analyze_query_meaning(query)
    initial_state: AgentState = {
        "query": query,
        "original_query": query,
        "conversation_id": conversation_id,
        "chat_history": chat_history,
        "document_ids": document_ids,
        "user_id": user_id,
        "room_id": room_id,
        "stream_mode": True,
        "memory_context": None,
        "consulted_memories": [],
        "provider": provider,
        "model": model,
        "temperature": temperature,
        "top_k": top_k,
        "intent": "qa",
        "semantic_intent": pre_profile.intent,
        "semantic_intent_label": pre_profile.intent_label,
        "meaning_query": pre_profile.meaning_query,
        "meaning_profile": pre_profile.to_dict(),
        "documents": [],
        "citations": [],
        "retrieval_retry_count": 0,
        "max_retries": 2,
        "is_relevant": False,
        "generation_grounded": True,
        "needs_visualization": False,
        "visualization": None,
        "answer": "",
        "error": None,
        "status_update": "Starting workflow",
    }

    citations_list: List[Dict[str, Any]] = []
    accumulated_answer: str = ""
    settings = get_settings()
    eff_provider = (provider or settings.DEFAULT_CHAT_PROVIDER).lower()
    eff_model = model or settings.DEFAULT_CHAT_MODEL
    has_vis = detect_visualization_need(query)
    is_greeting = any(re.match(p, query.strip(), re.IGNORECASE) for p in GREETING_PATTERNS)

    cached, hit_type, cached_query_vec = await lookup_cached_response(
        query=query,
        meaning_query=pre_profile.meaning_query,
        room_id=room_id,
        document_ids=document_ids,
        provider=eff_provider,
        model=eff_model,
        top_k=top_k,
        chat_history=chat_history,
        temperature=temperature,
        has_visualization=has_vis,
        semantic_intent=pre_profile.intent,
        is_greeting=is_greeting,
    )

    if cached is not None:
        logger.info(
            f"Inference telemetry [stream cache HIT:{hit_type}]: query='{query[:40]}' "
            f"provider={eff_provider} model={eff_model} latency_ms={round((time.perf_counter()-t_stream_start)*1000, 1)}"
        )
        yield format_sse("status", {"message": f"Retrieved cached response ({hit_type})..."})
        if cached.citations:
            yield format_sse("citations", {"citations": cached.citations})
        meta_payload = {
            "conversation_id": conversation_id,
            "response_type": cached.response_type,
            "intent": cached.intent,
            "semantic_intent": cached.semantic_intent,
            "semantic_intent_label": cached.semantic_intent_label,
            "meaning_query": cached.meaning_query,
            "has_citations": len(cached.citations) > 0,
            "citation_count": len(cached.citations),
            "generation_grounded": cached.generation_grounded,
            "has_visualization": False,
            "visualization": None,
            "provider": eff_provider,
            "model": eff_model,
            "cache_hit": True,
        }
        yield format_sse("meta", meta_payload)
        chunk_size = 128
        for i in range(0, len(cached.answer), chunk_size):
            yield format_sse("token", {"token": cached.answer[i : i + chunk_size]})
        if conversation_id and cached.answer:
            try:
                from app import database
                async with database.AsyncSessionLocal() as db:
                    db.add(
                        Message(
                            conversation_id=conversation_id,
                            role="assistant",
                            content=cached.answer,
                            citations=cached.citations,
                            metadata_info=meta_payload,
                        )
                    )
                    await db.commit()
            except Exception as db_err:
                logger.warning(f"Failed to persist cached assistant message: {db_err}")
        yield format_sse("done", {
            "answer": cached.answer,
            "citations": cached.citations,
            "visualization": None,
            **meta_payload,
        })
        return

    try:
        fast_greeting_mode = (
            is_greeting
            and getattr(settings, "FAST_GREETING_ENABLED", True)
            and not guardrail_service.scan_query(query)
        )
        if fast_greeting_mode:
            final_state = {
                "intent": "greeting",
                "semantic_intent": "greeting",
                "semantic_intent_label": "Greeting",
                "meaning_query": pre_profile.meaning_query,
                "documents": [],
                "citations": [],
                "retrieval_retry_count": 0,
                "generation_grounded": False,
                "visualization": None,
                "is_app_creation": False,
                "consulted_memories": [],
                "memory_context": "",
                "needs_visualization": False,
            }
        else:
            yield format_sse("status", {"message": "Searching documents & preparing inference..."})

            async with llm_concurrency_limiter.acquire():
                # Run workflow up to retrieval & evaluation
                final_state = await rag_agent_app.ainvoke(initial_state)

        intent = final_state.get("intent", "qa")

        citations_list = [
            c.model_dump() if isinstance(c, Citation) else c
            for c in final_state.get("citations", [])
        ]

        if intent in ("greeting", "guardrail_blocked"):
            citations_list = []

        if citations_list:
            yield format_sse("citations", {"citations": citations_list})

        if intent == "guardrail_blocked":
            refusal_ans = final_state.get("answer", "Safety policy refusal: Prohibited inquiry blocked.")
            meta_payload = {
                "conversation_id": conversation_id,
                "response_type": "guardrail_violation",
                "intent": "guardrail_blocked",
                "guardrail_blocked": True,
                "has_citations": False,
                "citation_count": 0,
                "consulted_memories_count": 0,
                "consulted_memories": [],
                "retrieval_retry_count": 0,
                "generation_grounded": True,
                "has_visualization": False,
                "visualization": None,
                "provider": provider,
                "model": model,
                "guardrail_alert": "Safety Guardrail: Request blocked. Repeated violations may result in account termination and reporting to authorities.",
            }
            yield format_sse("status", {"message": "Safety Guardrail triggered: Prohibited inquiry blocked."})
            yield format_sse("meta", meta_payload)
            chunk_size = 96
            for i in range(0, len(refusal_ans), chunk_size):
                yield format_sse("token", {"token": refusal_ans[i:i+chunk_size]})

            if conversation_id:
                try:
                    from app import database
                    async with database.AsyncSessionLocal() as s_db:
                        assistant_msg = Message(
                            conversation_id=conversation_id,
                            role="assistant",
                            content=refusal_ans,
                            citations=[],
                            metadata_info=meta_payload,
                        )
                        s_db.add(assistant_msg)
                        await s_db.commit()
                except Exception as db_err:
                    logger.error(f"Failed to persist guardrail refusal: {db_err}")

            yield format_sse("done", {
                "answer": refusal_ans,
                "citations": [],
                "conversation_id": conversation_id,
                **meta_payload,
            })
            return
        documents = final_state.get("documents", [])
        is_relevant = final_state.get("is_relevant", False)
        retrieval_retry_count = final_state.get("retrieval_retry_count", 0)
        generation_grounded = final_state.get("generation_grounded", True)
        visualization_data = final_state.get("visualization")

        # Evaluate if query requires scoped/missing documentation rather than ungrounded guessing
        requires_doc = should_require_scoped_docs(
            query,
            document_ids=document_ids,
            semantic_intent=final_state.get("semantic_intent"),
        )

        is_app_create = final_state.get("is_app_creation", False) or (intent == "app_creation")
        suggested_app_name = final_state.get("suggested_app_name") or "Custom Application Project"

        # Classify response style differentiator
        if intent == "greeting":
            response_type = "greeting"
            generation_grounded = False
        elif is_app_create:
            response_type = "app_creation"
            generation_grounded = False
        elif not documents or not is_relevant:
            response_type = "insufficient_info" if requires_doc else "ungrounded_sensible"
            generation_grounded = False
        elif citations_list:
            response_type = "grounded"
            generation_grounded = True
        else:
            response_type = "general"
            generation_grounded = False

        consulted_memories = final_state.get("consulted_memories", [])
        is_admin_or_staff = user_role in ("admin", "staff", "staffs")
        visible_consulted_memories = consulted_memories if is_admin_or_staff else []

        semantic_intent = final_state.get("semantic_intent")
        semantic_intent_label = final_state.get("semantic_intent_label")
        meaning_query = final_state.get("meaning_query")

        meta_payload = {
            "conversation_id": conversation_id,
            "response_type": response_type,
            "intent": intent,
            "semantic_intent": semantic_intent,
            "semantic_intent_label": semantic_intent_label,
            "meaning_query": meaning_query,
            "is_app_creation": is_app_create,
            "suggested_app_name": suggested_app_name,
            "communication_channels": ["Gmeet", "Teams", "Zoom", "others"],
            "has_citations": len(citations_list) > 0,
            "citation_count": len(citations_list),
            "consulted_memories_count": len(visible_consulted_memories),
            "consulted_memories": visible_consulted_memories,
            "retrieval_retry_count": retrieval_retry_count,
            "generation_grounded": generation_grounded,
            "has_visualization": bool(visualization_data and visualization_data.get("has_image")),
            "visualization": visualization_data,
            "provider": provider,
            "model": model,
        }
        yield format_sse("meta", meta_payload)

        status_synthesis = (
            f"Synthesizing {semantic_intent_label} answer aligned with query meaning..."
            if semantic_intent_label and intent == "qa"
            else "Synthesizing answer from verified evidence..."
        )
        yield format_sse("status", {"message": status_synthesis})

        token_budget = ModelFactory.get_intent_token_budget(semantic_intent, intent)

        def _get_stream_chat_model():
            chat_kwargs = {"max_tokens": token_budget} if token_budget is not None else {}
            return ModelFactory.get_chat_model(
                provider_name=provider,
                model_name=model,
                temperature=temperature,
                streaming=True,
                **chat_kwargs,
            )

        memory_context = final_state.get("memory_context")

        if is_app_create:
            chat_model = _get_stream_chat_model()
            yield format_sse("status", {"message": f"Architecting enterprise application blueprint for '{suggested_app_name}'..."})
            app_prompt = (
                f"You are a Principal Enterprise Solutions Architect and Technical Lead. The user wants to build and launch an application:\n\n"
                f"\"{query}\"\n\n"
                f"Provide an executive-grade, structured Application Blueprint covering:\n\n"
                f"### 🚀 1. Executive Solution Overview\n"
                f"- Project Title: **{suggested_app_name}**\n"
                f"- Core Purpose & Target Audience\n"
                f"- Key Business Value & Competitive Advantage\n\n"
                f"### 🛠️ 2. Recommended Technology Stack\n"
                f"- **Frontend:** Modern, responsive UI framework & styling\n"
                f"- **Backend & APIs:** Robust server architecture, REST/GraphQL endpoints\n"
                f"- **Database & Storage:** Scalable relational/document database & caching\n"
                f"- **Hosting & Cloud Infrastructure:** Zero-downtime containerized deployment\n\n"
                f"### 📦 3. Core Feature Specifications & MVP Deliverables\n"
                f"- User authentication, RBAC & profile management\n"
                f"- Core functional modules & workflow state machines\n"
                f"- Integrations (e.g. notifications, payments, third-party APIs)\n\n"
                f"### 🔒 4. Enterprise Security, Privacy & Compliance\n"
                f"- End-to-end data encryption (at rest & in transit)\n"
                f"- OWASP Top 10 defenses & audit logging\n\n"
                f"### 📅 5. Delivery Roadmap & Implementation Phases\n"
                f"- Phase 1: Prototype & Core Database Architecture (Weeks 1-2)\n"
                f"- Phase 2: Feature Development & Testing (Weeks 3-4)\n"
                f"- Phase 3: Production Hardening & Launch (Weeks 5-6)\n\n"
                f"---\n"
                f"💼 *A project request has been initialized on the Projects table. Fill out your contact details below to initiate a consultation call (via Google Meet, Teams, or Zoom) accompanied by the complete conversation transcripts.*"
            )
            app_messages = [
                SystemMessage(content="You are an expert enterprise solution architect creating structured, actionable software blueprints for client project requests."),
            ]
            if memory_context:
                app_messages.append(SystemMessage(content=memory_context))
            app_messages.extend(format_chat_history_messages(chat_history, query))
            app_messages.append(HumanMessage(content=app_prompt))
            async for token in safe_stream_tokens(chat_model, app_messages):
                accumulated_answer += token
                yield format_sse("token", {"token": token})

        elif intent == "greeting":
            if getattr(settings, "FAST_GREETING_ENABLED", True):
                fast_greeting = (
                    "Hello! I'm your AI assistant. Ask me anything about your uploaded documents, "
                    "or let me know how I can help you today."
                )
                accumulated_answer = fast_greeting
                yield format_sse("token", {"token": fast_greeting})
            else:
                chat_model = _get_stream_chat_model()
                greeting_messages = [SystemMessage(content=GREETING_SYSTEM_PROMPT)]
                if memory_context:
                    greeting_messages.append(SystemMessage(content=memory_context))
                greeting_messages.extend(format_chat_history_messages(chat_history, query))
                greeting_messages.append(HumanMessage(content=query))

                async for token in safe_stream_tokens(chat_model, greeting_messages):
                    accumulated_answer += token
                    yield format_sse("token", {"token": token})

        needs_vis = final_state.get("needs_visualization", False) or detect_visualization_need(query)

        if not is_app_create and intent != "greeting" and not documents and not needs_vis:
            if requires_doc:
                msg = "The provided documents do not contain sufficient information to answer this question. Please upload relevant files or check your query."
                accumulated_answer = msg
                yield format_sse("token", {"token": msg})
            else:
                chat_model = _get_stream_chat_model()
                meaning_profile = resolve_meaning_profile(final_state.get("meaning_profile"), query)
                static_p, dynamic_s = build_split_ungrounded_prompts(query, meaning_profile)
                ungrounded_messages = format_system_messages_for_cache(static_p, dynamic_s, eff_provider)
                if memory_context:
                    ungrounded_messages.append(SystemMessage(content=memory_context))
                ungrounded_messages.extend(format_chat_history_messages(chat_history, query))
                ungrounded_messages.append(HumanMessage(content=query))

                async for token in safe_stream_tokens(chat_model, ungrounded_messages):
                    accumulated_answer += token
                    yield format_sse("token", {"token": token})

        elif not is_app_create and intent != "greeting" and not documents and needs_vis:
            chat_model = _get_stream_chat_model()
            sample_messages = [
                SystemMessage(
                    content=(
                        "You are an expert Python data analyst and scientific visualization programmer. "
                        "When no specific dataset has been uploaded to the workspace, provide a complete, working Python script using a clean sample dataset "
                        "(e.g. pandas DataFrame or synthetic time series), explain the structure of the data and visualization, "
                        "and clearly inform the user that they can upload their custom dataset file (CSV/JSON/Excel) in the workspace sidebar to visualize their own data."
                    )
                ),
                HumanMessage(
                    content=f"User Query:\n{query}\n\nProvide the complete Python visualization program and clear explanation:"
                ),
            ]
            async for token in safe_stream_tokens(chat_model, sample_messages):
                accumulated_answer += token
                yield format_sse("token", {"token": token})

        elif not is_app_create and intent != "greeting":
            chat_model = _get_stream_chat_model()
            # Format context with numbered provenance headers, sanitization, and token-budget pruning
            context_budget = int(getattr(settings, "CONTEXT_TOKEN_BUDGET", 1800))
            context_str, comp_stats = format_grounded_context_chunks(documents, query, max_tokens=context_budget)

            meaning_profile = resolve_meaning_profile(final_state.get("meaning_profile"), query)
            static_p, dynamic_s = build_split_grounded_prompts(query, meaning_profile)
            messages = format_system_messages_for_cache(static_p, dynamic_s, eff_provider)
            if memory_context:
                messages.append(SystemMessage(content=memory_context))

            messages.extend(format_chat_history_messages(chat_history, query))

            user_prompt = GROUNDED_RAG_USER_PROMPT.format(query=query, context=context_str)
            messages.append(HumanMessage(content=user_prompt))
            logger.info(
                f"Inference telemetry [stream synth]: intent={meaning_profile.intent} max_tokens={token_budget} "
                f"ctx_tokens={comp_stats['compressed_tokens']}/{comp_stats['original_tokens']} (saved={comp_stats['tokens_saved']})"
            )

            async for token in safe_stream_tokens(chat_model, messages):
                accumulated_answer += token
                yield format_sse("token", {"token": token})

        # Emit visualization event if chart artifact was generated
        if visualization_data:
            yield format_sse("visualization", visualization_data)

        # Check if degenerate repetition occurred and trim trailing duplicate loops
        cut_idx = detect_repetition_loop(accumulated_answer)
        if cut_idx is not None:
            accumulated_answer = accumulated_answer[:cut_idx].rstrip()
            yield format_sse("visualization", visualization_data)

        # Post-stream grounding audit and deterministic document evidence attribution
        if not is_app_create and intent != "greeting" and documents and is_relevant and accumulated_answer:
            enriched_cits = enrich_citations_with_evidence(
                citations_list,
                documents,
                query=query,
                answer=accumulated_answer,
            )
            citations_list = [c.model_dump() if isinstance(c, Citation) else c for c in enriched_cits]
            g_res = verify_answer_grounding(
                answer=accumulated_answer,
                documents=documents,
                citations=citations_list,
                query=query,
            )
            generation_grounded = bool(g_res["is_grounded"])
            if "do not contain sufficient information" in accumulated_answer.lower():
                response_type = "insufficient_info"
            else:
                response_type = "grounded" if generation_grounded else "unverified"

            meta_payload["generation_grounded"] = generation_grounded
            meta_payload["response_type"] = response_type
            meta_payload["grounding_score"] = g_res["grounding_score"]
            meta_payload["citation_count"] = len(citations_list)
            meta_payload["has_citations"] = len(citations_list) > 0

            appendix = build_evidence_appendix(
                citations=citations_list,
                answer=accumulated_answer,
                is_grounded=generation_grounded,
                unsupported_claims=g_res.get("unsupported_claims"),
            )
            if appendix:
                accumulated_answer = accumulated_answer.rstrip() + appendix
                yield format_sse("token", {"token": appendix})

            yield format_sse("citations", {"citations": citations_list})
            yield format_sse("meta", meta_payload)

        # Consolidate interaction into short-term / long-term memory
        try:
            await memory_manager.consolidate_interaction(
                query=query,
                answer=accumulated_answer,
                user_id=user_id,
                room_id=room_id,
                document_ids=document_ids,
            )
        except Exception as mem_err:
            logger.warning(f"Streaming memory consolidation skipped: {mem_err}")

        # Save assistant message with citations and rich differentiator metadata to database
        if conversation_id and accumulated_answer:
            try:
                from app import database
                async with database.AsyncSessionLocal() as db:
                    assistant_msg = Message(
                        conversation_id=conversation_id,
                        role="assistant",
                        content=accumulated_answer,
                        citations=citations_list,
                        metadata_info=meta_payload,
                    )
                    db.add(assistant_msg)
                    await db.commit()

                    try:
                        await memory_manager.record_chat_turn_memory(
                            user_id=user_id,
                            room_id=room_id,
                            conversation_id=conversation_id,
                            query=query,
                            answer=accumulated_answer,
                            db=db,
                        )
                    except Exception as mem_err:
                        logger.warning(f"Note during streaming chat STM/LTM persistence: {mem_err}")
            except Exception as e:
                logger.error(f"Failed to persist assistant message to database: {e}")

        yield format_sse("done", {
            "answer": accumulated_answer,
            "citations": citations_list,
            "visualization": visualization_data,
            "conversation_id": conversation_id,
            "response_type": response_type,
            "intent": intent,
            "semantic_intent": semantic_intent,
            "semantic_intent_label": semantic_intent_label,
            "meaning_query": meaning_query,
            "is_app_creation": is_app_create,
            "suggested_app_name": suggested_app_name,
            "retrieval_retry_count": retrieval_retry_count,
            "generation_grounded": generation_grounded,
            "provider": provider,
            "model": model,
        })

        # Populate LLM response cache (skip caching unverified/hallucinated responses)
        if (
            hit_type == "miss"
            and accumulated_answer
            and not visualization_data
            and response_type != "unverified"
        ):
            store_cached_response(
                query=query,
                meaning_query=meaning_query or pre_profile.meaning_query,
                answer=accumulated_answer,
                citations=citations_list,
                response_type=response_type,
                intent=intent,
                semantic_intent=semantic_intent,
                semantic_intent_label=semantic_intent_label,
                generation_grounded=generation_grounded,
                room_id=room_id,
                document_ids=document_ids,
                provider=eff_provider,
                model=eff_model,
                top_k=top_k,
                query_vector=cached_query_vec,
            )

    except TimeoutError as te:
        logger.warning(f"Local LLM concurrency bulkhead timeout: {te}")
        busy_msg = "The local AI server is currently handling high traffic. Please wait a few seconds and try again."
        yield format_sse("error", {"message": busy_msg, "retry_after": 5})
        yield format_sse("done", {
            "answer": busy_msg,
            "citations": [],
            "conversation_id": conversation_id,
            "response_type": "rate_limited",
            "intent": "error",
            "provider": provider,
            "model": model,
        })

    except Exception as e:
        logger.error(f"Error during RAG streaming: {e}", exc_info=True)
        if (provider or "").lower() == "ollama":
            from app.providers.ollama import invalidate_effective_ollama_url
            invalidate_effective_ollama_url()
        user_safe_error = "An error occurred while generating the answer. Please verify your model settings or try again."
        yield format_sse("error", {"message": user_safe_error})
        yield format_sse("done", {
            "answer": user_safe_error,
            "citations": [],
            "conversation_id": conversation_id,
            "response_type": "error",
            "intent": "error",
            "provider": provider,
            "model": model,
        })
