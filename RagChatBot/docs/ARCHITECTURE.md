# FlexPal — Architecture and Operations

Agentic RAG over enterprise documentation, deployed on AWS. Claude on Amazon
Bedrock answers questions from a citation-backed corpus; questions about current
issue-tracker state are routed to a Lambda instead of to retrieval.

Diagram: [`architecture.drawio`](architecture.drawio) — page 1 is the AWS
topology, page 2 is the request path, page 3 is the daily ingestion job. Open it at
[app.diagrams.net](https://app.diagrams.net) or with the VS Code Draw.io
extension.

| | |
|---|---|
| **Public URL** | https://d1id6to6bicq34.cloudfront.net |
| **Account / region** | 306649848935 / us-east-1 |
| **Terraform** | [`infra/terraform`](../infra/terraform) |
| **Corpus** | 2,000 documents in S3 → 45,454 chunks in OpenSearch |
| **Vector store** | OpenSearch Serverless, 0.5+0.5 OCU, standby disabled |
| **Rebuilt** | 2026-12-17 |

---

## 1. Request path

A browser loads the React bundle from CloudFront, then calls `/api/*` on the
**same CloudFront domain**. That is the one structural decision worth stating up
front: the distribution has two origins, S3 for static assets and the API
Gateway for `/api/*`. Because the API shares the frontend's origin, the browser
never issues a preflight, there is no CORS configuration to keep in step with a
changing frontend URL, and no API base URL is compiled into the bundle
(`VITE_API_BASE_URL` is empty).

```
Browser
  └─ HTTPS ─▶ CloudFront
                ├─ default behaviour ──▶ S3 (private, OAC)        static bundle
                └─ /api/*  (no cache) ─▶ API Gateway (HTTP API)
                                           └─ VPC link ─▶ internal ALB
                                                            └─▶ ECS Fargate
                                                                  ├─▶ ElastiCache Redis
                                                                  ├─▶ OpenSearch Serverless
                                                                  ├─▶ Bedrock
                                                                  ├─▶ Lambda (Jira)
                                                                  └─▶ CloudWatch
```

The ALB is **internal** and has no public DNS. Nothing reaches the tasks except
through API Gateway's VPC link, and the tasks have no public IP
(`assign_public_ip = false`); egress to Bedrock leaves through the NAT gateway.

---

## 2. Components

| Component | Resource | Notes |
|---|---|---|
| CDN | CloudFront `E2SOBLBGNTWMOA` | Two origins; `PriceClass_100`; OAC to S3 |
| Static assets | S3 `flexpal-dev-frontend-306649848935` | Private, versioned, AES256 |
| API edge | API Gateway HTTP API | `ANY /{proxy+}`, throttled 50 rps / 100 burst |
| Load balancer | Internal ALB | Health check `/api/health`, target type `ip` |
| Compute | ECS Fargate `flexpal-dev` | 512 CPU / 1024 MiB, desired 1, max 4 |
| Images | ECR `flexpal-dev` | Pulled through NAT |
| Tool | Lambda `flexpal-dev-jira-tool` | Python 3.12, arm64, 512 MB, outside the VPC |
| Models | Bedrock | Sonnet 4.6, Haiku 4.5, Titan Embed v2 |
| Vectors | OpenSearch Serverless `flexpal-dev` | VECTORSEARCH, faiss HNSW, cosine, 1024-dim, 45,454 chunks |
| Documents | S3 `flexpal-dev-documents-306649848935` | 2,000 files, versioned, read by the task role |
| Cache | ElastiCache Redis `cache.t4g.micro` | Exact-match answers, 1 h TTL, private subnet |
| Scheduler | EventBridge Scheduler + SQS DLQ | `cron(0 3 * * ? *)` → `ecs:RunTask` |
| Observability | CloudWatch | `/ecs/flexpal-dev`, namespace `FlexPal/LLM` |

### Network

A `/16` VPC across two availability zones, each with a `/20` public and a `/20`
private subnet. The ALB requires two AZs, which is why `az_count` has a
validation block rejecting anything below 2. One NAT gateway serves both private
subnets (`single_nat_gateway = true`): it halves the cost and is a single point
of failure for egress, which is the right trade in dev and the wrong one in
production.

There are **no VPC endpoints**. Every ECR image pull and every Bedrock call
leaves through the NAT at $0.045/GB. Negligible in dev; at steady traffic, S3
and ECR gateway endpoints are free and would remove most of it.

---

## 3. Model routing

Routing lives in [`model_config.yaml`](../backend/app/llm/model_config.yaml), not
in code, so changing which model serves a task is a config edit.

| Task | Model | Why |
|---|---|---|
| `rag_answer` | `claude-sonnet-4-6` | The user reads this output; it gets the strongest model |
| `query_rewrite` | `claude-haiku-4-5` | Short in, short out, never shown to the user |
| `jira_summary` | `claude-haiku-4-5` | Facts arrive already correct — formatting, not reasoning |
| Embeddings | `titan-embed-text-v2` | 1024 dimensions |

`LLMRouter` tries the task's model, then a de-duplicated fallback chain, and
raises `LLMRouterError` carrying the **primary** error so the caller maps the
right HTTP status rather than reporting whatever the last fallback said.
`BEDROCK_MODEL_ID` overrides the table without touching the chain.

### The `effort` trap

`BedrockProvider._build_kwargs` sends `thinking: {type: adaptive}` and
`output_config.effort` **only when `effort` is non-empty**. Haiku 4.5 rejects
that pair with HTTP 400 (*"adaptive thinking is not supported on this model"*),
so every Haiku entry in the routing table sets `effort: ""`.

This mattered more than it looks. With a non-empty effort on Haiku the entire
fallback chain was dead and every query rewrite failed silently — masked because
`RAGPipeline.rewrite` swallows its own errors by design and the primary answer
model is Sonnet. Pinned by `tests/test_bedrock_provider.py`.

The IAM policy scopes Bedrock to the exact model IDs in use, and lists both the
inference-profile ARNs and the underlying foundation-model ARNs — a cross-region
profile call is denied without the latter.

---

## 4. Intent routing

`POST /api/chat` does not go straight to retrieval. `Agent.answer` classifies
first, using rules rather than a model call: there are two task types and the
caller already implies which one, so a Haiku classification round-trip would
roughly double the latency and cost of every message to learn something a regex
already knows.

**Retrieval is the default.** A question only leaves it on positive evidence of
wanting live state:

| Question | Route | Reason |
|---|---|---|
| `is PLAT-00123 still open` | `jira` | Issue key, no narrative marker |
| `what caused the outage in PLAT-00123` | `rag` | Narrative — the index holds the story |
| `which P0s are open right now` | `jira` | Tracker noun + live marker + priority |
| `where do i file a ticket` | `rag` | Tracker noun alone is not enough |
| `what is the retention policy` | `rag` | Documentation |

The distinction is what each store can answer. Retrieval answers *what happened
in PLAT-00123* from an indexed snapshot, which goes stale the moment the issue is
edited. The tool answers *which P0s are open now* — retrieval structurally
cannot, because the index has no notion of *now* and no way to aggregate across
issues.

Two guards keep this conservative: a tracker noun needs a state or live word
beside it (`ticket` appears throughout documentation), and status matching is
longest-first so `In Review` is not read as `Open` inside `Reopened`.

**A tool failure degrades to retrieval**, and the `route` field reports the
branch that *actually ran* — a Jira question that fell back reports `rag`. Jira
pages are in the index too, so a stale answer beats an error.

---

## 5. The Jira tool

[`lambda/jira_tool/handler.py`](../lambda/jira_tool/handler.py) simulates the
tracker: same request and response shape as the real connector, no tenant
credentials. Operations are `search_issues` (filter by project, status,
priority, team, service) and `get_issue`.

Each issue is seeded **individually** (`Random(f"flexpal-jira-{index}")`) rather
than from one stream, so `get_issue` returns the identical record a user just
saw in `search_issues`. A global stream would make a record depend on how many
were generated before it, and the same key would describe two different issues
depending on how it was reached.

It runs **outside the VPC** deliberately: the simulated tracker needs no VPC
resources, and an ENI would add cold-start latency and consume subnet IPs for
nothing. A real connector reaching a private endpoint needs `vpc_config` and a
NAT route — the handler is the only thing that changes.

Swapping in real Jira means: replace the handler body with an
`api.atlassian.com` call, put the token in Secrets Manager, grant
`secretsmanager:GetSecretValue`, and keep the response shape. Nothing in the
backend changes.

---

## 6. RAG pipeline

1. **Guardrails** — reject prompt injection and oversized input before any spend
2. **Rewrite** — resolve a follow-up into a standalone query; skipped on turn 1
3. **Retrieve** — embed, k-NN at `top_k_retrieval = 10`, filtered by RBAC roles
4. **Rerank** — Reciprocal Rank Fusion of vector and lexical rankings, down to 5
5. **Generate** — answer from numbered context only, with citation markers
6. **Cite** — resolve `[n]` back to chunks, dropping any that point nowhere
7. **Guardrails** — mask PII on the way out

The lexical side of the rerank is weighted toward identifier-shaped tokens
(anything carrying a digit, hyphen, underscore or dot). That is what rescues
exact service names and issue keys, which embeddings blur.

Step 6 is why a citation in a response is always real: unresolvable markers are
dropped rather than shown.

---

## 6a. Response cache

Redis sits between the input guardrail and intent classification — after the
check that rejects injection, before anything billable. A hit returns the stored
`ChatResponse` with `cached: true` and makes no model call at all.

The key is a SHA-256 of the normalised question, the last six history turns, the
source filter, the sorted access roles, **the model id, and a hash of
`ANSWER_PROMPT`**. The last two matter more than they look: without them,
changing a prompt or routing to a different model keeps serving answers from the
old one until the TTL expires — a bug that presents as the model ignoring your
prompt change.

Two deliberate exclusions:

- **Jira answers are never cached.** `route == "jira"` means the question asked
  for current state; caching "which P0s are open right now" reintroduces exactly
  the staleness the live tool exists to remove.
- **Ungrounded answers are never cached.** Storing "the context does not contain
  the answer" would pin a retrieval gap in place for an hour after it is fixed.

Every cache failure — unreachable host, timeout, deserialisation error — is
logged and treated as a miss. The cache can never turn a working answer into an
error, which is what makes `CACHE_BACKEND` safe to leave unset.

---

## 6b. Daily ingestion

`EventBridge Scheduler → ecs:RunTask` at 03:00 UTC runs the same image with a
command override of `python -m app.cli sync`. Compute is free when it is not
running, and it fixes the API Gateway timeout problem by moving ingestion off
the request path entirely.

**There is no watermark.** Each indexed chunk stores the S3 ETag of the document
it came from, so the job compares the index against reality rather than against a
remembered timestamp. That costs one `ListObjectsV2` pass, which is cheap beside
embedding, and it buys the one thing a watermark cannot give you: **deletions are
visible**. A document removed at the source is removed from the index, instead of
staying retrievable and citable forever.

Four cases per document: new → ingest; ETag changed → delete the old chunks, then
ingest; unchanged → skip without fetching; absent from S3 but present in the
index → delete.

Operational details that were each a bug first:

- **`--prefix` does not narrow deletion.** Listing a prefix while reconciling the
  whole index would delete everything outside that prefix. The CLI now forces
  `delete_removed = False` whenever a prefix narrows the listing, and says so.
- **Never use `--reset` on a live index.** It wipes before it writes, so for the
  several minutes of a re-embed every query answers "the context does not contain
  the answer."
- **Exit 0 requires having written something.** A run that embedded 2,000
  documents and indexed none exited successfully once; `chunks_failed` is now
  tracked and a silent no-op exits 1.

Last full run, 2026-12-17: 2,000 scanned, 1,996 added, 4 unchanged, 1 deleted,
45,443 chunks indexed, 0 failed, 853 s.

---

## 6c. Evaluation

Two harnesses, and only one of them measures the deployment:

| | `app.cli eval` | `app.cli ragas` |
|---|---|---|
| Corpus | `CorpusSimulator`, synthetic | the real 2,000 S3 documents |
| Measures | retrieval only | retrieval **and** generation |
| Judge | none | Haiku 4.5 on Bedrock |
| Cost | free | ~$1–3 per 100 questions |
| Runs as | local command | one-off ECS task |

`app.cli eval` is kept for fast iteration on the ranking code, but its documents
are not the indexed ones, so its numbers say nothing about production. It also
has a cosmetic bug: the second line prints `hit@{args.questions and
pipeline.top_k_rerank}`, which renders the rerank width rather than a `k`.

### The gold set is facts, not opinions

The claims corpus states its values as `Label Value` lines, so reference answers
are **read out of the documents**, not generated:

```
Claim number C-1000
Claim status CLOSED
Current reserve EUR 0.00
```

That matters more than it looks. Asking an LLM to invent question/answer pairs
makes the eval circular — the judge and the thing being judged share the same
blind spots, and a retrieval failure can be excused by a wrong reference. Here a
wrong answer is wrong against the document.

Current gold set: **793 facts across 80 claims and 10 fields** (reserve, status,
disposition, paid-to-date, cause, policy, date of loss, line of business,
adjuster, insured), sampled with a fixed seed and **stratified by field** — an
unstratified sample mirrors field frequency, and the rarer fields are exactly
the ones most likely to break.

The Confluence half of the corpus is prose with no such structure, so it is
deliberately out of scope: generated pairs there would be a weaker and separate
exercise.

### Retrieval is scored twice, once without a model

Every gold item records the document its fact came from, so `hit@1` and `hit@k`
are computed by comparing source ids. Those numbers are exact and free. The
RAGAS metrics are neither — LLM-as-judge scores are noisy enough to be a
regression signal between runs rather than an absolute quality figure. **When a
judged metric and hit@k disagree, trust hit@k.**

Retrieval is reported at two levels. Document-level `hit@k` is strict: a fact
like "claim status" appears in the FNOL, the adjuster report *and* the
settlement letter, so retrieving the settlement letter when the gold document is
the FNOL counts as a miss even though the answer was present. `claim_hit@k` asks
only whether any document of the right claim came back. The pair separates two
defects that need different fixes: **found the claim, wrong document** against
**found the wrong claim entirely**.

Metrics collected: `faithfulness`, `answer_relevancy`, `context_recall`,
`llm_context_precision_with_reference`, each with a `__scored` count so a mean
is never read without knowing how many samples it covers. A metric that failed
on every sample reports `None`, not `0.0`: those mean different things, and
`0.0` reads as "the pipeline is broken".

**Faithfulness alone would hide the main defect.** A verified two-sample run
scored faithfulness 1.0 for both a correct answer and "the context does not
contain the answer" — the second is a faithful statement *about bad context*.
Context recall separated them, 1.0 against 0.0. That is the metric that
quantifies the identifier-retrieval failure in §9.

### Why an ECS task and not Lambda

Lambda was the obvious candidate and is the wrong fit:

- **Package size** rules out a zip deployment. `ragas` pulls langchain, datasets,
  pandas and pyarrow, well past the 250 MB unzipped limit, so it would need a
  container image anyway.
- **The 15-minute ceiling** is the real blocker. RAGAS makes 6–12 judge calls per
  question; 100 questions is 20–40 minutes. Fitting that into Lambda means a
  Step Functions Map fanning out per question plus an aggregator — three moving
  parts where a task is one.
- **The VPC.** The pipeline reaches OpenSearch through a VPC endpoint, so a
  Lambda importing it needs ENIs and NAT egress. The ECS task already runs there.

Compute is not the cost either way: judge tokens are, and they are identical.
Lambda would earn its place only for per-question parallelism in CI on every
prompt change.

### First measured run

20 questions, 82 s, $0.06 of pipeline spend, 0 errors:

| Metric | Value |
|---|---|
| `hit@1` | **0%** |
| `hit@k` | **0%** |
| `faithfulness` | 0.9167 |
| `answer_relevancy` | 0.3727 |
| `context_recall` | 0.2500 |
| `llm_context_precision_with_reference` | 0.2058 |
| grounded | 6/20 |

**Retrieval never once returned the right claim document.** Not ranked low —
absent. A question about C-1001 returned documents for C-1002, C-1034, C-1056
and C-1043; one claims question returned a *Confluence* page about model
rollback. The claim identifier carries almost no weight in the embedding.

That the ids were not simply mismatched was checked directly: gold
`C-1001:C-1001-adjuster-report` and retrieved `C-1002:C-1002-denial-letter` are
the same shape, so 0% is the retrieval, not the measurement.

**Faithfulness at 0.92 is the trap this harness exists to expose.** It is high
*because* the model behaves well: shown documents for the wrong claims it says
"the context does not contain any information about claim C-1001", which is a
perfectly faithful statement about that context. A faithfulness-only dashboard
would show a healthy system. `context_recall` at 0.25 and `answer_relevancy` at
0.37 are where the failure shows.

### Running it

```bash
# Inspect the gold set without asking or judging anything
python -m app.cli ragas --dry-run --questions 20

# A real run, as the deployed task
terraform output -raw eval_run_command     # prints the run-task invocation
```

The eval image is `:eval` in the same ECR repository — the serving image plus
the RAGAS toolchain, built `FROM` it so the pipeline under test is byte-for-byte
the deployed one. `requirements-eval.txt` is deliberately separate: those
packages have no business in an image that serves user traffic.

Reports land in `s3://flexpal-dev-eval-306649848935/runs/YYYY/MM/DD/`, in their
**own bucket** — written into a prefix of the documents bucket they would be
ingested by the nightly sync, and the eval's output would start answering users'
questions. Aggregates also go to the CloudWatch namespace `FlexPal/Eval`.

---

## 6d. Monitoring

Thinner than the rest of the system, and stated plainly because the gap is easy
to miss from the outside.

**Metrics existed but never arrived.** `CostTracker` publishes `TokenUsage`,
`CostUSD` and `Latency` to a CloudWatch namespace, and the task role permits
`PutMetricData` only on `FlexPal/LLM`. The tracker published to
`TravelAgent/LLM`. Every call was denied, and the failure was logged at
`logger.debug` while the app logs at INFO — so the metrics silently never
existed. Fixed: the namespace is now the `METRIC_NAMESPACE` constant, and the
first failure warns once instead of vanishing.

**One alarm in the whole stack.** The scheduler DLQ has a CloudWatch alarm.
Nothing alarms on API 5xx, p99 latency, ALB unhealthy hosts, Bedrock throttling,
cache error rate, or OpenSearch OCU creep — and there is no dashboard, so the
first signal of most failures is a user noticing.

---

## 7. Cost

Measured at the deployed configuration — 1 task at 512/1024, single NAT,
OpenSearch Serverless on with standby replicas disabled, Redis on:

| Line item | Per day | Pauses? |
|---|---|---|
| OpenSearch Serverless (0.5 index + 0.5 search OCU) | $5.76 | no — delete only |
| NAT Gateway | $1.08 | no |
| ALB (hourly + ~1 LCU) | $0.73 | no |
| ECS Fargate (1 × 512 CPU / 1024 MiB) | $0.59 | scale to zero |
| ElastiCache `cache.t4g.micro` | $0.38 | no — delete only |
| Public IPv4 on the NAT EIP | $0.12 | no |
| CloudWatch logs + metrics | ~$0.13 | shrinks with retention |
| CloudFront + S3 + API Gateway + Lambda + SQS | ~$0.02 | yes, per request |
| **Infrastructure** | **~$8.81** | |
| Bedrock, ~100 queries | ~$0.40 | yes, per token |
| **Total** | **~$9.20** | |

OpenSearch is 65% of the bill. It is the only line that is both large and
all-or-nothing: `standby_replicas = DISABLED` already halves the floor from the
2+2 OCU standard minimum ($23.04/day), and there is nothing below 0.5+0.5.

Measured per-call costs: a cited RAG answer is **$0.0026–0.0049** (Sonnet,
~830 input / 160 output tokens); a Jira summary is **$0.0022** (Haiku, 23 ms in
Lambda plus ~1.4 s generating); a cache hit is **$0**.

The daily sync costs nothing when the corpus has not changed — it lists 2,000
objects, compares ETags, embeds nothing and exits in about two minutes of
Fargate. A full re-embed of all 2,000 documents is ~$0.10 in Titan tokens and
853 s of task time.

Verify Bedrock pricing against the
[Bedrock pricing page](https://aws.amazon.com/bedrock/pricing/) — the figures in
`model_config.yaml` are Anthropic list prices, and Bedrock is partner-priced.

### Pausing

AWS has no pause. Metered resources cost nothing idle (CloudFront, API Gateway,
Lambda, Bedrock, S3, SQS); hourly ones bill regardless (OpenSearch, NAT, ALB,
Fargate, ElastiCache). Scaling ECS to zero saves $0.59 of $8.81 — it is not a
pause.

A real pause is `terraform destroy`. Both S3 buckets and the ECR repository now
carry `force_destroy` / `force_delete`, so a destroy no longer needs manual
clearing. What a destroy costs you:

- **The vector index is deleted with the collection.** The 2,000 source
  documents survive in S3, so resuming is `terraform apply`, an image push, a
  frontend upload, then `python -m app.cli sync` — about 35 minutes, 15 of it
  CloudFront and 14 the re-embed.
- **NAT Elastic IPs are released**, so the egress IP changes.

Two operational lessons from doing this, both the hard way:

```bash
terraform destroy -auto-approve | tee destroy.log   # WRONG
```

`$?` is the exit code of `tee`, not Terraform. A destroy that failed on two
resources reported success. Capture Terraform's own exit code.

**After an interrupted apply, query AWS, not state.** An apply killed mid-run
created an ElastiCache cluster and died before writing it to state.
`terraform state list` showed nothing; the cluster billed for two hours and
blocked the destroy of its own subnet group. `aws elasticache
describe-cache-clusters` is the source of truth, not the state file.

---

## 8. Deploying

```bash
cd infra/terraform && terraform apply

# backend
aws ecr get-login-password --region us-east-1 \
  | docker login --username AWS --password-stdin "$REPO"
docker build --platform linux/amd64 -t "${REPO}:latest" ./backend
docker push "${REPO}:latest"
aws ecs update-service --cluster flexpal-dev --service flexpal-dev \
  --force-new-deployment --region us-east-1

# frontend — no Node needed locally
docker run --rm -v "$PWD":/app -w /app -e VITE_API_BASE_URL="" \
  node:22-alpine sh -c "npm ci && npm run build"
aws s3 sync dist/assets "s3://$BUCKET/assets" --delete \
  --cache-control "public, max-age=31536000, immutable"
aws s3 cp dist/index.html "s3://$BUCKET/index.html" --cache-control "no-store"
aws cloudfront create-invalidation --distribution-id EE8TKDA8930PH --paths "/*"
```

Asset and shell caching differ on purpose. Vite emits content-hashed asset
names, so assets are immutable for a year; `index.html` is `no-store`, because a
cached shell keeps requesting the previous build's asset names after a redeploy.

Quote `"${REPO}:latest"` in zsh. Unquoted, `$REPO:latest` triggers the `:l`
history modifier and silently builds `flexpal-devatest:latest`.

**The task role's Lambda permission uses a predicted ARN**, not
`module.jira_tool.function_arn`: a `count` cannot depend on a value unknown
until apply. The function name is deterministic, so the two always agree.

---

## 9. Known limitations

**Exact identifiers do not retrieve.** This is the most important known defect,
and §6c now quantifies it: **hit@1 and hit@k are both 0%** over a 20-question
run. The data is indexed correctly; the failure is in ranking. All 80 FNOLs
share near-identical boilerplate, so their embeddings sit within 0.001 of each
other (0.9133 vs 0.9120), and the claim number is one token in an otherwise
identical document.

The existing RRF rerank cannot rescue this: it only reorders the 10 chunks k-NN
already returned, so it cannot retrieve what k-NN missed. Confluence content
questions work well; "what is the reserve on claim C-1000" does not, which is the
most natural question anyone would ask of a claims corpus.

The fix is **hybrid retrieval** — a BM25 query against OpenSearch alongside k-NN,
union the candidates, then feed the existing RRF. The `content` field is already
mapped as `text`, so this needs no reindex: a change to the retrieve step and one
image push.

**Ingestion cannot complete over HTTP.** API Gateway caps integration time at
~30 s, so `POST /api/ingest/simulate` returns `Service Unavailable` while the
work continues server-side. Use the scheduled sync task or `python -m app.cli
sync` instead; the HTTP ingest endpoints are development conveniences only.

**Citations are not clickable.** Document URLs are `s3://bucket/key`, which no
browser can open, so `App.jsx` deliberately renders them as plain text. Making
them open the file needs presigned URLs per citation or an
`/api/documents/{key}` proxy.

**No generation-quality evaluation and almost no alarming.** See §6c.

**No prompt versioning.** `ANSWER_PROMPT` and `REWRITE_PROMPT` are module-level
constants in `pipeline.py`. There is no version field, no registry, and
`prompt_version` appears in neither `ChatResponse` nor `CostTracker.track()`. A
prompt change needs a rebuild and a redeploy, cannot be rolled back as config,
and a regression cannot be attributed to a prompt revision after the fact. The
smallest fix is to move both into `model_config.yaml` with a `version` field.

**Access roles are not authenticated.** `default_access_roles` grants every role
to every caller. RBAC filtering works in the retrieval layer, but real
deployments must take roles from a Cognito token, not from config.

**CORS is wide open.** `allowed_cors_origins = ["*"]`. Same-origin delivery
through CloudFront means it can be narrowed to the distribution domain.

**Single NAT gateway** is a single point of egress failure. Set
`single_nat_gateway = false` for production.

**OpenSearch Serverless has no AZ redundancy.** `standby_replicas = DISABLED`
halves the cost floor and is why this runs at $5.76/day rather than $23.04. It is
a dev-only setting.

---

## 10. Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | Liveness, model/tool reachability, index stats. No billable call |
| GET | `/api/models` | Routing table and fallback chain |
| GET | `/api/usage` | Cost and latency per model |
| POST | `/api/chat` | Answer a question. Returns `route`, `citations`, `jira_issues` |
| POST | `/api/search` | Retrieval only — costs one embedding call |
| POST | `/api/ingest/simulate` | Generate and ingest a corpus (times out; see §9) |
| GET | `/api/index/stats` | Chunk counts by source |

```bash
curl -s https://d3t1egkaa350ca.cloudfront.net/api/health | jq
curl -s -X POST https://d3t1egkaa350ca.cloudfront.net/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message":"Which P0 issues are open right now?"}' | jq '.route, .jira_issues[].key'
```

---

## 11. Tests

145 tests, all passing, no AWS calls — `conftest.py` forces `EMBEDDING_BACKEND=hash`
and an in-process index. Run them from `backend/`: `pytest.ini` sets
`testpaths = tests` relative to that directory, so the repo root gives
collection errors.

| File | Covers |
|---|---|
| `test_intent.py` | Routing rules, including the conservative guards |
| `test_agent.py` | Branch selection, tool-failure degradation, empty results |
| `test_jira_lambda.py` | Filters, `get_issue`/`search_issues` agreement, bad keys |
| `test_bedrock_provider.py` | The `effort`/thinking pair and schema survival |
| `test_rag_pipeline.py` | Rerank, citation resolution, grounding |
| `test_response_cache.py` | Key composition, and that a failure is a miss |
| `test_s3_source.py`, `test_sync.py` | Connector parsing, the four sync cases |
| `test_gold_set.py` | Field extraction, heading traps, stratified sampling |
| `test_ragas_eval.py` | hit@k, the Bedrock finish-reason hook, aggregation |
| `test_vectorstore.py`, `test_chunker.py`, `test_api.py` | Index, chunking, routes |

```bash
cd backend && python -m pytest -q
```

---

## 12. Diagram notes

`architecture.drawio` uses the AWS 2019 shape library (`mxgraph.aws4.*`) with
AWS's own category colours: compute orange, networking purple, storage green,
machine learning teal. Solid connectors are the request path; dashed are
asynchronous or optional.

Three pages: the AWS topology, the request path, and the daily ingestion job.
Regenerate with the script in the scratchpad rather than editing the XML by hand.

If a shape renders as an empty box, the draw.io version predates that icon —
`bedrock`, `opensearch_service` and `elasticache_for_redis` are the recent ones. Updating draw.io fixes
it; the diagram's structure is unaffected.
