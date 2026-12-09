# Kaggle Research Japanese Layer Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** 再利用可能なKaggle原文・返信・図コーパスと日本語訳フローを提供する。
**Architecture:** ARCで使用したPython CLIと翻訳ジョブを既存テンプレートの配置へ移植する。通信部分をモックし、保存・差分判定・HTML出力を実際に動かす。
**Tech Stack:** Python 3.11+, pytest, Bash, Kaggle CLI/SDK, optional Claude CLI.
**Spec:** `docs/superpowers/specs/2026-12-09-kaggle-research-ja-design.md`

## Global Constraints
- コンペ固有資料・認証・実行状態はコピーしない。
- スクリプトの正本は `kaggle-template/scripts/`。
- スケジュール登録・外部への投稿は実行しない。

## Review Focus
- 新旧Writeup URLの発見とファイル名の衝突。
- コメント中の画像と本文中の画像の参照。
- 原文更新時の再翻訳と、翻訳失敗時の既存訳保全。
- NotebookコメントとDiscussion返信のJSON構造差。
- 日次ジョブが失敗を成功として記録しないこと。

### Task 1: コーパス取得とレンダリング
- [x] 既存回帰テストと追加のURL・本文/返信/図テストを先に配置し、未実装を確認する。
- [x] `kaggle_research.py`, `kaggle_topic_json.py`, `research_ja.py` を移植する。
- [x] 新形式Writeup URLとNotebookコメントのレンダリングを追加する。
- [x] pytestで保存・更新・HTMLと既存取得の回帰を確認する。

### Task 2: 翻訳運用と導線
- [x] 翻訳プロンプト、任意実行ジョブ、手動コマンド、スキル支援文書を移植・調整する。
- [x] 翻訳失敗で既存訳を失わず、ジョブが非ゼロ終了することをテストする。
- [x] README、Kaggle索引、ops設定例、インストール/解除処理を更新する。

### Task 3: 検証とレビュー
- [x] 全テスト、変更Pythonのlint、Bash構文、CLI help、diffを検証する。
- [x] 独立レビューで指摘された問題を修正し、必要な再検証をする。

## 検証記録

- 元実装の回帰17件に、本文/返信/図・訳出状態・Notebook・失敗復元などのテストを追加。
- ローカルbare Git remoteを使い、既存翻訳ブランチへの原文更新とpush失敗後の再試行を検証。
- 独立レビュー3件（base更新漏れ、ローカル図の検査漏れ、未送信commitの再試行）を修正。
- 実Kaggle取得・モデル翻訳・スケジュール登録は行わず、配布フローをオフライン検証。
