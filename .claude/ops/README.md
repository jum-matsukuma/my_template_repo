# Unattended daily jobs (`.claude/ops/`)

Scheduled jobs that fetch competition research and fact-check your docs, then
publish the result as a **draft PR** so nothing lands on a branch you rely on
without review.

## Setup

```bash
cd .claude/ops
cp ops.conf.example ops.conf     # fill in REPO, COMP, PREFIX, STOP_DATE
./install.sh                     # registers the LaunchAgents
launchctl list | grep <PREFIX>   # verify
```

Removal, which you should do the day the competition ends:

```bash
./uninstall.sh
```

## What runs

| job | default time | what it does |
|---|---|---|
| `research` | 03:03 | CLI/SDK取得 → 原文・返信・図の保存 → draft PR |
| `translate` | 04:04 | 日本語全訳 → 索引・HTML → draft PR（任意導入） |
| `factcheck` | 05:05 | deterministic ground truth → scoped agent → commit |

`run-daily.sh <job>` is the entry point for these jobs; it dispatches to `<job>.sh`.
Add your own job by dropping in a `myjob.sh` and adding it to `JOBS` in
`install.sh`.

## Why launchd, and not an in-session scheduler

A schedule owned by a chat session is a schedule that fails quietly. Session
schedulers expire (typically after 7 days) and **duplicate across concurrent
sessions**, so two sessions each fetch, each commit, and each push. launchd is
one per machine, survives session restarts and reboots, and is inspectable with
`launchctl list`.

The design rule that follows: **sessions hold no schedule at all.** Jobs publish
through git; sessions pick results up with a pull.

Caveat: LaunchAgents only fire while the user is logged in, because they need
keychain access for the Kaggle and GitHub credentials.

## Safety properties

These exist because each one has a matching failure story.

- **Repository lock.** All jobs share one atomic lockdir. A live holder is
  never reclaimed based on elapsed time; research and translation cannot
  checkout different branches concurrently. A busy job makes the other skip.
- **Per-day dedup.** A `.state-<job>` file holds the last completed date, so a
  manual run plus the scheduled run does not double-commit.
- **Sync in first.** `git pull --rebase --autostash` before doing anything,
  which absorbs whatever your interactive sessions pushed overnight.
- **Auto-stop.** Past `STOP_DATE` the runner boots out its own LaunchAgents and
  deletes the plists. A job that outlives its competition is a job you will
  forget to turn off.
- **No agent in the fetch path.** `research.sh` is a plain script. Judgement
  belongs in a session where you can see it, not in a 3am cron.
- **The factcheck agent has no Bash and no Task.** It reads, searches and
  edits. It cannot run training code, submit, or spawn subagents. The wrapper
  does the git work, where it is auditable.

## The PR flow

When the fetch finds a diff, `research.sh` commits to `ops/research-YYYY-MM-DD`
and opens a **draft** PR. If an `ops/research-*` PR is already open, it pushes
to that branch instead and appends the run summary as a comment — a week of
fetches becomes one reviewable thread, not seven abandoned PRs. No diff means no
PR at all.

## Reading the PR

The run summary is in the PR body. The section worth your attention is
**warnings**:

```
! 1 count mismatches (possible silent under-fetch):
    kernel foo/bar: fetched 3 of 4 comments
```

That means Kaggle reports more comments than the fetcher retrieved. Usually it
is a deleted comment. Occasionally it is the fetcher losing content, which is
exactly the failure that motivated the check — an earlier tool returned 15
comments where Kaggle showed 64, and nothing announced it.

## 原文・返信・図と日本語訳

researchジョブは既定で `research_ja.py prep` も実行し、原文Markdown・図・
Readerの原データと訳出manifestを保存する。`RENDER_ENABLED=0` で従来の取得だけにできる。
既存のops.confを使う場合は、`COMMIT_PATHS` に `research/rendered research/assets
research/.jina_raw research/translate_manifest.json` を追加する。

翻訳はClaude CLIへの認証が必要。次をops.confに設定してから `./install.sh` を再実行する。
既定は無効なので、テンプレートをコピーしただけではモデルを呼ばない。

```bash
TRANSLATE_ENABLED=1
TRANSLATE_MAX_PER_RUN=20
TRANSLATE_PREP_LIMIT=80
# BASE_BRANCH="your-research-base"  # 空ならoriginの既定ブランチ
```

原文のresearch PRをbaseへマージしてから翻訳する。translationジョブはbaseまたは
既存の翻訳PRブランチから始めるため、未マージのresearch PRを自動的には取り込まない。
手動の単発翻訳は `.claude/commands/research-ja.md` に従う。

1文書ずつ全文訳し、原文のハッシュが変わった文書だけ再訳する。
失敗した文書は以前の訳を復元する。途中まで成功した成果は保存するが、非ゼロ終了し
その日は未完了として再試行できる。`mark` は構造を検査し、意味の正しさは保証しない。
HTMLは既定で `~/Downloads/<PREFIX>-research-ja/` に出力する。
`TRANSLATE_HTML_DIR` で変更できる。

手動でジョブを起動する場合も `bash .claude/ops/run-daily.sh translate` を使う。
`uninstall.sh` は翻訳ジョブも解除する。設定だけでなく登録も解除したいときは
`./uninstall.sh translate` を実行する。

出力パスの `JA_DIR` を変更したらClaude Codeの `permissions.ask` も合わせる。
原文を分析の根拠にし、訳文は人間向けの派生物として出典を添える。
詳しくは [保存・翻訳ガイド](../skills/kaggle/research-ja-translation.md)。
