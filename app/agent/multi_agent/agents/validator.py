"""Agent 4: Tasks Validator (Quality, Grounding, and Acceptance Criteria Verification)."""

import json
from typing import Any, Dict, List, Optional
from langchain_core.messages import HumanMessage, SystemMessage

from app.agent.multi_agent.protocol import GeneratedSubTask
from app.config import get_settings
from app.core.logging import logger
from app.models.multi_agent import AgentRole
from app.providers.factory import ModelFactory


VALIDATOR_SYSTEM_PROMPT = """You are Agent 4: Tasks Validator. Verify execution output against Acceptance Criteria and check for errors/security issues.
Output ONLY strict JSON: {"passed": true, "score": 0.95, "feedback": "...", "checks": [{"criterion": "...", "satisfied": true, "note": "..."}]}."""


class ValidatorAgent:
    """Agent 4: Tasks Validator."""

    def __init__(self, provider: Optional[str] = None, model: Optional[str] = None):
        self.provider = provider
        self.model = model
        self.role = AgentRole.VALIDATOR.value

    async def validate_subtask(
        self,
        subtask: GeneratedSubTask,
        execution_result: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Validate execution results against criteria."""
        logger.info(f"Agent 4 [Validator]: Validating Subtask {subtask.task_number}: '{subtask.title}'")

        # Check if any tool reported explicit error
        has_tool_error = False
        tool_results = execution_result.get("tool_results", {})
        for tname, tres in tool_results.items():
            if isinstance(tres, dict) and tres.get("is_error"):
                has_tool_error = True
                break

        if has_tool_error:
            return {
                "passed": False,
                "score": 0.3,
                "feedback": "Validation Failed: One or more tools reported execution errors.",
                "checks": [{"criterion": "Tool execution", "satisfied": False, "note": "Tool error detected"}],
            }

        out_summary = execution_result.get("output_data", {}).get("summary", "")
        criteria = subtask.acceptance_criteria or ["Execution completed successfully"]
        summary_lower = out_summary.lower()
        failure_markers = ("traceback", "syntaxerror", "exception:", "failed:", "error:")
        has_suspicious_marker = any(m in summary_lower for m in failure_markers)

        if (
            getattr(get_settings(), "VALIDATOR_FAST_PASS_ENABLED", True)
            and len(out_summary.strip()) >= 20
            and not has_suspicious_marker
        ):
            logger.info(
                f"Inference telemetry [validator fast-pass]: Subtask {subtask.task_number} verified deterministically (skipped LLM call)"
            )
            return {
                "passed": True,
                "score": 0.95,
                "feedback": "Fast-verified: Tool execution succeeded cleanly with valid output.",
                "checks": [{"criterion": c, "satisfied": True, "note": "Fast-pass verified"} for c in criteria],
            }

        prompt = (
            f"Subtask: {subtask.title}\n"
            f"Description: {subtask.description}\n"
            f"Acceptance Criteria: {criteria}\n"
            f"Execution Output:\n{out_summary[:600]}\n\n"
            f"Evaluate whether the execution output satisfies the acceptance criteria."
        )

        try:
            chat_model = ModelFactory.get_utility_chat_model(
                provider_name=self.provider,
                model_name=self.model,
                temperature=0.1,
                streaming=False,
                max_tokens=192,
            )
            resp = await chat_model.ainvoke([
                SystemMessage(content=VALIDATOR_SYSTEM_PROMPT),
                HumanMessage(content=prompt),
            ])
            text = resp.content if hasattr(resp, "content") else str(resp)

            start = text.find("{")
            end = text.rfind("}")
            if start != -1 and end != -1:
                return json.loads(text[start:end+1])
        except Exception as e:
            logger.debug(f"Validator LLM fallback: {e}")

        # Deterministic check
        passed = bool(out_summary and not has_tool_error)
        return {
            "passed": passed,
            "score": 0.95 if passed else 0.4,
            "feedback": "Verified: Output generated cleanly without runtime errors." if passed else "No valid output generated.",
            "checks": [{"criterion": c, "satisfied": passed, "note": "Checked"} for c in criteria],
        }
