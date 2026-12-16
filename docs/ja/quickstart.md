# クイックスタートガイド（5 分で試す）

[English](../en/quickstart.md) | [日本語](quickstart.md)

> **ドキュメント案内（3 層構成）**: **Quickstart**（現在地） | [Operator Guide](operator-guide.md)（日常運用・逆引きトラブルシュート） | Reference（[セットアップガイド](setup.md) / [使用方法とコマンドリファレンス](usage.md)）

このガイドは、初見ユーザーが最短ルートで Orchestune を動かすための薄い入口です。全オプション・設定キー・内部契約の正本は Reference 層（[`setup.md`](setup.md)・[`usage.md`](usage.md)）を参照してください。

## どちらのルートから始めるか

| ルート | 向いているケース | GitHub 設定 |
| :--- | :--- | :--- |
| **ルート A: `orchestune local`** | まず 5 分で計画承認→実装→検証→別セッションレビューの流れを体験したい | 不要 |
| **ルート B: 既存リポジトリで 1 タスク回す** | 自分の GitHub リポジトリで Issue 単位の worktree 開発を始めたい | 必要（`gh` 認証） |

---

## ルート A: GitHub なしで 5 分試す（`orchestune local`）

GitHub 認証やリモートリポジトリなしで、単一タスクの計画・承認・実装・検証・別セッションレビュー・採用判断までをローカルで完走できます。

### 1. 前提環境

- Python 3.12 以上（`python` コマンドで利用可能）、`uv`、Git
- 初回コミット済みで作業ツリーがクリーン（`git status --porcelain` が空）であり、実行可能な検証コマンド（例: `pytest`、`python -m unittest`、`make ci`）がある Git リポジトリ
- `PATH` 上の認証済み Codex CLI（`codex`）または Claude Code（`claude`）
  - ※ モデル呼び出しはオンラインで行われます（オフライン実行は非対応）。

### 2. 最小の対話フロー

対話モードでは、ジョブ ID・計画ダイジェスト・DAG ファイルを手入力する必要はありません。

```bash
# 1. Orchestune CLI を導入（または対象リポジトリで `uv sync`）
uv tool install "git+https://github.com/Saltmu/orchestune.git"

# 2. リポジトリ内でローカル実行を開始（計画を作成し、承認プロンプトを表示）
orchestune local start --request "小さな変更とテストを追加する"
```

1. **計画を読む**: 端末に表示された `goal`・`write_paths`・`ci_argv` を確認します。
2. **承認または保留**: `この計画で実装しますか？ [y/N]: ` で `y` を入力すると実装・検証・レビューが進みます。`N`（または Enter）を押すとコードを変更せずに承認を保留できます（保留中のジョブは `orchestune local status` でいつでも確認できます）。
3. **差分とレビュー結果を確認する**:
   ```bash
   orchestune local result
   ```
   変更は隔離ブランチ（`orchestune/local/<ID>`）上に作成されており、**まだ元のブランチには反映されていません**。
4. **保持または採用を決定する**:
   ```bash
   # 元のブランチへ採用する場合:
   git merge --ff-only "orchestune/local/<ID>"
   orchestune local result --decision adopted

   # 元のブランチへマージせず、ブランチと成果物を保持して終了する場合:
   # orchestune local result --decision keep
   ```

