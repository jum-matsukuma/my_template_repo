#!/usr/bin/env python3
"""Differential fetch of a Kaggle competition's public research surface.

Covers four surfaces. Discovery comes from the official Kaggle CLI; notebook
topic details use its matching official SDK because the CLI projection omits
the root body. Only writeup *bodies* need an external renderer:

  notebook source        kernels pull
  discussion list        competitions topics list -p 1..N   (ALL pages)
  discussion + comments  competitions topics show --format json
  kernel comments        kernels topics list -> SDK forums_topic_show
  writeup DISCOVERY      regex over the fetched discussion corpus  (CLI-native)
  writeup BODY           r.jina.ai reader                         (external)

Design notes, each of which exists because the naive version cost us real
information on a live competition:

  * FULL ENUMERATION IS THE DEFAULT. Paging stops only when Kaggle runs out of
    topics. `--top-topics N` is an opt-in fast path. A top-N-only fetcher builds
    a permanent blind spot: the manifest then only ever refreshes what it
    already knows, so whatever fell outside the first cut is never seen again.
    (Measured: 158 threads existed, 43 were tracked.)
  * COUNTS ARE SELF-VERIFIED. Kaggle reports `commentCount` on the topic; we
    compare it against what we actually parsed. API-declared records without a
    public body are provenance-preserving limitations, while transport failures
    remain errors. An earlier fetcher silently returned 15 comments where
    Kaggle showed 64.
  * --format json EVERYWHERE. The plain-text CLI output truncates comment
    bodies; the JSON form does not.
  * WRITEUP EDITS ARE DETECTED, not just new writeups: we store a sha256 of the
    body and re-fetch on a schedule, so an in-place revision shows up as a diff.
  * FAILURES ARE LOUD. Anything that could not be fetched lands in the manifest
    under `errors` and in the printed summary, so the unattended daily job can
    put it in the PR body instead of quietly reporting success.

State lives in <out>/manifest.json so re-runs pull only new or changed items.

Raw pulls go under <out>/ and are meant to be gitignored (other people's source
and licensing). Only your own derived digests get committed.

Usage:
  kaggle_research.py --comp <slug> [--out research]
  kaggle_research.py --comp <slug> --audit          # coverage report, no fetch
  kaggle_research.py --comp <slug> --dry-run
  kaggle_research.py --comp <slug> --full           # ignore manifest, re-pull all

Requires the official Kaggle CLI >= 2.2 (`kernels topics` landed in 2.2).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

KAGGLE = "kaggle"
JINA = "https://r.jina.ai/"

# Kaggle starts 429-ing on sustained sequential topic fetches; 4s was the
# measured-safe spacing for a >60 item run.
DEFAULT_SLEEP = 4.0
JINA_SLEEP = 6.0
WRITEUP_RE = re.compile(
    r"https?://(?:www\.)?kaggle\.com/writeups/([A-Za-z0-9_\-]+)/([A-Za-z0-9_\-]+)"
)
COMPETITION_WRITEUP_RE = re.compile(
    r"https?://(?:www\.)?kaggle\.com/competitions/"
    r"([A-Za-z0-9_\-]+)/writeups/([A-Za-z0-9_\-]+)"
)


# Score fields live on the notebook record, but the manifest only ever holds the
# CURRENT value: a notebook that is re-run overwrites its own score with no
# trace, and `--full` rebuilds the notebooks section from scratch and erases all
# of them at once. Both of those lose information that cannot be re-fetched --
# a score you did not write down before the notebook was deleted, or re-scored,
# is gone. So every observation is also appended to a plain CSV that is only
# ever added to.
SCORE_FIELDS = (
    "publicScore",
    "currentScore",
    "bestScore",
    "bestScoreVersion",
    "scoreSource",
    "scoredAtRunTime",
)
LEDGER_COLUMNS = (
    "observedAt",
    "ref",
    "publicScore",
    "bestScoreVersion",
    "lastRunTime",
    "votes",
    "title",
)


def load_score_ledger(path: Path) -> dict[str, str]:
    """ref -> the most recently recorded publicScore, so we append only changes."""
    last: dict[str, str] = {}
    if not path.exists():
        return last
    try:
        with path.open(newline="") as f:
            for row in csv.DictReader(f):
                if row.get("ref"):
                    last[row["ref"]] = row.get("publicScore") or ""
    except OSError:
        pass
    return last


def append_score_observation(path: Path, row: dict) -> None:
    """Append one line. Header written on first use; the file is never rewritten."""
    exists = path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_COLUMNS, extrasaction="ignore")
        if not exists:
            w.writeheader()
        w.writerow(row)


def save_manifest(path: Path, manifest: dict) -> None:
    """Write the manifest atomically.

    Used for the end-of-run write AND for mid-run checkpoints. Via a temp file
    plus replace, so a process killed during the write cannot leave a truncated
    manifest behind -- losing the state file is worse than losing a run.
    """
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    tmp.replace(path)


def _as_float(v) -> float | None:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return None


def as_int(v) -> int | None:
    """Comment counts arrive as int from `--format json`, but manifests written
    by older revisions of this script hold the string form ("5"). Comparing the
    two raises TypeError mid-run -- and an `==` between them does not raise at
    all, it just reports "changed" forever and defeats the differential fetch.
    So every count goes through here before it is compared."""
    if v is None:
        return None
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------
# process helpers
# --------------------------------------------------------------------------
def kaggle(args: list[str], timeout: int = 300) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            [KAGGLE, *args], capture_output=True, text=True, timeout=timeout
        )
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s"
    except FileNotFoundError:
        print(
            "error: `kaggle` CLI not found on PATH. Install with "
            "`uv tool install kaggle` and authenticate (see kaggle-api-setup.md).",
            file=sys.stderr,
        )
        sys.exit(2)


# Kaggle answers 429 under sustained sequential calls. Matching on the numeral
# alone is not enough: kaggle_json truncates the CLI's message to 200 chars, so
# a traceback or warning preamble can push the status line out of view, and a
# throttled call that stalls comes back as "timeout after Ns" with no code in it
# at all. Both spellings and the timeout are treated as "ask again".
def is_rate_limited(err: str | None) -> bool:
    if not err:
        return False
    low = err.lower()
    return "429" in low or "too many requests" in low or "timeout after" in low


def retry_on_429(call, attempts: int = 4, delay: float = 5.0):
    """Run `call() -> (rows, err)`, backing off while Kaggle is throttling.

    4 attempts sleeping 5s / 15s / 45s. The point is to outlast a rate-limit
    window, so the last delay has to actually be slept -- an earlier version
    looped 3 times but skipped the final sleep, spending 20s where the comment
    claimed 65s and giving up inside the very window it was meant to survive.
    """
    rows, err = call()
    for _ in range(attempts - 1):
        if rows is not None or not is_rate_limited(err):
            return rows, err
        time.sleep(delay)
        delay *= 3
        rows, err = call()
    return rows, err


# The CLI reports an empty collection as prose on stdout rather than as `[]`.
# That is a legitimate "nothing here", not a failure, and must not be counted as
# an error -- most notebooks have no comment thread at all.
EMPTY_SENTINELS = ("no topics found", "not found", "no results", "none found")


def kaggle_json(args: list[str], timeout: int = 300):
    """Run a CLI command with --format json and parse it.

    Returns (data, error). `data == []` means the collection is genuinely empty;
    `data is None` means the call failed and `error` explains why.
    """
    rc, out, err = kaggle([*args, "--format", "json"], timeout=timeout)
    if rc != 0:
        return None, (err.strip() or out.strip())[:200]
    out = out.strip()
    if not out:
        return [], None
    # The CLI occasionally prefixes a warning line before the JSON payload.
    start = min((i for i in (out.find("["), out.find("{")) if i != -1), default=-1)
    if start == -1:
        if any(s in out.lower() for s in EMPTY_SENTINELS):
            return [], None
        return None, f"no JSON in output: {out[:120]}"
    try:
        data, end = json.JSONDecoder().raw_decode(out[start:])
    except json.JSONDecodeError as e:
        return None, f"JSON decode: {e}"
    trailing = out[start + end :].strip()
    if trailing and not re.fullmatch(r"Next Page Token\s*=\s*\S+", trailing):
        return None, f"unexpected text after JSON: {trailing[:120]}"
    return data, None


def parse_csv(text: str) -> list[dict]:
    lines = text.splitlines()
    for i, ln in enumerate(lines):
        if ln.startswith(("ref,", "id,")):
            return list(csv.DictReader(io.StringIO("\n".join(lines[i:]))))
    return []


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def safe_name(ref: str) -> str:
    return ref.replace("/", "__")


# --------------------------------------------------------------------------
# discussion topics
# --------------------------------------------------------------------------
def list_all_topics(comp: str, max_pages: int = 60, sleep: float = 0.5):
    """Page through EVERY discussion topic. This is the default on purpose.

    Returns (topics, error). A non-None error means enumeration stopped early --
    auth, rate limit, network -- so the caller is holding a PARTIAL list. That
    has to be reported: silently returning what we happened to collect would let
    the daily job mark a run successful while whole pages went unseen.
    """
    seen: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        # Retried for the same reason as the kernel probe, but the stakes are
        # higher: a 429 here abandons enumeration entirely, so the run sees zero
        # discussion topics and the whole day's discussion diff is skipped. That
        # is not hypothetical -- the 2026-09-04 manifest recorded exactly this
        # ("topic enumeration stopped at page 1: 429"). Retrying the page keeps
        # a transient throttle from costing a day of coverage.
        rows, err = retry_on_429(
            lambda p=page: kaggle_json(
                ["competitions", "topics", "list", comp, "-p", str(p), "-s", "new"]
            )
        )
        if rows is None:
            print(f"  ! topics list page {page}: {err}", file=sys.stderr)
            return seen, f"topic enumeration stopped at page {page}: {err}"
        if not rows:
            break
        before = len(seen)
        for r in rows:
            tid = str(r.get("id") or "")
            if tid:
                seen[tid] = r
        # No new ids on a full page means the API is repeating itself; stop.
        if len(seen) == before:
            return seen, f"topic enumeration repeated full page {page}"
        if len(rows) < 20:
            break
        time.sleep(sleep)
    else:
        return seen, f"topic enumeration reached safety cap ({max_pages} pages)"
    return seen, None


def list_top_topics(comp: str, n: int):
    """Opt-in fast path: only the top-N. Leaves a blind spot by construction."""
    seen: dict[str, dict] = {}
    errs = []
    for sort in ("top", "new"):
        rows, err = kaggle_json(["competitions", "topics", "list", comp, "-s", sort])
        if rows is None:
            print(f"  ! topics list ({sort}): {err}", file=sys.stderr)
            errs.append(f"topics list ({sort}): {err}")
            continue
        for r in rows[:n]:
            tid = str(r.get("id") or "")
            if tid:
                seen.setdefault(tid, r)
    return seen, ("; ".join(errs) if errs else None)


def fetch_topic(tid: str, dest: Path) -> tuple[dict | None, str | None]:
    """Fetch one topic with its full comment tree as JSON."""
    data, err = kaggle_json(["competitions", "topics", "show", str(tid)])
    if data is None:
        return None, err
    if not isinstance(data, dict) or "topic" not in data:
        return None, f"unexpected payload shape: {type(data).__name__}"
    dest.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    topic = data.get("topic") or {}
    comments = data.get("comments") or []
    coverage = summarize_discussion_comments(topic, comments)
    return {
        "title": (topic or {}).get("title"),
        # research_ja.py renders this into every document header and the JA
        # index. It was missing, so every rendered author read "?".
        "authorName": (topic or {}).get("authorName"),
        "votes": (topic or {}).get("votes"),
        "commentCount": (topic or {}).get("commentCount"),
        "commentsFetched": coverage["commentsFetched"],
        "commentsUnavailable": coverage["commentsUnavailable"],
        "placeholderCommentIds": coverage["placeholderCommentIds"],
        "postDate": (topic or {}).get("postDate"),
        "path": str(dest),
    }, None


# --------------------------------------------------------------------------
# notebooks + kernel comments
# --------------------------------------------------------------------------
def list_kernels(comp: str, sort: str, n: int) -> list[dict]:
    rc, out, err = kaggle(
        [
            "kernels",
            "list",
            "--competition",
            comp,
            "--sort-by",
            sort,
            "--page-size",
            str(n),
            "--csv",
        ]
    )
    if rc != 0:
        print(f"  ! kernels list ({sort}): {err.strip()[:200]}", file=sys.stderr)
    return parse_csv(out)


def list_all_kernels(
    comp: str, max_pages: int = 40, page_size: int = 50
) -> tuple[dict, str | None]:
    """Page through every public notebook for the competition."""
    seen: dict[str, dict] = {}
    for page in range(1, max_pages + 1):
        rc, out, err = kaggle(
            [
                "kernels",
                "list",
                "--competition",
                comp,
                "--sort-by",
                "dateCreated",
                "--page-size",
                str(page_size),
                "-p",
                str(page),
                "--csv",
            ]
        )
        if rc != 0:
            print(f"  ! kernels list page {page}: {err.strip()[:160]}", file=sys.stderr)
            return (
                seen,
                f"kernel enumeration stopped at page {page}: {err.strip()[:160]}",
            )
        rows = parse_csv(out)
        if not rows:
            break
        before = len(seen)
        for r in rows:
            if r.get("ref"):
                seen[r["ref"]] = r
        if len(seen) == before:
            return seen, f"kernel enumeration repeated page {page}"
        if len(rows) < page_size:
            break
    else:
        return seen, f"kernel enumeration reached safety cap ({max_pages} pages)"
    return seen, None


def list_kernel_topics(ref: str) -> tuple[list | None, str | None]:
    """Cheap probe: the comment threads on a notebook, with their counts.

    One call per notebook. It is what makes change detection correct: comments
    accumulate on their own timeline, entirely independent of when the notebook
    last ran. (Measured: a thread posted 2026-06-23 on a notebook whose
    lastRunTime is 2026-08-01.) Keying comment freshness off lastRunTime would
    mean a new comment on an older notebook is never seen -- precisely the kind
    of silent miss this tool exists to prevent.
    """
    # One probe per notebook per run means 400+ sequential calls, and Kaggle
    # answers 429 partway through: a run on 2026-09-04 recorded 131 of them
    # against this endpoint alone. A 429 is not "no comments", it is "ask
    # again", so back off and retry rather than filing an error and moving on --
    # otherwise a single burst costs a third of the corpus its comment update
    # for that day.
    return retry_on_429(lambda: kaggle_json(["kernels", "topics", "list", ref]))


def _kaggle_sdk_python() -> tuple[str | None, str | None]:
    """Find a Python interpreter containing the SDK used by the Kaggle CLI."""
    configured = os.environ.get("KAGGLE_PYTHON")
    if configured:
        return configured, None
    executable = shutil.which(KAGGLE)
    if executable:
        try:
            first_line = Path(executable).read_text(errors="ignore").splitlines()[0]
        except (OSError, IndexError):
            first_line = ""
        if first_line.startswith("#!"):
            interpreter = first_line[2:].strip().split()[0]
            if Path(interpreter).exists():
                return interpreter, None
    if importlib.util.find_spec("kaggle") is not None:
        return sys.executable, None
    return None, "could not locate the official Kaggle SDK interpreter"


def fetch_kernel_topic(topic_id: int) -> tuple[dict | None, str | None]:
    """Fetch the SDK topic model, including root ``content`` omitted by CLI JSON."""
    interpreter, err = _kaggle_sdk_python()
    if interpreter is None:
        return None, err
    helper = Path(__file__).with_name("kaggle_topic_json.py")
    try:
        proc = subprocess.run(
            [interpreter, str(helper), str(topic_id)],
            capture_output=True,
            text=True,
            timeout=300,
        )
    except subprocess.TimeoutExpired:
        return None, "timeout after 300s"
    if proc.returncode != 0:
        return None, (proc.stderr.strip() or proc.stdout.strip())[-400:]
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"SDK JSON decode: {exc}"
    if not isinstance(data, dict) or not isinstance(data.get("topic"), dict):
        return None, f"unexpected SDK payload shape: {type(data).__name__}"
    return data, None


def _comment_records(comments: list) -> list[dict]:
    """Flatten returned comments without discarding nested replies."""
    records: list[dict] = []
    for comment in comments or []:
        if not isinstance(comment, dict):
            continue
        records.append(comment)
        records.extend(_comment_records(comment.get("replies") or []))
    return records


def _has_comment_identity_or_body(record: dict) -> bool:
    return bool(
        (record.get("authorName") or "").strip()
        or (record.get("content") or "").strip()
    )


def summarize_discussion_comments(topic: dict, comments: list[dict]) -> dict:
    """Summarize reply availability for a competition discussion topic."""
    declared = as_int(topic.get("commentCount")) or 0
    records = _comment_records(comments)
    fetched = sum(_has_comment_identity_or_body(record) for record in records)
    placeholders = [
        record["id"]
        for record in records
        if not _has_comment_identity_or_body(record) and record.get("id") is not None
    ]
    return {
        "commentsFetched": fetched,
        "commentsUnavailable": max(0, declared - fetched),
        "placeholderCommentIds": placeholders,
    }


def summarize_kernel_threads(threads: list[dict]) -> dict:
    """Account for available bodies separately from upstream-declared records."""
    declared = 0
    fetched = 0
    placeholders: list[int | str] = []
    for thread in threads:
        topic = thread.get("topic") or {}
        declared += as_int(topic.get("commentCount")) or 0
        if _has_comment_identity_or_body(topic):
            fetched += 1
        elif topic.get("id") is not None:
            placeholders.append(topic["id"])
        for comment in _comment_records(thread.get("comments") or []):
            if _has_comment_identity_or_body(comment):
                fetched += 1
            elif comment.get("id") is not None:
                placeholders.append(comment["id"])
    return {
        "threads": len(threads),
        "commentCount": declared,
        "commentsFetched": fetched,
        "commentsUnavailable": max(0, declared - fetched),
        "placeholderCommentIds": placeholders,
        "schemaVersion": 2,
    }


def kernel_comment_record_is_current(
    prev: dict | None, declared: int, threads: int
) -> bool:
    """Only v2 records may skip SDK detail fetching on later runs."""
    return bool(
        prev is not None
        and as_int(prev.get("commentCount")) == declared
        and prev.get("threads") == threads
        and (as_int(prev.get("schemaVersion")) or 0) >= 2
        and not prev.get("upstreamStatus")
    )


def kernel_comment_schema_complete(records: dict) -> bool:
    """Every existing thread must have passed through the SDK detail model."""
    return all(
        (as_int(record.get("threads")) or 0) == 0
        or (as_int(record.get("schemaVersion")) or 0) >= 2
        for record in records.values()
    )


def mark_not_visible_kernel_comments(records: dict, visible_refs: set[str]) -> None:
    """Classify historical threads absent from a complete public listing."""
    for ref, record in records.items():
        if ref in visible_refs or (as_int(record.get("threads")) or 0) == 0:
            continue
        declared = as_int(record.get("commentCount")) or 0
        fetched = as_int(record.get("commentsFetched")) or 0
        record.update(
            {
                "commentsUnavailable": max(0, declared - fetched),
                "placeholderCommentIds": record.get("placeholderCommentIds") or [],
                "upstreamStatus": "not-visible",
                "schemaVersion": 2,
            }
        )


def collect_comment_limitations(topics: dict, kernel_comments: dict) -> list[dict]:
    """Build deterministic, nonblocking provenance for unavailable API content."""
    limitations: list[dict] = []
    for topic_id, record in sorted(topics.items()):
        unavailable = as_int(record.get("commentsUnavailable")) or 0
        placeholders = record.get("placeholderCommentIds") or []
        if unavailable or placeholders:
            limitations.append(
                {
                    "scope": "discussion",
                    "topicId": topic_id,
                    "type": "comment-content-unavailable",
                    "declared": as_int(record.get("commentCount")) or 0,
                    "fetched": as_int(record.get("commentsFetched")) or 0,
                    "unavailable": unavailable,
                    "placeholderCommentIds": placeholders,
                }
            )
    for ref, record in sorted(kernel_comments.items()):
        unavailable = as_int(record.get("commentsUnavailable")) or 0
        placeholders = record.get("placeholderCommentIds") or []
        upstream_status = record.get("upstreamStatus")
        if unavailable or placeholders or upstream_status:
            limitation = {
                "scope": "kernel",
                "ref": ref,
                "type": "comment-content-unavailable",
                "declared": as_int(record.get("commentCount")) or 0,
                "fetched": as_int(record.get("commentsFetched")) or 0,
                "unavailable": unavailable,
                "placeholderCommentIds": placeholders,
            }
            if upstream_status:
                limitation["upstreamStatus"] = upstream_status
            limitations.append(limitation)
    return limitations


def fetch_kernel_comments(
    ref: str, dest: Path, topics: list
) -> tuple[dict | None, str | None]:
    """Pull the full comment tree for each of a notebook's threads.

    This is the surface an earlier implementation missed entirely, reaching for
    the kagglesdk discussions client instead and under-fetching by ~4x.
    """
    if not topics:
        dest.write_text("[]")
        return {
            "threads": 0,
            "commentCount": 0,
            "commentsFetched": 0,
            "commentsUnavailable": 0,
            "placeholderCommentIds": [],
            "schemaVersion": 2,
        }, None

    threads = []
    for t in topics:
        data, terr = retry_on_429(lambda tid=int(t.get("id")): fetch_kernel_topic(tid))
        if data is None:
            return None, f"topic {t.get('id')}: {terr}"
        if data["topic"].get("commentCount") is None:
            data["topic"]["commentCount"] = t.get("commentCount")
        threads.append(data)
        time.sleep(1.0)

    dest.write_text(json.dumps(threads, indent=2, ensure_ascii=False))
    return summarize_kernel_threads(threads), None


# --------------------------------------------------------------------------
# writeups: CLI-native discovery, external body fetch
# --------------------------------------------------------------------------
def discover_writeups(disc_dir: Path) -> dict[str, str]:
    """Extract every writeup URL mentioned anywhere in the discussion corpus.

    Discovery deliberately uses only CLI-fetched material, so a writeup is never
    missed because an external service was unavailable.
    """
    found: dict[str, str] = {}
    for f in sorted(disc_dir.glob("*.json")):
        try:
            text = f.read_text(errors="ignore")
        except OSError:
            continue
        for user, slug in WRITEUP_RE.findall(text):
            found[f"{user}/{slug}"] = f"https://www.kaggle.com/writeups/{user}/{slug}"
        for comp, slug in COMPETITION_WRITEUP_RE.findall(text):
            found[f"competitions/{comp}/{slug}"] = (
                f"https://www.kaggle.com/competitions/{comp}/writeups/{slug}"
            )
    return found


# The notebook page renders its leaderboard score as prominent text -- the
# first thing a human sees on it -- but NO CLI surface exposes it: `kernels
# list` returns only ref/title/author/lastRunTime/totalVotes in every output
# format (measured on CLI 2.2.3, csv and json alike). `--sort-by
# scoreDescending` proves the API knows the score, yet it only yields an
# ordering, not the values. So the number comes from the same reader the
# writeup bodies use. The block looks like:
#
#     Public Score
#
#     32.22
#
#     Best Score
#
#     [32.22 V1](https://www.kaggle.com/code/<ref>?scriptVersionId=344341692)
#
SCORE_RE = re.compile(r"^Public Score\s*\n+\s*([-\d.]+)\s*$", re.M)
BEST_SCORE_RE = re.compile(
    r"^Best Score\s*\n+\s*\[([-\d.]+)[^\]]*\]\([^)]*scriptVersionId=(\d+)", re.M
)
RUNTIME_RE = re.compile(r"Logs\s+([\d.]+)\s+second run\s*-\s*(\w+)")

# A hydrated kernel page always carries at least one of these. Without such a
# check a reader failure and a genuinely unscored notebook are the same thing --
# an empty result -- and the manifest would record "no score" permanently for a
# notebook that actually has one. That exact conflation cost 13 documents in
# research_ja.py's has_post(); it is not repeated here.
KERNEL_PAGE_MARKERS = ("Competition Notebook", "Continue exploring", "## License")


def score_ranked_refs(comp: str, n: int = 100) -> tuple[list[str] | None, str | None]:
    """Notebook refs in Kaggle's own score order, best first.

    `kernels list --sort-by scoreDescending` is accepted by the API but the
    payload carries no score value (verified 2026-09-02: the REST record has
    ref/title/author/lastRunTime/totalVotes and nothing else). So this gives an
    ORDERING and not the numbers -- which is exactly what is needed to check the
    numbers we scraped: sort our parsed scores by this order and they must come
    out non-increasing. A parser that silently reads the wrong element on some
    page layout shows up here as an inversion instead of as a plausible number.
    """
    rows, err = kaggle_json(
        [
            "kernels",
            "list",
            "--competition",
            comp,
            "--sort-by",
            "scoreDescending",
            "--page-size",
            str(min(n, 200)),
        ]
    )
    if rows is None:
        return None, err
    return [r.get("ref") for r in rows if r.get("ref")], None


def parse_kernel_score(body: str) -> tuple[dict | None, str | None]:
    """Pull the score block out of a rendered kernel page.

    Returns (record, error). A record whose publicScore is None means the page
    hydrated but the notebook has no score (never submitted); an error means we
    could not tell, and the caller must not write a value.
    """
    if not any(m in body for m in KERNEL_PAGE_MARKERS):
        return None, f"reader returned no kernel page ({len(body)}B)"
    rec: dict = {
        "publicScore": None,
        "currentScore": None,
        "bestScore": None,
        "bestScoreVersion": None,
    }
    m = SCORE_RE.search(body)
    if m:
        rec["currentScore"] = m.group(1)
    m = BEST_SCORE_RE.search(body)
    if m:
        rec["bestScore"], rec["bestScoreVersion"] = m.group(1), m.group(2)
    # `publicScore` means the BEST score, because that is what Kaggle ranks by
    # and what the playwright route reads (kernel.bestPublicScore). The page's
    # "Public Score" line is the CURRENT version's score, which can be lower --
    # nihilisticneuralnet/...-for-t4x2 showed 10.42 current against 11.67 best.
    # Treating the two as one field put that notebook out of order against
    # Kaggle's own scoreDescending ranking, which is how this was caught.
    rec["publicScore"] = rec["bestScore"] or rec["currentScore"]
    m = RUNTIME_RE.search(body)
    if m:
        rec["runSeconds"], rec["runStatus"] = float(m.group(1)), m.group(2)
    return rec, None


def scores_via_playwright(refs, on_result, log=print) -> str | None:
    """Read notebook scores straight from Kaggle, one browser for the whole batch.

    Preferred over the reader route, for a measured reason. The reader's
    anonymous tier blocks by DOMAIN, and the block is triggered by *other
    people's* content: on 2026-09-01 every kaggle.com fetch started returning

        AbuseAlleviationError: Anonymous access to domain www.kaggle.com
        blocked until ... due to previous abuse found on
        https://www.kaggle.com/code/<someone-else>/...:
        Suspicious action: Request to local network: http://127.0.0.1:7860/

    i.e. a stranger published a notebook that tripped the reader's abuse
    heuristics and our score pass died with it. Nothing on our side could have
    prevented or predicted that. Driving the page ourselves has no such shared
    fate, sends no URL to a third party, and returns the score as a NUMBER from
    the page's own view-model instead of text we have to regex.

    `on_result(ref, rec, err)` is called per notebook so the caller can
    checkpoint; a non-None err means "could not tell", never "no score".
    Returns an error string if the browser could not start at all.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return "playwright not installed (uv sync --extra kaggle)"

    try:
        pw_ctx = sync_playwright().start()
    except Exception as e:  # noqa: BLE001
        return f"playwright failed to start: {e}"

    # One browser does NOT survive a few hundred pages: a 389-notebook pass died
    # at page 100 with `Error: write EPIPE` on the chromium driver socket, taking
    # the rest of the run with it. So the browser is recycled every CHUNK pages
    # and any driver-level failure is contained to its chunk -- refs that never
    # got a score simply stay absent from the manifest, which is what makes the
    # next run pick them up again.
    CHUNK = 40
    done = 0
    try:
        for start in range(0, len(refs), CHUNK):
            batch = refs[start : start + CHUNK]
            try:
                browser = pw_ctx.chromium.launch(headless=True)
            except Exception as e:  # noqa: BLE001
                if start == 0:
                    pw_ctx.stop()
                    return (
                        f"chromium failed to launch ({e}); "
                        "run: playwright install chromium"
                    )
                log(f"    ! chromium relaunch failed ({str(e)[:80]}); stopping early")
                break
            try:
                page = browser.new_page()
                for ref in batch:
                    grabbed: dict = {}

                    def on_response(resp, _g=grabbed):
                        if "GetKernelViewModel" in resp.url and resp.status == 200:
                            try:
                                _g["body"] = resp.json()
                            except Exception:  # noqa: BLE001, S110
                                pass

                    page.on("response", on_response)
                    try:
                        page.goto(f"https://www.kaggle.com/code/{ref}", timeout=45000)
                        page.wait_for_timeout(4000)
                    except Exception as e:  # noqa: BLE001
                        on_result(ref, None, f"page load: {str(e)[:120]}")
                        continue
                    finally:
                        try:
                            page.remove_listener("response", on_response)
                        except Exception:  # noqa: BLE001, S110
                            pass

                    data = grabbed.get("body")
                    if not data:
                        # The view-model never arrived: we do NOT know the
                        # score, which is a different thing from knowing there
                        # is none.
                        on_result(ref, None, "no GetKernelViewModel response")
                        continue

                    kernel = data.get("kernel") or {}
                    best = data.get("bestSubmissionScore") or {}
                    sub = data.get("submission") or {}
                    rec = {
                        "publicScore": _str_or_none(
                            kernel.get("bestPublicScore")
                            or best.get("scoreFormatted")
                            or sub.get("scoreFormatted")
                        ),
                        "currentScore": _str_or_none(sub.get("scoreFormatted")),
                        "bestScore": _str_or_none(best.get("scoreFormatted")),
                        "bestScoreVersion": _str_or_none(
                            best.get("kernelVersionNumber")
                        ),
                        "scoreSource": "playwright",
                    }
                    on_result(ref, rec, None)
                    done += 1
                    if done % 25 == 0:
                        log(f"    scored {done}/{len(refs)}")
            except Exception as e:  # noqa: BLE001
                # Driver died mid-chunk. Whatever this chunk already recorded is
                # checkpointed by the caller; the rest is retried next run.
                log(f"    ! browser died at {done}/{len(refs)}: {str(e)[:100]}")
            finally:
                try:
                    browser.close()
                except Exception:  # noqa: BLE001, S110
                    pass
    finally:
        try:
            pw_ctx.stop()
        except Exception:  # noqa: BLE001, S110
            pass
    return None


