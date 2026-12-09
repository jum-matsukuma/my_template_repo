#!/bin/bash
# Daily Japanese translation layer for the fetched research corpus.
#
# Two layers, same shape as factcheck.sh:
#   1. a plain script (research_ja.py prep) that renders the selected threads to
#      markdown, downloads their figures, and glues the reply thread onto the end
#      of the body -- no model involved
#   2. a bounded headless agent, invoked ONCE PER DOCUMENT, that translates one
#      English file into one Japanese file and nothing else
#
# One agent per document rather than one agent for the batch: a translation run
# that dies at document 30 of 48 should keep the 29 finished translations, and a
# per-document turn budget is the only bound that actually holds -- a single
# agent asked to translate a batch will silently start summarizing when it runs
# low on turns, which is the one failure this whole job exists to avoid.
#
# WHY THE JAPANESE SIDE IS SEGREGATED: a translation is a lossy derivative. An
# agent that cites it inherits a translator's paraphrase instead of what the
# author wrote, and nothing downstream announces the substitution. So agents
# read research/rendered/ (English), humans read docs/research-ja/ (Japanese),
# and .claude/settings.json puts the latter behind an `ask` rule so this is
# mechanical rather than a convention people remember. Note what that gates: an
# agent choosing to read a translation by itself, not a human asking it to.
# Unattended runs have no approver, so they are refused.
set -uo pipefail

# shellcheck source=/dev/null
source "${CONF:?run via run-daily.sh}"

: "${REPO:?ops.conf must set REPO}"
: "${COMP:?ops.conf must set COMP}"
: "${PREFIX:?ops.conf must set PREFIX}"
cd "$REPO" || exit 1

# Opt-in: this is the only daily job that spends model tokens per document.
if [ "${TRANSLATE_ENABLED:-0}" != "1" ]; then
  echo "[translate] TRANSLATE_ENABLED is not 1 in ops.conf; nothing to do"
  exit 0
fi

OUT_DIR="${OUT_DIR:-research}"
JA_DIR="${JA_DIR:-docs/research-ja}"
TRANSLATE_ARGS="${TRANSLATE_ARGS:-}"
MAX_PER_RUN="${TRANSLATE_MAX_PER_RUN:-20}"
PREP_LIMIT="${TRANSLATE_PREP_LIMIT:-80}"
TRANSLATE_PATHS="${TRANSLATE_PATHS:-$JA_DIR $OUT_DIR/rendered $OUT_DIR/assets $OUT_DIR/.jina_raw $OUT_DIR/translate_manifest.json}"
OPS_DIR="${OPS_DIR:-$REPO/.claude/ops}"
PROMPT_FILE="$OPS_DIR/translate-prompt.md"

[ -f "$PROMPT_FILE" ] || { echo "[translate] missing $PROMPT_FILE"; exit 1; }
[ -n "${JINA_API_KEY:-}" ] && export JINA_API_KEY

TOOL="scripts/research_ja.py"
[ -f "$TOOL" ] || TOOL="kaggle-template/scripts/research_ja.py"
[ -f "$TOOL" ] || { echo "[translate] no research_ja.py found under $REPO"; exit 1; }

if ! command -v claude >/dev/null 2>&1; then
  echo "[translate] claude CLI not on PATH; translation cannot run"
  exit 1
fi

# --- branch FIRST, then render and translate -------------------------------
# Same reasoning as factcheck.sh: `git checkout -b X` with no start point
# branches from whatever is checked out, which overnight is often somebody's
# feature branch, and a dirty tree makes `git add` unable to tell the job's
# output from a human's work in progress.
# shellcheck disable=SC2086
if [ -n "$(git status --porcelain -- $TRANSLATE_PATHS 2>/dev/null)" ]; then
  echo "[translate] $TRANSLATE_PATHS already has uncommitted changes; refusing to run"
  exit 1
fi

ORIG_BRANCH="$(git rev-parse --abbrev-ref HEAD)"
if [ "$ORIG_BRANCH" = "HEAD" ]; then
  echo "[translate] detached HEAD (interrupted rebase?); refusing to run"
  exit 1
fi

DATE="$(date +%F)"
# Follow the configured research base, otherwise the remote default branch.
BASE="${BASE_BRANCH:-}"
if [ -z "$BASE" ]; then
  BASE="$(git symbolic-ref --short refs/remotes/origin/HEAD 2>/dev/null | sed 's|^origin/||')"
  BASE="${BASE:-main}"
fi
git rev-parse --verify -q "origin/$BASE" >/dev/null \
  || { echo "[ops] origin/$BASE does not exist (set BASE_BRANCH in ops.conf)"; exit 1; }
BRANCH="ops/translate-${PREFIX}-$DATE"

