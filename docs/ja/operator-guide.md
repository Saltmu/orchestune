# Operator Guide（日常運用・逆引きトラブルシュート）

> **ドキュメント導線（3 層構成）**
> - **Quickstart（5 分で試す）**: [quickstart.md](quickstart.md)
> - **Operator Guide（本ドキュメント）**: 日常運用のコマンド早見・詰まったときの逆引き対処
> - **Reference（詳細仕様・契約の正本）**: [setup.md](setup.md) / [usage.md](usage.md) / [status-labels.md](status-labels.md) / [verification-contracts.md](verification-contracts.md)

このガイドは、Orchestune を日常運用するオペレーター向けに「よく使うコマンド」「詰まったときの症状別対処」「復旧・保守コマンドの使い分け」を逆引き形式でまとめたものです。各コマンドの全オプションや内部台帳スキーマの正本は [usage.md](usage.md) と [setup.md](setup.md) を参照してください。

---

## 1. 日常運用のコマンド早見表

書き込みや状態遷移を伴うコマンドは、既定で **プレビュー（読み取り専用）** として動作し、`--apply` を付けたときだけ実行されます。

| 目的 | コマンド（最小形） | 主な用途・補足 | 詳細リファレンス |
| :--- | :--- | :--- | :--- |
| 親・子の全体状況を見る | `orchestune status -p <EPIC>` | 親ダッシュボード・直近の統合観測・滞留確認 | [usage.md — status](usage/dispatch-and-integration.md#4-ディスパッチ状態orchestune-status) |
| 人手停止の原因をトリアージする | `orchestune status --detail` | `status:blocked-human-review` の原因・推奨コマンド一覧 | [usage.md — status --detail](usage/dispatch-and-integration.md#5-人手レビュー停止のトリアージorchestune-status---detail) |
| 次のワークフロー手順を確認 | `orchestune agent workflow next --issue <N> --session-dir <dir> --json` | 現在のステージと推奨次アクション（読み取り専用） | [usage.md — workflow next](usage/claim-and-complete.md#3-次のワークフロー操作orchestune-agent-workflow-next) |
| 完了前の前提ゲートを点検 | `orchestune agent workflow check pre-complete --issue <N> --session-dir <dir>` | PR・CI・レビュー・read 証跡の充足を事前確認 | [usage.md — workflow check](usage/claim-and-complete.md#4-ワークフローの読み取り専用チェックorchestune-agent-workflow-check) |
| 空き子タスクを Pull 取得 | `orchestune agent claim --next -p <EPIC> --apply --json` | 依存関係・分散 Footprint・リースを検証して 1 件確保（`orchestune-worker` 併用可） | [usage.md — Pull 型ワーカー](usage/claim-and-complete.md#pull-型参加ワーカーorchestune-agent-claim---next-と-orchestune-worker) |
| 全 EPIC 横断で自動巡回取得 | `orchestune agent claim --next --any-parent --apply --ttl 3600 --json` | open EPIC を自動発見し短め TTL で 1 件確保（空振り時は dry-run が Exit 23） | [usage.md — Pull 型ワーカー](usage/claim-and-complete.md#pull-型参加ワーカーorchestune-agent-claim---next-と-orchestune-worker) |
| 親ブランチ統合と GC に専念 | `orchestune-dispatch --apply --integrate-only -p <EPIC>` | Pull ワーカー完了後の自動統合・子クローズ・GC | [usage.md — Pull 型ワーカー](usage/claim-and-complete.md#pull-型参加ワーカーorchestune-agent-claim---next-と-orchestune-worker) |
| 完了済み worktree を回収 | `orchestune gc --apply` | `handoff-ready` 状態の worktree と一時資源を整理 | [usage.md — gc](usage/claim-and-complete.md#5-handoff-readyタスクのgcorchestune-gc) |
| ランタイム台帳を圧縮する | `orchestune maintenance compact --apply` | `events.jsonl` / `run_state.json` の安全な圧縮・アーカイブ | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-ランタイム台帳の圧縮と古い成果物の整理orchestune-maintenance) |
| 古いレポート・一時物を削除 | `orchestune maintenance prune --apply` | 古い dispatch report・`.orchestune/tmp/`・ログの整理 | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-ランタイム台帳の圧縮と古い成果物の整理orchestune-maintenance) |

> **重要**: GitHub Issue / PR のラベル（`status:*` 等）は `gh issue edit --add-label` などで直接変更しないでください。ラベル遷移は常に `orchestune agent claim` / `complete` / `recover` / Dispatcher / Integrator を経由させます。

---

## 2. 症状別の逆引きトラブルシュート

### 2.1 `status:blocked-human-review` が出た

まず原因マーカーと推奨復旧コマンドを確認して、どのゲートで停止したかを特定します。

```bash
orchestune status --detail
```

代表的な原因と初動対処は以下のとおりです（ラベル遷移規則の正本は [status-labels.md](status-labels.md) を参照）。

| 原因マーカー / 理由 | 起きていること | 初動対処 |
| :--- | :--- | :--- |
| `child-review-gate`（`legacy` / `skipped` / `not_pass` / `sha_mismatch` / `absent`） | 子 PR のレビュー証跡が未達、またはマージ対象 SHA と不一致のため親ブランチ更新を停止 | **未 handoff（`absent` や `complete` 拒否時）**: 最新 HEAD のレビュー完了後に `orchestune agent complete --apply` を実行。**handoff 済み（`legacy` / `skipped` / `not_pass` / `sha_mismatch`）**: 同一 claim の `complete` 再実行は再生のみ（引数変更は `request_fingerprint_mismatch` で拒否）となるため、受け入れる実行に限り明示的に `--child-review-gate off` で再開し、親 Issue の `status:blocked-human-review` ラベルを解除する（詳細: [ディスパッチ・統合・監視 §2.5](usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)） |
| `final_pr_conflict` | 全子完了後の最終 PR 作成前試しマージで `origin/main` と `parent/issue-<N>` が競合 | `parent/issue-<N>` へ `origin/main` を取り込んで競合解消・push すると、次サイクルで自動再開する |
| `manual-merge-required` | 子ブランチのリベースや統合でコンフリクトまたは CI 失敗が発生 | 対象ブランチを手動でリベース・修正して CI 通過させ、必要に応じて `recover` で再開する |
| 対話タスクの停止後再開 | ブロッカー解消後に完了済み `blocked` タスクを新世代で再開したい | プライマリ checkout から `orchestune recover --issue <N>`（プレビュー確認後に `--apply`）を実行する |

---

### 2.2 放置された `status:in-progress` Issue を解放したい

別マシンや中断セッションの残骸で、ローカル claim・worktree・リモートブランチ・オープン PR のいずれも存在しないのに `status:in-progress` だけが残った場合は、`orchestune recover` で自動診断して安全に解放できます。

```bash
# 1. まずプレビューで安全条件（孤立状態であること）を確認
orchestune recover --issue <N>

# 2. 問題なければ適用（既定で status:queued へ戻す）
orchestune recover --issue <N> --apply

# 人手確認へ送りたい場合は --target-status を指定
orchestune recover --issue <N> --to blocked-human-review --apply
```

- ローカルの active worktree、有効なリモートリース、リモートブランチ、またはオープン PR が 1 つでも残っている場合は **Fail-Closed で拒否**されます。
- 通常の停止済みローカル claim の解放・マーカー修復・外部実行停止確認の手順は [usage.md — recover](usage/recovery-and-maintenance.md#1-ローカルclaimの復旧orchestune-recover) を参照してください。

---

### 2.3 レビュー待機が timeout / stall した

`scripts/wait_for_review.py` は無限待機せず、以下の終了コードと診断 JSON（`--output-file`）で終了します。

| 終了コード | 意味 | 対処手順 |
| :--- | :--- | :--- |
| **Exit `20`** | `--timeout`（既定 1800 秒）超過（`review_timeout`） | 元プロセスの終了を確認したうえで、同じ reviewer に対して `--no-post --round <n>` で **1 回だけ**待機を再開する |
| **Exit `21`** | 進行中 tracker が `--stall-grace`（既定 600 秒）変化なし（`review_stalled`） | tracker の最終更新と見える場合は workflow run を確認し、同様に `--no-post --round <n>` で再開する |
| **Exit `30`** | 結果未到達・partial・stale・Completed だが本文なし | 判断せず `--no-post` で再取得する（tracker 表だけでは合格扱いにならない） |

- **多重起動禁止**: 待機プロセスは常に 1 本のみにし、`pgrep -f` / `pkill -f` による監視・停止は行わないでください。
- 有限回の再開でも完了しない場合は、timeout を pass / skip に読み替えず、`orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout`（または `review-stalled`）で安全に停止します。
- reviewer の切り替えは人間の明示指示がある場合のみ `--switch-reviewer` で行います。詳細は [usage.md — レビュートリガーの再開と置換](usage/claim-and-complete.md#レビュートリガーの再開と置換) および [usage.md — レビュー待機の timeout と stall](usage/claim-and-complete.md#レビュー待機の-timeout-と-stall) を参照してください。

---

### 2.4 ローカル CI が重い・`local-fast-and-remote` で `complete` が失敗した

2 CPU 環境（Antigravity VM 等）でテスト実行が重い場合は、役割分担モードを活用します。

- **TDD・実装反復中**: 対象ファイル限定かつ `--no-cov` で回す（`uv run pytest <対象> --no-cov`）。
- **コミット・PR 作成直前**: リモート CI ゲートが有効な環境（`ci-evidence-source = "local-fast-and-remote"` または `"remote"`）では `./scripts/local-ci.sh --mode fast`（Windows: `.\scripts\local-ci.ps1 -Mode fast`）で高速確認してから PR を作成し、GitHub Actions の `full` 通過を待ちます。
- **`complete` が `fast` 証跡を拒否した場合**:
  - `ci-evidence-source = "local"`（既定）または `"local-or-remote"` では、ローカル `fast` 証跡単独の完了は **Fail-Closed で拒否**されます。
  - `local-fast-and-remote` でも、オフライン・`required-ci-checks` 未設定・リモート未通過の状態では `fast` 単独で完了できません。
  - いずれの場合も、リモート Required Checks の全通過を待つか、ローカルで `./scripts/local-ci.sh --mode full` を実行して `full` 証跡を取り直してから `orchestune agent complete --apply` を再実行します。

推奨環境変数（`ORCHESTUNE_TEST_WORKERS=2`・`ORCHESTUNE_SHARED_MYPY_CACHE=1` 等）や自動 `full` 昇格条件の詳細は [usage.md — ローカル CI モード](usage/claim-and-complete.md#ローカル-ci-モードfast--fullと-2-cpu-vm-推奨プロファイル) を参照してください。

---

### 2.5 worktree や Footprint が競合・拡張が必要になった

- **実装中に宣言外のファイルを触る必要が出た場合**: コミット前に task worktree 内から予約とリモートリースを拡張します（Issue 本文を手で書き換えただけでは保持中の予約は広がりません）。
  ```bash
  orchestune agent claim <issue_number> --apply --amend-footprint --add-path <path>
  ```
- **別タスクと Footprint 重複警告が出た場合**: interactive 作業では続行しつつ重複先を記録し、相手が先にマージされたらリベースします（詳細: [usage.md — footprint 重複の警告](usage/claim-and-complete.md#footprint-重複の警告) / [予約の拡張](usage/claim-and-complete.md#予約の拡張--amend-footprint)）。
- **中断した claim や未回収の予約が残っている場合**: 出力された診断の指示に従い `--resume <claim_id>` または `orchestune recover` で復旧します（詳細: [usage.md — recover](usage/recovery-and-maintenance.md#1-ローカルclaimの復旧orchestune-recover)）。

---

## 3. `replan` / `remediate` / `recover` / `maintenance` の使い分け

迷ったときは「**何を変えたいか**」でコマンドを選びます。いずれも既定はプレビューです。

| コマンド | 対象 | いつ使うか | やってはいけないケース | 詳細リファレンス |
| :--- | :--- | :--- | :--- | :--- |
| **`orchestune replan`** | 未着手の分解計画（世代全体） | 要件変更や設計見直しで、**まだ着手されていない子タスク群**を新しい分解世代へ安全に置き換えたい | すでに進行中・完了済みの作業を無理に消す用途（既存履歴を保護するため停止する） | [planning-and-provision.md §4 replan](usage/planning-and-provision.md#4-未着手の分解世代を置き換えるorchestune-replan) |
| **`orchestune remediate`** | 親スコープ内の追加タスク | 進行中または統合中の親 EPIC に、不足テスト・不具合修正などの**補修サブタスクを後から追加**したい | 既存分解世代の全面作り直し（`replan` を使う） | [usage.md — remediate](usage/planning-and-provision.md#5-親スコープ内の補修タスクを追加するremediate) |
| **`orchestune recover`** | 個別 Issue の claim / 状態 | 中断したローカル claim の解放、マーカー修復、`blocked` タスクの再起動、放置 `in-progress` の解放を行いたい | 稼働中プロセスの強制終了（停止確認なしの強行は不可） | [usage.md — recover](usage/recovery-and-maintenance.md#1-ローカルclaimの復旧orchestune-recover) |
| **`orchestune maintenance`** | 台帳ファイル・一時成果物 | 肥大化した `events.jsonl` / `run_state.json` の圧縮（`compact`）や、古いレポート・`.orchestune/tmp/` の整理（`prune`） | 完了済み worktree の通常回収（まず `orchestune gc` を使う） | [usage.md — maintenance](usage/recovery-and-maintenance.md#2-ランタイム台帳の圧縮と古い成果物の整理orchestune-maintenance) |

---

## 4. Web AI 定期タスクによる自動巡回参加（3 ステップ導入）

GitHub 上の open な EPIC Issue をタスクボードに見立て、VM 付き Web AI（定期タスク等）が常駐 Webhook サーバーや公開 API なしで自律的に子タスクを 1 件ずつ実装・PR 作成・完了報告できる運用手順です。

### Step 1: 対象リポジトリへスキルを導入する

リポジトリルートで `orchestune-worker` を含むスキル一式を導入し、リポジトリに配置します。

```bash
orchestune skills install --target all --scope project
```

### Step 2: 最小権限の GitHub 認証（Fine-grained PAT）を設定する

Web AI の VM 環境へ対象リポジトリ限定の **Fine-grained PAT**（または `gh auth login`）を設定します。必要な最小権限は次のとおりです。

| Repository permission | 権限レベル | 用途 |
| :--- | :--- | :--- |
| **Contents** | Read and write | ブランチ push、リモート CAS リース（`refs/orchestune/leases/*`）の取得・解放 |
| **Issues** | Read and write | EPIC / 子 Issue の参照、Outcome Record コメント投稿、状態ラベル遷移 |
| **Pull requests** | Read and write | PR 作成・更新、レビュー返信コメントの投稿 |
| **Actions** | Read-only | リモート CI ワークフロー実行状態の確認 |
| **Checks** | Read-only | PR Required Checks（リモート CI 証跡）の確認 |

定期実行の先頭で `gh auth status` を確認し、**未認証または権限不足の場合は状態変更や再試行を行わず安全に停止**してください。

### Step 3: Web AI の定期タスクを登録する

エフェメラル VM（起動ごとにローカルの `run_state.json` や worktree が消える環境）では、1 回の定期起動を **空振り時の軽量プリチェック → 短め TTL claim → 実装・PR・レビュー → `complete --apply`** で完結させます。

```bash
# 1. 未 clone の場合は blobless clone、既存 checkout なら最新化
git clone --filter=blob:none <repo_url> && cd <repo_dir>
# （既存 checkout の場合: git fetch --prune）

# 2. 認証確認（未認証なら即停止）
gh auth status

# 3. 空振り時の軽量 dry-run プリチェック（Exit 23 なら worktree 作成せず即終了）
orchestune agent claim --next --any-parent --json

# 4. 候補がある場合のみ短め TTL（3600 秒）で確保し、orchestune-worker に従って 1 件完結
orchestune agent claim --next --any-parent --apply --ttl 3600 --json
```

> **プロンプト設定例**: 「`skills/orchestune-worker/SKILL.md` に従い、`parent_issue_number` を省略して `--any-parent` で dry-run プリチェックを実行してください。Exit `23` なら即終了し、候補がある場合のみ `--apply --ttl 3600` で 1 件確保して実装・PR・レビュー・`orchestune agent complete --apply` まで完結させてください（`max_tasks: 1`）。」

### 制御側（`--integrate-only`）との役割分担

単一制御所有者契約を維持するため、Web AI ワーカーと制御側マシンで責務を明確に分離します。

| 役割 | 実行者 | 主な責務 | 禁止事項 |
| :--- | :--- | :--- | :--- |
| **実行ワーカー（Pull 側）** | Web AI 定期タスク（複数可） | `--any-parent` 巡回、短め TTL（`--ttl 3600`）での claim、実装・テスト・PR・レビュー、`orchestune agent complete --apply`（リモート CI 証跡＋リース解放） | `orchestune-dispatch` の実行、`gh issue edit` による直接ラベル操作、リモートリースの強制削除 |
| **単一制御・統合所有者（Push 側）** | 制御マシン（1 台のみ） | `orchestune-dispatch --apply --integrate-only -p <EPIC>`（必要に応じて `--loop`）による親ブランチ統合・子クローズ・GC、および**失効リモートリースの Fail-Closed 回収**（open PR なしなら `status:queued` へ復帰、未マージ open PR ありなら `--adopt-pr` 案内付きで `status:blocked-human-review` へ遷移） | 複数マシンからの `orchestune-dispatch` 同時実行 |

コマンド詳細と EPIC ランキング規則は [usage.md — Pull 型参加ワーカー](usage/claim-and-complete.md#pull-型参加ワーカーorchestune-agent-claim---next-と-orchestune-worker) を参照してください。

---

## 5. 詳細リファレンスへのリンク

- **環境構築・クラウド実行・GitHub Actions 単一実行者契約**: [setup.md](setup.md)
- **全コマンド仕様・分解計画スキーマ・統合ゲート詳細**: [usage.md](usage.md)
- **状態ラベル一覧と遷移条件**: [status-labels.md](status-labels.md)
- **検証契約と誤動作検出の対照**: [verification-contracts.md](verification-contracts.md)
