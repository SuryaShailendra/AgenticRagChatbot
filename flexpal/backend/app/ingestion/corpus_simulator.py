"""Synthetic enterprise corpus.

FlexPal's real connectors read Confluence and Jira. Those need tenant
credentials, so this generates a corpus with the same *shape* instead: Confluence
pages, Jira issues and uploaded documents, each carrying the source, title, URL,
timestamps and RBAC roles the connectors would attach.

The content is templated and deliberately factual, so retrieval can be checked:
every document states facts that only it contains (its service name, owner, SLO,
runbook steps), which makes a generated question answerable from exactly one
document. That is what makes the simulation a test of RAG and not just of
throughput.

Deterministic for a given seed, so a run is reproducible.
"""

import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta

SERVICES = [
    "checkout-api", "payments-ledger", "identity-gateway", "search-indexer",
    "notification-hub", "inventory-sync", "pricing-engine", "fraud-scorer",
    "shipping-orchestrator", "catalog-ingest", "session-store", "audit-trail",
    "recommendation-feed", "invoice-renderer", "tax-calculator", "webhook-relay",
    "media-transcoder", "loyalty-points", "returns-portal", "vendor-registry",
]
TEAMS = [
    "Platform", "Payments", "Identity", "Search", "Growth",
    "Fulfilment", "Risk", "Data", "Billing", "Infrastructure",
]
ENVIRONMENTS = ["production", "staging", "canary"]
ROLE_POOL = ["engineering", "support", "finance", "leadership", "default"]

CONFLUENCE_SPACES = ["ENG", "PRODUCT", "RUNBOOK", "ARCH", "ONBOARD"]
JIRA_PROJECTS = ["PLAT", "PAY", "IDN", "SRCH", "FUL"]


@dataclass
class SourceDocument:
    """A document as a connector would hand it over, before chunking."""

    source: str
    source_id: str
    title: str
    text: str
    url: str
    metadata: dict = field(default_factory=dict)

    def to_chunk_metadata(self) -> dict:
        return {
            "source": self.source,
            "source_id": self.source_id,
            "title": self.title,
            "url": self.url,
            **self.metadata,
        }


