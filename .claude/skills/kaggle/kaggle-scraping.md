# Kaggle 公開情報の取得

**結論から: notebook・discussion・コメントは公式 Kaggle CLI / SDK で取れる。**
**ただし notebook の public score だけは CLI にも無く、ブラウザ駆動（Playwright）が要る。**

かつては Kaggle が JS SPA であることを理由にブラウザレンダリングが必須だったが、
CLI 2.2 以降は背後の API を正式に叩ける。実測で確認済み（下表）。
Discussion本文とWriteup本文は表・図を保つためReaderで取得し、返信の公式取得結果と結合する。

## 取得対象 × 手段（実測済み）

| 取得対象 | コマンド | 状態 |
|---|---|---|
| notebook ソース | `kaggle kernels pull <ref> -p <dir>` | ✅ |
| notebook 一覧 | `kaggle kernels list --competition <slug> -p N --page-size 50 --csv` | ✅ 全ページ列挙可 |
| discussion 一覧 | `kaggle competitions topics list <slug> -p N -s new --format json` | ✅ 全ページ列挙可 |
| discussion 返信・メタデータ | `kaggle competitions topics show <id> --format json` | ✅ 本文はReaderで補う |
| **kernel コメント** | CLI `kernels topics list` → SDK `forums_topic_show` | ✅ ルート本文を含む |
| **writeup 本文** | ❌ CLI に存在しない | → r.jina.ai |
| **notebook の public score** | ❌ CLI に存在しない（下記） | → Playwright（reader は不可） |

これらは `scripts/kaggle_research.py` に実装済み（雛形は `kaggle-template/scripts/`）。
個別に叩く前にまずそれを使うこと。

## 落とし穴（すべて実害があったもの）

### 1. `--format json` を必ず付ける

プレーン出力は**コメント本文を切り詰める**。同一スレッドで実測すると
プレーン 2253 バイト / JSON 4522 バイト。JSON なら 1700 字級の本文も完全に返る。

### 2. kernel topic の詳細だけは公式 SDK を使う

スレッドの列挙と件数確認は `kaggle kernels topics list <ref>` を使う。ただし
CLI 2.2.4 の `kernels topics show --format json` は topic の `content` を射影せず、
Notebookコメントのルート投稿本文が落ちる。返信0件・申告1件のスレッドが0件取得に
見えていたのはこのため。

詳細取得はCLIと同じ公式パッケージの `KaggleApi.forums_topic_show()` を使う。
返り値のtopicがルート投稿、commentsが返信ツリーである。topicの`content`を保存し、
comments内の`replies`も再帰的に数える。旧 `list_comments` の直呼びは返信ツリーを
辿らず取りこぼすため使わない。`scripts/kaggle_topic_json.py` がこの差を吸収する。

### 3. 件数を必ず自己検証する

`commentCount`（Kaggle の申告）と実際に取得できた件数を毎回照合すること。
上の取りこぼしは**何のエラーも出さずに起きた**。差分が出たら記録して人間に見せる。
削除済みコメントによる 1 件差は正常。

### 4. 上位 N 件だけ取ると盲点が恒久化する

ソート上位 N のみを取得して manifest に記録する設計だと、**差分取得は
「manifest にあるものの更新」しか見ない**ため、初回に外れたものは二度と現れない。
実例: 158 スレッド中 43 件しか追跡しておらず、上位陣との差を説明する情報が
見落とし側にあった。**全ページ列挙を既定にする。**

### 5. notebook の score は CLI から取れない（が、人間には最初に見えている）

`kernels list` が返すのは **`ref` / `title` / `author` / `lastRunTime` / `totalVotes` の
5 つだけ**で、`--format csv` でも `json` でも変わらない（CLI 2.2.3 で実測）。
一方 `--sort-by scoreDescending` は受理されるので、**API 側は score を持っている**。
つまり CLI から取れるのは順序だけで、値は取れない。

votes と score は別の情報で、一致もしない（実測: votes 422 の notebook が 33.89、
votes 182 の notebook が 11.67）。どちらも取っておく。

値は notebook ページに表示されている。取り方は2つあり、**既定は Playwright**。

**なぜ reader ではなく Playwright なのか（実測）。** 最初は writeup 本文と同じ
r.jina.ai で実装したが、400 本規模のバックフィル中に全件が 403 で落ちた:

```
AbuseAlleviationError: Anonymous access to domain www.kaggle.com blocked
until Tue Sep 01 2026 17:20:52 GMT due to previous abuse found on
https://www.kaggle.com/code/<別人>/...:
Suspicious action: Request to local network: http://127.0.0.1:7860/
```

こちらのレート超過ではなく、他人の notebook が reader の不正検知に触れた結果、
匿名利用者に対して kaggle.com 全体が約1時間ブロックされたもの。`--sleep` では避けられない。

ページを自分で開けばこの共倒れは無く、第三者に URL も渡さず、score を数値で取れる。
ページの view-model (`GetKernelViewModel`) を傍受する:

```
kernel.bestPublicScore          -> 32.22
bestSubmissionScore.scoreFormatted / .kernelVersionNumber
submission.scoreFormatted
```

`kaggle_research.py` の `scores_via_playwright()` がこれをやる（ブラウザは
バッチ全体で1つ）。reader 版の `fetch_kernel_score()` も残してあり、
`--score-via-reader` で切り替わる。Playwright が入っていなければ自動でそちらに落ちる。

