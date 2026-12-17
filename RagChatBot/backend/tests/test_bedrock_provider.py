"""Request construction for Bedrock.

The effort/thinking pair is the fragile part: models differ on whether they
accept it, and getting it wrong fails the call with HTTP 400 rather than
degrading, which takes the whole fallback chain down with it.
"""

import pytest

from app.llm.base_provider import LLMRequest
from app.llm.providers.bedrock_provider import BedrockProvider


@pytest.fixture
def provider():
    return BedrockProvider(aws_region="us-east-1", timeout_seconds=5, cost_config={})


def test_effort_sends_adaptive_thinking(provider):
    kwargs = provider._build_kwargs(LLMRequest(messages=[], model="m", effort="low"))
    assert kwargs["thinking"] == {"type": "adaptive"}
    assert kwargs["output_config"]["effort"] == "low"


def test_empty_effort_omits_thinking_entirely(provider):
    """Haiku 4.5 rejects the pair with 400. Omitting both is what lets it serve
    as a fallback for a model that does use thinking."""
    kwargs = provider._build_kwargs(LLMRequest(messages=[], model="m", effort=""))
    assert "thinking" not in kwargs
    assert "output_config" not in kwargs


def test_a_json_schema_survives_an_empty_effort(provider):
    """output_config carries both effort and format. Dropping effort must not
    drop the schema with it."""
    schema = {"type": "object", "properties": {"a": {"type": "string"}}}
    kwargs = provider._build_kwargs(
        LLMRequest(messages=[], model="m", effort="", json_schema=schema)
    )
    assert "thinking" not in kwargs
    assert kwargs["output_config"]["format"]["schema"] == schema
    assert "effort" not in kwargs["output_config"]


def test_no_temperature_is_ever_sent(provider):
    kwargs = provider._build_kwargs(LLMRequest(messages=[], model="m", effort="high"))
    assert "temperature" not in kwargs


def test_system_prompt_is_omitted_when_empty(provider):
    assert "system" not in provider._build_kwargs(LLMRequest(messages=[], model="m"))
    kwargs = provider._build_kwargs(LLMRequest(messages=[], model="m", system_prompt="hi"))
    assert kwargs["system"] == "hi"
