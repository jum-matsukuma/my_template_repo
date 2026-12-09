"""Offline contracts for the distributed corpus and translation pipeline."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from scripts import kaggle_research, research_ja


def prep_args(tmp_path, **overrides):
    values = dict(
        out=str(tmp_path / "research"),
        docs=str(tmp_path / "docs/research-ja"),
        comp="example",
        jina_key=None,
        topic=None,
        writeups_only=False,
        min_votes=0,
        skip_writeups=False,
        full=False,
        limit=0,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_discovers_both_writeup_url_forms(tmp_path):
    (tmp_path / "1.json").write_text(
        json.dumps(
            {
                "content": "https://www.kaggle.com/writeups/alice/method "
                "https://www.kaggle.com/competitions/example/writeups/method"
            }
        )
    )
    found = kaggle_research.discover_writeups(tmp_path)
    assert set(found.values()) == {
        "https://www.kaggle.com/writeups/alice/method",
        "https://www.kaggle.com/competitions/example/writeups/method",
    }
    assert len(found) == 2


def test_nested_replies_are_rendered():
    text = research_ja.comments_section(
        [
            {
                "authorName": "a",
                "content": "first",
                "replies": [{"authorName": "b", "content": "important correction"}],
            }
        ]
    )
    assert "important correction" in text
    assert "Comments (2)" in text


def test_localize_preserves_figures_used_by_old_translation(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    old = assets / "old.png"
    old.write_bytes(b"\x89PNG\r\n\x1a\nold")
    research_ja.localize_images("Revised post without figures.", assets, "../assets")
    assert old.exists(), "A pending translation may still reference the previous figure"


def test_notebook_threads_are_rendered_without_reader(tmp_path, monkeypatch):
    args = prep_args(tmp_path)
    out = Path(args.out)
    (out / "kernel_comments").mkdir(parents=True)
    (out / "manifest.json").write_text(
        json.dumps(
            {
                "kernel_comments": {
                    "alice/notebook": {"threads": 1, "commentsFetched": 2}
                },
                "notebooks": {"alice/notebook": {"title": "Useful notebook"}},
            }
        )
    )
    (out / "kernel_comments/alice__notebook.json").write_text(
        json.dumps(
            [
                {
                    "topic": {"authorName": "alice", "content": "Root question"},
                    "comments": [{"authorName": "bob", "content": "Technical answer"}],
                }
            ]
        )
    )
    monkeypatch.setattr(
        research_ja,
        "jina_fetch",
        lambda *a, **kw: (_ for _ in ()).throw(
            AssertionError("Notebook comment bodies are already present in SDK JSON")
        ),
    )
    assert research_ja.prep(args) == 0
    documents = list((out / "rendered").glob("*.md"))
    assert len(documents) == 1
    text = documents[0].read_text()
    assert "Root question" in text and "Technical answer" in text
    assert "https://www.kaggle.com/code/alice/notebook" in text


def test_topic_translation_lifecycle_and_figures(tmp_path, monkeypatch):
    args = prep_args(tmp_path)
    out = Path(args.out)
    docs = Path(args.docs)
    (out / "discussions").mkdir(parents=True)
    metadata = {
        "title": "A method",
        "authorName": "alice",
        "commentCount": 1,
        "votes": 2,
    }
    (out / "manifest.json").write_text(json.dumps({"topics": {"1": metadata}}))
    thread = out / "discussions/1.json"
    thread.write_text(
        json.dumps(
            {
                "comments": [
                    {
                        "authorName": "bob",
                        "content": '<p>Correction</p><img src="https://example.com/reply.png">',
                    }
                ]
            }
        )
    )
    body = (
        "# A method\n\n"
        + "Detailed method. " * 50
        + "\n![plot](https://example.com/body.png)"
    )
    monkeypatch.setattr(research_ja, "jina_fetch", lambda *a, **kw: (body, None))
    monkeypatch.setattr(research_ja.time, "sleep", lambda _: None)

    def image_fetch(url, dest=None, **kwargs):
        Path(dest).write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 256)
        return 0, "", ""

    monkeypatch.setattr(research_ja, "curl", image_fetch)
    assert research_ja.prep(args) == 0
    state = json.loads((out / "translate_manifest.json").read_text())
    key, record = next(iter(state["docs"].items()))
    text = Path(record["src"]).read_text()
    assert "Correction" in text and "Comments (1)" in text
    assert record["images"] == 2
    assert "https://www.kaggle.com/competitions/example/discussion/1" in text
    assert len(research_ja.pending_list(state, docs)) == 1
    docs.mkdir(parents=True)
    (docs / f"{key}.ja.md").write_text(text.replace("Detailed method.", "詳細な手法。"))
    assert research_ja.mark(SimpleNamespace(out=args.out, docs=args.docs, key=key)) == 0
    assert (
        research_ja.index(SimpleNamespace(out=args.out, docs=args.docs, comp="example"))
        == 0
    )
    state = json.loads((out / "translate_manifest.json").read_text())
    assert research_ja.pending_list(state, docs) == []
    assert (
        research_ja.html(
            SimpleNamespace(out=args.out, docs=args.docs, dest=str(tmp_path / "html"))
        )
        == 0
    )
    assert len(list((tmp_path / "html/assets").rglob("*.png"))) == 2
    # A new reply must invalidate the translation even when the body is cached.
    thread.write_text(json.dumps({"comments": [{"content": "New correction"}]}))
    assert research_ja.prep(args) == 0
    state = json.loads((out / "translate_manifest.json").read_text())
    assert len(research_ja.pending_list(state, docs)) == 1


def test_flattened_comments_can_be_rendered_without_duplicate_replies():
    flat = research_ja.flatten_comments(
        [{"content": "root", "replies": [{"content": "unique reply"}]}]
    )
    assert research_ja.comments_section(flat).count("unique reply") == 1


def test_mark_rejects_missing_translation(tmp_path):
    args = prep_args(tmp_path)
    out = Path(args.out)
    out.mkdir()
    state = {"docs": {"topic": {"srcSha": "abc", "src": str(out / "topic.md")}}}
    (out / "translate_manifest.json").write_text(json.dumps(state))
    assert (
        research_ja.mark(SimpleNamespace(out=args.out, docs=args.docs, key="topic"))
        == 1
    )
    assert (
        "translated"
        not in json.loads((out / "translate_manifest.json").read_text())["docs"][
            "topic"
        ]
    )


def test_mark_rejects_truncated_translation(tmp_path):
    args = prep_args(tmp_path)
    out, docs = Path(args.out), Path(args.docs)
    out.mkdir()
    docs.mkdir(parents=True)
    source = out / "source.md"
    source.write_text(
        "# Title\n\n## Method\n\nDetails\n\n## Comments (1)\n\n### Bob\n\nCorrection\n"
    )
    (docs / "topic.ja.md").write_text("# 題名\n\n要約だけ。\n")
    state = {"docs": {"topic": {"src": str(source), "srcSha": "abc"}}}
    (out / "translate_manifest.json").write_text(json.dumps(state))
    assert (
        research_ja.mark(SimpleNamespace(out=args.out, docs=args.docs, key="topic"))
        == 1
    )
    assert (
        "translated"
        not in json.loads((out / "translate_manifest.json").read_text())["docs"][
            "topic"
        ]
    )


def test_mark_rejects_missing_local_figure(tmp_path):
    args = prep_args(tmp_path)
    out, docs = Path(args.out), Path(args.docs)
    out.mkdir()
    docs.mkdir(parents=True)
    source = out / "source.md"
    source.write_text("# Title\n\n![figure](../assets/topic/img-123.png)\n")
    (docs / "topic.ja.md").write_text("# 題名\n\n図を省略しました。\n")
    (out / "translate_manifest.json").write_text(
        json.dumps({"docs": {"topic": {"src": str(source), "srcSha": "abc"}}})
    )
    assert (
        research_ja.mark(SimpleNamespace(out=args.out, docs=args.docs, key="topic"))
        == 1
    )


def test_missing_discussion_json_is_not_a_successful_render(tmp_path, monkeypatch):
    args = prep_args(tmp_path)
    out = Path(args.out)
    out.mkdir()
    (out / "manifest.json").write_text(
        json.dumps({"topics": {"1": {"title": "Missing replies", "commentCount": 1}}})
    )
    body = "# Missing replies\n\n" + "Detailed explanation. " * 40
    monkeypatch.setattr(research_ja, "jina_fetch", lambda *a, **kw: (body, None))
    monkeypatch.setattr(research_ja.time, "sleep", lambda _: None)
    assert research_ja.prep(args) == 1
    state = json.loads((out / "translate_manifest.json").read_text())
    assert state["errors"]
    assert not list((out / "rendered").glob("*.md"))
