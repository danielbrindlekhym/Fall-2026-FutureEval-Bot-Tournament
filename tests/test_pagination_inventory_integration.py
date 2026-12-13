from __future__ import annotations

from urllib.parse import urlencode

import pytest

from futureeval_bot.api import FeedPaginationIncomplete, Metaculus
from futureeval_bot.inventory import inventory_counts, release_inventory


CHECKED_AT = "2026-11-09T12:00:00+00:00"
BASE_FILTERS = {
    "include_coherence": "false", "include_cp_history": "false",
    "include_cp_scores": "false", "include_movements": "false",
    "tournaments": "33121",
    "include_descriptions": "true",
    "with_cp": "false",
    "limit": "100",
    "order_by": "scheduled_close_time",
}


def question_post(question_id: int) -> dict:
    return {
        "id": question_id + 1000,
        "published_at": "2026-11-08T10:00:00Z",
        "question": {
            "id": question_id,
            "type": "binary",
            "open_time": "2026-11-08T10:00:00Z",
            "scheduled_close_time": "2026-11-10T10:00:00Z",
            "actual_close_time": None,
        },
    }


def next_page(offset: int) -> str:
    return Metaculus.BASE + "/posts/?" + urlencode({**BASE_FILTERS, "offset": str(offset)})


def collect(pages: list[dict], *, statuses: list[str] | None = None):
    client = object.__new__(Metaculus)
    calls = []

    def fake_request(method, path, **kwargs):
        assert (method, path) == ("GET", "/posts/")
        params = kwargs["params"]
        calls.append({key: list(value) if isinstance(value, list) else value for key, value in params.items()})
        return pages.pop(0)

    client.request = fake_request
    try:
        posts = Metaculus.posts(client, 33121, statuses=statuses)
    except FeedPaginationIncomplete as error:
        return client, calls, error
    return client, calls, posts


def test_imported_metaculus_and_inventory_integrate_on_contiguous_pages():
    client, calls, posts = collect([
        {"results": [question_post(1)], "next": next_page(1)},
        {"results": [question_post(2)], "next": None},
    ])

    assert [call["offset"] for call in calls] == [0, 1]
    assert all(call["tournaments"] == 33121 for call in calls)
    inventory = release_inventory(posts, client.feed_pages, CHECKED_AT)
    counts = inventory_counts(inventory)
    assert inventory["visible_question_ids"] == [1, 2]
    assert inventory["pagination_complete"] is True
    assert counts["currently_visible_questions"] == 2
    assert counts["pagination_complete"] is True
    assert counts["complete_official_released_inventory"] is False


def test_missing_next_after_accumulated_page_stays_incomplete_downstream():
    client, calls, error = collect([
        {"results": [question_post(1)], "next": next_page(1)},
        {"results": [question_post(2)]},
    ])

    assert isinstance(error, FeedPaginationIncomplete)
    assert error.failure_subtype == "continuation_missing"
    assert error.pagination_disposition == "continuation_rejected"
    assert (error.pages_completed, error.items_received, error.last_page_items) == (2, 2, 1)
    assert [call["offset"] for call in calls] == [0, 1]
    assert [page["has_next"] for page in client.feed_pages] == [True, True]


@pytest.mark.parametrize("indicator", [False, "", 0, [], {}], ids=["false", "empty", "zero", "list", "object"])
def test_invalid_non_null_next_after_accumulated_page_stays_incomplete(indicator):
    client, calls, error = collect([
        {"results": [question_post(1)], "next": next_page(1)},
        {"results": [question_post(2)], "next": indicator},
    ])

    assert isinstance(error, FeedPaginationIncomplete)
    assert error.failure_subtype == "continuation_missing"
    assert error.pagination_disposition == "continuation_rejected"
    assert (error.pages_completed, error.items_received, error.last_page_items) == (2, 2, 1)
    assert [call["offset"] for call in calls] == [0, 1]


