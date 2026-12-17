# FlexPal

Agentic RAG over enterprise documentation. Claude on Amazon Bedrock answers
questions from a retrieved, citation-backed corpus; a simulated 8,500-document
corpus stands in for the Confluence and Jira connectors so the pipeline can be
run and measured without tenant credentials.

## Documentation

* [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — deployed topology, model and
  intent routing, cost, the deploy/pause runbook and known limitations.
* [docs/architecture.drawio](docs/architecture.drawio) — three pages: the AWS
  topology, the request path, and the daily ingestion job. Opens at
  app.diagrams.net.

## Architecture

```
                        ┌──────────────────────────────┐
  Internet ─────────────▶ API Gateway (HTTP API)        │  throttle · CORS · access logs
                        └──────────────┬───────────────┘
                                       │ VPC link
                        ┌──────────────▼───────────────┐
                        │ internal ALB                  │  health checks · draining
                        └──────────────┬───────────────┘
                                       │
                        ┌──────────────▼───────────────┐
                        │ ECS Fargate (private subnets) │
                        │                               │
                        │   Guardrails.check_input      │
                        │            │                  │
                        │   RAGPipeline.answer           │
                        │     rewrite ──▶ LLMRouter      │
                        │     retrieve ─▶ VectorStore    │
                        │     rerank   (RRF + lexical)   │
                        │     generate ─▶ LLMRouter      │
                        │     cite     (resolve markers) │
                        │            │                  │
                        │   Guardrails.check_output     │
                        └───────┬───────────────┬───────┘
                                │ NAT           │
                     ┌──────────▼────┐  ┌───────▼──────────┐
                     │ Bedrock        │  │ OpenSearch       │
                     │ Claude + Titan │  │ Serverless (opt) │
                     └────────────────┘  └──────────────────┘
```

### Request path

1. **Guardrails** reject prompt injection and oversized input before any spend.
2. **Rewrite** resolves a follow-up into a standalone query — skipped on the
   first turn, where there is nothing to resolve.
3. **Retrieve** embeds the query and runs k-NN, filtered by the caller's RBAC
   roles so a user cannot retrieve a chunk their role cannot see.
4. **Rerank** fuses the vector ranking with a lexical ranking (Reciprocal Rank
   Fusion). The lexical side is weighted toward identifier-shaped tokens, which
   is what rescues exact service names and issue keys that embeddings blur.
5. **Generate** answers from numbered context only, with citation markers.
6. **Cite** resolves `[n]` markers back to real chunks and drops any that point
   nowhere, so every citation in a response is real.
7. **Guardrails** mask PII in the model's text on the way out.

## Layout

```
backend/app/
  llm/                  provider interface, router, cost tracker, guardrails
    model_config.yaml   routing table, fallback chain, prices
  embeddings/           Titan embeddings; deterministic offline backend
  ingestion/            chunker, corpus simulator, pipeline orchestrator
  vectorstore/          interface + local NumPy and OpenSearch backends
  rag/pipeline.py       rewrite → retrieve → rerank → generate → cite
  cli.py                ingest / eval / ask / stats
frontend/               React chat UI with citations
infra/terraform/        VPC, ECR, ALB, ECS, API Gateway, OpenSearch (gated)
```

## Requirements

- Python 3.10+ (3.12 in the image)
- AWS account with Bedrock **model access** granted for a Claude model and
  `amazon.titan-embed-text-v2:0`
- Docker and Terraform 1.6+ for the deployment path

## 1. Configure

```bash
aws sts get-caller-identity          # confirm credentials resolve
cp backend/.env.example backend/.env
```

Grant model access in the Bedrock console, then check what this account can
actually invoke:

```bash
aws bedrock list-inference-profiles \
  --query 'inferenceProfileSummaries[?contains(inferenceProfileId, `anthropic`)].inferenceProfileId' \
  --output text | tr '\t' '\n' | sort
```

Models are chosen in `backend/app/llm/model_config.yaml`, not in `.env`:

| Task | Model | Why |
|---|---|---|
| `rag_answer` | Claude Sonnet 4.6 | the user reads this output |
| `query_rewrite` | Claude Haiku 4.5 | short in, short out, never shown |

A model that cannot be reached is not fatal — the router logs it and moves to
the next entry in the fallback chain.

## 2. Ingest the simulated corpus

```bash
cd backend
pip install -r requirements.txt
python -m app.cli ingest --documents 8500
```

The simulator generates Confluence pages, Jira issues and policy documents in a
50/35/15 mix, each with the source, title, URL, timestamps and RBAC roles a real
connector would attach. Facts are unique per document, so a generated question
has exactly one correct source — that is what makes the run a test of retrieval
and not just of throughput.

Free, offline alternative (no Bedrock calls, no semantics — plumbing only):

```bash
EMBEDDING_BACKEND=hash python -m app.cli ingest --documents 8500
```

## 3. Query

```bash
python -m app.cli ask "what availability target does checkout-api-003 have?"
python -m app.cli eval --questions 50      # retrieval hit@1 / hit@5
python -m app.cli stats
```

Or run the stack:

```bash
docker compose up --build       # UI on http://localhost:8080
```

## API

| Route | Purpose |
|---|---|
| `GET /api/health` | liveness, provider status, index stats. No model call. |
| `GET /api/models` | routing table and fallback chain |
| `GET /api/usage` | token, cost and latency totals per model |
| `POST /api/chat` | full RAG answer with citations |
| `POST /api/search` | retrieval only — one embedding call, no generation |
| `POST /api/ingest/simulate` | generate and ingest a corpus |
| `GET /api/index/stats` | chunk counts by source |

## 4. Deploy

```bash
cd infra/terraform
cp terraform.tfvars.example terraform.tfvars
terraform init
terraform plan          # review before applying — resources below bill hourly
terraform apply
terraform output deploy_commands    # build, push, force a new deployment
```

### Costs to know before `apply`

| Resource | Note |
|---|---|
| NAT gateway | ~$32/mo each plus data. `single_nat_gateway = true` uses one; set false for production HA. |
| **OpenSearch Serverless** | **~$700/mo minimum** — 2 OCUs indexing + 2 search, billed whether queried or not. Gated behind `enable_opensearch`, default **false**. |
| ALB | ~$16/mo plus LCUs |
| Fargate | per task-hour; 2 tasks of 1 vCPU / 2 GB by default |
| Bedrock | per token; `GET /api/usage` reports what the app has spent |

With `enable_opensearch = false` the service runs the local vector backend. That
is correct for the simulation but **container-local**: the index does not
survive task replacement and is not shared between tasks. Enable OpenSearch for
anything real.

### Security posture

- Tasks run in private subnets with no public IP; the ALB is internal; the only
  public entry point is the API Gateway.
- The task role grants `bedrock:InvokeModel` on **named model ARNs only**, not
  `*` — both the inference-profile ARN and the underlying foundation-model ARNs,
  which a cross-region profile call needs.
- `cloudwatch:PutMetricData` is scoped to the `FlexPal/LLM` namespace.
- Deployments use the ECS circuit breaker with automatic rollback.

## Design notes

- **No `temperature` anywhere.** Current Claude models ignore it or reject a
  non-default value outright. Thinking depth is `effort`, set per task in the
  routing table.
- **Classification is rule-based.** The caller already knows the task type, so
  spending a model call to re-derive it would add cost and latency for nothing.
- **Retrieval is exact in the local backend.** Cosine over a NumPy matrix is
  O(n) per query — a few milliseconds at simulation scale, and it needs no
  cluster. OpenSearch's HNSW index is approximate but scales past this.
- **Prices in `model_config.yaml` are Anthropic list prices.** Bedrock is
  partner-priced and bills separately; verify against
  [Bedrock pricing](https://aws.amazon.com/bedrock/pricing/) before trusting the
  cost figures the app reports.

## Tests

```bash
cd backend && python -m pytest
```

The suite runs fully offline and free: deterministic embeddings, in-process
index, no Bedrock calls. Run it from `backend/` — `pytest.ini` sets
`testpaths = tests` relative to that directory.

## Evaluation

Quality is measured against the real corpus, not the simulator:

```bash
# See the gold set without spending anything
cd backend && python -m app.cli ragas --dry-run --questions 20

# A real run, in the cloud, against the deployed index
cd infra/terraform && terraform output -raw eval_run_command
```

Reference answers are read out of the claim documents' structured fields, so
"correct" is a fact rather than another model's opinion. Reports go to the eval
results bucket and aggregates to the CloudWatch namespace `FlexPal/Eval`.
A run costs roughly $1-3 in judge tokens per 100 questions.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) section 6c for what the metrics
mean and why faithfulness alone is misleading here.
