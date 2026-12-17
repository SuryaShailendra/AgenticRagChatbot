from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings.

    AWS credentials are never read from here: the Bedrock clients resolve them
    through the normal boto3 chain (env vars, shared config, SSO, task role).
    Model routing lives in app/llm/model_config.yaml.
    """

    app_name: str = "flexpal"
    app_env: str = "dev"

    # --- AWS / Bedrock ---
    aws_region: str = "us-east-1"
    bedrock_model_id: str = ""
    bedrock_timeout_seconds: float = Field(default=60, gt=0, le=600)
    cloudwatch_metrics: bool = False

    # --- Embeddings ---
    # bedrock = Amazon Titan (billed); hash = deterministic offline, no semantics.
    embedding_backend: str = "bedrock"
    embedding_model_id: str = "amazon.titan-embed-text-v2:0"
    embedding_dim: int = 1024
    embedding_concurrency: int = Field(default=16, ge=1, le=64)

    # --- Vector store ---
    # local = in-process NumPy index; opensearch = managed/Serverless cluster.
    vector_backend: str = "local"
    local_index_path: str = "data/index/flexpal"
    opensearch_host: str = ""
    opensearch_port: int = 443
    opensearch_index: str = "flexpal-docs"

    # --- RAG ---
    chunk_size: int = Field(default=512, ge=128, le=4096)
    chunk_overlap: int = Field(default=50, ge=0, le=512)
    top_k_retrieval: int = Field(default=10, ge=1, le=100)
    top_k_rerank: int = Field(default=5, ge=1, le=50)
    max_context_chars: int = Field(default=8000, ge=1000, le=100000)
    ingestion_batch_size: int = Field(default=256, ge=1, le=4096)

    # --- Document source ---
    # S3 prefix holding the real corpus. The first path segment of each key is
    # the source system ("confluence/", "claims/", "policies/"), which is what
    # source_filter on /api/chat and /api/search matches against.
    documents_bucket: str = ""
    documents_prefix: str = ""
    # Largest single object the sync will read, guarding the task's memory.
    documents_max_bytes: int = Field(default=5 * 1024 * 1024, ge=1024)
    # Remove indexed documents that have disappeared from S3. Off would leave
    # deleted documents retrievable and citable forever.
    documents_delete_removed: bool = True

    # --- Response cache ---
    # none = disabled (every query pays for an embedding and a generation);
    # redis = ElastiCache, exact-match only. A cache failure is always a miss,
    # so an unreachable Redis degrades latency and cost, never correctness.
    cache_backend: str = "none"
    redis_host: str = ""
    redis_port: int = 6379
    redis_tls: bool = False
    redis_timeout_seconds: float = Field(default=2, gt=0, le=30)
    cache_ttl_seconds: int = Field(default=3600, ge=60, le=604800)

    # --- Evaluation ---
    eval_results_bucket: str = ""
    # Haiku judges: the work is classification against supplied text, repeated
    # 6-12 times per question, not open-ended reasoning.
    eval_judge_model_id: str = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
    eval_questions: int = 100
    eval_seed: int = 1337
    eval_concurrency: int = 4
    eval_metric_namespace: str = "FlexPal/Eval"

    # --- Tools ---
    # Lambda holding the live Jira lookup. Empty disables the tool and every
    # Jira-routed question falls back to retrieval.
    jira_lambda_name: str = ""
    jira_lambda_timeout_seconds: float = Field(default=10, gt=0, le=60)

    # --- API ---
    frontend_origins: str = "http://localhost:8080"
    # Roles used when a request carries no authenticated identity. Real
    # deployments take these from the Cognito token, not from config.
    default_access_roles: str = "engineering,support,finance,leadership,default"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    @property
    def cors_origins(self) -> list[str]:
        return [origin.strip() for origin in self.frontend_origins.split(",") if origin.strip()]

    @property
    def access_roles(self) -> list[str]:
        return [role.strip() for role in self.default_access_roles.split(",") if role.strip()]


@lru_cache
def get_settings() -> Settings:
    return Settings()
