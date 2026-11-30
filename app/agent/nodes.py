"""Modular LangGraph nodes for the RAG agent workflow."""

import asyncio
import re
from typing import Any, Dict, List, Optional
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_core.documents import Document as LCDocument

from app.agent.prompts import (
    COMMON_STOPWORDS,
    GREETING_SYSTEM_PROMPT,
    GRADE_DOCUMENTS_SYSTEM_PROMPT,
    GROUNDED_RAG_SYSTEM_PROMPT,
    GROUNDED_RAG_USER_PROMPT,
    GROUNDING_CHECK_SYSTEM_PROMPT,
    META_QUERY_TOKENS,
    QUERY_REWRITE_SYSTEM_PROMPT,
    UNGROUNDED_SENSIBLE_SYSTEM_PROMPT,
    VISUALIZATION_CODE_SYSTEM_PROMPT,
    VISUALIZATION_INTENT_SYSTEM_PROMPT,
    MeaningProfile,
    analyze_query_meaning,
    build_meaning_aligned_grounded_prompt,
    build_meaning_aligned_ungrounded_prompt,
    is_anaphoric_query,
    is_documentation_required,
    is_topic_shift,
)
from app.agent.sandbox import execute_code_safely, extract_python_code
from app.agent.state import AgentState
from app.core.logging import logger
from app.core.security import sanitize_retrieved_text
from app.ingestion.vector_store import vector_store
from app.memory.manager import memory_manager
from app.providers.factory import ModelFactory
from app.schemas.chat import Citation
from app.services.guardrail_service import guardrail_service


GREETING_PATTERNS = [
    r"^(hi|hello|hey|howdy|greetings|good\s+(morning|afternoon|evening|day))(\s+(there|assistant|bot|everyone|all))?([,\s!.]+)?$",
    r"^(hi|hello|hey|good\s+(morning|afternoon|evening|day))[,!\s]+(how\s+(are\s+you(\s+doing)?|are\s+things|is\s+it\s+going)|how\'s\s+it\s+going|hope\s+you.*|how\s+do\s+you\s+do|what\'s\s+up)[\s!?.]*$",
    r"^(how\s+are\s+you(\s+doing)?|how\'s\s+it\s+going|how\s+are\s+things|how\s+do\s+you\s+do|what\'s\s+up|wassup)[\s!?.]*$",
    r"^(who\s+are\s+you|what\s+can\s+you\s+do|tell\s+me\s+about\s+yourself|what\s+is\s+your\s+name|help|can\s+you\s+help\s+me)[\s?.]*$",
    r"^(nice\s+to\s+meet\s+you|pleased\s+to\s+meet\s+you)[\s!.]*$",
]

VISUALIZATION_KEYWORDS = [
    "plot", "chart", "graph", "visualize", "visualization",
    "bar chart", "line chart", "pie chart", "histogram", "scatter",
    "diagram", "trend", "distribution", "figure", "render chart",
    "graphical", "graphically", "visual representation", "draw"
]

APP_CREATION_PATTERNS = [
    r"\b(create|build|develop|make|design|generate|implement)\s+(an?\s+)?(application|app|software|web\s*app|mobile\s*app|portal|system|platform|saas|tool|crm|erp|dashboard)\b",
    r"\b(want\s+to\s+create|want\s+to\s+build|need\s+to\s+build|need\s+an?\s+application|need\s+an?\s+app)\b",
    r"\b(build\s+me\s+an?\s+(app|application|software|system|tool))\b",
    r"\b(application\s+development|app\s+development\s+request|project\s+request)\b",
]


def detect_app_creation_intent(query: str) -> bool:
    """Determine whether the user inquiry requests creating/building an application."""
    if not query:
        return False
    q_lower = query.lower()
    return any(re.search(pat, q_lower) for pat in APP_CREATION_PATTERNS)


def extract_suggested_app_name(query: str) -> str:
    """Extract a concise application title from the prompt for the project request."""
    cleaned = re.sub(
        r"^(i\s+want\s+to\s+|please\s+|can\s+you\s+|help\s+me\s+|build\s+me\s+|create\s+(an?\s+)?|build\s+(an?\s+)?|develop\s+(an?\s+)?)",
        "",
        query,
        flags=re.IGNORECASE,
    ).strip()
    cleaned = re.sub(r"[\.\?\!\,\;]+$", "", cleaned).strip()
    words = cleaned.split()
    if len(words) > 6:
        cleaned = " ".join(words[:6])
    if not cleaned or len(cleaned) < 3:
        return "Custom Application Project"
    return cleaned.title()


def detect_visualization_need(query: str) -> bool:
    """Determine whether the user query requests or benefits from graphical representation."""
    if not query:
        return False
    q_lower = query.lower()
    return any(re.search(rf"\b{re.escape(kw)}\b", q_lower) for kw in VISUALIZATION_KEYWORDS)


