"""Intent routing: retrieval is the default, and only positive evidence of a
request for live tracker state moves a question off it."""

import pytest

from app.rag.intent import classify


@pytest.mark.parametrize(
    "question,expected_key",
    [
        ("is PLAT-00123 still open", "PLAT-00123"),
        ("PLAT-00123", "PLAT-00123"),
        ("status of pay-00045 please", "PAY-00045"),
    ],
)
def test_a_bare_issue_key_goes_to_the_tracker(question, expected_key):
    route, payload = classify(question)
    assert route == "jira"
    assert payload == {"operation": "get_issue", "issue_key": expected_key}


@pytest.mark.parametrize(
    "question",
    [
        "what caused the outage in PLAT-00123",
        "summarize the root cause of PAY-00045",
        "what is the resolution for IDN-00010",
    ],
)
def test_a_narrative_question_about_a_key_goes_to_retrieval(question):
    """The tracker holds fields; the index holds the story. A key in the text is
    not on its own a reason to prefer live state."""
    assert classify(question)[0] == "rag"


@pytest.mark.parametrize(
    "question",
    [
        "what is our incident response process",
        "what is the data retention policy",
        "how do i deploy a service",
        "explain the runbook for checkout-api",
    ],
)
def test_documentation_questions_go_to_retrieval(question):
    assert classify(question)[0] == "rag"


def test_filters_are_extracted_from_an_aggregate_question():
    route, payload = classify("which P0 issues are open right now")
    assert route == "jira"
    assert payload["operation"] == "search_issues"
    assert payload["priority"] == "P0"
    assert payload["status"] == "Open"


def test_project_and_team_filters():
    _, payload = classify("how many tickets are blocked in PAY")
    assert payload["status"] == "Blocked"
    assert payload["project"] == "PAY"

    _, payload = classify("show me all open tickets assigned to Payments")
    assert payload["team"] == "Payments"


def test_a_tracker_noun_alone_is_not_enough():
    """"Ticket" appears throughout support documentation. Without a request for
    state, the question is about how tickets work, not about current ones."""
    assert classify("where do i file a ticket")[0] == "rag"


def test_a_state_word_alone_is_not_enough():
    assert classify("when is the office open")[0] == "rag"


def test_in_review_is_not_read_as_open():
    """Longest-first matching: a naive scan would fire on a substring."""
    _, payload = classify("list all issues in review for Search")
    assert payload["status"] == "In Review"
