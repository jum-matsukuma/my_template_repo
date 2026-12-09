"""Regression tests for Kaggle public-comment acquisition."""

from __future__ import annotations

import sys
from types import SimpleNamespace

from scripts import kaggle_research, kaggle_topic_json


def test_kaggle_json_accepts_cli_next_page_token_suffix(monkeypatch):
    monkeypatch.setattr(
        kaggle_research,
        "kaggle",
        lambda args, timeout=300: (
            0,
            '[{"id": 1}]\nNext Page Token = 2\n',
            "",
        ),
    )

    data, error = kaggle_research.kaggle_json(["competitions", "topics", "list"])

    assert error is None
    assert data == [{"id": 1}]


def test_audit_fails_when_topic_enumeration_is_incomplete(monkeypatch, tmp_path):
    monkeypatch.setattr(
        kaggle_research,
        "list_all_topics",
        lambda comp: ({}, "topic enumeration stopped: network failure"),
    )
    monkeypatch.setattr(
        kaggle_research, "score_ranked_refs", lambda comp, n: ([], None)
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kaggle_research.py",
            "--comp",
            "example-competition",
            "--out",
            str(tmp_path / "research"),
            "--audit",
        ],
    )

    assert kaggle_research.main() == 1


def test_audit_rejects_top_topic_cap(monkeypatch, tmp_path):
    monkeypatch.setattr(
        kaggle_research,
        "list_top_topics",
        lambda comp, count: (_ for _ in ()).throw(AssertionError("must not enumerate")),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kaggle_research.py",
            "--comp",
            "example-competition",
            "--out",
            str(tmp_path / "research"),
            "--audit",
            "--top-topics",
            "1",
        ],
    )

    assert kaggle_research.main() == 1


def test_topic_enumeration_reports_repeated_full_page(monkeypatch):
    page = [{"id": value} for value in range(1, 21)]
    monkeypatch.setattr(kaggle_research, "kaggle_json", lambda args: (page, None))
    monkeypatch.setattr(kaggle_research.time, "sleep", lambda seconds: None)

    topics, error = kaggle_research.list_all_topics("competition")

    assert len(topics) == 20
    assert "repeated full page" in error


def test_topic_enumeration_reports_safety_cap(monkeypatch):
    page = [{"id": value} for value in range(1, 21)]
    monkeypatch.setattr(kaggle_research, "kaggle_json", lambda args: (page, None))
    monkeypatch.setattr(kaggle_research.time, "sleep", lambda seconds: None)

    topics, error = kaggle_research.list_all_topics("competition", max_pages=1)

    assert len(topics) == 20
    assert "reached safety cap" in error


def test_partial_comment_migration_is_not_considered_current():
    stale = {"threads": 1, "commentCount": 1, "commentsFetched": 0}

    assert not kaggle_research.kernel_comment_record_is_current(stale, 1, 1)


def test_reappearing_notebook_retries_a_not_visible_thread():
    historical = {
        "threads": 1,
        "commentCount": 1,
        "commentsFetched": 0,
        "upstreamStatus": "not-visible",
        "schemaVersion": 2,
    }

    assert not kaggle_research.kernel_comment_record_is_current(historical, 1, 1)


def test_zero_declared_count_thread_still_requires_root_migration():
    stale = {"threads": 1, "commentCount": 0, "commentsFetched": 0}

    assert not kaggle_research.kernel_comment_record_is_current(stale, 0, 1)
    assert not kaggle_research.kernel_comment_schema_complete({"owner/notebook": stale})


def test_empty_topic_root_is_recorded_as_an_api_placeholder():
    coverage = kaggle_research.summarize_kernel_threads(
        [
            {
                "topic": {
                    "id": 725188,
                    "commentCount": 0,
                    "authorName": "",
                    "content": "",
                },
                "comments": [],
            }
        ]
    )

    assert coverage["commentsFetched"] == 0
    assert coverage["placeholderCommentIds"] == [725188]