サンプルリポジトリの作成手順は [セットアップガイド: ローカル自律実行のセットアップ](setup.md#ローカル自律実行のセットアップ) を参照してください。複数ジョブ選択、`status --verbose`、非対話での `resume --approve-plan`、検証失敗からの再開、終了コードの詳細は [ローカル自律実行と起動コンテキスト §1 ローカル自律実行](usage/local-and-context.md#1-ローカル自律実行-orchestune-local) を参照してください。

---

## ルート B: 既存リポジトリで最初の 1 タスクを回す

GitHub Issue と worktree を使って、既存のプロジェクトで最初の 1 タスクを実装・検証・完了報告する最短手順です。

### 1. 最小セットアップ

1. **GitHub CLI の認証と必要ラベルを確認する**

```bash
gh auth status
orchestune doctor --fix
```

2. **AI アシスタントへスキルを配布する**（推奨: プロジェクト単位で共有）

```bash
orchestune skills install --target all --scope project
```

> 詳細は [セットアップガイド §2 エージェントへのスキル配布と管理](setup.md#2-エージェントへのスキル配布と管理) を参照してください。

3. **最小の `orchestune.toml` を作成する**（対話作成: `orchestune config init`）

```toml
# プロジェクトルートの orchestune.toml（Git 管理外）
dispatch-target = "auto"
reviewer-bot = "auto"
# 対象リポジトリ自身の CI コマンドを設定（例: "make ci"、"npm run ci"、Orchestune 本体開発なら "./scripts/local-ci.sh"）
ci-command = "<YOUR_CI_COMMAND>"
ci-evidence-source = "remote"
```

4. **2 CPU Linux VM 環境（Ubuntu 24.04 など）でローカル CI 前提ツールを整える場合**

Orchestune リポジトリ自体や同等の Linux VM では、依存同期・Node.js・Quint・`gitleaks` をまとめて整備するスクリプトを利用できます。

```bash
./scripts/setup-vm-env.sh --check-only  # 読み取り専用の事前チェック
./scripts/setup-vm-env.sh               # 不足ツールを導入
```

導入要件や Cloud Routine / GitHub Actions 連携の詳細は [セットアップガイド §0 導入要件](setup.md#0-導入要件prerequisites) および [`setup.md`](setup.md) を参照してください。

### 2. 最小ワークフロー（Claim → 実装・CI → PR・レビュー → Complete）

1. **タスクを引き取り、専用 worktree を確保する**

```bash
# 個別 Issue を直接引き取る場合
orchestune agent claim <ISSUE_NUMBER> --apply

# 親 EPIC から次の着手可能な子 Issue を Pull 引き取りする場合（orchestune-worker 相当）
orchestune agent claim --next -p <EPIC_NUMBER> --apply --json
```

2. **確保した worktree 内で実装・対象リポジトリの CI を実行する**

```bash
cd <WORKTREE_PATH>
# 対象プロジェクトの依存同期・実装・テスト後に、対象リポジトリの CI コマンドを実行（例: make ci / npm run ci）
<YOUR_CI_COMMAND>
# Orchestune 本体開発での例:
#   uv sync
#   ./scripts/local-ci.sh --mode pre-push  # ci-evidence-source = "remote" の場合
#   ./scripts/local-ci.sh                  # ローカル完全 CI 証跡が必要な場合
```

3. **PR を作成し、レビュー対応後に完了報告する**

```bash
git push -u origin HEAD
gh pr create --base <BASE_BRANCH> --title "<PR_TITLE>" --body-file <SESSION_DIR>/pr-body.md

# レビュー指摘への判断を <SESSION_DIR>/review-reply.md に記録・投稿後、Issue を完了報告
orchestune agent complete --apply --issue <ISSUE_NUMBER> --pr <PR_NUMBER> --result done \
  --reviewer <claude|codex|skip> --review-reply <SESSION_DIR>/review-reply.md
```

各コマンドの全オプションと完了条件の詳細は [利用手引き: 日常の開発フロー](usage.md#日常の開発フロー)、[`orchestune agent claim`](usage/claim-and-complete.md#1-タスクの着手とワークツリー準備orchestune-agent-claim)、[`orchestune agent complete`](usage/claim-and-complete.md#2-ローカルci証跡の保存と完了処理-orchestune-agent-complete) を参照してください。

---

## 次に読むドキュメント

| 目的 | 参照先 |
| :--- | :--- |
| 日常運用のコマンド早見表、`blocked-human-review` 対処、復旧コマンドの使い分け | [Operator Guide](operator-guide.md) |
| 導入要件、スキル管理、Cloud / GitHub Actions 構成 | [セットアップガイド (`setup.md`)](setup.md) |
| 全 CLI オプション、分解計画スキーマ、統合・復旧の詳細仕様 | [使用方法とコマンドリファレンス (`usage.md`)](usage.md) |
| `status:*` ラベルの意味と状態遷移 | [`status-labels.md`](status-labels.md) |
| 検証・ゲート・CI 証跡の契約 | [`verification-contracts.md`](verification-contracts.md) |
| 全体設計・DAG・統合アーキテクチャ | [`architecture.md`](architecture.md) |
