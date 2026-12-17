"""Chat entry point: decide whether a question wants retrieval or the tracker.

                      classify (rules, no model call)
                        |                    |
                     "rag"                "jira"
                        |                    |
                 RAGPipeline.answer    JiraTool.call (Lambda)
                        |                    |
                 cited answer          summarise with Haiku
                                             |
                                       answer + issue list

Both branches return the same shape, so the frontend renders one thing. The
Jira branch summarises with the cheap model: the facts are already structured,
so the model is formatting, not reasoning, and Sonnet would be paying for
judgement that is not needed. A tool failure degrades to retrieval rather than
to an error, because a stale answer beats no answer.
"""

import logging
import time

from app.llm.router import LLMRouter
from app.rag.intent import classify
from app.rag.pipeline import RAGPipeline, RAGResult
from app.tools.jira_tool import JiraTool, JiraToolError

logger = logging.getLogger(__name__)

JIRA_PROMPT = """You summarise live results from an issue tracker.

The issues below are current tracker state, fetched just now — not documentation.
Report exactly what the records say: keys, statuses, priorities, owning teams.
Do not infer causes or resolutions; those live in the documentation, not here.

If the list is empty, say plainly that no issues match, and name the filters that
were applied so the user can widen them.

Be concise. Lead with the count, then the issues as a short list, each one
beginning with its key.

# Filters applied
{filters}

# Issues ({count}{truncated})
{issues}"""


class Agent:
    def __init__(self, router: LLMRouter, pipeline: RAGPipeline, jira: JiraTool):
        self.router = router
        self.pipeline = pipeline
        self.jira = jira

    async def answer(
        self,
        question: str,
        history: list[dict],
        access_roles: list[str] | None = None,
        source_filter: str | None = None,
    ) -> tuple[RAGResult, str, list[dict]]:
        """Return (result, route_taken, issues).

        route_taken is what actually ran, which is not always what was chosen —
        a Jira question falls back to "rag" when the tool is unreachable.
        """
        route, payload = classify(question)

        if route == "jira" and self.jira.enabled:
            try:
                return await self._answer_from_jira(question, payload)
            except JiraToolError as exc:
                # Degrade rather than fail: Jira pages are in the index too, so
                # retrieval can usually still say something useful.
                logger.warning("Jira tool failed, falling back to retrieval: %s", exc)
        elif route == "jira":
            logger.info("Question routed to Jira but the tool is not configured; using retrieval")

        result = await self.pipeline.answer(
            question=question,
            history=history,
            access_roles=access_roles,
            source_filter=source_filter,
        )
        return result, "rag", []

    async def _answer_from_jira(self, question: str, payload: dict) -> tuple[RAGResult, str, list[dict]]:
        started = time.perf_counter()
        tool_result = await self.jira.call(**payload)
        tool_ms = (time.perf_counter() - started) * 1000

        issues = tool_result.get("issues", [])
        filters = tool_result.get("filters") or {"issue_key": payload.get("issue_key", "—")}

        rendered = "\n".join(
            f"- {i['key']} | {i['status']} | {i['priority']} | {i['issue_type']}"
            f" | team {i['team']} | service {i['service']} | updated {i['updated_at'][:10]}"
            for i in issues
        ) or "(none)"

        generation_started = time.perf_counter()
        response = await self.router.generate(
            message=question,
            task_type="jira_summary",
            system_prompt=JIRA_PROMPT.format(
                filters=", ".join(f"{k}={v}" for k, v in filters.items()) or "none",
                count=len(issues),
                truncated=", more available" if tool_result.get("truncated") else "",
                issues=rendered,
            ),
        )
        generation_ms = (time.perf_counter() - generation_started) * 1000

        result = RAGResult(
            answer=response.content.strip(),
            citations=[],
            retrieved=len(issues),
            rewritten_query=None,
            # Grounded in tool output rather than in retrieved context. The
            # frontend uses this to decide whether to expect citations.
            grounded=True,
            usage={
                "input_tokens": response.input_tokens,
                "output_tokens": response.output_tokens,
                "cost_usd": response.cost_usd,
                "model": response.model,
            },
            timings_ms={
                "tool_ms": round(tool_ms, 1),
                "generation_ms": round(generation_ms, 1),
                "total_ms": round(tool_ms + generation_ms, 1),
            },
        )
        return result, "jira", issues
