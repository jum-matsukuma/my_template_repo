#!/usr/bin/env python3
"""Emit one Kaggle forum topic using the official SDK's complete model.

The Kaggle CLI intentionally projects only a subset of topic fields and drops
the root post's ``content``.  This helper runs in the CLI's Python environment,
where the matching official SDK is already installed, and preserves that root
post together with every returned reply page.
"""

from __future__ import annotations

import argparse
import json
from typing import Any


def _plain(value: Any) -> Any:
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return value


def serialize_topic_result(result: tuple) -> dict:
    """Convert ``forums_topic_show``'s tuple to stable JSON-compatible data."""
    topic, comments, next_page_token = result
    return {
        "topic": _plain(topic),
        "comments": [_plain(comment) for comment in (comments or [])],
        "nextPageToken": next_page_token or "",
    }


def fetch_topic(topic_id: int) -> dict:
    """Fetch all pages for one topic while preserving nested reply trees."""
    from kaggle.api.kaggle_api_extended import KaggleApi

    api = KaggleApi()
    api.authenticate()
    payload = serialize_topic_result(api.forums_topic_show(topic_id, page_size=100))
    token = payload.pop("nextPageToken")
    while token:
        page = serialize_topic_result(
            api.forums_topic_show(topic_id, page_size=100, page_token=token)
        )
        payload["comments"].extend(page["comments"])
        token = page.pop("nextPageToken")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("topic_id", type=int)
    args = parser.parse_args()
    print(json.dumps(fetch_topic(args.topic_id), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