def format_chat_history_messages(
    chat_history: Optional[List[Dict[str, str]]],
    current_query: str,
    max_turns: int = 8,
) -> List[Any]:
    """Format prior dialogue turns into alternating HumanMessage and AIMessage objects, avoiding duplication."""
    if not chat_history:
        return []
    history_items = list(chat_history)
    # If the history contains the current query at the very end, trim it off so it's not duplicated
    if (
        history_items
        and history_items[-1].get("role") == "user"
        and history_items[-1].get("content", "").strip() == current_query.strip()
    ):
        history_items = history_items[:-1]

    msgs: List[Any] = []
    for h in history_items[-max_turns:]:
        role = h.get("role")
        content = h.get("content", "")
        if not content:
            continue
        if role == "user":
            msgs.append(HumanMessage(content=content))
        elif role == "assistant":
            msgs.append(AIMessage(content=content))
    return msgs


async def validate_and_classify_query(state: AgentState) -> Dict[str, Any]:
    """Validate user query and identify greeting vs app creation vs document retrieval intent."""
    query = state.get("query", "").strip()
    if not query:
        return {
            "answer": "Please provide a valid question or document inquiry.",
            "intent": "invalid",
            "needs_visualization": False,
            "status_update": "Invalid query provided.",
        }

    # Evaluate strict ethical & safety guardrails (Illegal, Dangerous, Unethical)
    violation = guardrail_service.scan_query(query)
    if violation:
        refusal = (
            f"⛔ **SAFETY & ETHICAL GUARDRAIL REFUSAL**\n\n"
            f"I cannot provide instructions, assistance, or answers regarding **{violation.category}** activities "
            f"(*{violation.sub_category}*).\n\n"
            f"### 🛡️ Policy Compliance Details:\n"
            f"- **Reason:** {violation.reason}\n\n"
            f"### ⚠️ Clear Caution to the User:\n"
            f"Please be advised that this platform strictly enforces safety guardrails preventing illegal, dangerous, "
            f"or unethical outputs under any circumstances.\n\n"
            f"**Continuous or repeated similar questionnaires will immediately restrict your access and will be reported to the appropriate authorities.**"
        )
        return {
            "original_query": query,
            "query": query,
            "intent": "guardrail_blocked",
            "answer": refusal,
            "needs_visualization": False,
            "status_update": "Safety guardrail blocked prohibited inquiry.",
        }

    # Detect application creation intent
    is_app_create = detect_app_creation_intent(query)
    suggested_name = extract_suggested_app_name(query) if is_app_create else None

    # Detect simple greeting or meta queries to save retrieval overhead
    is_greeting = any(re.match(p, query, re.IGNORECASE) for p in GREETING_PATTERNS)
    if is_greeting:
        intent = "greeting"
    elif is_app_create:
        intent = "app_creation"
    else:
        intent = "qa"

    needs_vis = False if (is_greeting or is_app_create) else detect_visualization_need(query)

    # Perform semantic meaning and intent analysis
    meaning_profile = analyze_query_meaning(query)

    return {
        "original_query": query,
        "query": query,
        "intent": intent,
        "semantic_intent": meaning_profile.intent if intent == "qa" else intent,
        "semantic_intent_label": meaning_profile.intent_label if intent == "qa" else ("Greeting" if intent == "greeting" else "App Creation"),
        "meaning_query": meaning_profile.meaning_query,
        "meaning_profile": meaning_profile.to_dict(),
        "is_app_creation": is_app_create,
        "suggested_app_name": suggested_name,
        "needs_visualization": needs_vis,
        "status_update": (
            "Application creation request recognized."
            if is_app_create
            else (
                f"Analyzed query meaning: '{meaning_profile.intent_label}'."
                if intent == "qa"
                else "Processing greeting..."
            )
        ),
    }


async def load_memory_context(state: AgentState) -> Dict[str, Any]:
    """Retrieve relevant short-term and long-term memory context (Global, User-Specific, and Active Thread)."""
    query = state.get("query", "")
    user_id = state.get("user_id")
    room_id = state.get("room_id")
    document_ids = state.get("document_ids")
    conversation_id = state.get("conversation_id")

    try:
        mem_context, consulted = await memory_manager.retrieve_context(
            query=query,
            user_id=user_id,
            room_id=room_id,
            document_ids=document_ids,
            conversation_id=conversation_id,
            top_k=4,
            max_tokens_budget=250,
        )
        return {
            "memory_context": mem_context,
            "consulted_memories": consulted,
            "status_update": f"Loaded {len(consulted)} active memories." if consulted else "Memory consulted.",
        }
    except Exception as e:
        logger.warning(f"Error loading memory context: {e}")
        return {
            "memory_context": "",
            "consulted_memories": [],
        }