準備: `uv sync --extra kaggle` と `playwright install chromium`（どちらも無償）。

> **旧 `fetch_discussions.py` を復活させる話ではない。** discussion と notebook ソースは
> 今も公式CLI/SDKが正で、Playwrightが要るのは **scoreという公式取得面に存在しない1面だけ**。
> 取りこぼしの前科があったのは「内部 API で discussion を列挙する」旧実装であって、
> ここでやっているのは1ページを開いて自分の view-model を読むことに限られる。

**取得失敗と「score が無い notebook」を混同しないこと。** どちらも「値が無い」に
見えるが、前者を後者として記録すると score を持つ notebook に「score なし」が
焼き付く。ページが描画された印（`Competition Notebook` など）を先に確認し、
無ければ値ではなくエラーを返している。

score の鮮度は `lastRunTime` で判定する（再実行しない限り score は動かない）。
初回は全 notebook 分の reader 取得が要るが、以降は動いたものだけになる。

### 6. レートリミット

60 件を超える連続取得で 429 が出る。トピック取得の間に 4 秒、
Jina 経由は 6 秒空ける。

## writeup と score — レンダラが要る2つの対象

CLI に writeup サブコマンドは無い（`competitions pages` は overview 系のみ）。
生 `curl` は 8.7KB の JS シェルしか返さず本文は入っていない。

**ただし発見（discovery）は CLI だけでできる。** writeup の URL は discussion
本文に貼られるので、取得済み discussion コーパスを正規表現で走査すれば
新規 writeup を検知できる。実測: 1 スレッドから 22 本の URL を抽出。

したがって:

- **検知は CLI 由来**（外部依存ゼロ・無人ジョブでも静かに失敗しない）
- **本文取得のみ** `https://r.jina.ai/<url>` を使う

```bash
curl -s -m 120 -H "x-no-cache: true" "https://r.jina.ai/https://www.kaggle.com/writeups/<user>/<slug>"
```

`x-no-cache: true` を付けないとリーダー側のキャッシュを掴む。
`JINA_API_KEY` があれば `Authorization: Bearer` で渡すとレート制限が緩む。

**404 は本文に埋め込まれて返る。** リーダーは HTTP 200 を返しつつ本文に
`Warning: Target URL returned error 404` と書く。これを見ないと、削除された
writeup の 400 バイトの Cookie バナーを「取得成功」として保存してしまう
（実際にそうなっていた事例あり）。

### 外部サービスを使うことの評価

送るのは URL のみで、対象は公開ページなので内容の機密性は無い。ただし
**「どのコンペの何を調べているか」は第三者のログに残る**。開催中コンペでは
これを踏まえて判断すること。使用面を writeup だけに絞れば曝露は最小化できるし、
無人ジョブのクリティカルパスから外れるので可用性リスクも消える。

## 公式 CLI と Jina が両方使えなくなったら

この節は「（discussion 取得のために）二度と Playwright を書かなくて済むように」ではなく、
**本当に必要になった時に一から調べ直さなくて済むように**残してある。

- Kaggle の内部エンドポイントは `https://www.kaggle.com/api/i/<Service>`
  （例: `discussions.DiscussionsService`）。**バージョン無しで予告なく変わる**
- 内部エンドポイントの多くは**ブラウザコンテキストを検証する**ので、`requests`
  だけでは通らずページ遷移が要る。これが当初 Playwright を導入した理由
- 旧実装（Playwright + 内部 API、490 行）は git 履歴にある:

  ```bash
  SHA=$(git log --all --diff-filter=D --format=%h -- '*fetch_discussions.py' | head -1)
  git show "${SHA}^:kaggle-template/scripts/fetch_discussions.py"
  ```

  **`^` を付けて親コミットを指すこと** — 削除コミットそのものには
  もうファイルが無い
- **ただし取りこぼしの前科がある実装なので、復活させるより
  レンダリング済みページを取りに行く方が筋が良い**

## 認証

`kaggle-api-setup.md` を参照。CLI は 2.2 以上が必要
（`kernels topics` は 2.2 で入った）。`kaggle --version` で確認すること。

## 日本語訳レイヤ

取得した英語原文から図つきの日本語全訳を作る手順は
[research-ja-translation.md](research-ja-translation.md) にある。

重要なのは役割分担で、**エージェントが根拠にしてよいのは英語原文
（`research/rendered/*.md`）だけ**、日本語訳（`docs/research-ja/`）は人間専用。
訳文は `.claude/settings.json` の `permissions.ask` に入っていて、エージェントが
自分の判断で開こうとすると確認が入る（無人実行は承認者がいないので拒否される）。

## 原文・返信・図と日本語訳

`research_ja.py prep` がDiscussion本文をReaderで取得し、公式CLIの返信を連結する。
NotebookコメントはSDK取得済みJSONから親投稿と入れ子返信を文書化する。
図の保存、日本語全訳、原文更新の検知、HTML出力は
[research-ja-translation.md](research-ja-translation.md) を参照。
Writeupの発見はDiscussion内のリンクに限られる。従来形式に加えて
`/competitions/<comp>/writeups/<slug>` 形式にも対応するが、全Writeupの網羅は保証しない。
