"""Regression tests for the Japanese research export."""

from __future__ import annotations

from types import SimpleNamespace

from scripts import research_ja


def test_html_export_absolutizes_kaggle_root_relative_links(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "README.md").write_text("# Index\n")
    (docs / "topic.ja.md").write_text(
        "# Topic\n\n[@cpmpml](/cpmpml) のコメントです。\n"
    )
    dest = tmp_path / "html"

    result = research_ja.html(
        SimpleNamespace(docs=str(docs), dest=str(dest), out=str(tmp_path / "research"))
    )

    assert result == 0
    assert (
        'href="https://www.kaggle.com/cpmpml"' in (dest / "topic.ja.html").read_text()
    )


def test_html_export_preserves_protocol_relative_links(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "README.md").write_text("# Index\n")
    (docs / "topic.ja.md").write_text(
        "# Topic\n\n[external](//example.com/path) へのリンクです。\n"
    )
    dest = tmp_path / "html"

    result = research_ja.html(
        SimpleNamespace(docs=str(docs), dest=str(dest), out=str(tmp_path / "research"))
    )

    assert result == 0
    assert 'href="//example.com/path"' in (dest / "topic.ja.html").read_text()