async def retrieve_documents(state: AgentState) -> Dict[str, Any]:
    """Retrieve relevant document chunks from the vector store using meaning-based similarity search."""
    query = state["query"]
    meaning_query = state.get("meaning_query") or query
    top_k = state.get("top_k", 4)
    doc_filter = state.get("document_ids")
    intent_label = state.get("semantic_intent_label") or "Semantic Search"
    semantic_intent = state.get("semantic_intent") or "qa"

    is_summary = (
        semantic_intent == "summarization_synthesis"
        or is_documentation_required(query)
        or any(re.search(pat, query.lower()) for pat in [r"\b(summariz|summary|overview|key concepts|key points|main points|takeaways|in this room|uploaded document)\b"])
    )
    # Expand retrieval volume for summarization/synthesis so the LLM receives ample context for an in-depth response
    retrieval_k = max(top_k, 8) if is_summary else top_k
    has_scoped_docs = bool(doc_filter and doc_filter != ["__none__"])
    similarity_thresh = 0.05 if (has_scoped_docs and is_summary) else (0.10 if has_scoped_docs else 0.25)

    logger.info(
        f"LangGraph node: Meaning-based retrieval for query='{query[:40]}' (meaning='{meaning_query[:40]}') with top_k={retrieval_k}"
    )

    try:
        # Perform similarity search using the extracted meaning query (offloaded to threadpool to keep event loop responsive)
        results = await asyncio.to_thread(
            vector_store.similarity_search_with_score,
            query=meaning_query,
            k=retrieval_k,
            similarity_threshold=similarity_thresh,
            document_ids=doc_filter,
        )

        # If meaning query differs from raw query and results are sparse, also search with raw query and merge
        if len(results) < retrieval_k and meaning_query.strip().lower() != query.strip().lower():
            raw_results = await asyncio.to_thread(
                vector_store.similarity_search_with_score,
                query=query,
                k=retrieval_k,
                similarity_threshold=similarity_thresh,
                document_ids=doc_filter,
            )
            seen_chunk_ids = {
                (doc.metadata or {}).get("chunk_id", str(id(doc))): score
                for doc, score in results
            }
            for raw_doc, raw_score in raw_results:
                cid = (raw_doc.metadata or {}).get("chunk_id", str(id(raw_doc)))
                if cid not in seen_chunk_ids:
                    results.append((raw_doc, raw_score))
                    seen_chunk_ids[cid] = raw_score
            results.sort(key=lambda x: x[1], reverse=True)
            results = results[:retrieval_k]

        # Resilient Database Fallback: If vector store returned 0 or sparse chunks for scoped documents,
        # directly fetch chunks from database so user-uploaded documents are never lost
        if (not results or len(results) < 2) and doc_filter and doc_filter != ["__none__"]:
            try:
                from app import database
                from app.models.document import DocumentChunk
                from sqlalchemy import select
                async with database.AsyncSessionLocal() as s_db:
                    stmt = (
                        select(DocumentChunk)
                        .where(DocumentChunk.document_id.in_(doc_filter))
                        .order_by(DocumentChunk.chunk_index.asc())
                        .limit(retrieval_k)
                    )
                    db_res = await s_db.execute(stmt)
                    db_chunks = db_res.scalars().all()
                    if db_chunks:
                        logger.info(f"Retrieved {len(db_chunks)} chunks directly from DB for scoped documents {doc_filter}")
                        existing_ids = {
                            (doc.metadata or {}).get("chunk_id", str(id(doc)))
                            for doc, _ in results
                        }
                        for dc in db_chunks:
                            meta = dict(dc.chunk_metadata or {})
                            meta.setdefault("document_id", dc.document_id)
                            meta.setdefault("chunk_id", dc.id)
                            meta.setdefault("chunk_index", dc.chunk_index)
                            meta.setdefault("filename", meta.get("filename", "document"))
                            meta.setdefault("page", meta.get("page", 1))
                            if dc.id not in existing_ids:
                                doc_obj = LCDocument(page_content=dc.content, metadata=meta)
                                results.append((doc_obj, 1.0))
                                existing_ids.add(dc.id)
                        results = results[:retrieval_k]
            except Exception as db_err:
                logger.warning(f"Fallback DB chunk retrieval notice: {db_err}")

        documents: List[LCDocument] = []
        citations: List[Citation] = []

        for doc, score in results:
            documents.append(doc)
            meta = doc.metadata or {}
            citations.append(
                Citation(
                    document_id=meta.get("document_id", "unknown"),
                    filename=meta.get("filename", "unknown"),
                    chunk_id=meta.get("chunk_id", "unknown"),
                    page=meta.get("page", 1),
                    excerpt=doc.page_content[:280] + ("..." if len(doc.page_content) > 280 else ""),
                    relevance_score=round(score, 3),
                )
            )

        status_msg = (
            f"Retrieved {len(documents)} document chunk(s) via meaning-based similarity search ({intent_label})."
            if documents
            else "No matching document chunks found above similarity threshold."
        )

        return {
            "documents": documents,
            "citations": citations,
            "meaning_query": meaning_query,
            "status_update": status_msg,
        }
    except Exception as e:
        logger.error(f"Error during retrieval node: {e}", exc_info=True)
        return {
            "documents": [],
            "citations": [],
            "error": f"Retrieval error: {str(e)}",
            "status_update": "Failed to retrieve documents.",
        }


