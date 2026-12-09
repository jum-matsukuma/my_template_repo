# 原文・返信・図と日本語全訳

## 保存先と役割

| パス | 内容 |
|---|---|
| `research/discussions/` | Discussionの公式CLI取得JSON |
| `research/kernel_comments/` | NotebookコメントのSDK取得JSON（親投稿と返信） |
| `research/writeups/` | WriteupのReader取得Markdown |
| `research/.jina_raw/` | Discussion本文のReader取得原データ |
| `research/rendered/` | 本文・返信をまとめた英語Markdown。分析時の参照先 |
| `research/assets/<key>/` | 本文と返信中の図。原文・訳文で共有 |
| `research/translate_manifest.json` | 原文ハッシュ、訳出状態、取得エラー・警告 |
| `docs/research-ja/` | 人間向け日本語全訳と索引 |

`kaggle-template/scripts/` をコピーすると `scripts/` に配置される。
テンプレート内で試す場合はコマンドの `scripts/` を `kaggle-template/scripts/` にする。
Python標準ライブラリとcurlを使用する。取得にはKaggle CLI 2.2以上と認証が必要。
SDKヘルパー `kaggle_topic_json.py` は取得スクリプトと同じ場所へコピーする。

## 手動フロー

```bash
# 原データを取得
python3 scripts/kaggle_research.py --comp <slug> --out research

# 本文を取得し、返信を連結、図を保存（モデルは使わない）
python3 scripts/research_ja.py prep --comp <slug> --out research --docs docs/research-ja

# 未訳・原文更新済みの文書を確認
python3 scripts/research_ja.py pending --out research --docs docs/research-ja
```

続いて `/research-ja` に従って1文書ずつ翻訳する。翻訳はPythonスクリプト自身ではなく、
対話中のエージェントまたは任意導入のClaude CLIが行う。
`.claude/ops/translate-prompt.md` が翻訳規約の正本。
本文・返信を全文訳し、見出し階層・表・図・コード・数値を保存する。要約に置き換えない。

```bash
# 1文書の翻訳が完了するたびに実行
python3 scripts/research_ja.py mark --out research --docs docs/research-ja --key <key>

# 索引と図パスを整え、HTMLを出力
python3 scripts/research_ja.py index --comp <slug> --out research --docs docs/research-ja
python3 scripts/research_ja.py html --out research --docs docs/research-ja --dest /absolute/path/to/export
```

`mark` は見出し階層・表の行数・図・コードの一致を確認してから完了状態を記録する。
これは構造の検査であり、訳の意味や全文性を完全に保証するものではない。
`html` は図をコピーし、壊れたローカル参照があれば非ゼロ終了する。

## 差分と対象範囲

- 既定は取得済みの全Discussion・Writeup・Notebookコメント。
- Notebookはコメント欄を文書化する。Notebookの実行出力やソース全体の翻訳は対象外。
- 本文の表・図を保つためDiscussion本文はReader (`r.jina.ai`)、返信は公式CLIを使う。
  NotebookコメントはSDK JSONから親投稿と入れ子返信を連結する。
- 原文ハッシュが変わると `pending` に再登場する。本文だけの編集はコメント数では
  検知できないため、定期的に `prep --full` を実行する。
- `--limit N` はReaderアクセス回数の上限。処理済みキャッシュを使い、次回に続きを処理する。
- `--writeups-only` は解法投稿とWriteupに限定し、Notebookコメントを除外する。
- `--skip-writeups` は独立したWriteupを除外する。
- Writeup発見は取得済みDiscussionに含まれるリンクが対象。
  `/writeups/<user>/<slug>` と `/competitions/<comp>/writeups/<slug>` に対応する。
  Kaggleに存在する全Writeupの網羅を保証するものではない。
- APIが本文を公開しないコメントと、通信失敗は区別する。取得manifestの
  `limitations` / `errors` と、翻訳manifestの `warnings` / `errors` を確認する。

## 図と既存訳を壊さない

図の保存名はURLのハッシュを使う。挿入で連番がずれることはない。
括弧入りの画像URLを扱い、保存後に画像ヘッダーを確認する。
旧図は再翻訳待ちの訳文が参照する可能性があるため、自動削除しない。
図パスの変更はモデルに任せず `index` で行う。
再訳時は既存訳を退避し、新しい訳が成功して `mark` が通るまで保管する。

## 原文と訳文

判断の根拠は `research/rendered/` の原文に置く。訳文には原文へのリンクと
`HUMAN-ONLY-TRANSLATION` マーカーを付ける。
Claude Codeでは既定の `permissions.ask` に `Read(./docs/research-ja/**)` を設定している。
ユーザーから訳文を読む指示がある場合はその指示を優先する。
この権限設定はClaude Code向けで、他のエージェントに同じ強制力を保証しない。
出力先を変更する場合は設定側のパスも合わせる。

## 日次翻訳（任意）

`.claude/ops/ops.conf` に `TRANSLATE_ENABLED=1` を設定してから
`.claude/ops/install.sh` で登録する。Claude CLIの認証が必要。
1文書1プロセスで訳し、既定は1回20件まで。成功済みは次回スキップする。
失敗した訳文は以前のものへ戻し、非ゼロ終了してその日を完了扱いにしない。
新しい取得物は研究用draft PRをマージしてから翻訳ジョブのbaseへ供給する。
設定例・登録・停止は [opsのREADME](../../ops/README.md) を参照する。

原文・図・翻訳の権利は原著者に帰属する。出典URLと著者情報を残し、
公開・再配布する場合は元資料のライセンスに従う。