def test_complete_notebook_listing_marks_historical_comment_thread_not_visible():
    records = {
        "gone/notebook": {
            "threads": 1,
            "commentCount": 1,
            "commentsFetched": 0,
        }
    }

    kaggle_research.mark_not_visible_kernel_comments(records, set())

    assert records["gone/notebook"] == {
        "threads": 1,
        "commentCount": 1,
        "commentsFetched": 0,
        "commentsUnavailable": 1,
        "placeholderCommentIds": [],
        "upstreamStatus": "not-visible",
        "schemaVersion": 2,
    }


def test_complete_listing_marks_zero_count_historical_thread_not_visible():
    records = {
        "gone/root-only": {
            "threads": 1,
            "commentCount": 0,
            "commentsFetched": 0,
        }
    }

    kaggle_research.mark_not_visible_kernel_comments(records, set())

    assert records["gone/root-only"]["upstreamStatus"] == "not-visible"
    assert records["gone/root-only"]["schemaVersion"] == 2


def test_kernel_coverage_counts_the_topic_root_as_a_comment():
    coverage = kaggle_research.summarize_kernel_threads(
        [
            {
                "topic": {
                    "id": 728883,
                    "commentCount": 1,
                    "authorName": "Youssef Aoun",
                    "content": "<p>Root comment</p>",
                },
                "comments": [],
            }
        ]
    )

    assert coverage == {
        "threads": 1,
        "commentCount": 1,
        "commentsFetched": 1,
        "commentsUnavailable": 0,
        "placeholderCommentIds": [],
        "schemaVersion": 2,
    }


def test_kernel_coverage_records_upstream_shortfall_as_unavailable():
    coverage = kaggle_research.summarize_kernel_threads(
        [
            {
                "topic": {
                    "id": 684838,
                    "commentCount": 14,
                    "authorName": "Root author",
                    "content": "root",
                },
                "comments": [
                    {"id": 1, "authorName": "A", "content": "one"},
                    {"id": 2, "authorName": "B", "content": "two"},
                ],
            }
        ]
    )

    assert coverage["commentsFetched"] == 3
    assert coverage["commentsUnavailable"] == 11


def test_empty_api_placeholder_is_a_limitation_not_a_fetched_comment():
    coverage = kaggle_research.summarize_kernel_threads(
        [
            {
                "topic": {
                    "id": 684725,
                    "commentCount": 2,
                    "authorName": "Root author",
                    "content": "root",
                },
                "comments": [
                    {"id": 10, "authorName": "A", "content": "reply"},
                    {"id": 11, "authorName": "", "content": ""},
                ],
            }
        ]
    )

    assert coverage["commentsFetched"] == 2
    assert coverage["commentsUnavailable"] == 0
    assert coverage["placeholderCommentIds"] == [11]

    limitations = kaggle_research.collect_comment_limitations(
        {}, {"owner/notebook": coverage}
    )
    assert limitations == [
        {
            "scope": "kernel",
            "ref": "owner/notebook",
            "type": "comment-content-unavailable",
            "declared": 2,
            "fetched": 2,
            "unavailable": 0,
            "placeholderCommentIds": [11],
        }
    ]


def test_sdk_result_serializes_topic_root_and_nested_replies():
    root = SimpleNamespace(
        to_dict=lambda: {
            "id": 99,
            "commentCount": 3,
            "authorName": "Root",
            "content": "root body",
        }
    )
    nested = SimpleNamespace(
        to_dict=lambda: {
            "id": 101,
            "authorName": "Reply",
            "content": "reply body",
            "replies": [{"id": 102, "authorName": "Nested", "content": "nested"}],
        }
    )

    payload = kaggle_topic_json.serialize_topic_result((root, [nested], ""))

    assert payload["topic"]["content"] == "root body"
    assert payload["comments"][0]["replies"][0]["id"] == 102