# A week of daily translations belongs in one reviewable thread, not seven
# abandoned PRs -- so extend an open one if it exists.
EXISTING=""
if command -v gh >/dev/null 2>&1; then
  EXISTING="$(gh pr list --state open --limit 100 --json headRefName \
                --jq "[.[].headRefName | select(startswith(\"ops/translate-${PREFIX}-\"))][0] // empty" \
                2>/dev/null || true)"
fi
[ -n "$EXISTING" ] && BRANCH="$EXISTING"

CREATED_BRANCH=0
restore_branch() {
  local rc=$?
  if [ "$(git rev-parse --abbrev-ref HEAD)" != "$ORIG_BRANCH" ]; then
    git checkout -q "$ORIG_BRANCH" 2>/dev/null && echo "[translate] restored branch $ORIG_BRANCH"
    if [ "$CREATED_BRANCH" = "1" ] && \
       [ -z "$(git rev-list "origin/$BASE..$BRANCH" 2>/dev/null)" ]; then
      git branch -q -D "$BRANCH" 2>/dev/null && echo "[translate] removed empty $BRANCH"
    fi
  fi
  exit "$rc"
}
trap restore_branch EXIT

if git show-ref --verify --quiet "refs/heads/$BRANCH"; then
  git checkout -q "$BRANCH" || exit 1
elif git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
  git checkout -q -b "$BRANCH" "origin/$BRANCH" || exit 1
  CREATED_BRANCH=1
else
  # No bare fallback: `git checkout -b "$BRANCH"` with no start point
  # branches from whatever HEAD happens to be at 03:00, i.e. the
  # developer's feature branch, and the draft PR then carries all of
  # that WIP. Refuse instead, the way factcheck.sh already does.
  git checkout -q -b "$BRANCH" "origin/$BASE" 2>/dev/null \
    || { echo "[translate] cannot branch from origin/$BASE"; exit 1; }
  CREATED_BRANCH=1
fi

# An open translation PR can outlive several merged research updates. Refresh
# its source corpus before calculating pending documents; stop on conflicts.
if ! git merge --no-edit "origin/$BASE"; then
  git merge --abort 2>/dev/null || true
  echo "[translate] cannot merge origin/$BASE; resolve the translation branch"
  exit 1
fi

# --- layer 1: deterministic render (body + figures + comment thread) --------
echo "[translate] rendering translatable sources"
# shellcheck disable=SC2086
python3 "$TOOL" prep --comp "$COMP" --out "$OUT_DIR" --docs "$JA_DIR" \
  --limit "$PREP_LIMIT" $TRANSLATE_ARGS 2>&1 | tail -20
# Kept so the run does not report success after a render that partly failed;
# run-daily.sh only stamps the day complete on rc=0, so a retry can still run.
PREP_RC=${PIPESTATUS[0]}
JOB_RC=$PREP_RC
FAILED=0

PENDING=""
if [ "$PREP_RC" -eq 0 ]; then
  PENDING="$(python3 "$TOOL" pending --out "$OUT_DIR" --docs "$JA_DIR" \
               --porcelain --limit "$MAX_PER_RUN")" || exit 1
fi

if [ -z "$PENDING" ]; then
  echo "[translate] every rendered document already has a current translation"
else
  # --- layer 2: one bounded agent per document ------------------------------
  # No Bash and no Task: it reads one English file and writes one Japanese file.
  # Read on $JA_DIR goes through permissions.ask, so an unattended agent cannot
  # read an existing translation -- and Write refuses to overwrite a file the
  # agent has not read. The existing file therefore has to go, but it is moved
  # aside rather than deleted: an agent that fails (max-turns, error, empty
  # write) would otherwise leave a good translation destroyed AND have the
  # deletion staged into the nightly commit by `git add -A` below.
  mkdir -p "$JA_DIR"
  N=0
  while IFS=$'\t' read -r KEY SRC DEST; do
    [ -n "$KEY" ] || continue
    N=$((N + 1))
    echo "[translate] ($N) $KEY"
    BACKUP=""
    if [ -s "$DEST" ]; then
      BACKUP="$(mktemp)"
      mv "$DEST" "$BACKUP"
    else
      rm -f "$DEST"
    fi
    PROMPT="$(sed -e "s|@@SRC@@|$SRC|g" -e "s|@@DEST@@|$DEST|g" "$PROMPT_FILE")"
    claude -p "$PROMPT" \
      --permission-mode acceptEdits \
      --allowedTools Read Grep Glob Write \
      --disallowedTools Bash Task WebSearch WebFetch \
      --max-turns 30 \
      --add-dir "$REPO" </dev/null 2>&1 | tail -5
    AGENT_RC=${PIPESTATUS[0]}
    # </dev/null matters: without it the agent inherits the here-string feeding
    # this while-loop, consumes the remaining pending lines as its own stdin,
    # and the loop silently translates exactly one document per run.
    if [ "$AGENT_RC" -eq 0 ] && [ -s "$DEST" ] && \
       python3 "$TOOL" mark --out "$OUT_DIR" --docs "$JA_DIR" --key "$KEY" >/dev/null; then
      echo "[translate]     wrote $DEST"
      [ -n "$BACKUP" ] && rm -f "$BACKUP"
    else
      FAILED=1
      rm -f "$DEST"
      if [ -n "$BACKUP" ]; then
        mv "$BACKUP" "$DEST"
        echo "[translate]     FAILED: agent wrote nothing; restored previous $DEST"
      else
        echo "[translate]     FAILED: $DEST was not written (will retry next run)"
      fi
    fi
  done <<< "$PENDING"
  # Commit completed documents so the next run starts clean, but report the
  # batch as failed so run-daily.sh does not stamp it complete.
  [ "$FAILED" -eq 0 ] || JOB_RC=1
fi

# --- index + optional HTML export ------------------------------------------
if [ "$JOB_RC" -eq 0 ]; then
  python3 "$TOOL" index --comp "$COMP" --out "$OUT_DIR" --docs "$JA_DIR" 2>&1 | tail -3
  [ "${PIPESTATUS[0]}" -eq 0 ] || exit 1
fi

HTML_DIR="${TRANSLATE_HTML_DIR:-$HOME/Downloads/${PREFIX}-research-ja}"
if [ "$JOB_RC" -eq 0 ] && [ "${TRANSLATE_HTML:-1}" = "1" ]; then
  python3 "$TOOL" html --out "$OUT_DIR" --docs "$JA_DIR" --dest "$HTML_DIR" 2>&1 | tail -2
  [ "${PIPESTATUS[0]}" -eq 0 ] || exit 1
fi

# --- commit; the agent has no Bash by design -------------------------------
# `git diff` alone compares the worktree to the INDEX, so work this job already
# staged reads as "no changes" and never gets committed. Compare against HEAD.
# shellcheck disable=SC2086
if git diff --quiet HEAD -- $TRANSLATE_PATHS 2>/dev/null \
   && [ -z "$(git ls-files --others --exclude-standard -- $TRANSLATE_PATHS 2>/dev/null)" ]; then
  echo "[translate] no changes to commit"
else
  # Optional paths such as assets may never have existed in a text-only corpus.
  # Include present paths and tracked deletions, and exclude unrelated staging.
  COMMIT_PATHS=()
  for item in $TRANSLATE_PATHS; do
    if [ -n "$(git ls-files --cached --others --exclude-standard -- "$item")" ]; then
      COMMIT_PATHS+=("$item")
    fi
  done
  git add -A -- "${COMMIT_PATHS[@]}" || exit 1
  git commit -q -m "docs(research-ja): daily translation $DATE [launchd]" \
    -- "${COMMIT_PATHS[@]}" || exit 1
fi

# Always retry publishing existing local commits after a failed push, even if
# this run generated no new bytes.
if [ -z "$(git rev-list "origin/$BASE..HEAD")" ]; then
  echo "[translate] no translation commits to publish"
  exit "$JOB_RC"
fi
if ! git push -q -u origin "$BRANCH"; then
  echo "[translate] push failed (commit is local on $BRANCH)"
  exit 1
fi
echo "[translate] pushed to $BRANCH"

STATUS="$(python3 "$TOOL" pending --out "$OUT_DIR" --docs "$JA_DIR" 2>&1 | head -12)"
if command -v gh >/dev/null 2>&1; then
  BODY_FILE="$(mktemp)"
  {
    printf '%s\n' "Kaggle公開情報の日本語全訳（本文・返信・図）。"
    printf '\n%s\n' "索引: $JA_DIR/README.md"
    printf '%s\n' "HTML: $HTML_DIR/index.html"
    printf '%s\n' "原文: $OUT_DIR/rendered/ （分析時はこちらを参照）"
    printf '%s\n' "出典・著者情報を保持。翻訳と原図の権利は原著者に帰属する。"
    printf '\n```\n%s\n```\n' "$STATUS"
  } > "$BODY_FILE"
  if ! gh pr view "$BRANCH" >/dev/null 2>&1; then
    if gh pr create --draft --base "$BASE" \
        --title "docs(research-ja): $COMP 日本語訳" --body-file "$BODY_FILE"; then
      echo "[translate] draft PR opened"
    else
      echo "[translate] PR creation failed; next run will retry"
      JOB_RC=1
    fi
  else
    if ! gh pr comment "$BRANCH" --body-file "$BODY_FILE"; then
      echo "[translate] PR status update failed"
      JOB_RC=1
    fi
  fi
  rm -f "$BODY_FILE"
fi

# A render that failed part way must not mark the day complete, or the retry
# never runs and the gap is invisible.
exit "$JOB_RC"
