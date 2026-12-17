"""Simulated Jira issue tracker, behind Lambda.

The real FlexPal connector would call api.atlassian.com with a token from
Secrets Manager. This stands in for it: same request and response shape, no
tenant credentials, deterministic for a given seed.

Why Lambda at all, when Jira pages are already in the RAG index: retrieval
answers "what happened in PLAT-00123" from an indexed snapshot, which goes stale
the moment someone edits the issue. A live lookup answers "which P0s are open
right now", which retrieval structurally cannot — the index has no notion of
now, and no way to aggregate across issues. Those are different questions, so
they get different machinery.

Event shape:
    {"operation": "search_issues", "project": "PLAT", "status": "Open",
     "priority": "P0", "team": "Payments", "service": "checkout-api", "limit": 10}
    {"operation": "get_issue", "issue_key": "PLAT-00123"}

Response shape:
    {"ok": true, "operation": ..., "issues": [...], "count": n, "truncated": bool}
    {"ok": false, "error": "...", "operation": ...}
"""

import random
from datetime import datetime, timedelta

# Mirrors backend/app/ingestion/corpus_simulator.py so a key cited from the RAG
# index resolves to the same issue here. If that list changes, change it here.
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
JIRA_PROJECTS = ["PLAT", "PAY", "IDN", "SRCH", "FUL"]
STATUSES = ["Open", "In Progress", "In Review", "Done", "Blocked"]
PRIORITIES = ["P0", "P1", "P2", "P3"]
ISSUE_TYPES = ["Bug", "Task", "Story", "Incident"]

TOTAL_ISSUES = 2975  # 8500 * 0.35, the corpus simulator's Jira share.
MAX_LIMIT = 25
BASE_DATE = datetime(2026, 1, 1)


def _issue(index: int) -> dict:
    """Build issue `index` deterministically.

    Seeded per issue rather than once for the whole set, so a single get_issue
    returns the same record as the same issue inside a search — a global stream
    would make a record depend on how many were generated before it.
    """
    rng = random.Random(f"flexpal-jira-{index}")
    project = JIRA_PROJECTS[index % len(JIRA_PROJECTS)]
    service = f"{SERVICES[index % len(SERVICES)]}-{index // len(SERVICES):03d}"
    team = TEAMS[(index + 3) % len(TEAMS)]
    status = rng.choice(STATUSES)

    return {
        "key": f"{project}-{index:05d}",
        "project": project,
        "status": status,
        "priority": rng.choice(PRIORITIES),
        "issue_type": rng.choice(ISSUE_TYPES),
        "team": team,
        "service": service,
        "summary": f"{rng.choice(ISSUE_TYPES)} in {service}",
        "assignee": f"{team.lower()}-oncall@example.com",
        "created_at": (BASE_DATE + timedelta(days=rng.randint(0, 200))).isoformat(),
        "updated_at": (BASE_DATE + timedelta(days=rng.randint(200, 330))).isoformat(),
        "resolved": status == "Done",
        "url": f"https://example.atlassian.net/browse/{project}-{index:05d}",
    }


def _matches(issue: dict, filters: dict) -> bool:
    for field, wanted in filters.items():
        if wanted is None:
            continue
        actual = str(issue.get(field, ""))
        # Service is a prefixed name ("checkout-api-003"), so callers asking for
        # "checkout-api" should match. Everything else compares whole.
        if field == "service":
            if not actual.lower().startswith(str(wanted).lower()):
                return False
        elif actual.lower() != str(wanted).lower():
            return False
    return True


def search_issues(event: dict) -> dict:
    try:
        limit = int(event.get("limit") or 10)
    except (TypeError, ValueError):
        return {"ok": False, "error": "limit must be an integer", "operation": "search_issues"}
    limit = max(1, min(limit, MAX_LIMIT))

    filters = {
        "project": event.get("project"),
        "status": event.get("status"),
        "priority": event.get("priority"),
        "team": event.get("team"),
        "service": event.get("service"),
    }

    found = []
    scanned = 0
    for index in range(TOTAL_ISSUES):
        scanned += 1
        issue = _issue(index)
        if _matches(issue, filters):
            found.append(issue)
            # Stop at limit+1 so "truncated" is known without scanning the rest.
            if len(found) > limit:
                break

    truncated = len(found) > limit
    return {
        "ok": True,
        "operation": "search_issues",
        "issues": found[:limit],
        "count": len(found[:limit]),
        "truncated": truncated,
        "scanned": scanned,
        "filters": {k: v for k, v in filters.items() if v is not None},
    }


def get_issue(event: dict) -> dict:
    key = (event.get("issue_key") or "").strip().upper()
    if not key:
        return {"ok": False, "error": "issue_key is required", "operation": "get_issue"}

    try:
        project, number = key.rsplit("-", 1)
        index = int(number)
    except ValueError:
        return {
            "ok": False,
            "error": f"{key} is not a valid issue key — expected PROJECT-NNNNN",
            "operation": "get_issue",
        }

    if project not in JIRA_PROJECTS:
        return {
            "ok": False,
            "error": f"Unknown project {project}. Known: {', '.join(JIRA_PROJECTS)}",
            "operation": "get_issue",
        }
    if not 0 <= index < TOTAL_ISSUES:
        return {"ok": False, "error": f"{key} does not exist", "operation": "get_issue"}

    issue = _issue(index)
    # Keys encode their own project, so a mismatch means the caller asked for a
    # key that cannot exist rather than one that is merely missing.
    if issue["key"] != key:
        return {"ok": False, "error": f"{key} does not exist", "operation": "get_issue"}

    return {"ok": True, "operation": "get_issue", "issues": [issue], "count": 1, "truncated": False}


OPERATIONS = {"search_issues": search_issues, "get_issue": get_issue}


def lambda_handler(event, context):
    operation = (event or {}).get("operation", "search_issues")
    handler = OPERATIONS.get(operation)
    if handler is None:
        return {
            "ok": False,
            "error": f"Unknown operation {operation}. Known: {', '.join(OPERATIONS)}",
            "operation": operation,
        }
    try:
        return handler(event or {})
    except Exception as exc:  # noqa: BLE001 — the caller gets an error, not a 500
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "operation": operation}