def test_server_offset_gap_remains_incomplete_even_with_terminal_null():
    client, calls, error = collect([
        {"results": [question_post(1)], "next": next_page(50)},
        {"results": [question_post(2)], "next": None},
    ])

    assert isinstance(error, FeedPaginationIncomplete)
    assert error.failure_subtype == "continuation_offset_invalid"
    assert error.pagination_disposition == "continuation_rejected"
    assert (error.pages_completed, error.items_received, error.last_page_items) == (1, 1, 1)
    assert [call["offset"] for call in calls] == [0]


def test_public_feed_response_options_are_explicit_on_every_page():
    url = ("https://www.metaculus.com/api/posts/?include_coherence=false&include_cp_history=false"
           "&include_cp_scores=false&include_descriptions=true&include_movements=false&limit=100"
           "&offset=100&order_by=scheduled_close_time&tournaments=33121&with_cp=false")
    first = [question_post(i) for i in range(1, 101)]
    client, calls, posts = collect([
        {"results": first, "next": url},
        {"results": [question_post(101)], "next": None},
    ])
    assert posts == first + [question_post(101)]
    assert [call["offset"] for call in calls] == [0, 100]
    for call in calls:
        for option in ("include_coherence", "include_cp_history", "include_cp_scores", "include_movements"):
            assert call[option] == "false"
    assert client.inventory_progress()["pagination_complete"] is True


@pytest.mark.parametrize("drift", ["changed", "missing", "repeated", "unexpected"])
def test_response_option_drift_stops_before_second_request(drift):
    url = next_page(1)
    option = "include_cp_history=false"
    assert option in url
    invalid = {
        "changed": url.replace(option, "include_cp_history=true"),
        "missing": url.replace(option + "&", ""),
        "repeated": url + "&" + option,
        "unexpected": url + "&unknown=false",
    }
    client, calls, error = collect([{"results": [question_post(1)], "next": invalid[drift]}])
    assert len(calls) == 1
    assert isinstance(error, FeedPaginationIncomplete)
    assert error.failure_subtype == "continuation_filter_mismatch"
    assert client.inventory_progress()["pagination_complete"] is False


def countless_pages(n):
    rows = [question_post(i) for i in range(1, n + 1)]
    pages = [{"results": rows[i:i+100], "next": next_page(i+100)} for i in range(0, n, 100)]
    return pages + [{"results": [], "next": next_page(n+100)},
                    {"results": rows[-1:], "next": next_page(n+99)}]


@pytest.mark.parametrize("n", [100, 255])
def test_countless_tail_checks_contiguous_boundary_and_overlap(n):
    client, calls, posts = collect(countless_pages(n))
    assert [c["offset"] for c in calls] == list(range(0, n, 100)) + [n, n-1]
    assert len(posts) == n
    assert client.inventory_progress()["pagination_disposition"] == "terminal_boundary_checked"
    assert client.feed_pages[-1]["has_next"]
    inventory = release_inventory(posts, client.feed_pages, CHECKED_AT)
    assert inventory["pagination_complete"]
    assert not inventory["complete_official_released_inventory"]


@pytest.mark.parametrize("fault", ["overlap", "gap", "drift", "duplicate", "tail_changed", "empty"])
def test_countless_tail_rejects_uncertain_boundary(fault):
    pages = countless_pages(255)
    if fault == "overlap":
        pages[-1]["results"] = [question_post(1)]
    elif fault == "gap":
        pages[2]["next"] = next_page(299)
    elif fault == "drift":
        pages[-1]["next"] += "&unknown=1"
    elif fault == "duplicate":
        pages[2]["results"][0] = question_post(1)
    elif fault == "tail_changed":
        pages[-2]["results"] = [question_post(256)]
    else:
        pages = [{"results": [], "next": next_page(100)}]
    client, calls, error = collect(pages)
    assert isinstance(error, FeedPaginationIncomplete)
    assert not client.inventory_progress()["pagination_complete"]
