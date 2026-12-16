# Orchestune

**並列に動くAIコーディングエージェントの競合を、コードを書き始める前に検出し、すべてのタスクと結果をGitHub Issueで追跡するツールです。**

[English](README.md) | [日本語](README.ja.md)

Orchestuneは、承認された分解計画を依存関係付きのGitHub Issueへ変換し、分離されたworktreeで動くエージェントの作業を調整し、ブランチ・PR・CI結果を元のタスクに紐づけます。Claude Code、Codex CLI、Antigravity、Grok CLI向けスキルとして動作します。

## ドキュメント

| 層 | 目的 | ドキュメント |
| :--- | :--- | :--- |
| **1. Quickstart** | 5 分で試す（`orchestune local` または既存リポジトリでの最初の 1 タスク） | [クイックスタートガイド](docs/ja/quickstart.md) |
| **2. Operator Guide** | 日常運用の早見表、`blocked-human-review` 対処、復旧コマンド逆引き | [Operator Guide](docs/ja/operator-guide.md) |
| **3. Reference** | 詳細仕様・全 CLI オプション・契約の正本 | [セットアップガイド](docs/ja/setup.md)、[使用方法とコマンドリファレンス](docs/ja/usage.md)、[status:* ラベルのライフサイクル](docs/ja/status-labels.md)、[検証契約](docs/ja/verification-contracts.md)、[アーキテクチャと設計思想](docs/ja/architecture.md) |

## 向いている用途

複数モジュールにまたがる機能、共有インターフェースや依存関係のある変更、エージェント用スキル自体の開発で、席を外している間もまとまった作業を進めたい場合に向いています。1回のプロンプトに収まる小さなタスクなら、エージェントに直接頼む方が速くクオーター消費も抑えられます。

## 実際の開発例

