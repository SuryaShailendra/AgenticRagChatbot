"""Tools the agent can call instead of retrieving."""

from functools import lru_cache

from app.config import Settings
from app.tools.jira_tool import JiraTool, JiraToolError

__all__ = ["JiraTool", "JiraToolError", "get_jira_tool"]


# Cached on the primitive fields rather than on Settings, which pydantic does
# not make hashable — the same shape as get_router and get_vector_store.
@lru_cache(maxsize=1)
def _build_jira_tool(function_name: str, aws_region: str, timeout_seconds: float) -> JiraTool:
    return JiraTool(
        function_name=function_name,
        aws_region=aws_region,
        timeout_seconds=timeout_seconds,
    )


def get_jira_tool(settings: Settings) -> JiraTool:
    """One client per process. Disabled, not absent, when the Lambda is unset."""
    return _build_jira_tool(
        settings.jira_lambda_name,
        settings.aws_region,
        settings.jira_lambda_timeout_seconds,
    )
