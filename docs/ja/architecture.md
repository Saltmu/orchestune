# アーキテクチャと設計思想

Orchestuneがどのように並列開発タスクを競合なく構築し、エージェントを自律駆動させ、安全に統合・マージするのか、その全体構造・設計原則・パッケージ境界を説明します。

## このドキュメントの読み方

| 知りたいこと | 読む箇所 |
| --- | --- |
| 全体の流れ | [1. システム全体像](#1-システム全体像) |
| なぜこの設計なのか | [2. コア設計思想](#2-コア設計思想) |
| 各サブシステムの仕様 | [3. 主要サブシステム概要](#3-主要サブシステム概要)とリンク先の詳細文書 |
| モジュールの置き場所とimport規則 | [4. モジュール層構造とパッケージ境界](#4-モジュール層構造とパッケージ境界) |
| `ledger`と所有権契約、共有パッケージの境界 | [共有実行台帳とパッケージ境界 (ledger.md)](architecture/ledger.md) |
| 親Issueへのサイクルレポートと計測値 | [ディスパッチサイクルレポートと計測 (dispatch-cycle.md)](architecture/dispatch-cycle.md) |

---

## 1. システム全体像

Orchestuneは、GitHubを「唯一の信頼できる情報源（Single Source of Truth）」とし、決定論的なPython制御エンジンがLLM実装エージェントをオーケストレーションするアーキテクチャを採用しています。人間が関与するのは前段の「分解ゲート」と後段の「検収ゲート」の2点のみで、その間はすべて自律的に進行します。

```mermaid
graph TD
    HU1["人間: 分解ゲート<br/>decomposition_plan.md の承認"]
    HU2["人間: 検収ゲート<br/>唯一の人間クリック"]

    subgraph GH ["GitHub (Source of Truth)"]
        GI["Issues<br/>status:* / shared_contract:*"]
        GP["子ブランチ / 子PR"]
        PB["parent/issue-N"]
        MB["main"]
    end

    subgraph ENG ["Orchestune Engine (決定論的Python)"]
        L1["Forge / git_cli (L1)<br/>gh・git を実行する唯一の境界"]
        REC["State Recovery (L2)<br/>GitHubからの状態再構築"]
        DAG["DAG Engine (L2)<br/>Precedence DAG・Conflict Graph"]
        DP["Dispatcher (L4/L3)<br/>スケジューリング・worktree作成・リベース"]
        IG["Integrator (L3)<br/>マージ前CI・自動統合・最終PR作成"]
    end

    subgraph EX ["Agent Execution"]
        WT["隔離Git Worktree（子タスクごと）"]
        AG["AIコーディングエージェント<br/>Claude Code など"]
    end

    HU1 -->|承認| DAG
    GI -->|ラベル・PR状態の読み取り| L1
    L1 -->|状態復元| REC
    REC -->|実行状態の再構築| DP
    DAG -->|Ready集合・排他制約| DP
    DP -->|footprint / symbols| DAG
    DP -->|worktree作成・タスク起動| AG
    AG -->|隔離領域で作業| WT
    WT -->|commit / push / PR| GP
    GI -->|status:done ラベル検知| IG
    IG -->|専用一時worktreeでマージ前CI| PB
    IG -->|CI通過後に自動マージ| PB
    IG -->|子Issueを自動クローズ| GI
    GP -->|CI通過済み・未完了の依存先ブランチを検知| DP
    DP -->|下流の仕掛かり中ブランチを依存先ブランチへリベース| GP
    IG -->|全子Issue完了 → 最終PR作成| MB
    HU2 -->|レビューしてマージ| MB
```

- エンジン側からGitHubへの読み書きは、すべてL1アダプタ（`forge` / `git_cli`）を経由します（[4.2節](#42-ciで機械的に検証される不変条件)でCIが機械検証）。
- Integratorのトリガーは子PRではなく子Issueの`status:done`ラベルです。マージ前CI用の一時worktreeはエージェントの隔離worktreeとは別に確保され、エンジンがエージェントの作業領域へ書き込むことはありません。

---

## 2. コア設計思想

### 2.1 設計目標: クオーター効率

Orchestuneは個人開発者と少人数チームのためのオーケストレーターです。AI利用クオーター（セッション/週次の使用枠）と人間の在席時間はどちらも有限であるため、すべての設計判断はただ1つの目標――**消費クオーター1単位あたりの「完成した、マージ可能な成果物」を最大化すること**――から導かれています（単一タスクの最短化は目的ではなく、小さな作業は直接エージェントへ依頼する方が効率的です）。

* **最大の無駄は手戻り**: マージコンフリクト、粒度を誤ったサブタスク、実装重複はクオーターを二重に消費します。競合分析・共有コントラクトゲート・マージ前CIは、わずかな事前コストで手戻りの波及を防ぎます。
* **並列実行は手段**: DAG構築は、安全に並列化できる独立サブタスクを抽出し、複数エージェントで同時にクオーターを消費できるようにするために存在します。
* **無人運転が並列性を効率へ変換する**: 夜間やステートレスCI上で人間の在席を待たずに進めるため、GitHubからの自己修復、子レベル自動マージ、人間の判断の2点限定を採用しています。

<a id="determinism"></a>

### 2.2 決定論: LLMは判断、共有状態の自動遷移はPython

LLM呼び出しはクオーターを消費する希少な操作です。Orchestuneは**判断が代替不能な箇所（分解、実装、統合diffの意味的レビュー、`status:not-needed`の判定）にのみLLMを使い、ラベル監視・DAG再計算・状態再構築・GC・エスカレーションはすべて決定論的なPythonで処理します**。

責務の境界は「誰の領域へ書き込むか（スコープ）」で引かれています。

| 主体 | 書き込み先 |
| --- | --- |
| **LLM** | 割り当てられた隔離領域（worktree・自分のブランチ）および判断の表明（Outcome Record・コメント・PR。Cloud Routineの独立検証レビュアーによる判定ラベル付与を含む） |
| **Python** | **共有状態のうち自動で進む部分**（子PR→親ブランチ統合マージ、Issueの生死、通常サイクルのラベル遷移、依存解決、クオーター台帳の更新） |
| **人間** | **検収マージ**（親ブランチ→`main`の最終PR。「唯一の人間クリック」） |

通常の実装ワーカーは共有ラベルを直接操作せず、要件充足済みと判断した場合も Outcome Record（`<!-- orchestune:outcome -->`、`result: not-needed`）をコメント投稿します。Cloud Routineの独立検証レビュアーのみが指示に従って判定ラベルを付与しますが、共有状態へ取り込むかの最終実行は常にPython側が行います。

#### 逸脱検知と有界な終端

LLMもインフラも失敗しうる前提で、逸脱点ごとに決定論的な検知・回復経路を用意しています。

| 逸脱 | 検知 | 決定論的な処理 |
| --- | --- | --- |
| 分解の誤り（未確立の共有拡張ポイント） | [共有コントラクトゲート (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#5-通常のfootprint重複と共有コントラクトゲートの違い) | 警告 |
| 計画の陳腐化（`symbols`が実在しない） | [ASTによるシンボル検証 (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#6-分解計画とコードベースの突合陳腐化検知) | Issue本文へ中立な注記 |
| 宣言の誤り（footprint外への変更） | 実行時の逸脱検知（`dispatch.locks.check_footprint_deviation`） | Conflict Graph再計算（除外規則と回数上限つき） |
| インフラの失敗（ローカル状態の消失） | — | [GitHubを真実とする再構築 (state-recovery.md)](architecture/state-recovery.md#2-github-as-single-source-of-truth) |
| エージェントの自己申告（`result: not-needed`） | 記憶を持たない独立セッションによる再検証（Cloud Routine時） | Outcome Recordとラベル遷移経由でPython側がクローズ |

すべての回復ループは有界であり、自動的に収束できない場合は対象Issueを`status:blocked-human-review`へ遷移させて停止します。

- **既定で有界**: Conflict Graph再計算回数、並行実行数（`max-concurrent`）、ゾンビ/タイムアウト回収の再投入回数（`--max-task-reclaims`、既定3回）、タスクタイムアウト（`task-timeout-seconds = 7200`、外部実行は停止確認まで枠を保持）。
- **Integratorの待機期限**: 依存準備・CI・親Issueごとのサイクルに期限を設け、確認済みタイムアウトのみGitHub上の記録に基づき最大`max-integration-timeout-retries`回再試行します。停止・rollback・書き込みを確認できない場合は人間確認のため保持します（[統合 §5](architecture/integration.md#bounded-execution)）。
- **明示設定で有効化**: 時間枠の起動上限（`max-launches-per-window`）とトークン消費上限（[使い方とコマンドリファレンス](usage.md)参照）。
- **機械検証**: `tests/test_architecture.py`が有限リトライ/回収/レビュータイムアウト設定と終端動作の対応を明示レジストリで検証します。

> **既知の欠落（トークン消費の観測不可）**: `max_tokens_per_window`はクラウドターゲット（`ClaudeCodeCloudRoutineDispatchTarget`・`CodexCloudDispatchTarget`）では発火しません。クラウド消費量を問い合わせる公開APIがなく、`collect_usage`が`None`を返すためです（`recompute_count` / `forced_serial` / `launch_history`は永続化済みで対象外）。

Orchestuneの目標は「常に自動解決する」ことではなく、**収束するか、人間が対処可能な状態で安全に停止するか**のいずれかに到達させることです。

<a id="human-approval-points"></a>

### 2.3 人間の承認ポイントと品質ゲート

人間が内容を判断・クリックする地点は2点に限定されています。

1. **分解ゲート**: ディスパッチ開始前に`decomposition_plan.md`（粒度・footprint・依存関係）をレビュー・承認する。
2. **検収ゲート（唯一の人間クリック）**: 全子Issueの自動クローズ後にIntegratorが作成する`parent/issue-{N}` → `main`の最終PRをレビュー・マージする（マージ検知後、親Issueも自動クローズ）。

この間、子レベルの統合PRマージ・CI検証・リベース・Issueクローズは人間の判断を介さず自律進行します（`risk:flagged`ラベルは可視化専用でブロックしません）。各サブタスクの履歴はGitHub上に保全され、applyモードのディスパッチサイクルごとに親Issueへサイクルレポートを投稿することでトレーサビリティを補完します（[dispatch-cycle.md](architecture/dispatch-cycle.md)）。

機械的・意味的な安全性は**マージ前CI**と**二層レビューゲート**で担保します。

- **第1層（子PRレビュー証跡ゲート）**: 開発スキルが子PR上でレビューループを実行して指摘ごとの判断を記録し、`orchestune agent complete --apply --result done`がPRの最新レビュー状態・レビュー対象SHAと照合してdone Outcome Recordへ保存します。検証失敗時は投稿せず拒否します。
- **第2層（統合PRセマンティックレビューゲート）**: 複数タスク統合PRに対し、post-cycleの`SemanticReviewCycleRunner`がセマンティックレビュー・修正ループを駆動し（既定`required`）、Integratorが確定します（単一タスク時はFast-Pathで即時統合）。ローカルCLIターゲット使用時、fixエージェントは`dispatch.local_semantic_fix`が管理する入力SHAからの専用detached worktreeで実行され、終了時に削除されます。
- 既定の`required`では合格証跡が欠ける子が1件でもあればfail-closedで停止し、親Issueを`status:blocked-human-review`へ遷移させます（詳細: [integration.md](architecture/integration.md)、運用: [ディスパッチ・統合・監視 §2.5](usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)）。

---

## 3. 主要サブシステム概要

詳細な仕様・計算式・制御フローは各個別ドキュメントに分離しています。

### 3.1 DAG構築・スケジューリング・競合制御
詳細: [DAG構築・スケジューリング・競合制御 (dag-and-scheduling.md)](architecture/dag-and-scheduling.md)

* **二重グラフモデル**: 因果依存（`depends_on`）の**Precedence DAG**と、排他制約（`footprint` / `symbols` / `shared_contract`重複）の**Conflict Graph**を分離。
* **類似度・競合分析**: IDF重み付きOtsuka-Ochiai類似度によるメタデータ重複分析（Co-Coder論文適応）。
* **スケジューリング (#660) と Execution Profiles (#670)**: クリティカルパス・後続解放数・コスト/手戻りリスク・トークン予算・agingで「いつ・誰を起動するか」を決め、`Execution Profiles`（`deep-reasoning`, `fast-code`等）が設定からモデル・推論強度を解決（`resolve_execution_profile` / `ExecutionSelection`）して「どう実行するか」を担います。
* **共有コントラクトゲート & ASTシンボル検証**: 未確立の共有拡張ポイントのhotspot検出と、計画とコードベースのAST突合による陳腐化検知。

### 3.2 ステートレスCIと自己修復
詳細: [ステートレスCIと自己修復 (state-recovery.md)](architecture/state-recovery.md)

* **GitHub as Single Source of Truth**: 揮発性CI環境を前提とし、ローカル状態消失時もGitHubの`status:*`ラベル・PRブランチから再構築。ゾンビ/タイムアウト回収には`task_reclaim_counts`上限（#512）を適用。
* **リポジトリ整合性control loop**: `ConsistencySupervisor`が修復判断・順序・有界再試行・再観測・結果集約を単一所有し、型付きExecutorがlive preconditionの背後で変更を実行します（`off` / `shadow` / `repair`は追加のrepository-wide loopのみを段階化）。

### 3.3 統合パイプライン・自動リベース・読み取り陳腐化ゲート
詳細: [統合パイプライン・二層モデル・自動リベース (integration.md)](architecture/integration.md)

* **親ブランチ二層モデル**: 長命ブランチ`parent/issue-{N}`へ子PRをCI通過後に自動マージ・クローズし、全完了後に最終PRを作成。任意で`integrator.final_acceptance_review`（L2、`integrator.parent_completion`から呼出）による最終受け入れレビュー依頼を行います。
* **自動リベース（stack）**: [共通stack target policy](architecture/integration.md#dependency-target-fallback)が**CI通過済みで未実効完了の単一依存先ブランチ**を返したときのみリベースを実行。targetが無い場合はリベースを見送り、起動baseは`parent/issue-{N}`（未設定時は`origin/main`）へfallbackします。
* **排他制御**: 同一マシンファイルロック（#377）、GitHub Actionsの`concurrency`グループ推奨、およびCAS多層防御（#435）。
* **読み取り依存と陳腐化ゲート（`read_dependencies` / `stale-read-gate`）**: claim時の開始checkpoint、`complete --read-evidence`の凍結Outcome、統合済みreader snapshotをつなぎ、順方向・同一試行内・逆方向の読み取り交差を検出します。交差は`candidate_stale`（意味的不整合の断定ではない）として第2層レビューへ渡し、欠落や部分coverageは`unknown`のまま扱います。`stale-read-gate`は既定`advisory`（表示のみ）、`off`（省略）、`required`（完全coverageと第2層検証完了まで親更新を停止）。対象はGit管理下の記録済みファイル依存に限られ、未観測readやserializabilityは保証しません（設計背景: [旧#490](https://github.com/Saltmu/orchestune/issues/490)）。

<a id="dependency-cycle-context"></a>

### 3.4 CycleContext（1サイクルのSession / Unit of Work）

`CycleContext`は1ディスパッチサイクルの公開Session / Unit of Workであり、初期観測と同一サイクル内で確認済みの差分を所有します（永続データの正本はGitHubと`RunState`側に留めます）。`CycleQueries`（実装: L2 `CycleTaskView`）と`CycleActions`（`RunState`所有、Contextへ一度だけbind）は`_CycleState`を通じて同一境界を共有し、全phaseが一貫した依存・状態ビューを参照します。

- `record_*` APIは外部I/Oを行わず、呼出側の成功確認済み事実のみを受理します（`record_transition`は遷移規則より先にIssue・状態・実行主張を検証し、不確定な起動を確定起動として公開しません）。
- 更新後を読む呼出側は`record_*`後に再queryします。Dispatcherは公開`DispatchSnapshot`やサイクル凍結点は導入しません（分散トランザクションや自動rollbackも非導入）。
- 詳細契約: [Identity / Lifecycle / Policyとstack契約](architecture/dag-and-scheduling.md#dependency-three-layers) / [record APIの成功postcondition](architecture/state-recovery.md#dependency-record-postconditions) / [共通target policyとfallback](architecture/integration.md#dependency-target-fallback)

### 3.5 ディスパッチサイクルレポートと計測
詳細: [ディスパッチサイクルレポートと計測 (dispatch-cycle.md)](architecture/dispatch-cycle.md)

* applyモードの各ディスパッチサイクル終了時に、選定タスク・逸脱・完了・昇格の要約を親Issueへ投稿（#396）し、サイクルレコードへphaseごとの所要時間と`gh`試行数を`timings`として記録します。

### 3.6 補助サブシステム（運用・コンテキスト・対話UI）

* **共有コンテキスト索引 (`context.*`)**: 確定済み成果の収集・SQLite索引化・決定的BM25検索・予算付きコンテキスト構成を提供。
* **ローカル試行 (`local.*`)**: GitHubを介さず単一リポジトリ内で計画承認→実装→CI→別セッションレビューを試行するワークフロー。
* **保守・コンパクション (`maintenance.*`, `ledger.*_compaction`)**: 単一所有者ロック下での`events.jsonl`・`run_state.json`アーカイブ/圧縮および一時ファイル整理。
* **対話設定とTUI (`config_wizard.*`, `tui.*`)**: `orchestune.toml`の対話生成・編集と、オプショナル依存`orchestune[tui]`に基づくTextual共通基盤（Concert Hall配色・日英切替・非TTY/未導入時フォールバック）。

---

## 4. モジュール層構造とパッケージ境界

`orchestune/__init__.py`が公開APIを`__all__`で宣言します。そこに含まれないものはすべて内部実装であり、予告なく改名・削除される可能性があります。

### 4.1 5つの層

`orchestune/`配下の全モジュール（`orchestune/__init__.py`を除く）はちょうど1つの層に属し、**同じ層または下位の層からのみimport可能**です。

**表記ルール**: 表の`pkg.*`は、トップレベルパッケージ`pkg`のうち他行に個別記載されていない全モジュール（`__init__`およびサブパッケージ含む）を指し、`name`はその単一モジュールを指します（裸のパッケージ名は`__init__`）。機能パッケージ（`claim`、`complete`、`dispatch`、`read_dependencies`等）は1機能内のCLI（L4）・ワークフロー（L3）・ドメイン処理（L2）・契約/DTO（L0）を意図的に層分割しています。

| 層 | 役割 | モジュール |
| --- | --- | --- |
| **L4** | **エントリポイント**<br/>`main()` を持つモジュール | `claim.cli`, `cli`, `complete.cli`, `config_wizard.cli`, `context.cli`, `dag.cli`, `dispatch.dispatcher`, `dispatch.doctor.cli`, `dispatch.gc_cli`, `dispatch.review_cli`, `installer.cli`, `maintenance.cli`, `monitor`, `provisioning.cli`, `recovery.cli`, `remediation.cli`, `replan.cli`, `scratch.cli`, `workflow.cli`, `routing.cli`, `local.cli` |
| **L3** | **ワークフロー**<br/>ディスパッチサイクルと統合パイプライン | `claim.amend`, `claim.service`, `complete.service`, `complete.unclaimed`, `config_wizard.tui`, `config_wizard.wizard`, `dispatch.cycle.run`, `dispatch.cycle.actions`, `dispatch.cycle.consistency_adapters`, `dispatch.cycle.status_initialization`, `dispatch.cycle.context`, `dispatch.cycle.execution`, `dispatch.cycle.execution_contracts`, `dispatch.cycle.report`, `dispatch.cycle.state_changes`, `dispatch.gc_service`, `dispatch.phase.gc`, `dispatch.phase.rebase`, `dispatch.phase.reconciliation`, `dispatch.phase.scheduling`, `dispatch.loop`, `dispatch.queue`, `dispatch.postcycle`, `dispatch.pre_scheduling_integration`, `dispatch.reporting.report`, `installer.doctor`, `installer.engine`, `installer.migration`, `integrator`, `integrator.automerge_step`, `integrator.child_issue_close`, `integrator.coordinator`, `integrator.parent_completion`, `integrator.remote_ci_gate`, `integrator.review_gate`, `integrator.step_preflight`, `integrator.steps`, `integrator.types`, `maintenance`, `maintenance.prune`, `maintenance.stats`, `maintenance.sync`, `maintenance.sync_records`, `provisioning.flow`, `recovery.abandoned_in_progress`, `recovery.blocked_restart`, `recovery.external_service`, `recovery.plan_service`, `recovery.service`, `remediation.apply`, `replan.apply`, `local.service` |
| **L2** | **ドメイン**<br/>DAG構築・スコアリング・ディスパッチ機構 | `claim.*`, `complete.*`, `config_wizard.*`, `tui.*`, `config_schema`, `dispatch_profiles`, `execution_profiles`, `consistency.*`, `context.compose`, `dag.*`, `dependencies.*`, `dispatch.*`, `installer.*`, `integrator.*`, `issue_notice`, `issue_parsing`, `ledger.*`, `pr_link_notice`, `pr_link_notice_trust`, `provisioning.*`, `recovery`, `recovery.diagnose`, `recovery.plan_builder`, `recovery.external_completion`, `recovery.external_execution`, `recovery.release_review`, `remediation.*`, `replan.*`, `session_dirs`, `parent_status`, `status_snapshot`, `targets.*`, `task_branch_resolution`, `worktree_ops.*`, `workflow.stages`, `workflow.check`, `workflow.next`, `workflow.readers`, `workflow.guidance`, `routing.connector_observation`, `routing.decide`, `routing.observe`, `routing.target_resolution`, `local.*` |
| **L1** | **アダプタ**<br/>外部開発ツールを実行するモジュール群 | `forge.*`, `infra.*`, `local.agent`, `read_dependencies.git`, `read_dependencies.storage`, `read_dependencies.cross_epic_storage`, `context.fetch`, `context.storage` |
| **L0** | **インフラ**<br/>純粋なDTOと依存を持たないヘルパ | `blocked_report`, `bounded_limit`, `branch_naming`, `claim`, `claim.contracts`, `claim.lease_contracts`, `claim.global_reservation_contracts`, `claim.global_reservation_rules`, `claim.global_reservation_gc`, `complete`, `complete.contracts`, `config_contracts`, `consistency.contracts`, `consistency.models`, `consistency.vocabulary`, `context.*`, `cycle_cache_contracts`, `dag`, `dag.models`, `dispatch`, `dispatch.config`, `dispatch.cycle`, `dispatch.cycle.events`, `dispatch.doctor`, `dispatch.doctor.models`, `dispatch.launch`, `dispatch.phase`, `dispatch.recovery`, `dispatch.queue_contracts`, `dispatch.reporting`, `dispatch.remote_lock_contracts`, `dispatch.reporting.progress`, `dispatch.result`, `dispatch.retry_policy`, `dispatch.semantic_review`, `dispatch.timings`, `dispatch.usage_limit`, `exit_codes`, `footprint_paths`, `infra`, `infra.command_metrics`, `infra.execution_deadline`, `infra.json_state`, `infra.local_process_env`, `infra.process_utils`, `installer`, `installer.contracts`, `integrator.failure_diagnostics`, `integrator.timeout_policy`, `labels`, `lock_contracts`, `merge_evidence`, `models`, `not_needed_review_contract`, `decision_explanation`, `operator_guidance`, `outcome_record`, `ownership_contracts`, `plan_identity`, `plan_writer`, `pr_freshness`, `remote_ci_checks`, `provisioning`, `recovery.contracts`, `recovery.plan_contracts`, `remediation`, `remediation.models`, `replan`, `replan.impact_models`, `replan.models`, `review.*`, `scratch`, `task_metadata`, `validation`, `version`, `workflow`, `workflow.contracts`, `routing`, `routing.contracts`, `local`, `local.contracts`, `local.models`, `read_dependencies.*` |

**層配置の設計ポイント**:

- **DTOをL1より下のL0に置く理由**: `GitHubForge`（L1）が`IssueRecord`・`PrRecord`を返すため、純粋なDTOをL1より上位に置くと依存が上向きになります。
- **コネクタ登録のL2モジュール（封筒型v2）**: 公開 wire は `schema_version: 2` 封筒型へ統一されており、`provisioning.connector_envelope` が不変型・strict JSON decoder（重複キー検出・暗黙変換禁止）・canonical digest、`provisioning.connector_validation` が共通検証入口、`provisioning.connector_validation_flow` が検証済み状態からのアクション選択・reconcile・verify、`provisioning.connector_plan` が `draft_preview` / `preview` / `approved_plan` 構築を担います。`connector_reconcile`・`connector_verify`・`connector_parent_guard` は旧 permissive decoder を撤去し共通検証への純粋委譲とします。
- **L4の定義**: 「`main()`を持ち、`cli`以外からimportされない」ことで定義されます。`cli`が各サブコマンドのエントリポイントへ振り分ける唯一の例外であり、`ALLOWED_L4_DEPENDENTS`で管理されます。
- **機能パッケージの層分割例**:
  - `claim`: 分散リース契約（L0 `claim.lease_contracts`）、Git ref CASリース・3層Footprint照合・適格EPIC発見（L2 `claim.remote_lease` / `claim.distributed_footprint` / `claim.epic_board`）、選出・取得ワークフロー（L3 `claim.service`）、CLI（L4 `claim.cli`）。
  - `dispatch` リモート排他ロック: schema v1 契約（L0 `dispatch.remote_lock_contracts`）、Git ref CAS 取得・期限切れ奪取・延長・解放・セッション管理（L2 `dispatch.remote_lock`）、`--apply` / `--loop` 統合と Fail-Closed 終了コード `2`（L3 `dispatch.loop` / L4 `dispatch.dispatcher`）。
  - `review` / `complete`: 第1層レビュー証跡スキーマ（L0 `review.local_evidence`）、ローカルCLIレビュー起動・`ci_evidence.json` v2検証（L2 `complete.local_review_runner` / `complete.ci_evidence_models`）。
  - `read_dependencies`: 共有v1契約と純粋判定（L0 `read_dependencies.*`）、Git object・snapshot操作（L1 `read_dependencies.git` / `storage`）、既存フロー接続（L2 `claim.read_checkpoint`, `complete.read_evidence`, `integrator.read_*`, `dispatch.semantic_review.read_context`）。

#### 共有実行台帳（ledger）

`ledger`は`claim`・`complete`・`dispatch`・`integrator`・状態表示が共有するL2基盤です。一般の層規則より厳しく、外部依存をL0/L1に限定しています（[4.2節ルール6](#42-ciで機械的に検証される不変条件)）。各モジュールの責務（`recovery_receipts`、`events_compaction`、`run_state_compaction`等）と所有権契約は[ledger.md](architecture/ledger.md)、`ActiveWorktree`のライフサイクル優先順位は[state-recovery.md](architecture/state-recovery.md#active-worktree-lifecycle)を参照してください。

### 4.2 CIで機械的に検証される不変条件

`tests/test_architecture.py`が毎回以下を検証するため、上記の層表がコードから静かに乖離することはありません。

1. **依存は下向きのみ**: 厳密に上位の層に属するモジュールはimportできません。L4エントリポイントをimportできるのは振り分けを担う`cli`のみです。
2. **`git` / `gh` の実行はL1に閉じ込める**: `subprocess`で`git`・`gh`を起動できるモジュールは下表に限定されます。

   | コマンド | 実行を許可されるモジュール |
   | --- | --- |
   | `gh` | `forge.admin` |
   | `git` | `infra.git_cli` |

   エージェントCLI起動（`dispatch.targets`）やCIスクリプト実行（`dispatch.rebase`）は対象外であり、uv・`.venv`操作はL1 `infra.python_env`に集約しています。静的検査はソース上のリテラルargvを走査してL2等での誤用事故を捕捉する設計であり、失敗時はL1へ切り出す合図として扱います。
3. **循環インポートはゼロ**: モジュール間の循環importおよび循環検知をすり抜ける関数内内部importを禁止します（遅延起動のための`cli`のみ例外）。
4. **表は網羅的である**: `orchestune/`配下の全`.py`ファイル（境界宣言側である`orchestune/__init__.py`を除く）が、日英両ドキュメントでちょうど1つの層に現れる必要があります。`__init__.py`がL4をimportしないことも別途検証します。
5. **パッケージ間循環の禁止（許容リスト付きratchet）**: トップレベルパッケージ（`orchestune.<pkg>`）間の循環importを、同一層・下向き方向を含めて禁止します。既存の循環のみ`KNOWN_PACKAGE_CYCLE_EDGES`に理由と解消予定Issue付きで記録し、新規追加を阻止しつつ解消済みエッジの削除を機械強制します（`orchestune/__init__.py`は対象外）。
6. **ledgerの依存は内部参照とL0/L1のみ**: `tests/test_ledger_architecture.py`が別のL2およびL3/L4への依存を拒否し、`ledger → claim/dispatch`および`complete → dispatch`の非依存を維持します。

### 4.3 なぜ `Forge` はクラスではなくプロトコルなのか

L1のGitHub境界は単一の具象クライアントではなく3つの`Protocol`に分割されています。

- `IssueForge`: Issueの読み取りとラベル操作
- `PullRequestForge`: PRの列挙・作成・マージ
- `RepoAdminForge`: 認証確認と必須ラベルの初期化

`Forge`はこれらの合成であり、`GitHubForge`が唯一の`gh`実装です。最小のProtocolだけを受け取ることで（例: `run_bootstrap`は`RepoAdminForge`のみ）、意図しないAPI呼出を防ぎ、テストもモジュールパッチではなく`fake_forge`フィクスチャ等の軽量なフェイク注入で完結できます。
