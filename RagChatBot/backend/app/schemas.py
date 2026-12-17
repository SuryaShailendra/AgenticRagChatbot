from typing import Annotated, Literal

from pydantic import BaseModel, Field


class ChatTurn(BaseModel):
    role: Literal["user", "assistant"]
    content: Annotated[str, Field(min_length=1, max_length=8000)]


class ChatRequest(BaseModel):
    message: Annotated[str, Field(min_length=1, max_length=4000)]
    history: list[ChatTurn] = Field(default_factory=list, max_length=20)
    # Restrict retrieval to one source ("confluence", "jira", "document").
    source: str | None = None


class CitationModel(BaseModel):
    marker: int
    chunk_id: str
    source: str
    source_id: str
    title: str
    url: str
    score: float


class JiraIssueModel(BaseModel):
    key: str
    status: str
    priority: str
    issue_type: str
    team: str
    service: str
    summary: str = ""
    assignee: str = ""
    updated_at: str = ""
    url: str = ""


class ChatResponse(BaseModel):
    answer: str
    citations: list[CitationModel] = Field(default_factory=list)
    # Which branch answered: "rag" (retrieval) or "jira" (live tool). A Jira
    # question that fell back to retrieval reports "rag", the branch that ran.
    route: Literal["rag", "jira"] = "rag"
    jira_issues: list[JiraIssueModel] = Field(default_factory=list)
    # True when this exact question was answered from the response cache, so no
    # model was called. usage and timings_ms are those of the original answer.
    cached: bool = False
    retrieved: int = 0
    rewritten_query: str | None = None
    grounded: bool = True
    usage: dict = Field(default_factory=dict)
    timings_ms: dict = Field(default_factory=dict)


class SearchRequest(BaseModel):
    """Retrieval without generation — useful for inspecting the index."""

    query: Annotated[str, Field(min_length=1, max_length=4000)]
    top_k: int = Field(default=10, ge=1, le=50)
    source: str | None = None


class SearchHitModel(BaseModel):
    chunk_id: str
    content: str
    score: float
    metadata: dict


class SearchResponse(BaseModel):
    hits: list[SearchHitModel]
    query: str


class IngestSimulationRequest(BaseModel):
    """Generate and ingest a synthetic corpus."""

    documents: int = Field(default=8500, ge=1, le=50000)
    seed: int = 1337
    # Wipe the index first so a re-run does not stack corpora.
    reset: bool = True


class IngestResponse(BaseModel):
    stats: dict
    index: dict
