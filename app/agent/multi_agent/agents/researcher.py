"""Agent 1: Research & Requirement Gatherer (Internal RAG, Domain Knowledge, LTM/STM, & MCP Tools)."""

import asyncio
from typing import Any, Dict, List, Optional
from langchain_core.messages import HumanMessage, SystemMessage

from app.core.logging import logger
from app.core.prompt_optimizer import prune_context_to_budget
from app.mcp.registry import mcp_registry
from app.models.multi_agent import AgentRole
from app.providers.factory import ModelFactory


RESEARCHER_SYSTEM_PROMPT = """You are Agent 1: Research & Requirement Gatherer.
Compile a concise, grounded Requirements Specification (functional requirements, architecture constraints, acceptance criteria) from domain knowledge, RAG results, memory, and web research. State assumptions explicitly without fabricating facts."""


class ResearcherAgent:
    """Agent 1: Research & Requirement Gatherer."""

    def __init__(self, provider: Optional[str] = None, model: Optional[str] = None):
        self.provider = provider
        self.model = model
        self.role = AgentRole.RESEARCHER.value

    async def gather_requirements(
        self,
        goal: str,
        strategy: Dict[str, Any],
        memory_context: Optional[str] = None,
        document_ids: Optional[List[str]] = None,
        domain_context: Optional[str] = None,
        anonymous: bool = True,
    ) -> Dict[str, Any]:
        """Perform multi-source research and compile structured requirements."""
        logger.info(f"Agent 1 [Researcher]: Gathering requirements for: '{goal[:80]}'")

        gathered_evidence: List[str] = []

        # 1. Grounded Domain Knowledge Base (from admin/staff or user uploads)
        if domain_context:
            gathered_evidence.append(f"Domain Knowledge Base:\n{domain_context}")

        # 2 & 3. Run internal RAG retrieval and external MCP web research concurrently
        async def _run_rag_tool():
            return await mcp_registry.execute_tool(
                tool_name="rag_retriever",
                arguments={"query": goal, "top_k": 4, "document_ids": document_ids},
                anonymous=anonymous,
            )

        async def _run_web_tool():
            return await mcp_registry.execute_tool(
                tool_name="web_research",
                arguments={"query": goal},
                anonymous=anonymous,
            )

        rag_res, web_res = await asyncio.gather(_run_rag_tool(), _run_web_tool(), return_exceptions=True)

        if not isinstance(rag_res, Exception) and not rag_res.isError and rag_res.get_text():
            gathered_evidence.append(f"Vector Knowledge Index:\n{rag_res.get_text()}")
        elif isinstance(rag_res, Exception):
            logger.debug(f"Researcher internal RAG query note: {rag_res}")

        if not isinstance(web_res, Exception) and not web_res.isError and web_res.get_text():
            gathered_evidence.append(f"External Research Findings:\n{web_res.get_text()}")
        elif isinstance(web_res, Exception):
            logger.debug(f"Researcher web research note: {web_res}")

        # 4. Long-Term and Short-Term Memory Context
        if memory_context:
            gathered_evidence.append(f"Historical Memory Context:\n{memory_context}")

        if gathered_evidence:
            evidence_block, _ = prune_context_to_budget(gathered_evidence, goal, max_tokens=900)
        else:
            evidence_block = "Standard software development baseline."

        prompt_text = (
            f"Goal: {goal}\n"
            f"Strategy: {strategy.get('strategy', 'Standard execution')}\n"
            f"Directives: {strategy.get('domain_directives', 'Follow architecture standards')}\n\n"
            f"Evidence:\n{evidence_block}\n\n"
            f"Produce a structured Requirements Specification (1. Functional Requirements, 2. Architecture & Constraints, 3. Security Mandates, 4. Acceptance Criteria):"
        )

        try:
            chat_model = ModelFactory.get_chat_model(
                provider_name=self.provider,
                model_name=self.model,
                temperature=0.2,
                streaming=False,
                max_tokens=768,
            )
            resp = await chat_model.ainvoke([
                SystemMessage(content=RESEARCHER_SYSTEM_PROMPT),
                HumanMessage(content=prompt_text),
            ])
            spec_text = resp.content if hasattr(resp, "content") else str(resp)
        except Exception as e:
            logger.warning(f"Researcher LLM generation fallback: {e}")
            spec_text = (
                f"### Requirements Specification for: {goal}\n"
                f"1. Functional Scope: Implement all capabilities required to satisfy: {goal}\n"
                f"2. Technical Architecture: Modular micro-tasks, asynchronous I/O, MCP tool interfaces.\n"
                f"3. Security Mandates: Zero PII exposure, sanitized inputs, AST-validated execution.\n"
                f"4. Acceptance Criteria: All generated subtasks execute and pass verification."
            )

        return {
            "requirements_spec": spec_text,
            "evidence_sources": len(gathered_evidence),
            "evidence_summary": evidence_block[:400],
        }