Orchestune自身の[親Issue #1368](https://github.com/Saltmu/orchestune/issues/1368)では、CLIへのRich表示導入を**8つの子タスク**（共通表示部品、status/doctor、dispatch進捗、provision、ライフサイクル、セットアップ、DAG/recovery/scratch、ルートhelp/README）に分解しました。[最初の実装PR #1419](https://github.com/Saltmu/orchestune/pull/1419)から[最終統合PR #1439](https://github.com/Saltmu/orchestune/pull/1439)までの待機を含む経過時間は**約12時間41分**（2026-10-25 11:21〜2026-10-26 00:02 UTC）です。通常の人手判断は計画承認と最終PRマージの2点ですが、この実行では[統合中の復旧操作](https://github.com/Saltmu/orchestune/issues/1368#issuecomment-6398337132)も実施しました。

## 最初の計画を試す

Python 3.12以上、uv、認証済みGitHub CLIを用意し、対象リポジトリで初期設定を行います（前提条件は[セットアップガイド](docs/ja/setup.md)、他の導入方法は[インストール方法](#インストール方法)を参照）：

```bash
uv tool install "git+https://github.com/Saltmu/orchestune.git"
orchestune skills install --target all --scope project
orchestune config init
```

コーディングアシスタントに「この機能をorchestuneで分解し、計画の保存先を教えて」と依頼し、Issue起票前に計画を検証します：

```bash
orchestune dag --plan "<saved-plan-path>"
```

### ローカル自律実行（GitHub設定不要）

GitHub認証・`gh`・remote・ラベルなしで試す場合は `orchestune local start --request "小さな変更の依頼"` を使います（初回コミット済みのGitリポジトリ、実行可能な検証コマンド、PATH上の認証済みオンライン `codex` または `claude` CLIが必要）。計画を確認・承認し、検証とレビューが通った分離ブランチ `orchestune/local/<ID>` の差分を確認したうえで `keep` / `adopted` を選べます。手順は[クイックスタートガイド](docs/ja/quickstart.md)、[セットアップガイド](docs/ja/setup.md#ローカル自律実行のセットアップ)、[利用手引き](docs/ja/usage/local-and-context.md#1-ローカル自律実行-orchestune-local)を参照してください。

⚠️ **β版**: 主要ワークフローは利用可能ですが、安定版までにAPI、CLIコマンド、ワークフローが変更される可能性があります。

## 主な機能

1. **大きなタスクを追跡可能な作業単位へ分解**: 範囲、受け入れ基準、検証手順、依存関係、変更予定ファイル/シンボルを含む分解計画を作成します。
2. **実装開始前に依存関係と競合を検証**: 計画からDAGを構築し、循環依存、重複編集、共有契約リスク、危険な並列実行を事前に検出します。
3. **実行計画をGitHub上の追跡可能なIssueへ変換**: 承認された計画から、依存関係とステータスラベル付きの親・子Issueを起票します。
4. **AIによる自律的な実装と統合を協調**: 着手可能なIssueをローカルまたはクラウドのエージェントへ割り当て、GitHub Issue/PRから進捗を復元しつつ統合します。

👉 詳細は [アーキテクチャと設計思想](docs/ja/architecture.md)、[status:* ラベルのライフサイクル](docs/ja/status-labels.md)、[オペレーター完了および GC ライフサイクル](docs/ja/operator-completion-lifecycle.md) を参照してください。

## 設計思想: クオーター効率

個人開発者と少人数チームにとっての希少資源は、**AI利用クオーターと人間が席にいられる時間**です。DAG検証、GitHubからの状態自己修復、2点の人間承認モデルにより無人実行の安全性を保ち、共有状態の自動遷移は決定論的なPythonが担うことでLLMクオーターを判断箇所に集中させます（[2.2 決定論](docs/ja/architecture.md#determinism)）。

## インストール方法

👉 導入前に、対象リポジトリの前提条件（エージェント規律・CIの厚さ・`ci-command`設定）を[セットアップガイドの「0. 導入要件」](docs/ja/setup.md#0-導入要件prerequisites)で確認してください。

Python 3.12以上、uv、GitHub CLIを用意した状態で実行します：

```bash
# CLIをグローバルインストール（最新をGitから入れる場合は git+https://github.com/Saltmu/orchestune.git）
uv tool install "orchestune==<RELEASE_VERSION>"

# プロジェクトへスキル配布（チーム共有推奨。グローバル配布は --scope user）
orchestune skills install --target all --scope project
```

👉 `orchestune skills doctor`、更新・削除、Cloud RoutineやCodex Cloudの設定は [セットアップガイド](docs/ja/setup.md) を参照してください。

## 使い方

通常は「この機能をorchestuneで分解して」のように自然言語で依頼するだけで、`orchestune`スキルが分解・DAG検証から承認後の`orchestune-provision`までを既定で代行します（`orchestune-dispatch`への引き継ぎは明示的に依頼された場合に実行します）。以下は内部で実行される各段階であり、状態復元時の手動実行にも利用できます：

1. **分解と検証**: `decomposition_plan.md` を作成し、DAG検証後に計画を承認します。
2. **Issue起票**: 依存関係付きの親・子GitHub Issueを起票します。
3. **ディスパッチ**: 着手可能なサブタスクを分離worktreeでローカルまたはクラウドのエージェントへ割り当てます。
4. **追跡と統合**: Issue、PR、CI結果を追跡し、依存タスクの統合を調整します。

```bash
orchestune config init                                 # 設定ファイル作成（編集は config edit）
orchestune dag --plan decomposition_plan.md            # 計画のDAG検証
orchestune provision --plan decomposition_plan.md      # Issue起票プレビュー
orchestune provision --plan decomposition_plan.md --apply
orchestune dispatch                                    # ディスパッチャーのドライラン
orchestune dispatch --apply
```

👉 各コマンドの全オプションと `decomposition_plan.md` スキーマは [使用方法とコマンドリファレンス](docs/ja/usage.md) を参照してください。

## CLIの表示

対話端末ではRich表示を使い、パイプ・リダイレクト・CI・`TERM=dumb`・`ORCHESTUNE_CLI_PLAIN=1` ではplain表示になります。`NO_COLOR`（空でない値）で色のみ無効化できます。JSON出力と `orchestune agent scratch create` のパス出力は装飾されず、`orchestune status --watch` はTTYでは上書き更新、plain/非TTYではスナップショットを追記します。

## コントリビュート

Orchestune自体の開発（テスト・ローカルCI実行）は [CONTRIBUTING.ja.md](CONTRIBUTING.ja.md) を参照してください。
