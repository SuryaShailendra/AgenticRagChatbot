"""Live Jira lookups, executed in Lambda.

The RAG index holds a snapshot of Jira pages; this reaches the tracker itself.
Kept behind Lambda rather than called inline so the credential and the
tracker's rate limit live in one place, and so a slow tracker cannot occupy a
Fargate worker for the length of its timeout.
"""

import asyncio
import json
import logging

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)


class JiraToolError(RuntimeError):
    """The Lambda could not be invoked, or reported a failure."""


class JiraTool:
    def __init__(self, function_name: str, aws_region: str, timeout_seconds: float = 10.0):
        self.function_name = function_name
        self.enabled = bool(function_name)
        self._client = None
        self._aws_region = aws_region
        # One retry: a cold start that misses the deadline is worth retrying,
        # a bad request is not, and botocore cannot tell them apart.
        self._config = Config(
            region_name=aws_region,
            read_timeout=timeout_seconds,
            connect_timeout=min(5.0, timeout_seconds),
            retries={"max_attempts": 2, "mode": "standard"},
        )

    def _lambda(self):
        if self._client is None:
            self._client = boto3.client("lambda", config=self._config)
        return self._client

    def _invoke_sync(self, payload: dict) -> dict:
        response = self._lambda().invoke(
            FunctionName=self.function_name,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode(),
        )
        # A handler that raised returns 200 with FunctionError set, so the
        # status code alone does not tell you the call succeeded.
        if response.get("FunctionError"):
            raise JiraToolError(f"Jira tool raised: {response['Payload'].read().decode()[:300]}")
        return json.loads(response["Payload"].read())

    async def call(self, **payload) -> dict:
        if not self.enabled:
            raise JiraToolError("Jira tool is not configured (JIRA_LAMBDA_NAME is unset)")

        try:
            result = await asyncio.to_thread(self._invoke_sync, payload)
        except (BotoCoreError, ClientError) as exc:
            raise JiraToolError(f"Could not invoke the Jira tool: {exc}") from exc

        if not result.get("ok"):
            raise JiraToolError(result.get("error", "The Jira tool reported an unspecified failure"))
        return result

    async def health_check(self) -> bool:
        if not self.enabled:
            return False
        try:
            await self.call(operation="search_issues", limit=1)
            return True
        except Exception:
            return False
