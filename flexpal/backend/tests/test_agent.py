"""Agent routing: which branch runs, and what happens when the tool is down."""

from dataclasses import dataclass

import pytest

from app.agent import Agent
from app.rag.pipeline import RAGResult
from app.tools.jira_tool import JiraToolError


@dataclass
class FakeResponse:
    content: str = "summarised"
    model: str = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    input_tokens: int = 100
    output_tokens: int = 40
    cost_usd: float = 0.0003
    latency_ms: float = 120.0
    provider: str = "bedrock"


class FakeRouter:
    def __init__(self):
        self.task_types = []

    async def generate(self, message, task_type, system_prompt="", json_schema=None):
        self.task_types.append(task_type)
        self.last_system_prompt = system_prompt
        return FakeResponse()


class FakePipeline:
    def __init__(self):
        self.calls = 0

    async def answer(self, question, history, access_roles=None, source_filter=None):
        self.calls += 1
        return RAGResult(answer="from the index", retrieved=5)


class FakeJira:
    def __init__(self, enabled=True, issues=None, fail=False):
        self.enabled = enabled
        self.fail = fail
        self.calls = []
        self._issues = issues if issues is not None else [
            {
                "key": "PLAT-00005", "status": "Open", "priority": "P0", "issue_type": "Bug",
                "team": "Platform", "service": "checkout-api-000", "updated_at": "2026-08-01T00:00:00",
            }
        ]

    async def call(self, **payload):
        self.calls.append(payload)
        if self.fail:
            raise JiraToolError("Lambda unreachable")
        return {"ok": True, "issues": self._issues, "count": len(self._issues),
                "truncated": False, "filters": {"status": "Open"}}


@pytest.fixture
def parts():
    return FakeRouter(), FakePipeline(), FakeJira()


async def test_a_live_question_uses_the_tool_and_the_cheap_model(parts):
    router, pipeline, jira = parts
    result, route, issues = await Agent(router, pipeline, jira).answer(
        "which P0 issues are open right now", history=[]
    )

    assert route == "jira"
    assert pipeline.calls == 0, "retrieval should not have run"
    assert router.task_types == ["jira_summary"]
    assert issues[0]["key"] == "PLAT-00005"
    assert result.retrieved == 1
    assert result.citations == [], "tool results are not citations"


async def test_a_documentation_question_uses_retrieval(parts):
    router, pipeline, jira = parts
    result, route, issues = await Agent(router, pipeline, jira).answer(
        "what is our incident response process", history=[]
    )

    assert route == "rag"
    assert pipeline.calls == 1
    assert jira.calls == []
    assert issues == []
    assert result.answer == "from the index"


async def test_a_tool_failure_degrades_to_retrieval():
    """A stale answer beats an error: Jira pages are in the index too."""
    router, pipeline = FakeRouter(), FakePipeline()
    jira = FakeJira(fail=True)

    result, route, issues = await Agent(router, pipeline, jira).answer(
        "which P0 issues are open right now", history=[]
    )

    assert jira.calls, "the tool should have been attempted"
    assert route == "rag", "the route reported is the branch that actually ran"
    assert pipeline.calls == 1
    assert result.answer == "from the index"
    assert issues == []


async def test_an_unconfigured_tool_skips_straight_to_retrieval():
    router, pipeline = FakeRouter(), FakePipeline()
    jira = FakeJira(enabled=False)

    _, route, _ = await Agent(router, pipeline, jira).answer("is PLAT-00123 still open", history=[])

    assert route == "rag"
    assert jira.calls == [], "a disabled tool must not be invoked"
    assert pipeline.calls == 1


async def test_an_empty_result_still_reports_the_filters(parts):
    """The model is told what was filtered on so it can tell the user how to
    widen the search, rather than just saying nothing was found."""
    router, pipeline, _ = parts
    jira = FakeJira(issues=[])

    result, route, issues = await Agent(router, pipeline, jira).answer(
        "which P0 issues are open right now", history=[]
    )

    assert route == "jira"
    assert issues == []
    assert result.retrieved == 0
    assert "status=Open" in router.last_system_prompt
    assert "(none)" in router.last_system_prompt
