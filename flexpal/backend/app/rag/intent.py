"""Route a question to retrieval or to the live Jira tool.

Rule-based, for the reason the router's own docstring gives: a Haiku round-trip
to classify would roughly double the latency and cost of every message to learn
something a regex already knows. The rules are deliberately conservative —
retrieval is the default, and a question only leaves it on positive evidence
that it wants live tracker state.

The distinction being drawn:

    "what caused the outage in PLAT-00123"   -> rag   (indexed narrative)
    "is PLAT-00123 still open"               -> jira  (current field value)
    "which P0s are open right now"           -> jira  (aggregate over now)
    "what is our incident process"           -> rag   (documentation)
"""

import re

# PLAT-00123. Requires the full five digits the corpus uses, so prose like
# "SRE-1" or a date range does not read as a key.
ISSUE_KEY_RE = re.compile(r"\b(PLAT|PAY|IDN|SRCH|FUL)-(\d{5})\b", re.IGNORECASE)

PROJECTS = ["PLAT", "PAY", "IDN", "SRCH", "FUL"]
STATUSES = ["Open", "In Progress", "In Review", "Done", "Blocked"]
PRIORITIES = ["P0", "P1", "P2", "P3"]
TEAMS = [
    "Platform", "Payments", "Identity", "Search", "Growth",
    "Fulfilment", "Risk", "Data", "Billing", "Infrastructure",
]

# Wanting current state, not a description of it.
_LIVE_MARKERS = (
    "right now", "currently", "at the moment", "today", "this week",
    "still open", "still blocked", "latest", "outstanding", "unresolved",
    "how many", "list all", "show me all", "assigned to", "who owns",
)
_TRACKER_NOUNS = ("issue", "issues", "ticket", "tickets", "bug", "bugs", "incident", "incidents")
_STATE_VERBS = ("open", "blocked", "in progress", "in review", "done", "resolved", "closed")

# Asking what happened or why, which is what the index is for.
_NARRATIVE_MARKERS = (
    "root cause", "why did", "what caused", "how was it fixed", "postmortem",
    "resolution", "what happened", "explain", "summarise", "summarize",
    "process", "policy", "runbook", "how do i", "what is the",
)


def _find(text: str, candidates: list[str]) -> str | None:
    """First candidate appearing as a whole word, matched longest-first.

    Longest-first matters for statuses: "In Review" contains no other status,
    but a naive scan for "Open" would fire on "Reopened".
    """
    lowered = text.lower()
    for candidate in sorted(candidates, key=len, reverse=True):
        if re.search(rf"\b{re.escape(candidate.lower())}\b", lowered):
            return candidate
    return None


def classify(question: str) -> tuple[str, dict]:
    """Return ("jira"|"rag", payload-for-the-tool).

    The payload is empty for "rag".
    """
    text = question.strip()
    lowered = text.lower()

    key_match = ISSUE_KEY_RE.search(text)
    narrative = any(marker in lowered for marker in _NARRATIVE_MARKERS)

    # A named key with a narrative question is a retrieval job: the index holds
    # the summary, root cause and resolution that the tracker's fields do not.
    if key_match and not narrative:
        return "jira", {"operation": "get_issue", "issue_key": key_match.group(0).upper()}

    if narrative:
        return "rag", {}

    live = any(marker in lowered for marker in _LIVE_MARKERS)
    tracker_noun = any(re.search(rf"\b{noun}\b", lowered) for noun in _TRACKER_NOUNS)
    state_verb = any(re.search(rf"\b{re.escape(verb)}\b", lowered) for verb in _STATE_VERBS)
    priority = _find(text, PRIORITIES)

    # Needs to be about tracker objects AND about their present state. Either
    # alone is too weak: "ticket" appears in documentation, and "open" appears
    # in half of all prose.
    if tracker_noun and (live or state_verb or priority):
        payload = {"operation": "search_issues", "limit": 10}
        if priority:
            payload["priority"] = priority
        if status := _find(text, STATUSES):
            payload["status"] = status
        if project := _find(text, PROJECTS):
            payload["project"] = project
        if team := _find(text, TEAMS):
            payload["team"] = team
        return "jira", payload

    return "rag", {}
