# /research-ja — Kaggle公開情報の図付き日本語全訳

取得済みコーパスの原文・返信・図を保存し、日本語全訳とHTMLを作成する。
このコマンドが指定されたら、以下を実行する。

## 1. 原文を準備

`<slug>` はコンペの設定から取得する。設定がなければユーザー指定値を使う。
スクリプトは通常 `scripts/`、このテンプレートでは `kaggle-template/scripts/` にある。

```bash
python3 scripts/research_ja.py prep --comp <slug> --out research --docs docs/research-ja
python3 scripts/research_ja.py pending --out research --docs docs/research-ja --porcelain
```

取得manifestがなければ先に `kaggle_research.py --comp <slug> --out research` を実行する。
`prep` のエラーがあれば解消し、警告に取得できなかった図や返信がないか確認する。
既定でDiscussion・Writeup・Notebookコメントを対象とする。

## 2. 1文書ずつ全文訳

`pending --porcelain` は `key<TAB>原文パス<TAB>出力先` を返す。
各行について自分で原文を読み、`.claude/ops/translate-prompt.md` の規約に従って
日本語訳を書く。本文・返信を省略せず、見出し・表・コード・数値・画像行を保つ。
画像パスはコピーしたままにし、後で `index` に修正させる。

既存の訳文を置き換える場合は、先に一時ファイルへ退避する。
成功判定までは退避ファイルを残し、失敗したら新しい不完全な訳を除いて復元する。

```bash
python3 scripts/research_ja.py mark --out research --docs docs/research-ja --key <key>
```

`mark` の構造検査が通ってから退避ファイルを削除し、次の文書へ進む。
件数や時間の上限で止めた場合は、残った文書数を伝える。全文完了とは報告しない。

## 3. 索引・HTML

```bash
python3 scripts/research_ja.py index --comp <slug> --out research --docs docs/research-ja
python3 scripts/research_ja.py html --out research --docs docs/research-ja --dest /absolute/path/to/export
```

原文・訳文・HTMLへのパスと、残件数・取得制約を報告する。
分析は原文を根拠にする。ユーザーが明示的に訳文を読むよう指示した場合はその指示を優先する。
詳細は [research-ja-translation.md](../skills/kaggle/research-ja-translation.md)。