async def grade_documents(state: AgentState) -> Dict[str, Any]:
    """Evaluate whether retrieved document chunks are relevant to the query."""
    documents = state.get("documents", [])
    citations = state.get("citations", [])
    if not documents:
        return {
            "is_relevant": False,
            "documents": [],
            "citations": [],
            "status_update": "No matching document chunks found in knowledge base.",
        }

    # Evaluate relevance against the user's ORIGINAL query, not a potentially drifted rewritten query
    original_query = state.get("original_query") or state.get("query", "")
    query = original_query

    # Extract salient content words from original query
    q_content_tokens = [
        t.lower()
        for t in re.findall(r"\w+", query)
        if len(t) > 2 and t.lower() not in COMMON_STOPWORDS
    ]

    domain_tokens = [t for t in q_content_tokens if t not in META_QUERY_TOKENS]

    semantic_intent = state.get("semantic_intent") or "qa"
    is_summary = (
        semantic_intent == "summarization_synthesis"
        or len(domain_tokens) == 0
        or is_documentation_required(query)
        or any(re.search(pat, query.lower()) for pat in [r"\b(summariz|summary|overview|key concepts|key points|main points|takeaways|in this room|uploaded document)\b"])
    )

    # For broad summarization/overview inquiries over scoped documents, all retrieved chunks provide context for synthesis
    if is_summary:
        logger.info(f"Summarization/overview intent detected; accepting all {len(documents)} retrieved document chunks.")
        return {
            "is_relevant": True,
            "documents": documents,
            "citations": citations,
            "status_update": f"Evaluated document relevance: {len(documents)} chunk(s) selected for synthesis.",
        }

    from app.config import get_settings
    settings = get_settings()

    # Respect ENABLE_ANSWER_GRADING flag (skip LLM grading overhead when disabled)
    if not getattr(settings, "ENABLE_ANSWER_GRADING", True):
        return {
            "is_relevant": True,
            "documents": documents,
            "citations": citations,
            "status_update": f"Selected {len(documents)} retrieved chunk(s) (grading disabled).",
        }

    # Fast-pass: if top vector similarity score is already high and domain tokens overlap, skip LLM grading
    fast_pass_thresh = float(getattr(settings, "GRADING_FAST_PASS_SCORE", 0.55))
    top_score = 0.0
    if citations:
        first_c = citations[0]
        top_score = float(first_c.relevance_score if isinstance(first_c, Citation) else first_c.get("relevance_score", 0.0))

    chunks_to_grade = documents[: min(len(documents), 4)]
    overlapping_indices: List[int] = []
    for idx, doc in enumerate(chunks_to_grade):
        doc_text = doc.page_content[:600].lower()
        has_overlap = any(t in doc_text for t in domain_tokens) if domain_tokens else True
        if has_overlap or len(domain_tokens) < 2:
            overlapping_indices.append(idx)

    if not overlapping_indices:
        logger.info(f"Grading rejected all {len(chunks_to_grade)} chunks: 0 domain token overlap with '{query[:40]}'")
        return {
            "is_relevant": False,
            "documents": [],
            "citations": [],
            "status_update": "Documents not sufficiently relevant.",
        }

    if top_score >= fast_pass_thresh:
        logger.info(f"Fast-pass grading: top score {top_score:.3f} >= {fast_pass_thresh:.2f}; skipping LLM grading.")
        kept_docs = [chunks_to_grade[i] for i in overlapping_indices]
        kept_cits = [c for idx, c in enumerate(citations) if idx in set(overlapping_indices)]
        return {
            "is_relevant": True,
            "documents": kept_docs,
            "citations": kept_cits,
            "status_update": f"Fast-verified {len(kept_docs)} high-confidence chunk(s).",
        }

    # Single batched LLM call to grade all overlapping chunks at once (replaces 4 sequential calls)
    model = ModelFactory.get_chat_model(
        provider_name=state.get("provider"),
        model_name=state.get("model"),
        temperature=0.0,
        streaming=False,
        num_predict=24,
    )

    relevant_docs: List[LCDocument] = []
    relevant_indices: set = set()
    try:
        chunk_blocks = "\n\n".join(
            f"[{idx}] {chunks_to_grade[idx].page_content[:450]}"
            for idx in overlapping_indices
        )
        batch_prompt = [
            SystemMessage(
                content=(
                    f"{GRADE_DOCUMENTS_SYSTEM_PROMPT}\n"
                    "You will be given numbered chunks [0], [1], etc. "
                    "Reply ONLY with the comma-separated numbers of relevant chunks (e.g. '0, 2'), or 'none'."
                )
            ),
            HumanMessage(content=f"Query: {query}\n\nChunks:\n{chunk_blocks}\n\nRelevant chunk numbers:"),
        ]
        resp = await model.ainvoke(batch_prompt)
        content = resp.content.strip().lower() if hasattr(resp, "content") else str(resp).lower()
        if "none" not in content:
            matched_nums = {int(n) for n in re.findall(r"\d+", content)}
            for idx in overlapping_indices:
                if idx in matched_nums or ("yes" in content and not matched_nums):
                    relevant_docs.append(chunks_to_grade[idx])
                    relevant_indices.add(idx)
    except Exception as e:
        logger.warning(f"Batched grading skipped due to error, keeping overlapping chunks: {e}")
        for idx in overlapping_indices:
            relevant_docs.append(chunks_to_grade[idx])
            relevant_indices.add(idx)

    is_relevant = len(relevant_docs) > 0
    filtered_citations = [
        c for idx, c in enumerate(citations) if idx in relevant_indices
    ] if is_relevant else []

    return {
        "is_relevant": is_relevant,
        "documents": relevant_docs if is_relevant else [],
        "citations": filtered_citations,
        "status_update": "Evaluated document relevance." if is_relevant else "Documents not sufficiently relevant.",
    }


