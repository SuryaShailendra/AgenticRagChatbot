"""The Jira tool Lambda, imported directly from the deployment package."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lambda" / "jira_tool"))

import handler  # noqa: E402


def test_search_applies_every_filter():
    result = handler.lambda_handler(
        {"operation": "search_issues", "status": "Open", "priority": "P0", "limit": 5}, None
    )
    assert result["ok"] is True
    assert result["count"] <= 5
    assert result["issues"], "the corpus should contain at least one open P0"
    for issue in result["issues"]:
        assert issue["status"] == "Open"
        assert issue["priority"] == "P0"


def test_get_issue_agrees_with_search():
    """A record must not depend on how it was reached, or a user who searches
    and then asks about one result gets two different answers."""
    found = handler.lambda_handler({"operation": "search_issues", "limit": 3}, None)["issues"]
    for issue in found:
        fetched = handler.lambda_handler(
            {"operation": "get_issue", "issue_key": issue["key"]}, None
        )
        assert fetched["ok"] is True
        assert fetched["issues"][0] == issue


def test_keys_are_case_insensitive():
    assert handler.lambda_handler({"operation": "get_issue", "issue_key": "plat-00000"}, None)["ok"]


@pytest.mark.parametrize(
    "key,fragment",
    [
        ("NOPE-00001", "Unknown project"),
        ("PLAT-99999999", "does not exist"),
        ("garbage", "not a valid issue key"),
        ("", "required"),
    ],
)
def test_bad_keys_report_why(key, fragment):
    result = handler.lambda_handler({"operation": "get_issue", "issue_key": key}, None)
    assert result["ok"] is False
    assert fragment in result["error"]


def test_unknown_operation_lists_the_known_ones():
    result = handler.lambda_handler({"operation": "delete_everything"}, None)
    assert result["ok"] is False
    assert "search_issues" in result["error"]


def test_limit_is_capped():
    result = handler.lambda_handler({"operation": "search_issues", "limit": 10_000}, None)
    assert result["count"] <= handler.MAX_LIMIT


def test_service_filter_matches_the_unprefixed_name():
    result = handler.lambda_handler(
        {"operation": "search_issues", "service": "checkout-api", "limit": 5}, None
    )
    assert result["ok"] is True
    for issue in result["issues"]:
        assert issue["service"].startswith("checkout-api")