def _str_or_none(v):
    return None if v is None or v == "" else str(v)


def fetch_kernel_score(ref: str, api_key: str | None) -> tuple[dict | None, str | None]:
    """Fetch one notebook's public score through the Jina reader."""
    if not shutil.which("curl"):
        return None, "curl not found"
    url = f"https://www.kaggle.com/code/{ref}"
    cmd = ["curl", "-sS", "-m", "120", "-H", "x-no-cache: true", "-H", "x-timeout: 30"]
    if api_key:
        cmd += ["-H", f"Authorization: Bearer {api_key}"]
    cmd.append(f"{JINA}{url}")

    last = "unknown"
    for _attempt in range(2):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        except subprocess.TimeoutExpired:
            last = "timeout"
            time.sleep(15)
            continue
        body = p.stdout
        if "returned error 404" in body or "returned error 403" in body:
            return None, "GONE"
        if p.returncode == 0 and len(body) > 400 and "URL Source:" in body:
            rec, err = parse_kernel_score(body)
            if rec is not None:
                return rec, None
            last = err or "unparseable"
        else:
            last = (p.stderr.strip() or f"short/invalid response ({len(body)}B)")[:160]
        time.sleep(15)
    return None, last


def fetch_writeup(
    url: str, dest: Path, api_key: str | None
) -> tuple[str | None, str | None]:
    """Fetch a rendered writeup body through the Jina reader.

    The only external dependency in this tool. Kaggle serves writeups as a JS
    shell (a direct curl returns ~8KB with none of the prose), and the official
    CLI exposes no writeup surface at all, so a renderer is unavoidable here.
    """
    if not shutil.which("curl"):
        return None, "curl not found"
    cmd = ["curl", "-sS", "-m", "120", "-H", "x-no-cache: true", "-H", "x-timeout: 30"]
    if api_key:
        cmd += ["-H", f"Authorization: Bearer {api_key}"]
    cmd.append(f"{JINA}{url}")

    last = "unknown"
    for _attempt in range(3):
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=150)
        except subprocess.TimeoutExpired:
            last = "timeout"
            time.sleep(15)
            continue
        body = p.stdout
        # The reader answers 200 even when Kaggle served a 404, embedding the
        # real status in the body. Without this check a deleted writeup gets
        # saved as a ~400 byte cookie-banner stub that looks like a real fetch --
        # which is exactly what an earlier ad-hoc process did.
        if "returned error 404" in body or "returned error 403" in body:
            return None, "GONE"
        if p.returncode == 0 and len(body) > 400 and "URL Source:" in body:
            dest.write_text(body)
            return body, None
        last = (p.stderr.strip() or f"short/invalid response ({len(body)}B)")[:160]
        time.sleep(15)
    return None, last


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main() -> int:
    ap = argparse.ArgumentParser(
        description="Differential fetch of a Kaggle competition's research surface."
    )
    ap.add_argument("--comp", required=True, help="competition slug")
    ap.add_argument("--out", default="research")
    ap.add_argument(
        "--top-topics",
        type=int,
        default=0,
        help="opt-in fast path: only top-N topics instead of full enumeration "
        "(leaves a permanent blind spot; default 0 = fetch everything)",
    )
    ap.add_argument(
        "--top-notebooks",
        type=int,
        default=0,
        help="0 = enumerate all notebooks; N = top-N by votes + newest",
    )
    ap.add_argument("--skip-notebooks", action="store_true")
    ap.add_argument(
        "--skip-comments",
        action="store_true",
        help="skip kernel comments (the slowest stage)",
    )
    ap.add_argument("--skip-writeups", action="store_true")
    ap.add_argument(
        "--skip-scores",
        action="store_true",
        help="skip notebook public scores (one reader fetch per changed notebook)",
    )
    ap.add_argument(
        "--score-via-reader",
        action="store_true",
        help="force the r.jina.ai route for scores instead of driving the page "
        "(the reader's anonymous tier blocks kaggle.com domain-wide when any "
        "user's notebook trips its abuse heuristics -- measured 2026-09-01)",
    )
    ap.add_argument(
        "--score-limit",
        type=int,
        default=0,
        help="0 = no cap; N = at most N score fetches this run, highest votes first",
    )
    ap.add_argument(
        "--writeup-refresh-days",
        type=int,
        default=7,
        help="re-fetch known writeup bodies this often to catch edits",
    )
    ap.add_argument("--sleep", type=float, default=DEFAULT_SLEEP)
    ap.add_argument("--full", action="store_true", help="ignore manifest, re-pull all")
    ap.add_argument(
        "--audit",
        action="store_true",
        help="report coverage vs manifest and exit without fetching",
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--jina-key", default=None, help="optional JINA_API_KEY for a higher rate limit"
    )
    ap.add_argument(
        "--now",
        default=None,
        help="ISO date override for reproducible runs (default: today)",
    )
    a = ap.parse_args()

    if a.audit and a.top_topics:
        print("error: --audit requires full topic enumeration; remove --top-topics")
        return 1

    import os
    from datetime import date, timedelta

    today = date.fromisoformat(a.now) if a.now else date.today()
    jina_key = a.jina_key or os.environ.get("JINA_API_KEY")

    out = Path(a.out)
    nb_dir, disc_dir = out / "notebooks", out / "discussions"
    kc_dir, wu_dir = out / "kernel_comments", out / "writeups"
    for d in (nb_dir, disc_dir, kc_dir, wu_dir):
        d.mkdir(parents=True, exist_ok=True)
    manifest_path = out / "manifest.json"

    disk = {}
    if manifest_path.exists():
        try:
            disk = json.loads(manifest_path.read_text())
        except json.JSONDecodeError:
            print("! manifest.json unreadable; starting fresh", file=sys.stderr)

    if not a.full:
        manifest = disk
    else:
        # --full re-pulls from scratch, but the manifest is written back as a
        # whole file. Sections this run is NOT re-fetching must be carried over
        # or they are erased -- including the writeup `gone` / `lastError`
        # markers, whose whole purpose is to stop the daily job re-reporting
        # writeups that were deleted upstream.
        manifest = {}
        if a.skip_notebooks or a.skip_comments:
            manifest["kernel_comments"] = disk.get("kernel_comments", {})
        if a.skip_notebooks:
            manifest["notebooks"] = disk.get("notebooks", {})
        else:
            # The source pull is being redone, but a score is not part of the
            # pull -- it is an observation that cost a page load each and cannot
            # be recovered for a notebook that has since been deleted. Carry the
            # score fields across rather than re-scraping 400 pages, or worse,
            # silently dropping the ones that are no longer reachable.
            kept = {}
            for ref, prev in (disk.get("notebooks") or {}).items():
                sub = {k: prev[k] for k in SCORE_FIELDS if k in prev}
                if sub:
                    kept[ref] = sub
            if kept:
                manifest["notebooks"] = kept
                print(f"  --full: kept score fields for {len(kept)} notebooks")
        if a.skip_writeups:
            manifest["writeups"] = disk.get("writeups", {})
        carried = [
            k for k in ("notebooks", "kernel_comments", "writeups") if k in manifest
        ]
        if carried:
            print(f"  --full: carrying over skipped sections {carried}")

    m_nb = manifest.setdefault("notebooks", {})
    m_tp = manifest.setdefault("topics", {})
    m_kc = manifest.setdefault("kernel_comments", {})
    m_wu = manifest.setdefault("writeups", {})
    errors: list[str] = []
    warnings: list[str] = []
    wu_gone: list[str] = []
    kc_changed: list[str] = []
    scored: list[str] = []
    deferred_scores = 0

    # Upgrade cached discussion metadata without another network call. Older
    # manifests counted empty API placeholders as fetched merely because an id
    # existed; the raw payload lets us separate available bodies from those
    # upstream placeholders deterministically.
    for record in m_tp.values():
        path = Path(record.get("path") or "")
        if not path.exists():
            continue
        try:
            payload = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue
        coverage = summarize_discussion_comments(
            payload.get("topic") or {}, payload.get("comments") or []
        )
        if coverage["commentsUnavailable"] or coverage["placeholderCommentIds"]:
            record.update(coverage)

    # ---- enumerate discussion topics (ALL of them, by default) ----
    print(f"enumerating topics for {a.comp} ...")
    topics, enum_err = (
        list_top_topics(a.comp, a.top_topics)
        if a.top_topics
        else list_all_topics(a.comp)
    )
    if enum_err:
        # Loud, and fatal to the run's exit status: everything downstream is
        # computed against a list we know is incomplete.
        errors.append(enum_err)
    print(f"  {len(topics)} topics visible on Kaggle, {len(m_tp)} tracked in manifest")

    missing = sorted(set(topics) - set(m_tp))
    if a.audit:
        audit_failed = bool(enum_err or missing)
        print(f"\n=== coverage audit: {a.comp} ===")
        print(f"topics on Kaggle : {len(topics)}")
        print(f"tracked          : {len(m_tp)}")
        print(f"NEVER FETCHED    : {len(missing)}")
        for t in missing[:40]:
            r = topics[t]
            title = (r.get("title") or "")[:64]
            votes = as_int(r.get("votes"))
            ccount = as_int(r.get("commentCount"))
            print(
                f"  {t}  votes={'?' if votes is None else votes:>3} "
                f"comments={'?' if ccount is None else ccount:>3}  {title}"
            )
        if len(missing) > 40:
            print(f"  ... and {len(missing) - 40} more")
        unknown_short = [
            (k, v)
            for k, v in m_tp.items()
            if as_int(v.get("commentCount")) is not None
            and (as_int(v.get("commentsFetched")) or 0) < as_int(v["commentCount"])
            and "commentsUnavailable" not in v
        ]
        known_unavailable = [
            (k, v)
            for k, v in m_tp.items()
            if (as_int(v.get("commentsUnavailable")) or 0) > 0
        ]
        print(f"\nUNKNOWN comment-count shortfalls: {len(unknown_short)}")
        audit_failed = audit_failed or bool(unknown_short)
        for k, v in unknown_short[:20]:
            print(f"  {k}: got {v.get('commentsFetched')} of {v['commentCount']}")
        print(
            "topics with API-declared content unavailable: "
            f"{len(known_unavailable)} (nonblocking; recorded in limitations)"
        )
        wu_known = len(m_wu)
        print(f"\nwriteups tracked : {wu_known}")

        # ---- notebook scores ----
        scored_nb = {
            k: v.get("publicScore")
            for k, v in m_nb.items()
            if v.get("publicScore") is not None
        }
        no_score = sum(
            1
            for v in m_nb.values()
            if "publicScore" in v and v.get("publicScore") is None
        )
        print(
            f"\nnotebooks with a score : {len(scored_nb)}"
            f"  (checked and unscored: {no_score},"
            f"  never checked: {len(m_nb) - len(scored_nb) - no_score})"
        )
        ranked, rerr = score_ranked_refs(a.comp, 100)
        if ranked is None:
            print(f"  ! could not fetch Kaggle's score ordering: {rerr}")
            audit_failed = True
        else:
            seq = [(r, scored_nb[r]) for r in ranked if r in scored_nb]
            inversions = [
                (seq[i][0], seq[i][1], seq[i + 1][0], seq[i + 1][1])
                for i in range(len(seq) - 1)
                if _as_float(seq[i][1]) is not None
                and _as_float(seq[i + 1][1]) is not None
                and _as_float(seq[i][1]) < _as_float(seq[i + 1][1])
            ]
            print(
                f"  cross-check vs Kaggle's scoreDescending order: "
                f"{len(seq)} comparable, {len(inversions)} inversion(s)"
            )
            for a_ref, a_sc, b_ref, b_sc in inversions[:10]:
                print(f"    ! {a_ref}={a_sc} ranked above {b_ref}={b_sc}")
            audit_failed = audit_failed or bool(inversions)
            if not inversions and seq:
                print("    (parsed scores agree with Kaggle's own ranking)")
        return 1 if audit_failed else 0

    # ---- fetch changed topics ----
    tp_new, tp_upd = [], []
    for tid, t in sorted(topics.items()):
        prev = m_tp.get(tid)
        cc = t.get("commentCount")
        changed = prev is None or str(prev.get("commentCount")) != str(cc)
        if not changed:
            continue
        (tp_new if prev is None else tp_upd).append(tid)
        if a.dry_run:
            continue
        rec, err = fetch_topic(tid, disc_dir / f"{tid}.json")
        if rec is None:
            errors.append(f"topic {tid}: {err}")
            continue
        m_tp[tid] = rec
        time.sleep(a.sleep)

    # ---- notebooks ----
    nb_new, nb_upd = [], []
    if not a.skip_notebooks:
        if a.top_notebooks:
            kernels = {
                k["ref"]: k for k in list_kernels(a.comp, "voteCount", a.top_notebooks)
            }
            for k in list_kernels(a.comp, "dateCreated", max(3, a.top_notebooks // 2)):
                kernels.setdefault(k["ref"], k)
        else:
            kernels, kernel_enum_err = list_all_kernels(a.comp)
            if kernel_enum_err:
                errors.append(kernel_enum_err)
            else:
                mark_not_visible_kernel_comments(m_kc, set(kernels))
        print(f"  {len(kernels)} notebooks visible, {len(m_nb)} tracked")

        for ref, k in sorted(kernels.items()):
            prev = m_nb.get(ref)
            changed = prev is None or prev.get("lastRunTime") != k.get("lastRunTime")
            if not changed:
                continue
            (nb_new if prev is None else nb_upd).append(ref)
            if a.dry_run:
                continue
            dest = nb_dir / safe_name(ref)
            dest.mkdir(parents=True, exist_ok=True)
            rc, o, e = kaggle(["kernels", "pull", ref, "-p", str(dest)])
            if rc == 0:
                m_nb[ref] = {
                    "title": k.get("title"),
                    "author": k.get("author"),
                    "votes": k.get("totalVotes"),
                    "lastRunTime": k.get("lastRunTime"),
                    "path": str(dest),
                }
            else:
                errors.append(f"kernels pull {ref}: {e.strip()[:160]}")
            # The pull loop had no spacing at all. On a first run that fires
            # 300+ back-to-back requests -- the same sustained-sequential
            # pattern that 429s the topic endpoint. A failed pull is recoverable
            # (the ref never enters the manifest, so the next run retries it),
            # but a run that trips the limit early leaves an empty directory per
            # remaining notebook and an errors list long enough to be useless.
            time.sleep(a.sleep / 4)

        # ---- notebook public scores (reader; no CLI surface exposes them) ----
        #
        # Freshness is keyed off lastRunTime: a score only changes when the
        # notebook is re-run and re-submitted. So the expensive first pass costs
        # one reader fetch per notebook, and every run after it costs one per
        # notebook that actually moved.
        #
        # Ordered by votes so that --score-limit, when set, spends the budget on
        # the notebooks anyone is actually reading.
        if not a.skip_scores and not a.dry_run:
            need = [
                ref
                for ref in kernels
                if a.full
                or "publicScore" not in (m_nb.get(ref) or {})
                or (m_nb.get(ref) or {}).get("scoredAtRunTime")
                != kernels[ref].get("lastRunTime")
            ]
            need.sort(key=lambda r: -(as_int(kernels[r].get("totalVotes")) or 0))
            if a.score_limit:
                deferred_scores = max(0, len(need) - a.score_limit)
                need = need[: a.score_limit]
            print(f"  scoring {len(need)} notebooks (of {len(kernels)})")
            ledger_path = out / "scores.csv"
            ledger_last = load_score_ledger(ledger_path)
            observed_at = a.now or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

            def record_score(ref, rec, err):
                # Checkpoint as we go. The first score pass is one page per
                # notebook -- 400+ notebooks is over half an hour -- and the
                # manifest used to be written only at the very end, so a run
                # killed at minute 39 threw away all 39 minutes and the next run
                # started from zero. Measured, not hypothetical.
                if rec is None:
                    errors.append(f"kernel score {ref}: {err}")
                    return
                entry = m_nb.setdefault(ref, {})
                entry.update(rec)
                entry["scoredAtRunTime"] = kernels[ref].get("lastRunTime")
                # Append-only ledger: one line the first time a score is seen and
                # one more each time it changes. Never a daily dump of every
                # notebook, so the file stays a readable history of what moved.
                new_score = rec.get("publicScore") or ""
                if ledger_last.get(ref, "__unseen__") != new_score:
                    append_score_observation(
                        ledger_path,
                        {
                            "observedAt": observed_at,
                            "ref": ref,
                            "publicScore": new_score,
                            "bestScoreVersion": rec.get("bestScoreVersion") or "",
                            "lastRunTime": kernels[ref].get("lastRunTime") or "",
                            "votes": kernels[ref].get("totalVotes") or "",
                            "title": (kernels[ref].get("title") or "").replace(
                                "\n", " "
                            ),
                        },
                    )
                    ledger_last[ref] = new_score
                if rec.get("publicScore") is not None:
                    scored.append(ref)
                if len(scored) % 25 == 0:
                    save_manifest(manifest_path, manifest)

            pw_err = None
            if not a.score_via_reader:
                pw_err = scores_via_playwright(need, record_score)
                if pw_err:
                    print(f"  ! playwright unavailable ({pw_err}); using the reader")
            if a.score_via_reader or pw_err:
                for ref in need:
                    rec, err = fetch_kernel_score(ref, jina_key)
                    if rec is not None:
                        rec["scoreSource"] = "reader"
                    record_score(ref, rec, err)
                    time.sleep(JINA_SLEEP)

        # ---- kernel comments (official CLI, with count verification) ----
        #
        # Freshness is keyed off the notebook's own comment count, NOT its
        # lastRunTime: the two move independently, so a new comment on an
        # untouched notebook must still be picked up. That costs one cheap
        # `topics list` call per notebook per run; the expensive `topics show`
        # only runs when the count actually moved.
        if not a.skip_comments and not a.dry_run:
            for ref in sorted(kernels):
                prev = m_kc.get(ref)
                topics_l, err = list_kernel_topics(ref)
                if topics_l is None:
                    errors.append(f"kernel topics list {ref}: {err}")
                    continue
                declared = sum(as_int(t.get("commentCount")) or 0 for t in topics_l)
                if (
                    kernel_comment_record_is_current(prev, declared, len(topics_l))
                    and not a.full
                ):
                    time.sleep(a.sleep / 4)
                    continue
                rec, err = fetch_kernel_comments(
                    ref, kc_dir / f"{safe_name(ref)}.json", topics_l
                )
                if rec is None:
                    errors.append(f"kernel comments {ref}: {err}")
                    continue
                m_kc[ref] = rec
                kc_changed.append(ref)
                time.sleep(1.0)

    # ---- writeups: discover via CLI corpus, fetch bodies via Jina ----
    wu_new, wu_changed = [], []
    if not a.skip_writeups:
        discovered = discover_writeups(disc_dir)
        print(
            f"  {len(discovered)} writeup URLs referenced in the discussion corpus, "
            f"{len(m_wu)} tracked"
        )
        stale_before = today - timedelta(days=a.writeup_refresh_days)
        for key, url in sorted(discovered.items()):
            prev = m_wu.get(key)
            if prev is None:
                wu_new.append(key)
            else:
                if prev.get("gone") and not a.full:
                    continue  # deleted upstream; nothing to re-fetch
                try:
                    last = date.fromisoformat((prev.get("fetched") or "")[:10])
                except ValueError:
                    last = date.min
                if last > stale_before and not a.full:
                    continue
            if a.dry_run:
                continue
            dest = wu_dir / f"{safe_name(key)}.md"
            body, err = fetch_writeup(url, dest, jina_key)
            if err == "GONE":
                # Deleted upstream. Terminal state: record it once so the daily
                # job stops re-reporting it, and keep any body we fetched before.
                m_wu.setdefault(key, {"url": url})["gone"] = today.isoformat()
                wu_gone.append(key)
                continue
            if body is None:
                # Detection already succeeded and is recorded; only the body is
                # missing, and it will be retried on the next run.
                errors.append(f"writeup {key}: {err}")
                m_wu.setdefault(key, {"url": url})["lastError"] = err
                continue
            digest = sha(body)
            if prev and prev.get("sha") and prev["sha"] != digest:
                wu_changed.append(key)
            # Full replace, which is what clears any previous lastError/gone
            # marker: a writeup that fetched cleanly is no longer in either state.
            m_wu[key] = {
                "url": url,
                "sha": digest,
                "bytes": len(body),
                "fetched": today.isoformat(),
                "path": str(dest),
            }
            time.sleep(JINA_SLEEP)

    if not a.dry_run:
        manifest["errors"] = errors
        manifest["warnings"] = warnings
        manifest["limitations"] = collect_comment_limitations(m_tp, m_kc)
        if kernel_comment_schema_complete(m_kc):
            manifest["commentSchemaVersion"] = 2
        else:
            manifest.pop("commentSchemaVersion", None)
        manifest["lastRun"] = today.isoformat()
        save_manifest(manifest_path, manifest)

    # ---- summary (parsed by the daily job for the PR body) ----
    print(f"\n=== {a.comp} ===")
    print(f"topics:     {len(tp_new)} new, {len(tp_upd)} updated (tracked {len(m_tp)})")
    print(f"notebooks:  {len(nb_new)} new, {len(nb_upd)} updated (tracked {len(m_nb)})")
    print(
        f"scores:     {len(scored)} notebooks scored this run"
        + (f", {deferred_scores} deferred by --score-limit" if deferred_scores else "")
        + "\n"
        f"comments:   {len(kc_changed)} notebooks with new/changed comments "
        f"(tracked {len(m_kc)})"
    )
    print(
        f"writeups:   {len(wu_new)} new, {len(wu_changed)} edited (tracked {len(m_wu)})"
    )
    if tp_new:
        print("  new topics:", ", ".join(tp_new[:15]))
    if wu_new:
        print("  new writeups:", ", ".join(wu_new[:10]))
    if wu_changed:
        print("  EDITED writeups:", ", ".join(wu_changed[:10]))
    if wu_gone:
        print("  deleted upstream (404):", ", ".join(wu_gone[:10]))
    if warnings:
        print(f"\n! {len(warnings)} count mismatches (possible silent under-fetch):")
        for w in warnings[:10]:
            print(f"    {w}")
    limitations = collect_comment_limitations(m_tp, m_kc)
    if limitations:
        unavailable = sum(item.get("unavailable", 0) for item in limitations)
        placeholders = sum(
            len(item.get("placeholderCommentIds") or []) for item in limitations
        )
        print(
            f"\nnotes: {unavailable} declared comments and {placeholders} API "
            "placeholders have no public body (recorded under limitations)"
        )
    if errors:
        print(f"\n! {len(errors)} errors:")
        for e in errors[:10]:
            print(f"    {e}")
    if a.dry_run:
        print("(dry-run: nothing fetched)")
    # Non-zero only on hard errors; count mismatches are surfaced, not fatal.
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