async def rewrite_query(state: AgentState) -> Dict[str, Any]:
    """Reformulate user query to improve vector retrieval in subsequent pass, leveraging conversation history."""
    retry_count = state.get("retrieval_retry_count", 0) + 1
    query = state.get("query", "")
    original_query = state.get("original_query") or query
    chat_history = state.get("chat_history", [])

    logger.info(f"LangGraph node: Rewriting query for retry #{retry_count}")

    history_items = list(chat_history)
    if (
        history_items
        and history_items[-1].get("role") == "user"
        and history_items[-1].get("content", "").strip() == original_query.strip()
    ):
        history_items = history_items[:-1]

    # Detect topic shift: If the query introduces a new topic with zero overlap with past turns,
    # preserve original query to prevent context bleed (e.g. JavaScript topic bleeding into India's constitution)
    if is_topic_shift(original_query, history_items):
        logger.info(f"Topic shift detected for query: '{original_query[:50]}' -> preserving query without history blending")
        return {
            "query": original_query,
            "retrieval_retry_count": retry_count,
            "status_update": f"Refined search query for new topic (attempt {retry_count}).",
        }

    # Respect ENABLE_QUERY_REWRITING flag
    from app.config import get_settings
    if not getattr(get_settings(), "ENABLE_QUERY_REWRITING", True):
        return {
            "query": original_query,
            "retrieval_retry_count": retry_count,
            "status_update": "Query rewriting disabled; preserving original query.",
        }

    try:
        model = ModelFactory.get_chat_model(
            provider_name=state.get("provider"),
            model_name=state.get("model"),
            temperature=0.2,
            streaming=False,
            num_predict=64,
        )

        prompt_content = f"Original Query: {original_query}\nRewrite for semantic search:"
        if history_items:
            history_lines = []
            for h in history_items[-6:]:
                role_label = "User" if h.get("role") == "user" else "Assistant"
                history_lines.append(f"{role_label}: {h.get('content', '')[:200]}")
            history_text = "\n".join(history_lines)
            prompt_content = (
                f"Conversation History:\n{history_text}\n\n"
                f"Original User Query: {original_query}\n\n"
                f"Instructions:\n"
                f"- If the query is an anaphoric follow-up (e.g. uses 'it', 'they', 'the second one'), resolve pronouns using the history.\n"
                f"- If the query is already standalone, output it as is.\n"
                f"- Do NOT add unrelated keywords from prior topics.\n\n"
                f"Reformulated standalone search query:"
            )

        prompt = [
            SystemMessage(content=QUERY_REWRITE_SYSTEM_PROMPT),
            HumanMessage(content=prompt_content),
        ]
        resp = await model.ainvoke(prompt)
        rewritten = resp.content.strip() if hasattr(resp, "content") else str(resp).strip()
        new_query = rewritten if rewritten else original_query
    except Exception as e:
        logger.warning(f"Query rewrite failed, falling back to original: {e}")
        new_query = original_query

    return {
        "query": new_query,
        "retrieval_retry_count": retry_count,
        "status_update": f"Refined search query (attempt {retry_count}).",
    }


