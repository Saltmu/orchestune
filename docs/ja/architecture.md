# アーキテクチャと設計思想

Orchestuneがどのように並列開発タスクを競合なく構築し、エージェントを自律駆動させ、最終的に安全にマージするのか、その内部設計とアーキテクチャについて説明します。

## このドキュメントの読み方

| 知りたいこと | 読む箇所 |
| --- | --- |
| 全体の流れ | [1. システム全体像](#1-システム全体像) |
| なぜこの設計なのか | [2. コア設計思想](#2-コア設計思想) |
| 各サブシステムの仕様 | [3. 主要サブシステム概要](#3-主要サブシステム概要)と、そこからリンクする詳細文書 |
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

エンジン側からGitHubへの読み書きは、すべてL1アダプタ（`forge` / `git_cli`）を経由します。この封じ込めは[4.2節](#42-ciで機械的に検証される不変条件)のとおりCIによって機械的に検証されます。

Integratorのトリガーは、子PRではなく子Issueの`status:done`ラベルです。マージ前CIに使う一時worktreeは、エージェントの隔離worktreeとは別に確保されます。エンジンがエージェントの作業領域へ書き込むことはありません。

---

## 2. コア設計思想

### 2.1 設計目標: クオーター効率

Orchestuneは個人開発者と少人数チームのためのオーケストレーターです。AI利用クオーター（サブスクリプションのセッション/週次の使用枠）は固定で、人間が席にいられる時間も限られています。

以下のすべての設計判断は、ただ1つの最適化目標から導かれています。それは、**消費したクオーター1単位あたりに生み出される「完成した、マージ可能な成果物」を最大化すること**です。個々のタスクの実時間を最短化することは目標では**ありません**。小さなタスクであれば、分解・Issue起票・ディスパッチを経るより、エージェントに直接依頼するほうが速く、消費クオーターも少なくて済みます。

この目標は、設計全体に次の3つの形で表れています。

* **最大の無駄は手戻りである**: マージコンフリクト、粒度を誤ったサブタスク、実装の重複は、いずれもクオーターを二重に消費させます。競合分析と共有コントラクトゲートはわずかな事前計画コストと引き換えに手戻りを回避し、マージ前CIは機械的な破綻が下流へ波及する前に捕捉します。
* **並列実行は目的ではなく手段である**: 独立したサブタスクがあれば、1つのエージェントが順番に消費するのではなく、複数のエージェントが同時にクオーターを消費できます。DAG構築は、そのタスクが許す限りの**安全な**並列度を見つけ出すために存在します。
* **並列実行をクオーター効率へ変換するのは「無人運転」である**: この利得は、人間が席を外している間（夜間や、ステートレスなCIランナー上）でも処理が進んで初めて実現します。状態をGitHubから自己修復する設計、子レベルの統合を人間を待たずに自動マージする設計、人間の判断を2点へ限定する設計は、すべてこのためです。サブタスクごとに人間のクリックを要求する設計では、パイプラインが人間の在席状況で停滞します。

<a id="determinism"></a>

### 2.2 決定論: LLMは判断、共有状態の自動遷移はPython

LLM呼び出しはクオーターを消費する希少な操作です。したがってOrchestuneは、**判断が代替不能な箇所（分解、実装、統合diffの意味的レビュー、`status:not-needed`の判定）にのみLLMを使い、それ以外はすべて決定論的なPythonで処理します**。ラベルのポーリング、DAGの再計算、ローカル状態の再構築、GC、エスカレーションは、いずれも「エージェントに考えさせる」ことも可能ですが、その都度クオーターを支払うことになります。

この方針には2つの効果があります。決定論的に処理した分だけ直接の消費が減り、非決定的な挙動が生む手戻り（2.1節で述べた最大の無駄）も減ります。

LLMとPythonの分担は、「LLMが何をしないか」ではなく、**スコープ**、つまり誰の領域へ書き込むかで線を引いています。

| | 書き込み先 |
|---|---|
| **LLM** | 自分に割り当てられた隔離領域（worktreeと自分のブランチ）、および判断の表明（Outcome Record・コメント・PR。Cloud Routineにおける独立検証レビュアーの判定ラベル付与を含む） |
| **Python** | **共有状態のうち自動で進む部分**（子PRから親ブランチへの統合マージ、Issueの生死、通常サイクルのラベル遷移、依存関係の解決、クオーター台帳の更新） |
| **人間** | **検収マージ**（親ブランチから`main`への最終PR。「唯一の人間クリック」） |

通常の実装ワーカーエージェントが、共有のGitHubラベルを直接操作することはありません。要件が既に満たされていると判断した場合も、ラベルを書き換えるのではなく、Outcome Record（`<!-- orchestune:outcome -->`、`result: not-needed`）をコメントとして投稿します。commit・push・PR作成も、自分のブランチの中だけで完結します。

唯一の例外はCloud Routineにおける独立検証レビュアーセッションで、`integration_coordinator`の指示に従って合否判定ラベルを付与します。**その成果を共有状態へ取り込むかどうかを決めるのは、エージェント自身ではありません。**

#### 前提: LLMもインフラも間違える

決定論だけでは足りません。LLMの出力もインフラも失敗しうるため、Orchestuneは**逸脱点を個別に列挙し、それぞれに決定論的な検知と回復を用意します**。

| 逸脱 | 検知 | 決定論的な処理 |
|---|---|---|
| 分解の誤り（未確立の共有拡張ポイント） | [共有コントラクトゲート (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#5-通常のfootprint重複と共有コントラクトゲートの違い) | 警告 |
| 計画の陳腐化（`symbols`が実在しない） | [ASTによるシンボル検証 (dag-and-scheduling.md)](architecture/dag-and-scheduling.md#6-分解計画とコードベースの突合陳腐化検知) | Issue本文へ中立な注記 |
| 宣言の誤り（footprint外への変更） | 実行時の逸脱検知（`dispatch.locks.check_footprint_deviation`） | Conflict Graph再計算（除外規則と回数上限つき） |
| インフラの失敗（ローカル状態の消失） | — | [GitHubを真実とする再構築 (state-recovery.md)](architecture/state-recovery.md#2-github-as-single-source-of-truth) |
| エージェントの自己申告（`result: not-needed`） | 記憶を持たない独立セッションによる再検証（Cloud Routineターゲット使用時のみ） | Outcome Recordとラベル遷移経由でPython側が決定論的にクローズ |

そして、**ループには上限があり、終端があります**。ただし、現状ではすべての経路がそうなっているわけではありません。

- 既定で有界: 実行時Conflict Graph再計算の回数、並行実行数（`max-concurrent`）、ゾンビ／タイムアウト回収による再投入回数（`--max-task-reclaims`、既定3回）。
- タスクのタイムアウト: **既定で有効**です（`task-timeout-seconds = 7200`。外部実行は停止確認まで枠を保持）。
- Integrator自身の待機: 依存準備・CI・親Issueごとのサイクルに期限があります。確認済みのtimeoutはGitHub上の回数に基づいて最大`max-integration-timeout-retries`回だけ再試行され、停止・rollback・書き込みを確認できない場合は人間確認のために保持されます（[統合 §5](architecture/integration.md#bounded-execution)）。
- 時間単位の起動数上限（`max-launches-per-window`）とトークン消費の上限: **既定では無効**で、必要な場合は明示的な設定が要ります（[使い方とコマンドリファレンス](usage.md)参照）。

自動的に収束できない場合、対象Issueは`status:blocked-human-review`へ遷移して停止します。

`tests/test_architecture.py`は、有限なリトライ／回収／レビュータイムアウト設定と宣言済み終端動作の対応を機械的に検証します。この検査は意図的に明示的なレジストリ方式です。回収ループの命名規約に一致する新設定に終端対応がなければ失敗させる一方、無関係な有界制御は個別機能のテストに委ねます。

> **既知の欠落**: 現時点で、終端へ到達しない経路が1つあります。
> - **トークン消費の観測不可**。`max_tokens_per_window`は、クラウドのディスパッチターゲット（`ClaudeCodeCloudRoutineDispatchTarget`・`CodexCloudDispatchTarget`）では発火しません。`collect_usage`の既定実装が`None`を返し、両ターゲットとも上書きしていないためです。クラウドセッションの消費量を問い合わせるポーリングAPIは公開されておらず、`is_complete`すらPR作成をプロキシシグナルにしています。したがって**無人運転の主経路ではトークン上限が効きません**。
>
>   これは永続化以前の問題で、そもそも記録すべきデータが生成されません。APIが公開され次第の再検討となります。なお`recompute_count`/`forced_serial`（子Issue本文）と`launch_history`（親Issue本文）は永続化済みで、この欠落の対象外です。

Orchestuneが**目指す**のは「常に自動で解決すること」ではなく、**収束するか、人間が対処可能な状態で停止するかのいずれかであること**です。上記の通りこれは設計目標であって、現時点で全経路が満たしているわけではありません。

<a id="human-approval-points"></a>

### 2.3 人間の承認ポイント

Orchestuneは、人間が**内容を判断・レビューする**地点を「分解点」と「検収（最終受け入れ）」の2点のみに限定する設計を採っています。親ブランチによる二層モデルでは、この2点がそのまま「人間がクリックする箇所」とも一致します。子レベルの統合はCI通過と子レビュー証跡の検証（既定）を条件に完全自動で進み、人間が操作するのは親ブランチ→mainの最終PRのマージだけです。

1. **分解ゲート**: ディスパッチ開始前に、人間が `decomposition_plan.md`（サブタスクの粒度、footprint、依存関係）をレビューし承認します。
2. **検収ゲート（唯一の人間クリック）**: 親Issue配下の全子Issueが自動クローズされた後にIntegratorが作成する、`parent/issue-{N}` → `main`の最終PRを、人間がレビューしてマージします。マージが検知されると、Integratorが親Issueを自動的にクローズします。別途手動でクローズする必要はありません。

分解ゲートと検収ゲートの間では、子レベルの統合PRマージ・CI検証・リベース・Issueクローズはすべて人間の判断を介さずに進行します。`risk:flagged` ラベルはリスクのあるサブタスクを可視化するためのものであり、追加の承認ゲートとしては機能しません。

#### 判断が2点だけで十分な理由

各サブタスクの履歴（Issue、PR、コミット、CIログ）はすべてGitHub上に保存されます。そのため、人間のレビュー労力を事前（分解）と事後（検収の1マージ）に集約しても、途中の子レベル統合を逐一見ることなくトレーサビリティを維持できます。

#### per-task承認の代替としてのCI

子レベルの統合におけるマージ前CI検証は、実質的にサブタスク単位の人間レビューの代替として機能します。すべての子レベル統合PRは`parent/issue-{N}`にマージされる前にCIをパスする必要があるため、個々の差分を人間が見なくても機械的な正しさは自動的に担保されます。

#### 二層レビューゲート（第1層子レビュー証跡ゲート ＋ 第2層統合PRセマンティックレビューゲート）

CIだけが自動ゲートではありません。Orchestuneでは子PRレビュー（第1層）と統合PRセマンティックレビュー（第2層）の二段構えで安全性を担保します。

- 開発スキル（第1層）: 子PR上でレビューループを実行し、LLMが指摘ごとに判断を記録します。
- `orchestune complete --apply --result done`: その判断表を、PRから取得し直したレビュー状態・レビュー対象SHAと突き合わせて検証し、結果をレビュー証跡としてdone Outcome Recordへ保存します。検証に失敗した場合はcompleteを拒否し、何も投稿しません。
- Integrator & Runner（第2層）: 複数タスク統合PRに対して、Dispatcher post-cycleの `SemanticReviewCycleRunner` がセマンティックレビュー・修正ループを駆動し（既定 `required`）、Integratorが確定します。子タスク1件の場合は単一タスクFast-Pathで即時統合されます。ローカルCLIターゲット（`claude-cli`, `codex-cli`, `agy-cli`, `grok-cli`）使用時、fixエージェントはメインチェックアウトではなく `dispatch.local_semantic_fix` が管理する入力SHAからの専用 detached worktree で実行され、operation 終端時に削除されます。

既定の`required`では、マージ対象のコミットに対する合格証跡を持たない子が1件でもあれば統合をfail-closedで停止し、親Issueを`status:blocked-human-review`へ遷移させます。詳細は[integration.md](architecture/integration.md)、運用・再開・移行は[使い方 §4.5](usage.md#45-子レビュー証跡ゲートと第2層セマンティックレビューゲート)を参照してください。

#### トレーサビリティの補完

`orchestune-dispatch`のイベントログ（`events.jsonl`）はCI実行のたびに揮発するため、それ単独では恒久的な履歴になりません。そこでapplyモードの各ディスパッチサイクルは、終了時に親Issueへサイクルレポートをコメントとして投稿します。投稿の条件・内容・失敗時の扱いと、サイクルレコードの計測値（`timings`）は[ディスパッチサイクルレポートと計測 (dispatch-cycle.md)](architecture/dispatch-cycle.md)にまとめています。

これにより、人間のレビュー労力を最も判断価値の高い2点（スコーピングと最終受け入れの1マージ）に集中させつつ、その間の機械的な処理（子レベルの自動マージ・自動クローズ、リベース、依存順序制御）は完全自動化されています。

---

## 3. 主要サブシステム概要

各サブシステムの詳細な仕様・計算式・制御フローは、次の個別ドキュメントに記載しています。

### 3.1 DAG構築・スケジューリング・競合制御
詳細: [DAG構築・スケジューリング・競合制御 (dag-and-scheduling.md)](architecture/dag-and-scheduling.md)

* **二重グラフモデル**: 因果関係（`depends_on`）を管理する**Precedence DAG**と、排他関係（`footprint`/`symbols`/`shared_contract`の重複）を管理する**Conflict Graph**を分離。
* **類似度計算と競合分析**: IDF重み付きOtsuka-Ochiai類似度によるメタデータ重複分析（Co-Coder論文適応）。
* **スケジューリングアルゴリズム (#660)**: クリティカルパス（bottom level）、後続解放数、完了履歴に基づく推定コスト・手戻りリスク、時間窓トークン予算（Token Budget）、飢餓回避agingによる多角的なスコアリング。
* **Execution Profiles & モデル選定 (#670)**: タスクの抽象プロファイル（`deep-reasoning`, `fast-code`等）を設定ファイルに基づいて具体的なLLMモデル・推論強度へ決定論的に解決（`resolve_execution_profile` / `ExecutionSelection`）。#660 スケジューラは「いつ・どのタスクを起動するか」、Execution Profilesは「どのように実行するか」を受け持ち、責務を明確に分けています。
* **共有コントラクトゲート & ASTシンボル検証**: 未確立の共有拡張ポイントに対する並列書き込みのhotspot検出、および計画とコードベースのAST突合による陳腐化検知。

### 3.2 自己修復（ステートリカバリ）機能
詳細: [ステートレスCIと自己修復 (state-recovery.md)](architecture/state-recovery.md)

* **ステートレス実行モデル**: GitHub Actions等の揮発性CI環境前提で、ディスク上のローカル状態消失時もGitHub上のIssue/PR状態からシームレスに再構築。
* **GitHub as Single Source of Truth**: `status:*` ラベルおよびPRブランチからの状態再構築と、ゾンビ／タイムアウト回収（`task_reclaim_counts`、#512）の終端保護。
* **リポジトリ整合性control loop**: `ConsistencySupervisor`が修復判断、実行順序、有界な再試行、authoritativeな再観測、結果集約を単一所有します。typed ExecutorはForge、Git、process、worktree、`run_state.json`への変更をlive preconditionの背後へ閉じ込めます。off/shadow/repair設定が段階化するのは追加のrepository-wide loopだけであり、既存の安全なstatus、recovery、GC自己修復境界はdefaultで有効なままです。詳細は[ステートレスCIと自己修復](architecture/state-recovery.md#3-リポジトリ整合性control-loop)を参照してください。

### 3.3 統合（Integration）と自動リベース
詳細: [統合パイプライン・二層モデル・自動リベース (integration.md)](architecture/integration.md)

* **親ブランチによる二層モデル**: `parent/issue-{N}` による長命ブランチを活用し、子タスクの統合はCI通過後に完全自動でマージ・クローズ。
* **自動リベース（stack）**: [共通stack target policy](architecture/integration.md#dependency-target-fallback)が**CI通過済みでまだ実効完了していない単一の依存先タスクのブランチ**をtargetとして返したときにだけ、下流の仕掛かり中ブランチをそのブランチへリベース。
  * targetが無ければリベースを見送り、起動時のbaseは`parent/issue-{N}`（親Issue未設定なら`origin/main`）へfallbackする。
  * targetがある場合の起動baseはその依存先ブランチになるため、`parent/issue-{N}`へマージ済みの成果物を引き継ぐかはそのブランチ次第。
* **検収ゲート**: 全子タスク完了後にIntegratorが作成する `parent/issue-{N}` → `main` の最終PRを人間がレビュー・マージ（唯一の人間クリック）。
* **排他制御と設計前提**: 同一マシンファイルロック前提（#377）、GitHub Actionsでの `concurrency` グループ推奨、およびCAS多層防御（#435）。

<a id="dependency-cycle-context"></a>

### 3.4 CycleContext Session / Unit of Workと依存状態の単一窓口

`CycleContext`は1 dispatch cycleの公開Session / Unit of Workです。初期観測と
同一cycleで確認済みの差分を所有しますが、GitHubと`RunState`の永続データそのものは
所有しません。`CycleQueries`は不変な`CycleTask` metadataと意味付きの依存・状態
queryを公開し、raw依存宣言はDAG consumerへ派生済み`SubTask`入力としてだけ渡します。
L2の`CycleTaskView`がquery実装を所有し、queryとrecordの窓口である`_CycleState`と
可変cycle ledgerを共有します。
`CycleActions`はcycleの`RunState`を所有し、Contextへ一度だけbindされるため、全phaseは
同じ境界で観測と記録を行います。

record APIは外部I/Oを行わず、呼出側の成功確認済みの事実だけを受け入れます。
`record_transition`はIssue、遷移先状態、実行中の主張を再試行や遷移規則より先に
検証します。確認済み完了には後から終端ラベルを付けられますが、古い非終端更新と
完了後の実行中状態は拒否します。起動factはboolを除く正のPIDまたは非空の外部IDを
必要とし、無効なhandle・時刻は`None`へ正規化します。不確定な起動を確定起動として
公開しません。

更新後を読む呼出側は`record_*`後に再queryします。Dispatcherは公開`DispatchSnapshot`や
サイクル凍結点は導入しません。分散transaction、自動rollbackも導入しません。

依存関係の契約は、次の詳細文書で定義しています。

- [Identity / Lifecycle / Policyとstack契約](architecture/dag-and-scheduling.md#dependency-three-layers)
- [record APIの成功postcondition](architecture/state-recovery.md#dependency-record-postconditions)
- [共通target policyとfallback](architecture/integration.md#dependency-target-fallback)

### 3.5 ディスパッチサイクルレポートと計測
詳細: [ディスパッチサイクルレポートと計測 (dispatch-cycle.md)](architecture/dispatch-cycle.md)

* **サイクルレポート**: applyモードの各ディスパッチサイクルの終了時に、選定タスク・逸脱・完了・昇格の要約を親Issueへコメントとして投稿（#396）。
* **計測値（`timings`）**: サイクルレコードに、phaseごとの所要時間と`gh`の試行数を記録。

---

## 4. モジュール層構造とパッケージ境界

`orchestune/__init__.py` は、パッケージの公開APIを `__all__` で宣言します。
そこに列挙されていないものはすべて内部実装であり、非推奨期間を置かずに
改名・削除される可能性があります。

### 4.1 5つの層

最終受け入れレビューの依頼部品 `integrator.final_acceptance_review` は、表の `integrator.*` に含まれるL2です。L3の `integrator.parent_completion` から呼び出します。

`orchestune/` のすべてのモジュールは、ちょうど1つの層に属します。モジュールは
自分と同じ層、または下位の層からのみimportでき、上位の層からはimportできません。

表の `pkg.*` は、トップレベルパッケージ `pkg` のモジュールのうち、表のほかの項目で個別に書かれていないものすべて（パッケージ自身の `__init__` とサブパッケージを含む）を表し、`name` はそのモジュール1つを表します（パッケージ名だけの `name` はその `__init__` です）。`pkg.*` は、パッケージのモジュールが最も多く属する層の行に書き、ほかの層に属するモジュールだけをその層の行に個別に書きます。機能パッケージ（`claim`、`complete`、`dispatch` など）は、1つの機能の CLI（L4）・手順（L3）・処理本体（L2）・データ型（L0）をまとめたもので、中を層で分けるのは意図した構成です。`review.local_evidence` は `review.*` 配下の L0 に属し、ローカル CLI・サブエージェント共通の Layer-1 レビュー証跡スキーマ、digest 検証、および `review.judgment` 向け変換を定義します。`complete.local_review_runner` は `complete.*` 配下の L2 で、ローカル CLI の起動とサブエージェント証跡の記録を行い、Git 参照は `infra.git_cli` だけを使います。`complete.ci_evidence_models` は `complete.*` 配下の L2 に属し、`ci_evidence.json` の v2 スキーマ定義・例外・生 JSON バリデーションを提供します。

read証跡は、claim時の開始点、`complete --read-evidence` の凍結済みOutcome、統合済みreader snapshotをつないで、記録済みの読み取り依存を親統合前に双方向で照合します。`read_dependencies.contracts` は共有v1型と純粋な判定規則を持ち、`codec` / `detection` / `validation` / `report_codec` / `snapshot_codec` はL0です。`read_dependencies.git` と `storage` はGit object・snapshotを扱うL1です。`claim.read_checkpoint`、`complete.read_evidence`、`integrator.read_context` / `read_gate` / `read_reports` / `read_publish`、`dispatch.semantic_review.read_context` はL2の既存claim・complete・第2層レビュー・統合処理に接続します。

Integratorは新しいreaderの入力に対する順方向、同一試行内、親へ統合済みreaderに対する逆方向の候補を検出します。内容・pathの交差は `candidate_stale` であり、意味的な不整合を断定しません。候補時は既存の第2層レビューへreport digestと候補を渡し、headまたはreportが変われば再検証します。read証跡の欠落や部分coverageは `unknown` のままです。`stale-read-gate` の既定 `advisory` は表示のみ、`off` は検出を省略し、`required` は完全なcoverageと必要な第2層検証が揃うまで親更新を止めます。これは記録されたGit管理下のファイル依存だけを扱い、未観測のreadや意味的正しさまでは保証しません。[旧#490](https://github.com/Saltmu/orchestune/issues/490)は設計背景であり、tool-call telemetryやserializabilityを保証するものではありません。


| 層 | 役割 | モジュール |
| --- | --- | --- |
| **L4** | **エントリポイント**<br/>`main()` を持つモジュール | `blocked_cli`, `bootstrap`, `claim.cli`, `cli`, `complete.cli`, `config_wizard.cli`, `context.cli`, `dag.cli`, `dispatch.dispatcher`, `dispatch.doctor.cli`, `dispatch.gc_cli`, `dispatch.review_cli`, `dispatch.reviewer_cli`, `installer.cli`, `maintenance.cli`, `monitor`, `provisioning.cli`, `recovery.cli`, `remediation.cli`, `replan.cli`, `scratch.cli`, `workflow.cli`, `local_trial.cli` |
| **L3** | **ワークフロー**<br/>ディスパッチサイクルと統合パイプライン | `claim.amend`, `claim.service`, `complete.service`, `complete.unclaimed`, `config_wizard.tui`, `config_wizard.wizard`, `dispatch.cycle.run`, `dispatch.cycle.actions`, `dispatch.cycle.context`, `dispatch.cycle.execution`, `dispatch.cycle.execution_contracts`, `dispatch.cycle.report`, `dispatch.cycle.state_changes`, `dispatch.gc_service`, `dispatch.phase.gc`, `dispatch.phase.rebase`, `dispatch.phase.reconciliation`, `dispatch.phase.scheduling`, `dispatch.loop`, `dispatch.postcycle`, `dispatch.pre_scheduling_integration`, `dispatch.reporting.report`, `installer.doctor`, `installer.engine`, `installer.migration`, `integrator`, `integrator.child_issue_close`, `integrator.coordinator`, `integrator.parent_completion`, `integrator.review_gate`, `integrator.steps`, `integrator.types`, `maintenance`, `maintenance.prune`, `provisioning.flow`, `recovery.abandoned_in_progress`, `recovery.blocked_restart`, `recovery.external_service`, `recovery.service`, `remediation.apply`, `replan.apply`, `local_trial.service` |
| **L2** | **ドメイン**<br/>DAG構築・スコアリング・ディスパッチ機構 | `claim.*`, `complete.*`, `config_wizard.*`, `tui.*`, `config_schema`, `execution_profiles`, `consistency.*`, `context.compose`, `dag.*`, `dependencies.*`, `dispatch.*`, `installer.*`, `integrator.*`, `issue_notice`, `issue_parsing`, `ledger.*`, `pr_link_notice`, `pr_link_notice_trust`, `provisioning.*`, `recovery`, `recovery.external_completion`, `recovery.external_execution`, `recovery.release_review`, `remediation.*`, `replan.*`, `session_dirs`, `setup_skills`, `parent_status`, `status_snapshot`, `targets.*`, `task_branch_resolution`, `worktree_ops.*`, `workflow.stages`, `workflow.check`, `workflow.next`, `workflow.readers`, `workflow.guidance`, `local_trial.*` |
| **L1** | **アダプタ**<br/>外部開発ツールを実行するモジュール群 | `forge.*`, `infra.*`, `read_dependencies.git`, `read_dependencies.storage`, `context.fetch`, `context.storage` |
| **L0** | **インフラ**<br/>純粋なDTOと依存を持たないヘルパ | `blocked_report`, `bounded_limit`, `branch_naming`, `claim`, `claim.contracts`, `claim.lease_contracts`, `complete`, `complete.contracts`, `config_contracts`, `consistency.contracts`, `consistency.models`, `consistency.vocabulary`, `context.*`, `dag`, `dag.models`, `dispatch`, `dispatch.config`, `dispatch.cycle`, `dispatch.cycle.events`, `dispatch.doctor`, `dispatch.doctor.models`, `dispatch.launch`, `dispatch.phase`, `dispatch.recovery`, `dispatch.reporting`, `dispatch.reporting.progress`, `dispatch.result`, `dispatch.retry_policy`, `dispatch.semantic_review`, `dispatch.timings`, `dispatch.usage_limit`, `exit_codes`, `footprint_paths`, `infra`, `infra.command_metrics`, `infra.execution_deadline`, `infra.json_state`, `infra.process_utils`, `installer`, `installer.contracts`, `integrator.timeout_policy`, `labels`, `lock_contracts`, `merge_evidence`, `models`, `not_needed_review_contract`, `operator_guidance`, `outcome_record`, `ownership_contracts`, `plan_identity`, `plan_writer`, `pr_freshness`, `provisioning`, `recovery.contracts`, `remediation`, `remediation.models`, `replan`, `replan.models`, `review.*`, `scratch`, `task_metadata`, `validation`, `version`, `workflow`, `workflow.contracts`, `local_trial`, `local_trial.contracts`, `local_trial.models`, `read_dependencies.*` |

（補足: Push / Pull ハイブリッド運用の分散リース契約は L0 の `claim.lease_contracts`、Git ref CAS リース操作と 3 層分散 Footprint 照合は L2 の `claim.*` 配下 `claim.remote_lease` / `claim.distributed_footprint`、`claim --next` の選出・取得フローは L3 `claim.service` / L4 `claim.cli` に配置されています。）

純粋なデータ転送モジュール（`models`, `dag.models`, `dispatch.result`）を
アダプタより下の **L0** に置いているのは、`GitHubForge` が `IssueRecord` /
`PrRecord` を返すためです。DTOを、それを生成するアダプタより上位に置くと、
この依存が上向きになってしまいます。

L4の定義は「`main()` を持ち、`cli` 以外からはimportされない」ことであって、「argparse配線しか含まない」ことではありません。`cli` が例外なのは、残り5つへ処理を振り分ける役割だからです（ガード側では `ALLOWED_L4_DEPENDENTS` として表現されています）。

新規のコードは常にその振る舞いを所有する層に配置する必要があり、境界は引き続きこの節と`tests/test_architecture.py`で機械的に検証されます。

#### 共有実行台帳（ledger）

`ledger` は `claim`・`complete`・`dispatch`・`integrator`・状態表示が共有する
L2 の基盤です。ledger の依存規則は一般のレイヤー規則より厳しく、ledger 内部の参照を
許可する一方、`orchestune` 内の外部依存は L0/L1 に限定します（4.2節のルール6）。
ledger は claim・dispatch に依存しません。

各モジュールの責務、所有権契約、および `targets`・リポジトリ設定・consistency status
kernel の境界は、[共有実行台帳とパッケージ境界 (ledger.md)](architecture/ledger.md)に
まとめています。`ledger.recovery_receipts` は操作別の型付き復旧receipt recordと
JSON codecを管理し、`ledger.events_compaction` は `events.jsonl` の単一所有者ロック下の
原子的圧縮・アーカイブと `intent_id` チェックポイント保持を担います。`ledger.run_state_compaction` は
`run_state.json` の完了済み履歴を fail-closed でアーカイブおよびコンパクションします。さらに L3 の `maintenance` / `maintenance.prune` が古いレポート・`.orchestune/tmp/`・完了済みログの保護付き整理を担い、L4 の `maintenance.cli` が `orchestune maintenance compact` / `prune` のエントリポイントを提供します。`ActiveWorktree` の詳細な仕様とライフサイクルの優先順位は
[ステートレスCIと自己修復 (state-recovery.md)](architecture/state-recovery.md#active-worktree-lifecycle)
を参照してください。

### 4.2 CIで機械的に検証される不変条件

`tests/test_architecture.py` が毎回以下をすべて検証するため、上記の表が
コードから静かに乖離することはありません。

1. **依存は下向きのみ**:
   厳密に上位の層に属するモジュールをimportすることはできません。特にL4のエントリポイントをimportしてよいのは、それらを合成する `cli` だけです。
2. **`git` / `gh` の実行はL1に閉じ込める**:
   いずれかのコマンドを指定する `subprocess` 呼び出しは以下のとおり厳密に分割されており、他のモジュールが新たに持つことは許されません。

   | コマンド | 実行を許可されるモジュール |
   | --- | --- |
   | `gh` | `forge.admin` |
   | `git` | `infra.git_cli` |

   対象はVCS・GitHubクライアントの表面のみです。それ以外の外部プロセス起動は意図的に対象外としており、ガードもしていません。具体的には、`dispatch.targets` はエージェントのCLIを起動し、`dispatch.rebase` はCIスクリプトを実行します。uvによる依存関係の同期やリポジトリローカルな `.venv` の仮想環境操作は、L1アダプタの `infra.python_env` にカプセル化しています。

   この検査の範囲は次のとおりです。ガードはソースからコマンドを読み取るため、検出できるのはリテラルのリストに限られます（直接渡す場合と、スコープ内のいずれかの代入がリテラルを束縛した変数を渡す場合です）。通常のコードに対して信頼できる程度にはPythonのスコープ規則を模しており、分岐とループを追い、クラス本体をメソッドから切り離し、`global` / `nonlocal` を尊重し、第1位置引数だけでなく `args=` キーワードも読みます。

   ただし評価は一切行いません。そのため、実行時に組み立てたコマンド、設定から読み込んだコマンド、他モジュールから渡されたコマンドは、まったく検出できません。

   この線引きは意図的なものです。この不変条件が存在する目的は、L2のモジュールで `run_git` ではなく `subprocess` を使ってしまうといった**事故を捕まえること**であって、意図的な回避を防ぐことではありません。`git_cli` の外で `git` を実行したい人はそうできますし、テストファイル内の静的検査でそれを止めることはできません。それを止めるのはコードレビューです。したがって `git` / `gh` のargvはリテラルで書き、ここでの失敗は「これはL1に属する」という合図として扱ってください。回避すべきパズルではありません。

3. **循環インポートはゼロ**:
   循環インポートは禁止されています。また、循環検知をすり抜ける関数内import（内部モジュールに対するもの）も禁止です。起動時間短縮のためにエントリポイントのimportを遅延させる `cli` のみが例外となります。
4. **表は網羅的である**:
   `orchestune/` 配下のすべての `.py` ファイルが、英語版・日本語版の両ドキュメントでちょうど1つの層に現れる必要があります。ただし `orchestune/__init__.py` 自身のみ意図的な例外です。パッケージルートは境界の**中にいる**のではなく境界を**宣言する**側であるため、層を持たずルール1の対象にもなりません。何をimportしてよいかは別途検査しており、L4のエントリポイントを取り込んでいないことを専用のテストが表明します（これが例外化によって失われうる性質であるためです）。
5. **パッケージ間循環の禁止（許容リスト付き ratchet）**:
   モジュール単位の循環禁止（ルール3）に加えて、トップレベルパッケージ（`orchestune.<pkg>`、単一モジュールはそのモジュール名）間での循環importも禁止されます。同一レイヤー内または上位→下位レイヤーであっても、パッケージ間の循環は許容されません。
   - 既存の循環は `KNOWN_PACKAGE_CYCLE_EDGES` の許容リストに明示的な理由と解消予定Issueを付与して記録されており、元の縮約グラフの強連結成分（SCC）から循環エッジを抽出して検査されます。
   - 新たな未許容循環の追加はCIで阻止され、リファクタリングにより解消された循環エッジは許容リストからの削除が機械的に強制されます（ratchet）。
   - パッケージルート（`orchestune/__init__.py`）は公開APIを再公開・宣言する側であるため（ルール4参照）、パッケージ間循環の検査対象外となります。
6. **ledger の依存は内部参照と L0/L1 のみ**:
   一般の下向きレイヤー規則だけでは禁止できない別の L2 モジュールへの依存も、
   L3/L4 への依存とともに専用テストで拒否します。`tests/test_ledger_architecture.py`
   の合成グラフは同じガードを呼び出し、パッケージ初期化・ネストしたモジュールの
   許可・禁止方向を検証します。所有権契約は依存を持たず、補助テストで
   ledger → claim/dispatch と complete → dispatch の依存がないことも維持します。

### 4.3 なぜ `Forge` はクラスではなくプロトコルなのか

L1の境界は、単一の具象クライアントではなく3つの `Protocol` クラスとして
表現されています。これにより、呼び出し側は実際に使うGitHubの機能だけに
依存できます。

- `IssueForge`: Issueの読み取りとラベル操作
- `PullRequestForge`: PRの列挙・作成・マージ
- `RepoAdminForge`: 認証確認と必須ラベルの初期化

`Forge` はこれらの合成であり、`GitHubForge` が唯一の `gh` 実装です。ラベルの
初期化しか行わない呼び出し側（`run_bootstrap`）は `RepoAdminForge` を受け取る
ため、誤ってPR系APIを呼び出すことができず、テストダブルも20個ではなく
2個のメソッドで済みます。

抽象がプロトコルであるため、テストはモジュール属性をパッチする代わりに
フェイクを注入できます。`IntegratorConfig(forge=...)` や
`DispatcherConfig(forge=...)` はプロトコルを満たす任意のオブジェクトを
受け付け、共有フィクスチャ `fake_forge` がその実体を提供します。