class CorpusSimulator:
    def __init__(self, seed: int = 1337):
        self.random = random.Random(seed)
        self.base_date = datetime(2026, 1, 1)

    def _roles(self) -> list[str]:
        count = self.random.randint(1, 3)
        return sorted(self.random.sample(ROLE_POOL, count))

    def _timestamp(self) -> str:
        return (self.base_date + timedelta(days=self.random.randint(0, 330))).isoformat()

    def _service_name(self, index: int) -> str:
        """Unique per document.

        A bare name from the pool would repeat once per cycle, so a question
        about "checkout-api" would have hundreds of equally-correct documents and
        the retrieval eval would be meaningless. The shard suffix makes the facts
        in each document unique to it.
        """
        return f"{SERVICES[index % len(SERVICES)]}-{index // len(SERVICES):03d}"

    def confluence_page(self, index: int) -> SourceDocument:
        service = self._service_name(index)
        team = TEAMS[index % len(TEAMS)]
        space = CONFLUENCE_SPACES[index % len(CONFLUENCE_SPACES)]
        slo = self.random.choice([99.5, 99.9, 99.95, 99.99])
        p99 = self.random.randint(120, 900)
        port = 8000 + (index % 900)
        page_id = f"{space}-{index:05d}"

        upstream = self._service_name(index + 1)
        downstream = self._service_name(index + 2)
        text = f"""# {service} service overview

The {service} service is owned by the {team} team. It runs on ECS Fargate in the
{self.random.choice(ENVIRONMENTS)} environment and listens on port {port}.

## Service level objective
{service} targets {slo}% availability measured over a rolling 28-day window. The
p99 latency budget is {p99} milliseconds. Breaching the budget for two
consecutive days pages the {team} on-call engineer.

## Dependencies
{service} depends on {upstream} for upstream reads
and publishes change events to {downstream}. It stores
state in an Aurora PostgreSQL cluster and caches hot keys in ElastiCache.

## Deployment
Deploys go out through a blue/green CodeDeploy pipeline. A deploy is rolled back
automatically when the canary error rate exceeds {self.random.randint(1, 5)}
percent over five minutes. The {team} team requires two approvals to deploy to
production outside the standard window.

## Escalation
Page the {team} on-call rotation first. If unacknowledged after
{self.random.randint(5, 20)} minutes the alert escalates to the {team}
engineering manager.
"""
        return SourceDocument(
            source="confluence",
            source_id=page_id,
            title=f"{service} service overview",
            text=text,
            url=f"https://example.atlassian.net/wiki/spaces/{space}/pages/{index}",
            metadata={
                "space": space,
                "team": team,
                "service": service,
                "updated_at": self._timestamp(),
                "access_roles": self._roles(),
            },
        )

    def jira_issue(self, index: int) -> SourceDocument:
        project = JIRA_PROJECTS[index % len(JIRA_PROJECTS)]
        service = self._service_name(index)
        team = TEAMS[(index + 3) % len(TEAMS)]
        issue_key = f"{project}-{index:05d}"
        status = self.random.choice(["Open", "In Progress", "In Review", "Done", "Blocked"])
        priority = self.random.choice(["P0", "P1", "P2", "P3"])
        issue_type = self.random.choice(["Bug", "Task", "Story", "Incident"])
        minutes = self.random.randint(10, 480)

        text = f"""{issue_key}: {issue_type} in {service}

Status: {status}
Priority: {priority}
Assignee team: {team}
Component: {service}

## Summary
A {issue_type.lower()} was raised against {service}. Requests to the
/{service.split('-')[0]} endpoint returned HTTP
{self.random.choice([400, 409, 422, 500, 502, 503])} for
{minutes} minutes before mitigation.

## Root cause
The {issue_type.lower()} was traced to
{self.random.choice([
    'a connection pool exhausted by a retry storm',
    'a schema migration applied out of order',
    'an expired credential in the task role',
    'a cache stampede after a cold deploy',
    'an unbounded page size in a downstream query',
])}.

## Resolution
{self.random.choice([
    'Rolled back to the previous task definition and raised the pool ceiling.',
    'Re-applied the migration in order and backfilled the affected rows.',
    'Rotated the credential and added an expiry alarm.',
    'Added a jittered retry budget and a request coalescer.',
    'Capped the page size and added a regression test.',
])}
Time to mitigate was {minutes} minutes. Follow-up work is tracked in
{project}-{index + 1:05d}.
"""
        return SourceDocument(
            source="jira",
            source_id=issue_key,
            title=f"{issue_key}: {issue_type} in {service}",
            text=text,
            url=f"https://example.atlassian.net/browse/{issue_key}",
            metadata={
                "project": project,
                "status": status,
                "priority": priority,
                "issue_type": issue_type,
                "team": team,
                "service": service,
                "updated_at": self._timestamp(),
                "access_roles": self._roles(),
            },
        )

    def policy_document(self, index: int) -> SourceDocument:
        team = TEAMS[index % len(TEAMS)]
        doc_id = f"POLICY-{index:05d}"
        days = self.random.choice([30, 60, 90, 180, 365])
        text = f"""{team} data retention and access policy

## Retention
{team} retains operational logs for {days} days and audit records for
{days * 2} days. Records beyond the window are deleted by a nightly job.

## Access
Access is granted by role. Engineering may read operational logs. Finance may
read billing records. Leadership may read aggregate reports only. Support may
read ticket history for the accounts they are assigned.

## Review
The {team} policy is reviewed every {self.random.choice([6, 12])} months. The
current owner is the {team} engineering manager. Exceptions require written
approval and expire after {self.random.choice([30, 90])} days.
"""
        return SourceDocument(
            source="document",
            source_id=doc_id,
            title=f"{team} data retention and access policy",
            text=text,
            url=f"s3://flexpal-docs/policies/{doc_id}.md",
            metadata={
                "team": team,
                "doc_type": "policy",
                "updated_at": self._timestamp(),
                "access_roles": self._roles(),
            },
        )

    def generate(self, total: int = 8500) -> list[SourceDocument]:
        """Generate `total` documents in a realistic source mix (50/35/15)."""
        confluence_count = int(total * 0.50)
        jira_count = int(total * 0.35)
        policy_count = total - confluence_count - jira_count

        documents = [self.confluence_page(i) for i in range(confluence_count)]
        documents += [self.jira_issue(i) for i in range(jira_count)]
        documents += [self.policy_document(i) for i in range(policy_count)]
        return documents

    def eval_questions(self, documents: list[SourceDocument], count: int = 50) -> list[dict]:
        """Questions whose answer lives in exactly one known document.

        Used to measure retrieval: a hit is correct when the gold document's
        chunks come back for its question.
        """
        pool = [d for d in documents if d.source == "confluence"]
        sampled = self.random.sample(pool, min(count, len(pool)))
        questions = []
        for doc in sampled:
            service = doc.metadata["service"]
            questions.append(
                {
                    "question": f"What availability target and latency budget does {service} have, and which team owns it?",
                    "gold_source": doc.source,
                    "gold_source_id": doc.source_id,
                    "gold_title": doc.title,
                }
            )
        return questions