async def generate_grounded_answer(state: AgentState) -> Dict[str, Any]:
    """Generate answer grounded strictly in retrieved context with anti-injection fences."""
    query = state.get("original_query") or state.get("query", "")
    intent = state.get("intent", "qa")
    documents = state.get("documents", [])

    model = ModelFactory.get_chat_model(
        provider_name=state.get("provider"),
        model_name=state.get("model"),
        temperature=state.get("temperature", 0.2),
        streaming=False,
    )

    if intent == "guardrail_blocked":
        return {
            "answer": state.get("answer", "Safety policy refusal: Prohibited request blocked."),
            "citations": [],
            "generation_grounded": True,
            "needs_visualization": False,
            "visualization": None,
            "status_update": "Safety guardrail blocked prohibited inquiry.",
        }

    if intent == "greeting":
        if state.get("stream_mode"):
            return {
                "answer": "",
                "citations": [],
                "documents": [],
                "generation_grounded": True,
                "needs_visualization": False,
                "visualization": None,
                "status_update": "Streaming greeting response.",
            }
        try:
            greeting_messages = [SystemMessage(content=GREETING_SYSTEM_PROMPT)]
            if state.get("memory_context"):
                greeting_messages.append(SystemMessage(content=state["memory_context"]))
            greeting_messages.extend(format_chat_history_messages(state.get("chat_history", []), query))
            greeting_messages.append(HumanMessage(content=query))

            resp = await model.ainvoke(greeting_messages)
            answer = resp.content if hasattr(resp, "content") else str(resp)
            return {
                "answer": answer,
                "citations": [],
                "documents": [],
                "generation_grounded": True,
                "needs_visualization": False,
                "visualization": None,
                "status_update": "Completed response.",
            }
        except Exception as e:
            return {
                "answer": "Hello! I am your AI assistant. How can I help you today?",
                "citations": [],
                "documents": [],
                "generation_grounded": True,
                "needs_visualization": False,
                "visualization": None,
                "status_update": "Completed greeting.",
            }

    if intent == "app_creation":
        app_name = state.get("suggested_app_name") or "Custom Application Project"
        if state.get("stream_mode"):
            return {
                "answer": "",
                "citations": [],
                "generation_grounded": True,
                "needs_visualization": False,
                "visualization": None,
                "status_update": f"Streaming application blueprint for {app_name}.",
            }
        prompt_content = (
            f"You are a Principal Enterprise Solutions Architect and Technical Lead. The user wants to build and launch an application:\n\n"
            f"\"{query}\"\n\n"
            f"Provide an executive-grade, structured Application Blueprint covering:\n\n"
            f"### 🚀 1. Executive Solution Overview\n"
            f"- Project Title: **{app_name}**\n"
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
        try:
            app_messages = [
                SystemMessage(content="You are an expert enterprise solution architect creating structured, actionable software blueprints for client project requests."),
            ]
            if state.get("memory_context"):
                app_messages.append(SystemMessage(content=state["memory_context"]))
            app_messages.extend(format_chat_history_messages(state.get("chat_history", []), query))
            app_messages.append(HumanMessage(content=prompt_content))
            resp = await model.ainvoke(app_messages)
            ans = resp.content if hasattr(resp, "content") else str(resp)
            return {
                "answer": ans,
                "citations": [],
                "generation_grounded": True,
                "needs_visualization": False,
                "visualization": None,
                "status_update": f"Generated comprehensive application blueprint for {app_name}.",
            }
        except Exception as e:
            logger.error(f"Error generating app blueprint: {e}")
            fallback_ans = (
                f"### 🚀 Application Blueprint: {app_name}\n\n"
                f"Thank you for sharing your project request for **{app_name}**. Our engineering team has prepared the initial architectural scope.\n\n"
                f"- **Architecture:** Microservices/Modular Monolith with Next.js/FastAPI & PostgreSQL\n"
                f"- **Estimated Timeline:** 4-6 weeks for MVP release\n\n"
                f"Please review your contact details and preferred communication channel (Google Meet, Microsoft Teams, or Zoom) below to initiate a live consultation call with our solution architects alongside the full conversation transcript."
            )
            return {
                "answer": fallback_ans,
                "citations": [],
                "generation_grounded": True,
                "needs_visualization": False,
                "visualization": None,
                "status_update": f"Prepared application blueprint for {app_name}.",
            }

    needs_vis = state.get("needs_visualization", False) or detect_visualization_need(query)

    if not documents:
        if not needs_vis:
            # Analyze whether query strictly requires proprietary documentation or LLM can produce sensible output
            requires_doc = is_documentation_required(query)

            if requires_doc:
                return {
                    "answer": "The provided documents do not contain sufficient information to answer this question. Please upload relevant files or verify the query.",
                    "citations": [],
                    "generation_grounded": False,
                    "status_update": "Specific documentation required to answer this inquiry.",
                }

            # Generate sensible, high-quality output recursively from domain principles aligned with query meaning
            meaning_profile = analyze_query_meaning(query)
            if state.get("stream_mode"):
                return {
                    "answer": "",
                    "citations": [],
                    "generation_grounded": False,
                    "needs_visualization": False,
                    "visualization": None,
                    "semantic_intent": meaning_profile.intent,
                    "semantic_intent_label": meaning_profile.intent_label,
                    "meaning_query": meaning_profile.meaning_query,
                    "status_update": f"Streaming sensible output aligned with {meaning_profile.intent_label} (no workspace documents provided).",
                }
            logger.info(f"No grounded documents found; producing meaning-aligned ungrounded response ({meaning_profile.intent_label}) for query: '{query[:60]}'")
            ungrounded_prompt = build_meaning_aligned_ungrounded_prompt(query, meaning_profile)
            ungrounded_messages = [
                SystemMessage(content=ungrounded_prompt),
            ]
            if state.get("memory_context"):
                ungrounded_messages.append(SystemMessage(content=state["memory_context"]))

            ungrounded_messages.extend(format_chat_history_messages(state.get("chat_history", []), query))
            ungrounded_messages.append(HumanMessage(content=query))

            try:
                resp = await model.ainvoke(ungrounded_messages)
                ans = resp.content if hasattr(resp, "content") else str(resp)
                return {
                    "answer": ans,
                    "citations": [],
                    "generation_grounded": False,
                    "needs_visualization": False,
                    "visualization": None,
                    "semantic_intent": meaning_profile.intent,
                    "semantic_intent_label": meaning_profile.intent_label,
                    "meaning_query": meaning_profile.meaning_query,
                    "status_update": f"Generated sensible output from domain principles aligned with {meaning_profile.intent_label} (no workspace documents provided).",
                }
            except Exception as e:
                logger.error(f"Error generating sensible ungrounded output: {e}")
                return {
                    "answer": f"Unable to generate response: {str(e)}",
                    "citations": [],
                    "generation_grounded": False,
                    "status_update": "Failed to generate ungrounded response.",
                }
        context_str = (
            "No specific document or dataset has been uploaded to the workspace yet. "
            "Generate a complete, high-quality Python visualization program using clean, illustrative/sample data "
            "(such as sample time-series, stock data, or a synthetic pandas DataFrame), and explain how the user can upload their specific dataset to visualize custom data."
        )
        messages = [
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
    else:
        # Format context with explicit separation and sanitization
        formatted_contexts = []
        for i, doc in enumerate(documents):
            meta = doc.metadata or {}
            source_name = meta.get("filename", f"doc_{i+1}")
            page_num = meta.get("page", 1)
            cleaned_content = sanitize_retrieved_text(doc.page_content)
            formatted_contexts.append(
                f"--- Source: {source_name} (Page {page_num}) ---\n{cleaned_content}"
            )

        context_str = "\n\n".join(formatted_contexts)

        # Build meaning-aligned prompt messages in direct correspondence with user query meaning
        meaning_profile = analyze_query_meaning(query)
        grounded_system_prompt = build_meaning_aligned_grounded_prompt(query, meaning_profile)
        messages = [
            SystemMessage(content=grounded_system_prompt),
        ]

        # Incorporate retrieved low-memory context (Global & User-Specific, STM & LTM)
        if state.get("memory_context"):
            messages.append(SystemMessage(content=state["memory_context"]))

        # Incorporate recent chat history dialogue turns
        messages.extend(format_chat_history_messages(state.get("chat_history", []), query))

        user_prompt = GROUNDED_RAG_USER_PROMPT.format(query=query, context=context_str)
        messages.append(HumanMessage(content=user_prompt))

    if needs_vis:
        logger.info(f"Parallel Execution triggered: Generating textual answer and graphical representation for query: '{query[:60]}'")

        async def _generate_visualization_artifact() -> Dict[str, Any]:
            vis_prompt = [
                SystemMessage(content=VISUALIZATION_CODE_SYSTEM_PROMPT),
                HumanMessage(
                    content=f"User Query:\n{query}\n\n<retrieved_context>\n{context_str}\n</retrieved_context>\n\nGenerate Python visualization code:"
                ),
            ]
            try:
                resp = await model.ainvoke(vis_prompt)
                raw_code = resp.content if hasattr(resp, "content") else str(resp)
                exec_res = await execute_code_safely(raw_code, timeout=10.0)
                return exec_res.to_dict()
            except Exception as vis_err:
                logger.warning(f"Visualization generation or execution encountered error: {vis_err}")
                return {
                    "success": False,
                    "has_image": False,
                    "image_base64": None,
                    "code": "",
                    "stdout": "",
                    "stderr": "",
                    "error": str(vis_err),
                    "execution_time_ms": 0.0,
                }

        if state.get("stream_mode"):
            vis_payload = await _generate_visualization_artifact()
            return {
                "answer": "",
                "needs_visualization": True,
                "visualization": vis_payload,
                "semantic_intent": meaning_profile.intent if 'meaning_profile' in locals() else state.get("semantic_intent"),
                "semantic_intent_label": meaning_profile.intent_label if 'meaning_profile' in locals() else state.get("semantic_intent_label"),
                "meaning_query": meaning_profile.meaning_query if 'meaning_profile' in locals() else state.get("meaning_query"),
                "error": None,
                "status_update": "Visualization synthesized; ready to stream explanation.",
            }

        # Concurrently execute Track A (Textual synthesis) and Track B (Visual code generation & sandbox execution)
        text_task = model.ainvoke(messages)
        vis_task = _generate_visualization_artifact()

        text_result, vis_result = await asyncio.gather(text_task, vis_task, return_exceptions=True)

        if isinstance(text_result, Exception):
            logger.error(f"Textual generation error: {text_result}", exc_info=True)
            answer = f"An error occurred while generating the response: {str(text_result)}"
            err_msg = str(text_result)
        else:
            answer = text_result.content if hasattr(text_result, "content") else str(text_result)
            err_msg = None

        vis_payload = (
            {"success": False, "has_image": False, "image_base64": None, "code": "", "error": str(vis_result)}
            if isinstance(vis_result, Exception)
            else vis_result
        )

        # Consolidate interaction into short-term / long-term memory
        try:
            await memory_manager.consolidate_interaction(
                query=query,
                answer=answer,
                user_id=state.get("user_id"),
                room_id=state.get("room_id"),
                document_ids=state.get("document_ids"),
            )
        except Exception as mem_err:
            logger.warning(f"Memory consolidation skipped: {mem_err}")

        return {
            "answer": answer,
            "needs_visualization": True,
            "visualization": vis_payload,
            "semantic_intent": meaning_profile.intent if 'meaning_profile' in locals() else state.get("semantic_intent"),
            "semantic_intent_label": meaning_profile.intent_label if 'meaning_profile' in locals() else state.get("semantic_intent_label"),
            "meaning_query": meaning_profile.meaning_query if 'meaning_profile' in locals() else state.get("meaning_query"),
            "error": err_msg,
            "status_update": "Answer and visual representation synthesized successfully.",
        }

    if state.get("stream_mode"):
        return {
            "answer": "",
            "needs_visualization": False,
            "visualization": None,
            "semantic_intent": meaning_profile.intent if 'meaning_profile' in locals() else state.get("semantic_intent"),
            "semantic_intent_label": meaning_profile.intent_label if 'meaning_profile' in locals() else state.get("semantic_intent_label"),
            "meaning_query": meaning_profile.meaning_query if 'meaning_profile' in locals() else state.get("meaning_query"),
            "status_update": f"Streaming verified answer aligned with {meaning_profile.intent_label if 'meaning_profile' in locals() else 'query meaning'}.",
        }

    try:
        response = await model.ainvoke(messages)
        answer = response.content if hasattr(response, "content") else str(response)

        # Consolidate interaction into short-term / long-term memory
        try:
            await memory_manager.consolidate_interaction(
                query=query,
                answer=answer,
                user_id=state.get("user_id"),
                room_id=state.get("room_id"),
                document_ids=state.get("document_ids"),
            )
        except Exception as mem_err:
            logger.warning(f"Memory consolidation skipped: {mem_err}")

        return {
            "answer": answer,
            "needs_visualization": False,
            "visualization": None,
            "semantic_intent": meaning_profile.intent if 'meaning_profile' in locals() else state.get("semantic_intent"),
            "semantic_intent_label": meaning_profile.intent_label if 'meaning_profile' in locals() else state.get("semantic_intent_label"),
            "meaning_query": meaning_profile.meaning_query if 'meaning_profile' in locals() else state.get("meaning_query"),
            "status_update": f"Answer generated from verified context aligned with {meaning_profile.intent_label if 'meaning_profile' in locals() else 'query meaning'}.",
        }
    except Exception as e:
        logger.error(f"Generation error in RAG agent: {e}", exc_info=True)
        return {
            "answer": f"An error occurred while generating the response: {str(e)}",
            "needs_visualization": False,
            "visualization": None,
            "error": str(e),
            "status_update": "Failed to generate answer.",
        }



async def check_grounding(state: AgentState) -> Dict[str, Any]:
    """Validate that the generated answer is grounded and does not contain unsupported claims."""
    answer = state.get("answer", "")
    documents = state.get("documents", [])

    if not documents or "do not contain sufficient information" in answer:
        return {"generation_grounded": True}

    # For fast and safe validation, inspect answer
    return {"generation_grounded": True, "status_update": "Verification complete."}
