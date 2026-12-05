# status:* ラベルのライフサイクル

`remediate --apply` で新規作成する補修タスクは、provisionと同じ初期ラベルを使います。
未完了の依存ありは `status:blocked`、依存なし・全依存完了済みは `status:queued` に加え、priorityと必要に応じてriskを付けます。
既存Issueにlifecycleラベルがない場合は `transition_status_label` のINITとして1つだけ付け、
既存のqueued/blockedや再開中のlifecycleを保持します。補助ラベルは変更しません。
登録だけではDispatcherを起動せず、次の通常サイクルで状態を評価します。

Orchestuneは、各サブタスクの進行状況をGitHub Issueの`status:*`ラベルとして
Source of Truthに保持します（[アーキテクチャ](./architecture.md)の「自己修復」で
述べた通り、`run_state.json`が消失してもこのラベルとオープンなPRから状態を
再構築できます）。本ドキュメントでは、10種類の`status:*`ラベルそれぞれが
「いつ・どのコードによって・どんな条件で」付与・解除・遷移されるかを一覧します。

対象ラベルとその定義は`orchestune/labels.py`の`StatusLabel`および`orchestune/forge/admin.py`の`REQUIRED_LABELS`（`orchestune bootstrap`実行時にGitHub上へ自動作成）を正としています。

## ラベル一覧

| ラベル | 意味 |
|---|---|
| `status:queued` | ディスパッチャーによる起動待ち |
| `status:blocked` | 未解決の依存関係により起動不可 |
| `status:in-progress` | エージェントが起動され作業中 |
| `status:done` | サブタスクの作業が完了 |
| `status:not-needed` | 対応不要と判定された（既にmainに実装済み等） |
| `status:blocked-human-review` | 人間の確認待ちで一時停止 |
| `status:blocked-recompute` | footprint逸脱によるConflict Graph再計算の影響でブロック |
| `status:force-serial` | Conflict Graph再計算のリトライ上限超過により強制直列化 |
| `status:manual-merge-required` | 自動リベース失敗により手動マージが必要 |

## 役割と通常遷移表

`orchestune/ledger/status_machine.py`は、`status:*`ラベルの役割・通常のlifecycle遷移・
追加／除去の計画を表す、Forgeに依存しない純粋モジュールです（ラベルの読み書きや
コールバックは行いません）。ラベルを実際に付け替える`transition_status_label`
（`orchestune/ledger/status_labels.py`）は、この計画を「追加 → 台帳確定コールバック →
旧ラベルを1要素ずつ列挙して除去」の順にForgeへ適用します。外部から見える挙動
（呼び出し履歴・Iterableの遅延評価・例外時の部分適用）は変えていません。

### 役割（`LABEL_ROLES`）

| 役割 | ラベル | 扱い |
|---|---|---|
| ACTIVE | `queued` / `blocked` / `in-progress` | lifecycle。同時に1つだけ持つ |
| ESCALATION | `blocked-human-review` / `manual-merge-required` | lifecycle。人間の確認が要る |
| FINAL | `done` / `not-needed` | lifecycle。終端 |
| AUXILIARY | `blocked-recompute` / `force-serial` / `external-lock` | lifecycleと共存できる補助ラベル |

単一性の検証対象は、ACTIVE・ESCALATION・FINALを合わせた7種類のlifecycleです
（`LIFECYCLE_ROLES`）。`orchestune/ledger/status_labels.py`の
`PRIMARY_STATUS_LABELS`（ACTIVEの3種類。順序は`in-progress` / `queued` / `blocked`）と
`TERMINAL_ESCALATION_LABELS`（ESCALATIONの2種類）は、この役割表から既存の明示順序で
導出しており、公開名・型・値・順序は変わりません。`consistency`側の同名
`PRIMARY_STATUS_LABELS`は7種類のlifecycleを表す別の契約で、統合していません。

### 通常遷移表（`ALLOWED_TRANSITIONS`）

通常のlifecycle遷移の**正は`ALLOWED_TRANSITIONS`**です。下表と図はこれに合わせ、
`tests/test_status_machine.py`が表と図の整合性を機械的に検証します。全lifecycleラベルは
同一操作の再実行として**自己遷移**（例: `blocked` → `blocked`）も許可されます。この表は
方針であり、**本番では不正な遷移を拒否しません**（人間確認ラベルの保護は
既存の呼び出し側の判断に残っています）。

| source | target | 主な経路 |
|---|---|---|
| `status:queued` | `status:in-progress` | 起動成功・claim・`reconcile_attempt` |
| `status:blocked` | `status:in-progress` | スタッキング起動（依存元ブランチ上で起動） |
| `status:blocked` | `status:queued` | 依存解決、`blocked-recompute`解除、base_sha前進による再キュー |
| `status:queued` | `status:blocked` | YAMLパースエラー、依存未解決への降格、起動失敗、footprint逸脱の再計算 |
| `status:in-progress` | `status:queued` | GC回収、recovery requeue、PRクローズによるCloudタスクの回収 |
| `status:in-progress` | `status:blocked` | claim後の起動失敗、完了ホールド、base branch red |
| `status:queued` | `status:blocked-human-review` | footprint不正、重複起動検知、actor権限不足によるエスカレーション |
| `status:blocked` | `status:blocked-human-review` | 重複起動検知・起動検証失敗によるエスカレーション |
| `status:in-progress` | `status:blocked-human-review` | outcome不在、CHANGES_REQUESTED、GC回収の上限超過などのエスカレーション |
| `status:not-needed` | `status:blocked-human-review` | 対応不要の検証レビューのタイムアウト（#511） |
| `status:in-progress` | `status:manual-merge-required` | 自動リベース失敗 |
| `status:queued` | `status:done` | 完了の確定（repair・`complete`） |
| `status:blocked` | `status:done` | 完了の確定（repair・`complete`） |
| `status:in-progress` | `status:done` | 完了（GCのdone cleanup、`complete`、既マージ検証の修復） |
| `status:queued` | `status:not-needed` | 対応不要の判定（replan・`complete`） |
| `status:blocked` | `status:not-needed` | 対応不要の判定（replan・`complete`） |
| `status:in-progress` | `status:not-needed` | 対応不要の判定（`complete`） |

### 遷移の分類

遷移元は、`old_labels`ではなく**実際に保持しているlifecycleラベル**で決めます。
`old_labels`には実際には存在しないラベルも含まれます。

| ケース | 定義 | 検証 |
|---|---|---|
| 通常遷移 | 単一のlifecycleを保持し、`ALLOWED_TRANSITIONS`にある | 呼び出し箇所ごとの実行テスト |
| 自己遷移・再実行 | 保持するlifecycleがtargetと同じ | ラベル状態の冪等性（コールバックのexactly-onceは保証しない） |
| 初期化 | lifecycleを1つも保持しない状態からの付与 | source無しの別ケース。発見可能性の事前条件を満たさない |
| 修復 | lifecycleを複数保持し、保持集合と削除候補を明示して収束させる | 修復ケースとして別途検証。許可表を広げて通さない |
| 補助操作 | 補助ラベルの付与・除去 | lifecycle遷移表へ混ぜず、共存・除去として検証 |

呼び出し箇所の棚卸し・実ラベル集合・分類は`tests/test_status_transition_callsites.py`
にあり、新しい呼び出し箇所が未登録だと失敗します。共通アダプターを使わない経路
（`complete/status_labels.py`の別アダプター、`dispatch/gc/policy_effects.py`の
`reconcile_labels`、`replan/operations.py`、Integratorのロールバックなど）も同ファイルに
記録していますが、今回の保証の対象外です。

### 状態遷移図との関係

下の図には、表と異なる3種類の線があります。いずれも通常のlifecycle遷移ではありません。

- `[*]`からの初期付与: sourceが無い初期化ケース。
- `blocked` → `blocked_recompute`: 補助ラベルの付与（元の`status:blocked`は残る）。
- `done` → `queued`: Integratorの仮マージCI失敗による差し戻し。`handle_merge_failure`が
  Forgeへ直接追加・除去する別経路で、共通アダプターも通常遷移表も経由しません。

### 不変条件と保証の前提

`tests/test_status_machine_stateful.py`は、失敗を注入できるFakeForgeとHypothesisの
`RuleBasedStateMachine`で、共通アダプターの局所的な安全性を検証します。

**A. 外部変更のない安全性と再試行**（未回復の操作は1件で、その間は新しい遷移を始めません）:

- 自システムの各操作の前後、および障害による停止後も、lifecycleが1つ以上ある。
- 完全な削除対象を持つ操作が正常完了すると、lifecycleはtargetだけになる。
- 途中失敗の後、外部変更がなく、add・コールバック・全removeが成功する**1回の完全な
  再試行**でtargetだけに収束する。以後の同一操作の再実行でラベル集合は変わらない
  （コールバックの実行回数は増え得る）。
- 通常ルールはESCALATION → ACTIVEを選ばない。**共通アダプター自身がこれを拒否する
  保証はない**。

**B. 任意の外部変更**: `external_relabel`はlifecycleの全削除・複数付与・ESCALATION追加を
行えるため、その直後に「1個以上」「成功後に必ず1個」を無条件には要求しません。モデルは
世代（epoch）を進めて古いpending retryを自動ルールから外し、必要な事前条件を満たす新しい
スナップショットからAの検証を再開します（テスト上の区切りで、本番の世代管理ではありません）。
外部変更後の修復・再計画は#1218、スケジューラー全体のlivenessは#1219の対象です。

保証しないこと: 無限に続く障害・外部変更、システム全体のliveness、別アダプターや直接Forge
操作、`old_labels`が不完全な場合の収束（例: `queued`と`done`を保持して`queued`だけ除去すると
`done`が残る現行挙動は互換性テストで固定）。

**実行と再現**:

- `uv run pytest tests/test_status_machine_stateful.py`（単独で約1.4秒）。CI profileは
  `tests/hypothesis_profiles.py`（`tests/conftest.py`の`pytest_plugins`から読み込み）に登録した`ci`（`max_examples=100`・`stateful_step_count=30`・
  `deadline=None`・`print_blob=True`）で、対象の`TestCase`に適用されていることをテストで確認します。
  別のprofileは環境変数`HYPOTHESIS_PROFILE`で選べます。`deadline=None`は総実行時間の上限保証では
  ありません。
- 失敗するとHypothesisが最小の反例を`state.<rule>(...)`の手順として表示します。
  `uv run pytest tests/test_status_machine_stateful.py --hypothesis-seed=<N>`で同じ反例を再現できます
  （同じseedを2回実行して同一の反例になることを、Hypothesis 6.168.3で確認済み）。
- `print_blob=True`により`@reproduce_failure`のblobも表示されますが、ステートマシンの
  `TestCase`や`runTest`に付けてもblobは再生されず新たな探索になるため、再現手順はseedを正とします。
- `.hypothesis/`は例データベースでGit管理外です。以前の失敗例が次回の実行で再生されます。

## Eventモデル（#1264）

`orchestune/ledger/status_events.py` は、タスク状態遷移を副作用のない純粋関数 `apply_event` として表現するEventモデルです（設計 #1219 §1）。
すべてのForgeラベル変更、完了確定、GC回収、retry予約、エスカレーションはEventとして抽象化され、
呼び出し箇所（`CALL_SITES` / `OUT_OF_SCOPE_PATHS` / ラベル不変の完了確定経路 / ラベル不変の予算経路）と対応付けられます。
`COMPLETION`は`orchestune complete`の完了ラベル調停で、primaryラベル・遷移先・`status:force-serial`以外の`status:*`（補助・未知のラベル）を保持していれば変更前に拒否します。
`COMPLETION_REVIEW`は、本番が`not-needed-review`ポリシーを作る`orchestune complete --apply --result not-needed`（cloud実行＝`external_id`あり、またはworktreeなし）の完了ラベル調停です。`COMPLETION`と同じ遷移（`status:not-needed`）ですが、適用後は`TaskModel.review_pending`が真になり、レビューがpassするまで`completion_done`は偽です（依存側は保留される）。ローカル実行（`external_id`なし）のnot-neededは従来どおり`COMPLETION`で、直ちに完了です。`not-needed-review:pending` は独立レビューの永続保留を示す補助ラベルです。公開前に追加・確認し、本番は台帳の保留と OR で依存を止めます。closed・done・完了 override でも迂回できません。
`AWAIT_REVIEW`はクラウド実行のnot-needed判定を独立検証レビューへ回す経路で、実行は終えますが、レビューの判定までは完了として扱いません。
`REVIEW_PASSED`は独立レビューの通過で、Issueをクローズし`not-needed-review`ポリシーをappliedにします（現行世代の pass と close を確認してから pending 補助ラベルを除去します）。この時点で初めて依存側から完了として扱われます。

### Event対応表

| Event | 遷移元 | 遷移先 | 発生元 |
|---|---|---|---|
| `QUEUE` (`PLAIN`) | `status:blocked` | `status:queued` | `remediation/operations.py::ensure_initial_label` |
| `BLOCK` (`PLAIN`) | `status:in-progress`, `status:queued` | `status:blocked` | `remediation/operations.py::ensure_initial_label` |
| `LAUNCH` (`CLAIM`) | `status:blocked`, `status:queued` | `status:in-progress` | `claim/service.py::_apply_status_label` |
| `COMPLETE` (`COMPLETION`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:done` | `complete/status_labels.py::_completion_mutate` |
| `NOT_NEEDED` (`COMPLETION`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:not-needed` | `complete/status_labels.py::_completion_mutate` |
| `NOT_NEEDED` (`COMPLETION_REVIEW`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:not-needed` | `complete/status_labels.py::_completion_mutate` |
| `BLOCK` (`COMPLETION`) | `status:in-progress`, `status:queued` | `status:blocked` | `complete/status_labels.py::_completion_mutate` |
| `COMPLETE_WITHOUT_LABEL` (`CYCLE`) | `status:blocked`, `status:blocked-human-review`, `status:done`, `status:in-progress`, `status:manual-merge-required`, `status:not-needed`, `status:queued` | - | `dispatch/cycle/context_state.py::_CycleState.record_completion` |
| `NOT_NEEDED` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:not-needed` | `dispatch/gc/rule_chain.py::_rule_not_needed` |
| `AWAIT_REVIEW` (`PLAIN`) | `status:in-progress` | - | `dispatch/gc/rule_chain.py::_rule_not_needed` |
| `RECLAIM` (`PLAIN`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/gc/cloud_completion.py::_handle_abandoned_cloud_reclaim` |
| `BLOCK` (`PLAIN`) | `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/gc/completion.py::_apply_blocked_hold` |
| `BLOCK` (`RECOMPUTE`) | `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/gc/completion.py::_apply_blocked_hold` |
| `COMPLETE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:done` | `dispatch/gc/completion.py::_apply_done_worktree_cleanup` |
| `BLOCK` (`BASE_BRANCH_RED`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/gc/completion.py::_apply_escalated_base_branch_red` |
| `NOT_NEEDED` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:not-needed` | `dispatch/gc/completion.py::_finalize_not_needed_worktree` |
| `NOT_NEEDED` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:not-needed` | `dispatch/gc/completion.py::_finalize_not_needed_worktree` |
| `AWAIT_REVIEW` (`PLAIN`) | `status:in-progress` | - | `dispatch/gc/completion.py::_finalize_not_needed_worktree` |
| `REQUEUE` (`EARLY_DEATH`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/gc/completion.py::_publish_requeue` |
| `REQUEUE` (`REVIEW_TIMEOUT`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/gc/completion.py::_publish_requeue` |
| `REQUEUE` (`USAGE_LIMIT`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/gc/usage_limit.py::_requeue` |
| `REQUEUE` (`REVIEW_TIMEOUT`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/gc/policy_effects.py::reconcile_labels` |
| `BLOCK` (`BASE_BRANCH_RED`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/gc/policy_effects.py::reconcile_labels` |
| `REVIEW_REJECT` (`PLAIN`) | `status:not-needed` | `status:queued` | `dispatch/gc/policy_effects.py::reconcile_labels` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `dispatch/gc/policy_effects.py::reconcile_labels` |
| `COMPLETE_WITHOUT_LABEL` (`REVIEW_PASSED`) | `status:not-needed` | - | `dispatch/gc/policy_review.py::reconcile_review` |
| `RECLAIM` (`PLAIN`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/gc/zombies.py::_notify_requeued_reclaim` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `dispatch/launch/service.py::_apply_invalid_footprint_blocking` |
| `BLOCK` (`PLAIN`) | `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/launch/service.py::_apply_yaml_error_blocking` |
| `BLOCK` (`PLAIN`) | `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/launch/service.py::_handle_launch_failure` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `dispatch/launch/service.py::_handle_launch_failure` |
| `LAUNCH` (`PLAIN`) | `status:blocked`, `status:queued` | `status:in-progress` | `dispatch/launch/service.py::_record_successful_launch` |
| `LAUNCH` (`RECOVERY`) | `status:blocked`, `status:queued` | `status:in-progress` | `dispatch/launch/attempts.py::reconcile_attempt` |
| `HOLD` (`EXTERNAL_LOCK`) | `status:blocked`, `status:in-progress`, `status:queued` | - | `dispatch/phase/rebase.py::_apply_external_lock_sync` |
| `QUEUE` (`EXTERNAL_LOCK`) | - | `status:queued` | `dispatch/phase/rebase.py::_apply_external_lock_sync` |
| `RELEASE_HOLD` (`EXTERNAL_LOCK`) | `status:blocked`, `status:blocked-human-review`, `status:done`, `status:in-progress`, `status:manual-merge-required`, `status:not-needed`, `status:queued` | - | `dispatch/phase/rebase.py::_apply_external_lock_sync` |
| `COMPLETE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:done` | `dispatch/prior_parent_merge.py::_apply_verified_repair` |
| `COMPLETE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:done` | `dispatch/prior_parent_merge.py::_normalize_closed_issue_label` |
| `NOT_NEEDED` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:not-needed` | `dispatch/prior_parent_merge.py::_normalize_closed_issue_label` |
| `COMPLETE_WITHOUT_LABEL` (`PRIOR_MERGE`) | `status:blocked`, `status:blocked-human-review`, `status:done`, `status:in-progress`, `status:manual-merge-required`, `status:not-needed`, `status:queued` | - | `dispatch/prior_parent_merge.py::reconcile_prior_parent_merges` |
| `RECOMPUTE` (`PLAIN`) | `status:in-progress` | - | `dispatch/rebase.py::_apply_forced_serial_event` |
| `RECOMPUTE` (`PLAIN`) | `status:in-progress` | - | `dispatch/rebase.py::_apply_recomputed_event` |
| `ESCALATE` (`MANUAL_MERGE`) | `status:in-progress` | `status:manual-merge-required` | `dispatch/rebase.py::_handle_rebase_failure` |
| `ESCALATE` (`MANUAL_MERGE`) | `status:in-progress` | `status:manual-merge-required` | `dispatch/rebase.py::_prepare_wip_backup_for_rebase` |
| `BLOCK` (`RECOMPUTE`) | `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/rebase.py::notify_recompute` |
| `BLOCK` (`BASE_BRANCH_RED`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/reconciliation.py::_apply_base_branch_red_escalate` |
| `QUEUE` (`BASE_BRANCH_RED`) | `status:blocked` | `status:queued` | `dispatch/reconciliation.py::_apply_base_branch_red_requeue` |
| `RELEASE_HOLD` (`BASE_BRANCH_RED`) | `status:blocked`, `status:blocked-human-review`, `status:done`, `status:in-progress`, `status:manual-merge-required`, `status:not-needed`, `status:queued` | - | `dispatch/reconciliation.py::_apply_base_branch_red_unmark` |
| `QUEUE` (`RECOMPUTE`) | `status:blocked` | `status:queued` | `dispatch/reconciliation.py::_resolve_one_blocked_recompute_issue` |
| `RELEASE_HOLD` (`RECOMPUTE`) | `status:blocked`, `status:blocked-human-review`, `status:done`, `status:in-progress`, `status:manual-merge-required`, `status:not-needed`, `status:queued` | - | `dispatch/reconciliation.py::_release_recompute_for_promotion` |
| `REQUEUE` (`RECOVERY`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/recovery/service.py::execute_recovery_requeue_command` |
| `QUEUE` (`PLAIN`) | `status:blocked` | `status:queued` | `dispatch/status_repair.py::_apply_command` |
| `BLOCK` (`PLAIN`) | `status:in-progress`, `status:queued` | `status:blocked` | `dispatch/status_repair.py::_apply_command` |
| `MERGE_REVERT` (`PLAIN`) | `status:done` | `status:queued` | `dispatch/status_repair.py::_apply_command` |
| `COMPLETE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:queued` | `status:done` | `dispatch/status_repair.py::_apply_command` |
| `REQUEUE` (`RECOVERY`) | `status:blocked`, `status:in-progress` | `status:queued` | `dispatch/status_repair.py::_apply_command` |
| `MERGE_REVERT` (`PLAIN`) | `status:done` | `status:queued` | `integrator/pr.py::handle_merge_failure` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `recovery/release_review.py::apply_release_review_label` |
| `REQUEUE` (`RECOVERY`) | `status:blocked`, `status:in-progress` | `status:queued` | `recovery/release_review.py::apply_abandoned_in_progress_label` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `recovery/release_review.py::apply_abandoned_in_progress_label` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `integrator/steps.py::AutoMergeChildIntegrationStep._restore_blocked_label` |
| `ESCALATE` (`PLAIN`) | `status:blocked`, `status:in-progress`, `status:not-needed`, `status:queued` | `status:blocked-human-review` | `ledger/escalation.py::apply_human_review_escalation` |
| `RECLAIM` (`PLAIN`) | `status:blocked`, `status:in-progress` | `status:queued` | `ledger/escalation.py::apply_human_review_escalation` |
| `REQUEUE` (`EARLY_DEATH`) | `status:blocked`, `status:in-progress` | `status:queued` | `ledger/escalation.py::apply_human_review_escalation` |
| `REQUEUE` (`USAGE_LIMIT`) | `status:blocked`, `status:in-progress` | `status:queued` | `ledger/escalation.py::apply_human_review_escalation` |
| `NOT_NEEDED` (`REPLAN`) | `status:blocked`, `status:blocked-human-review`, `status:in-progress`, `status:manual-merge-required`, `status:queued` | `status:not-needed` | `replan/operations.py::_transition_to_not_needed` |

### レビュー待ち区間の効果表（#1278）

`status:not-needed`を遷移元・遷移先に持つ全specがレビュー待ち（`review_pending`）へ与える効果を `REVIEW_PENDING_EFFECTS` が定め、表にないspecがnot-neededを保持しうるとテストが失敗します。

| Event / Kind | `review_pending` | 完了判定 |
|---|---|---|
| `NOT_NEEDED` / `COMPLETION_REVIEW` | 真にする | 偽。以前の`completion_confirmed`・`persistent_completion`は消す |
| `COMPLETE_WITHOUT_LABEL` / `REVIEW_PASSED` | 偽にする | 真（両値を確定）。待ちの間もNoOpにせず適用する |
| `REVIEW_REJECT` / `PLAIN` | 偽にする | 偽（queued）。両値を消す |
| `ESCALATE` / `PLAIN` | 待ち中なら偽にする | 偽（blocked-human-review）。待ち中なら両値を消す |
| `COMPLETE_WITHOUT_LABEL` / `CYCLE`・`PRIOR_MERGE` | 変えない | 待ち中は両値を新たに確定しない。レビューのpass以外では待ちを解かない |
| `NOT_NEEDED` / `REPLAN`・`PLAIN`・`COMPLETION`、`RELEASE_HOLD` | 変えない | 変えない（replanはレビューの台帳ポリシーを解かない） |
| `restart(ledger_loss=False)` | 保持する | 保持 |
| `restart(ledger_loss=True)` | ローカル review_pending は偽にする。永続 pending ラベルは保持 | pending がある間は未完了。ラベルのない旧保留は消失 |

待ちの間も`status:not-needed`は終端として扱い、`LAUNCH`は`terminal-state`で拒否されます。

### 台帳消失時の永続保留と復旧（#1299）

`run_state.json` の消失後も `not-needed-review:pending` が残る新規完了・補填済み世代は依存を進めません。純粋な state-only のガードには GitHub 情報がないため、観測ラベルを渡す統合境界で保証します。ラベル取得失敗は fresh repair を保留します。pass 後とローカル免除は完了、fail 後の queued と timeout 後の blocked-human-review は未完了です。移行前に区別を残さず台帳を失った旧履歴は自動判別できず、棚卸しが必要です。

移行は pending ラベル定義と全 reader（Dispatcher・fresh repair・Integrator）を先に更新し、既存の未 applied review journal を GC で補填・確認してから依存処理を再開し、新規 writer を有効化します。旧 reader との混在運用は保証対象外です。旧 Outcome 本文は変更しません。

新規 not-needed Outcome の `not_needed_review` は schema_version=1、requirement=`required` と世代付き operation_id、または `exempt-local` と null を予約時に固定します。旧フィールド省略は不明であり免除ではありません。台帳全体・所有権・レビュー起動を自動復元しません。バックアップがあれば同じ世代の台帳で GC を再開します。なければ独立レビューの既存結果または人間の明示判断で、現行 Outcome と operation ID を全ページ確認し、pass は close、fail は queued、結果不明は blocked-human-review（fail・結果不明では not-needed 除去を確認）へ移してから保留を解除します。ラベル削除や close だけでの復旧は禁止です。

モデルの `EventInput.review_release=True` は、現行世代を確認して保留を解除した review の fail/timeout だけを表します。通常の escalation・旧 coordinator のラベル変更はこの証拠を持たず、永続 pending を保持します。

## 予算付きループの終端性（#1266）

<!-- budget-termination -->

`tests/test_status_events_stateful.py` はEventモデル上で予算付きループの終端性を、`tests/test_status_event_retry_resume.py` は本番のretry経路の停止・再開を検証します（設計 #1219 §3）。期待値は #1219 の予算表と本番のdocstringから書いた表であり、`plan_retry`／`exceeds_limit`／`_resolve_reclaim_count` の戻り値からは作りません。

### 不変条件

`BudgetTerminationMachine`（Hypothesisの `RuleBasedStateMachine`）は、全(Event, Kind)、直前eventの再送、引退した起動・起動なしのevent（ABA系列）、`Stage.RESERVED`／`Stage.LABEL_ADDED` での停止と再開、`restart(ledger_loss)`、backoffをまたぐ時刻の進行、外部のラベル変更をランダムに生成します。外部のラベル変更の後は、Phase 1と同じく不変条件4・5の基準点を新しいラベルから取り直します。

1. **ループ測度**: in-progress・done・not-needed から queued（または in-progress）へ戻る適用、および in-progress から入った `status:blocked` からの戻りは、対応する予算を1つ消費するか（予約済みoperationの再開・再送は消費しない）、下記の許可リストに理由付きで載っています。
2. **台帳世代内の有界性**: 同じ台帳世代では、新規の論理retryの回数が下表の上限を超えません。`restart(ledger_loss=True)` はローカル予算（回収・早期終了・review timeout）だけを0へ戻し、永続予算（recompute・base-branch-red）は保持します。リセット対象は [セットアップ](setup.md) の「runner上で失われるローカル状態」の `task_reclaim_counts` 行とテストで一致させています。
3. **実行中の起動は1つ**: 別の起動が実行中のときの起動は適用されず、同じ起動の再送も再適用されません。
4. **完了済みは再起動しない**: 完了の取り消し（`MERGE_REVERT`／`REVIEW_REJECT`）か外部のラベル変更を経ない限り、完了したタスクは起動しません。
5. **ESCALATIONは不可逆**: 自動eventはESCALATIONのタスクへACTIVEラベルを付けません。人間の操作は外部のラベル変更として扱います。

| 予算 | 1台帳世代での新規retryの上限（既定値） | 上限を超えると |
|---|---|---|
| GC回収 | 3回（4回目でエスカレーション） | `status:blocked-human-review` |
| 早期終了 | 2回 | `status:blocked-human-review` |
| AIレビュー待機タイムアウト | 1回（`max_review_timeout_retries` は試行回数。2試行で再投入1回） | `status:blocked-human-review` |
| base-branch-red | 保留2回（3回目でエスカレーション） | `status:blocked-human-review` |
| footprint逸脱の再計算 | 2回 | `status:force-serial` |

### 予算なしループの許可リスト（`UNBUDGETED_LOOPS`）

本番の経路（`EVENT_BY_SOURCE`）のうち、実行済みのラベルから queued／in-progress へ戻るもの、または in-progress から `status:blocked` へ入るもの（依存が揃えば次cycleで再び昇格する2段ループの1段目）で、予算を消費しないものはこの表に限ります。表にない経路が対応表に現れるとテストが失敗します。設計時点で決めていたのは `MERGE_REVERT` と `REQUEUE`(`RECOVERY`) の2件で、残りは #1266 で見つかりました。

| Event / Kind | 予算を持たない理由 | 後続 |
|---|---|---|
| `MERGE_REVERT` / `PLAIN` | Integratorの仮マージCI失敗による done → queued の差し戻し。回数を記録しない | 予算化（#1219 の対象外候補） |
| `REQUEUE` / `RECOVERY` | 再起動で失われた実行の再投入。予算ではなく再起動の回数で抑えられる | なし |
| `REVIEW_REJECT` / `PLAIN` | 対応不要の独立レビュー却下による not-needed → queued（#1264 で追加）。1周ごとに独立レビューが1回必要 | 予算化の検討 |
| `BLOCK` / `PLAIN` | 起動失敗・blocked outcome の保留（in-progress → blocked）。依存がすべて完了していれば次cycleで再び昇格する | 起動失敗の繰り返しの予算化の検討 |
| `BLOCK` / `COMPLETION` | `orchestune complete --apply --result blocked`（in-progress → blocked）。他のblockedと同じく再び昇格する | 同上 |
| `BLOCK` / `RECOMPUTE` | 他タスクのfootprint逸脱によるblocked。逸脱した側のrecompute予算で抑えられるが、単一タスクのモデルからは見えない（予算は #1280 以降Issue本文に永続し、再起動でも0に戻らない） | なし |

### 本番retry経路の停止・再開

`tests/status_event_retry_harness.py` は、`run_state.json`（ディスク）とForgeだけを残して停止し、それ以外（メモリ上の `RunState`、回収・完了の文脈）を再構築して再開します。停止は `BaseException` で起こすので、本番の `except Exception` に握りつぶされません。停止点は予約の保存前後、遷移先ラベルの付与前後（付与後は確定コールバックの前）、確定の保存前後、旧ラベルの除去前後です。

- **GC回収**（`_refresh_reclaim` → `_reclaim_external_or_local`。`_record_reclaim` で予約、`_settle_reclaim` で確定）: どの停止点から再開しても回数は1回だけ増え、`pending` は解除されます。上限超過のエスカレーションはちょうど1回です。`status:blocked-human-review` の付与後に止まった場合、再開したGCはエスカレーション済みとして数えずに確定するだけで、残った `status:in-progress` はstatus repair（#1218）に委ねられます（モデルの `restart` も同じ結果を予測します）。予約・保留は既存の `TaskReclaimRecord` を更新するので、早期終了・review timeout・usage-limit の予算は回収で0に戻りません（#1279、`P3B-RECLAIM-BUDGET-PRESERVED`）。
- **早期終了・review timeout**（GC完了の `_publish_requeue`、確定は `_settle_completion_requeue`）: 予約がディスクに届いた後の停止では、再開しても回数を再消費せず `retry_at` も最初の値のままです。保存前の停止では予約が失われ、再開時の時刻で計画し直します。確定の保存後に止まると台帳から実行が外れるため、残った `status:in-progress` はstatus repairに委ねられます。
- **review timeoutのcompletion policy**（`_prepare` → `_apply_policy`）: operation単位の予約を再利用し、再投入コメントは1回だけです。
- **footprint逸脱の再計算**: 回数と `forced_serial` はIssue本文のFootprintフェンスに永続し、`run_state.json` を失っても本文から復元されます。通常の起動も、providerを呼ぶ前に現在のIssue本文・ラベルを読んでclaim予約へ引き継ぎ（`max` / OR、取得・保存できなければ起動を保留）、再投入後も予算は0に戻りません（#1280、`P3B-RECOMPUTE-BUDGET-PRESERVED`）。本文の書き込み後に止まっても二重に消費しません。ラベルだけの`status:force-serial`（本文に`forced_serial`が無い移行期のIssue）は、claimが`status:*`ラベルを除去する前に、所有者メタデータを書く既存の本文更新1回へ`forced_serial: true`として同乗させます（追加のforge呼び出しなし、下げない、#1304）。
- **base-branch-red**: attemptはIssueコメントのOutcome Recordから数え、同じ `(claim_id, head_sha)` の再送は同じattemptを使います。3回目でエスカレーションします。

### 実行時間と再現

`uv run pytest -q -n0 --no-cov <file> --hypothesis-profile ci` の単独実測（2026-10-07、Linux）は、`tests/test_status_events_stateful.py` が約1.0秒、`tests/test_status_event_retry_resume.py` が約0.7秒です。ci profile（100例・30step）のランダム系列は、予算上限や許可リストの欠落を確率的にしか見つけません（変異を入れた試行では各7〜8割）。そのため、予算ごとの上限は決定的テスト（`TestBudgetBounds`）で、許可リストの過不足は対応表との静的照合（`TestLoopRegistry`）で検出します。再現はseedを正とし（`--hypothesis-seed`）、有用な反例は決定的テストとして固定します。

## 依存解決の bounded liveness（#1265）

<!-- dependency-liveness -->

依存がすべて完了した `status:blocked` のタスク T が、有限cycle内で queued へ昇格すること（dry runでは `PromotionEvent` に現れること）を、モデルではなく本番コードで検証します（設計 #1219 §4、`tests/dependency_liveness_test_support.py`・`tests/test_dependency_liveness_stateful.py`）。1 cycle は本番の `_build_cycle_context` で `CycleContext` を作り、ケースの経路で依存先 D を完了させ、本番の `_run_pre_scheduling_reconciliation` を呼んで T のラベルと `PromotionEvent` を観測します。git・worktree・プロセスの副作用と昇格後のschedulingだけをスタブし、planner・executor・`CycleContext` は本物です。期待する完了と昇格の起点はfixtureの完了証拠（種別・対象・有効性・投入時点・取り消し）から独立に計算し、`is_effectively_done`／`is_completion_blocked`／plannerの戻り値は使いません。

**公平性の前提**（この区間でだけlivenessを要求します）:

- T は宣言依存を1件以上持ち、各 D にfixture上で有効な完了証拠があり、completion reservationが解放済みである
- T にpromotion hold（`ci:base-branch-red`／`status:blocked-recompute`）がなく、T はOPENで、Forge・taskの観測がKNOWNである
- cycleの開始時と昇格判定時の両方で上記が成り立ち、エラー・障害注入がない（何も変えない古いsnapshotのコールバックは区間をリセットしない）

保証上限は公平な N=1 cycle で、次のケースごとに、cycle 0（有効な完了証拠が昇格判定の入力として初めて利用可能になったcycle）から数えた期待遅延 d があります。両者は別の契約（`P3C-LIVENESS-BOUND`、`P3C-CASE-DELAY`）です。正確な定義、#1219 設計 §4 の「N+1 cycle」との関係、どのテストが何を検出するかは [verification-contracts.md](verification-contracts.md#cycle-definitions) を参照してください。

| ケース | D の完了の与え方 | 期待（cycle） | 備考 |
|---|---|---|---|
| `label` | cycle間に D へ `status:done` | 0 |  |
| `record_completion` | active worktreeの完了を同じcycleの `record_completion` で確定 | 0 |  |
| `dry_run` | ラベル完了を `apply=False` で実行 | 0（`PromotionEvent` に T、ラベルは不変） |  |
| `dry_run_record_completion` | 同じcycleの `record_completion` を `apply=False` で実行 | -（プレビューに現れない） | #882: 同じcycleの完了は `save_run_state` の成功後にだけ確定し、dry runは保存しない。#873 で未保存の上書きを廃止した |
| `outcome_not_needed` | outcome recordのみ（ラベルなし） | 0 | ローカル確定時に `status:not-needed` を付与し、保存後に同じcycleの依存判定へ伝搬する（#1269） |
| `prior_merge` | 検証済み先行マージ（`prior_parent_merge_completed_issue_numbers`）のみ | 0 |  |
| `status_repair` | `record_completion` に加え、executorの読み取りが D を実行中のまま返す | 0 | `execute_repair` が同じ `CycleContext` を使う（#902 Round 5） |
| `recompute_release` | T が `status:blocked-recompute` を持つ | 0 | `reconcile_recovery` が束縛されたcontextから昇格する（#902 Round 4） |
| `multiple_dependencies` | D1 をラベル、D2 を `record_completion` で別cycleに完了 | 0（遅い方のcycleから） |  |

ランダム系列（`complete_dependency`・`cycle`・`restart`・`fail_next`・`toggle_hold`・`stale_snapshot`・`duplicate_completion`）では、公平性の前提が続いたら T が昇格すること（liveness）と、有効な証拠が揃っていないかhold・reservationがあるcycleでは新たに昇格させないこと（安全性）を検証します。#902 Round 4/5 相当の誤配線（完了集合を空にする、使い捨てのcontextへ渡す）をテスト内のfaultとして入れ、`P3C-CASE-DELAY` の違反になることも確認しています。ほかの誤動作と違反すべき契約は [verification-contracts.md](verification-contracts.md) に一覧があります。同じ依存解決の Quint モデルを local CI のたびに固定 seed で探索し、生成したトレースをこの本番ハーネスで再生します（サンプリング探索であり、証明ではありません）。詳細は [Quint の節](verification-contracts.md#quint-model) を参照してください。

本番の欠陥として切り出したものはstrict xfailで固定しています: #1267（dry runのプレビューが未解放のreservationを無視する）と #1268（recompute解除がbase-branch-redのholdと取り消された証拠を無視する）。中間ノードのdry runプレビューでも、未解放のreservationだけが理由なら #1267 として除外します。ランダム系列がまれに見つけるもう1件の反例（障害つきのapply cycleの後、先行マージ証拠だけの依存を持つ T がdry runでプレビューされない）は #1281 で切り分けました。lag 下の primary-status-conflict 修復が依存の最後の lifecycle ラベルを外す本番の欠陥（原因A）は #1300 で修正し（先行マージ修復が書き込んだ Issue を同じ cycle の status repair から除外）、台帳に完了済み依存が残った blocked-recompute の T が保留されるだけの反例は、公平性の前提としてオラクルに取り込みました。

単独実行の実測は、PR #1273 で約8.4秒、#1266 の作業環境（新しいexample database、`-n0 --no-cov`、ci profile）で2.7〜6.3秒でした。

## status reconciliation の安全性と収束性（#1218）

status_machine は役割・通常遷移の許可判定・1操作の純粋計画を担当します。
consistency kernel は観測→desired→finding→typed repairを担当し、不確実なら保留します。
dispatch executor はfresh guard、mutation前のIntent永続化、適用、live verificationを担当します。
RuleChain / GC / rebase / Integratorは遷移選択の方針を担当し、全体のlivenessは保証外です。

FINAL / ESCALATIONはinvariant・planner・fresh executorで保護します。
保持する保護ラベル以外のACTIVE余剰は除去できますが、複数FINALや人間確認ラベルの
除去による競合解消はMANUALです。再投入には人間がラベル状態を整える必要があります。
completion overrideや依存元完了判定は変更しません。

唯一のFINAL→ACTIVE修復例外はlifecycleがちょうど
`{status:done, status:queued}`、desiredがqueuedの場合のdone除去です。
[差し戻し](#11-statusdone--statusqueued仮マージci失敗によるロールバック)を参照してください。
Integratorはqueued追加→done除去の順（#254）で操作し、除去失敗をrepairが完了します。
補助ラベルは例外を拡張せず、done+queued+blockedはMANUALです。
fresh状態にdone等が追加されたtransitionや無関係なremoveはIntent新規作成・mutation前に
SKIPPEDとなり、pending Intentのresumeにも同じguardを適用します。
代償として外部ツールが誤ってdoneにqueuedを付けた場合も再投入されます。
差し戻しIntentの証拠を要求する方式は別方針です。

promotion hold（`ci:base-branch-red`、`status:blocked-recompute`）の間は、
blocked→queuedに加え、queued初期付与とqueued保持の競合除去（差し戻しを含む）も保留します。
findingはMANUAL / INFOとして残り、古いcommandはSKIPPEDです。
宣言依存なしblockedはAUTOMATICのfindingとcandidateが残りますが、
dependencies-declared条件で毎cycle SKIPPEDとなり、収束保証外です。

1cycleはIntentのlive verification、fresh full scan、Supervisorの1pass、再観測です。
1passで複数commandを適用できますが、同じkeyを同じrepair呼び出し内で再実行しません。
FAILED / SKIPPEDの再試行は次cycleのfresh scanから行います。
完全・KNOWNなfact、OPENで観測可能なtask、安定した依存・completion・execution証拠、
apply有効、3command許可、hold・reservation・競合Intent・manual execution findingなし、
journal/API/verification成功の前提で、自動修復可能なケースは回復後ちょうど1cycle
で収束することを期待します（期待値は1cycle。上限k=3は別の上限で、まだ検証していません。
[verification-contracts.md](verification-contracts.md) を参照）。matchingの中断Intentも同cycleでresumeします。
その後2cycleでラベル不変・空計画・無mutation・新規Intentなしを確認します。
初期欠落・外部全削除を除き、各mutation後にlifecycleが残ります。

Forge未知は全task、taskの未知・欠落・重複・不正形は当該taskだけを保留します。
executionの曖昧な対応もUNKNOWNとして観測します（certainty列挙はKNOWN/UNKNOWN/STALE）。
MANUAL / INFOが残る空計画は正常の証明ではありません。
CLOSED / 不在Issue、apply=False、allowlist制限、completion reservation、競合Intentは
別の保留区間です。外部epoch変更で同targetのIntentでもresumeできなくなる場合
（transition Intent後の外部全削除でaddが必要になる等）は保留解消まで収束を主張しません。
無限障害・無限外部変更下の原子性・livenessは保証しません。
AUXILIARY・通常・未知statusラベルを保持し、forced-serial不整合は他方針に委ねます。

logger `orchestune.dispatch.status_repair` は単一の既知lifecycleから
既知lifecycleへのtransitionが通常表外の場合、WARNING
`status.repair-illegal-transition`を出します。issue・command・source・targetを含み、
取得済みfresh labelでguardより前に判定し、SKIPPEDにも警告します。
警告自体は拒否理由ではありません。初期化・多重修復・補助操作・正常/自己遷移は対象外です。
これはstatus repair境界のtripwireであり、全遷移経路を監視する保証ではありません。

再現例:
`uv --cache-dir .orchestune/uv-cache run pytest -n0 tests/test_status_reconciliation_stateful.py --hypothesis-seed=1218`。
CI profileは100例・30step・deadline=None・print_blob=Trueです。
縮小されたRule列を決定的テストとして保存します。表示blobは対応するHypothesisの
replay wrapperで使い、TestCaseメソッドへ直接付ける方法を再現手順にしません。
deadline=Noneは総時間上限ではありません。決定的テストはAPI副作用前後の失敗、
journal境界・mutation後verification前停止・永続状態を保持したrestartを検証します。

## 状態遷移図

```mermaid
stateDiagram-v2
    [*] --> queued: Issue起票時\n(依存なし/解決済み)
    [*] --> blocked: Issue起票時\n(未解決の依存あり)

    blocked --> queued: 依存解決\n(ConsistencySupervisor\n→ execute_status_repair_command)
    blocked --> blocked_recompute: footprint逸脱によるConflict Graph再計算\n(notify_recompute)

    queued --> in_progress: 起動成功\n(_apply_task_launches)
    queued --> blocked: YAMLパースエラー\n(_apply_yaml_error_blocking)
    queued --> blocked_human_review: 重複起動検知\n(_apply_duplicate_skip)
    blocked --> blocked_human_review: 重複起動検知\n(_apply_duplicate_skip)

    in_progress --> done: プロセス終了+新規コミットあり+outcome(done)\n(_finalize_completed_worktree)
    in_progress --> blocked_human_review: outcome不在または新規コミット無しの完了\n(_finalize_completed_worktree)
    in_progress --> blocked_human_review: 依存元PRがCHANGES_REQUESTED\n(_apply_changes_requested_escalation)
    in_progress --> manual_merge_required: 自動リベース失敗\n(_apply_auto_rebase)
    in_progress --> queued: ゾンビ/タイムアウト検知によるGC\n(run_gc_phase\n→ execution.reclaim)
    in_progress --> blocked_human_review: GC回収回数が上限超過\n(_apply_zombie_or_timeout_reclaim)
    in_progress --> not_needed: outcome(not-needed)またはstatus:not-needed検知\n(クローズ or 検証レビュー)
    in_progress --> blocked: base branch red検知 (outcome.reason=base-branch-red)\n(_finalize_completed_worktree、ci:base-branch-red付与)
    blocked --> queued: base_sha前進による再キュー\n(_handle_base_branch_red_recovery、ci:base-branch-red解除)
    in_progress --> blocked_human_review: base-branch-red 3回連続発生\n(_finalize_completed_worktree)
    in_progress --> blocked: staleな帳簿エントリの破棄\n(_apply_stale_active_entry_discard、\nラベル自体は外部で既に変更済み)

    done --> queued: Integrator仮マージCI失敗による差し戻し\n(handle_merge_failure)

    note right of blocked_recompute
        独立したラベルではなく、依存先Issueに
        追加付与される（元のstatus:blockedと併存）
    end note
```

`status:external-lock`は上記のライフサイクルと独立して、任意のタイミングで
付与・解除される横断的な状態です（下記「外部ロック」参照）。

## 各遷移の詳細

### 1. 初期付与: `status:queued` / `status:blocked`
- 発生元: `skills/orchestune-provision/SKILL.md`（Issue起票時、`gh issue create` / `orchestune provision`）
- 条件: 依存関係（`depends_on`）が未解決の先行タスクを持つ場合は`status:blocked`、
  依存が無い/全て解決済みの場合は`status:queued`。
- **actor権限検証（#119）**: `status:queued`が起動候補として実際に採用されるには、
  そのラベルを付与したユーザーのリポジトリ権限がtriage以上である必要がある
  （`orchestune/dispatch/actor_verification.py`）。権限不足の場合は自動起動を
  スキップし、`status:blocked-human-review`へ遷移させる（Issue作成時に付与された
  ラベルは`labeled`イベントを残さないため、付与者が特定できない場合はIssue
  作成者を実質的な付与者とみなす）。`status:blocked`からのスタッキング起動
  （セクション「3. 起動」参照）はこの検証の対象外。

### 2. `status:blocked` → `status:queued`（依存解決による昇格）
- 発生元: `orchestune/dispatch/cycle/run.py`のリポジトリ全体を対象とする
  `ConsistencySupervisor`境界。型付き`status.transition-label`コマンドを計画し、
  `orchestune/dispatch/status_repair.py`の`execute_status_repair_command`を通じて適用する。
- 条件: `depends_on`の全てが`status:done`または`status:not-needed`の
  Issueで解決済みになった場合（このサイクルで新規に完了したタスクも
  `completed_subtask_ids`として加味される）。
  ただし、現在のclaim世代で自ら`result=blocked`のOutcome Recordを報告したタスク（自停止タスク）は、
  自動修復による昇格から除外され`status:blocked`で保留される（修復の前提条件`no-current-blocked-outcome`）。
  人が`status:queued`へ再設定することで新しい世代として再投入できる。
  再投入・起動されるとfootprintに新しい`claim_id`が書き込まれるため、
  以前のblocked Outcomeコメントは削除されずに残るものの、
  古い世代の`claim_id`を持つためその後のディスパッチサイクルでは無視され正常に昇格できる。

### 3. `status:queued` / `status:blocked` → `status:in-progress`（起動）
- 発生元: `orchestune/dispatch/launch/service.py`の`_apply_task_launches`
- 条件: クオータに空きがあり選出され、`create_worktree_and_launch`
  （worktree作成・エージェント起動）が成功した場合。

### 4. `status:in-progress` → `status:done`（完了）
- 発生元: `orchestune/dispatch/gc/completion.py`の`_finalize_completed_worktree`
- 条件: エージェントプロセスが終了し、worktreeに未コミットの変更が無く、
  base_branchに対して実コミットが1件以上あり、かつ完了宣言レコード
  （`orchestune:outcome`、`result: done`）がPRまたはIssueコメントから
  確認できた場合。

### 5. `status:in-progress` → `status:blocked-human-review`（空コミット完了またはoutcome不在）
- 発生元: `orchestune/dispatch/gc/completion.py`の`_finalize_completed_worktree`
- 条件: プロセスは終了しworktreeもcleanだが、base_branchに対する新規コミットが
  0件の場合（空コミット完了、権限拒否等で実際には何も作業されなかった可能性があるため）、
  または新規コミットが存在しても完了宣言レコード（`orchestune:outcome`）が
  検出できない場合（outcome不在終了、レビューサイクル未完了や作業途中終了の可能性があるため）。
  いずれの場合も自動的な完了・依存タスク昇格を見送り、`status:blocked-human-review`へ
  フェイルクローズに倒す。

### 6. `status:in-progress` → `status:blocked-human-review`（重複起動検知）
- 発生元: `orchestune/dispatch/launch/service.py`の`_apply_duplicate_skip`
- 条件: 起動候補のブランチに対応する既存のオープンPRが検出され、そのPRが
  過去の完了履歴と異なるコミットへ更新されている（人間が介入した可能性が
  高い）場合。`status:queued`/`status:blocked`からも同様に遷移し得る。

### 7. `status:in-progress` → `status:blocked-human-review`（CHANGES_REQUESTED）
- 発生元: `orchestune/dispatch/cycle/run.py`の`_apply_changes_requested_escalation`
- 条件: 依存元PRがGitHub上でCHANGES_REQUESTEDを受けた場合、スタックされた
  タスクを一時停止する。

> **注記（#109）**: 上記3つの遷移（5〜7）は、いずれも
> `orchestune/ledger/escalation.py`の`apply_human_review_escalation`
> （`status:blocked-human-review`付与→現在のstatus:*ラベルを除去→理由コメント、
> という共通処理）へ実装を集約している。各呼び出し元（`_finalize_completed_worktree`
> /`_apply_duplicate_skip`/`_apply_changes_requested_escalation`）は、どの理由で
> エスカレーションするかを判断し、この共通関数を呼ぶだけの薄い層になっている。

### 8. `status:in-progress` → `status:manual-merge-required`（自動リベース失敗）
- 発生元: `orchestune/dispatch/rebase.py`の`_apply_auto_rebase`
- 条件: 依存先PRのCI通過を検知し自動リベースを試みたが、コンフリクトまたは
  リベース後のローカルCI失敗が発生した場合。

### 9. `status:in-progress` → `status:queued`（GC回収）
- 発生元: `orchestune/dispatch/phase/gc.py`の`run_gc_phase`。型付き
  `execution.reclaim`コマンドを計画し、`orchestune/dispatch/gc/zombies.py`の
  `execute_reclaim_repair_command`を通じて適用する。
- 条件: プロセス消失かつ未コミット変更あり（ゾンビ）、またはタイムアウト
  超過の場合。未コミット変更はWIPコミットとして退避した上で再キューイングする。
- 回数上限（[#512](https://github.com/Saltmu/orchestune/issues/512)）: 同一タスクを
  差し戻せるのは`max_task_reclaims`回（`--max-task-reclaims`、既定3回）まで。
  超過した場合は下記9-bへ遷移する。回数は`run_state.json`の`task_reclaim_counts`
  台帳へ、ラベル遷移より先に永続化される（ラベルだけ先に`status:queued`へ戻して
  保存前に停止すると、回数が数えられないまま再起動できてしまうため）。
  台帳の記録は、ディスパッチサイクルがGitHub上で**Issueのクローズを確認した
  時点**で破棄する（`dispatch.cycle.context.discard_reclaim_counts_for_closed_issues`）。
  `status:done`（ワーカーの完了）や`status:not-needed`の独立検証レビューへの
  送り出しでは破棄しない——前者はIntegratorの仮マージCI失敗で、後者はレビュー
  不合格で、それぞれ`status:queued`へ差し戻され得るため。クローズ済みのIssueが
  自動で再起動されることはなく、この判定は毎サイクルGitHubから導出し直すため、
  破棄の即時永続化は不要。なお、クローズ後にディスパッチサイクルが一度もその状態を
  観測しないまま再オープンされた場合は、直前の回数がそのまま引き継がれる
  （再オープンしたタスクは新規のタスクより早く人間の確認へ回り得る。回数が多い側＝
  ループせずに早く停止する方向の誤差）。

### 9-b. `status:in-progress` → `status:blocked-human-review`（GC回収の上限超過）
- 発生元: `orchestune/dispatch/gc/zombies.py`の`_apply_zombie_or_timeout_reclaim`
- 条件: ゾンビ／タイムアウト回収による再投入の累計回数が`max_task_reclaims`を
  超えた場合。`status:queued`への差し戻しを打ち切り、回収回数と最終理由を
  コメントした上で人間の確認待ちで停止する（構造的に必ずタイムアウトする
  タスクが無限に再起動され続けるのを防ぐため）。
  遷移自体は5〜7と同じ`apply_human_review_escalation`へ集約している。
- GCがタスクを自力で片付けられないまま繰り返す次の2経路も、同じ上限で本遷移を行う。
  いずれも未コミットの作業データを保全するためworktreeは削除せずに残し、そのパスを
  コメントで示す。
  - WIPバックアップコミットの作成に失敗して回収自体をスキップし続けている場合
    （`_apply_backup_failure`）
  - 未コミット変更が残るため完了処理を保留し続けている場合
    （`_apply_dirty_worktree_hold`。#212で導入された保留）

### 10. `status:in-progress` → クローズ or `not-needed-review:*`待ち
- 発生元: `orchestune/dispatch/gc/completion.py`の`_finalize_not_needed_worktree` / `orchestune/dispatch/gc/rule_chain.py`の`_rule_not_needed`
- 条件: セッションが完了宣言レコード（`orchestune:outcome`、`result: not-needed`）を残したか、外部自動化等により`status:not-needed`ラベルが付与された場合（ワーカー自身による直接のラベル操作は禁止）。クラウド
  ルーチンが利用可能なら即座にクローズせず独立検証レビューを起動し
  （`orchestune/integration_coordinator.py`）、レビュー結果に応じて後続
  サイクルでクローズする。ローカル環境では従来通り即座にクローズする。

### 10-b. `status:in-progress` → `status:blocked` + `ci:base-branch-red`（ベースブランチ由来のCI失敗） / base_sha前進による再キュー（#555）
- 発生元: `orchestune/dispatch/gc/completion.py`の`_finalize_completed_worktree`（保留）、`orchestune/dispatch/reconciliation.py`の`_handle_base_branch_red_recovery`（再キュー）
- 条件:
  - **保留**: エージェントが完了宣言レコード（`orchestune:outcome`、`result: blocked` / `reason: base-branch-red`）を残して終了した場合、`status:blocked`へ遷移させ、マーカーラベル`ci:base-branch-red`を付与して保留する。通常の依存解決による昇格（`_decide_blocked_promotions`）からは除外される。
  - **再キュー**: 対象ブランチのベースコミット（`base_sha`）の前進を検知した時点で`ci:base-branch-red`マーカーを除去し、依存関係が解決済みであれば`status:queued`へ戻す。
  - **エスカレーション**: 同一タスクで`base-branch-red`が3回連続（`attempt >= 3`）発生した場合は、自動再キューを打ち切り`apply_human_review_escalation`により`status:blocked-human-review`へエスカレーションする。



### 11. `status:done` → `status:queued`（仮マージCI失敗によるロールバック）

queued追加→done除去が中断した正確なdone+queued状態は、
[自動修復のFINAL保護](#status-reconciliation-の安全性と収束性1218)の唯一の例外です。
queued保持とpromotion hold不在を確認してdoneだけを除去します。
外部の誤ったqueued付与でもdoneタスクが再投入される代償があり、
それ以外の保護ラベル競合は人間が解消します。
- 発生元: `orchestune/integrator/pr.py`の`handle_merge_failure`
- 条件: Integratorによる仮マージ後のローカルCIが失敗した場合、マージを
  取り消しタスクを差し戻す。

### 12. footprint逸脱によるConflict Graph再計算（`status:blocked-recompute` / `status:force-serial`）
- 発生元: `orchestune/dispatch/rebase.py`の`_apply_footprint_deviation_outcome`
  （`notify_recompute`/`notify_force_serial`）
- 条件: active worktreeの実際の変更ファイルが宣言済み`footprint`から逸脱した
  場合、Conflict Graph再計算を行い、競合が検出されたIssueに`status:blocked-recompute`
  を付与する。再計算のリトライが上限（`max_recompute_retries`）に達した場合は、
  そのタスク自身に`status:force-serial`を付与し、以降のサイクルでは新規タスクの
  クオータを0にして単独直列実行にフォールバックする
  （[#92](https://github.com/Saltmu/orchestune/issues/92)で、無関係なタスクの
  起動まで妨げる点が課題として指摘されている）。

### 13. 外部ロック（`status:external-lock`）
- 発生元: `orchestune/dispatch/cycle/run.py`の`_apply_external_lock_sync`
  （判定は`orchestune/dispatch/locks.py`の`scan_external_locks`）
- 付与条件: タスクのfootprintが、Orchestune管理外のリモートブランチ・PRの
  変更ファイルと重なる場合（`status:done`のタスクは対象外）。
  - ただし、**`status:blocked`のタスク自身**の直接の`depends_on`が指す
    依存元タスクの検証済み運用ブランチ（正規ブランチ、または正規ブランチの
    不在確認後に単一Resolverが選んだupstream PRのhead_ref）との重なりは
    対象外（[#796](https://github.com/Saltmu/orchestune/issues/796)）。これは
    `_build_pr_mappings`とスタッキング起動が実際に使うブランチと完全一致する
    場合に限る。
    スタッキング（`_get_stack_eligible_tasks`）がbaseを割り当てるのは
    `status:blocked`のタスクだけなので、`status:queued`のタスク（本来は
    依存解決済みのはずだが、`QUEUED_WITH_UNRESOLVED_DEPENDENCIES`が
    検知・修復する異常系として依存未解決のまま`status:queued`になり得る）
    には適用しない。Schedulingもqueued候補の依存assessmentを再確認し、
    assessment欠落または未解決依存があれば起動せず依存待ちとして報告する。
    スタッキング起動（`orchestune/dispatch/launch/service.py`の
    `_get_stack_eligible_tasks`）は依存元ブランチをbaseに積むため、
    その重なりは「Orchestune管理外の衝突」ではない。祖先依存（依存元の
    さらに依存元）まではロック除外判定で遡らない。一方、stack対象の決定は
    共通policyで依存元自身のassessmentも確認し、未完了または取得不能なら
    fail closedにする。見た目上は`issue-{N}-{subtask_id}`の
    形状に一致していても、既定prefix以外のブランチ（人間や他エージェントが
    独自prefixで作成したもの等）は対象外としない。依存元が既に`status:done`
    または`status:not-needed`に到達している場合も対象外としない
    （`_is_task_stack_eligible`はdoneな依存をスタックのbaseに選ばないため、
    その時点でこのタスクは通常のparent/mainからそのまま起動され得る。
    Integratorのマージが未完了で依存元PRの変更が実際にはbaseへ入っていない
    場合、これは正真正銘の外部衝突であるため）。PRについては、headブランチ
    名が依存元の正規ブランチと完全一致し、かつ同一リポジトリ由来（フォーク
    でない）と確認できる場合に限って対象外とする（タイトル・本文中の`#N`言及や
    `Closes`参照だけでは対象外にしない）。ブランチ名が一致しない、または
    フォーク／出自不明のPRは、従来通り衝突として扱う（fail closed）。
- 解除条件: 重なりが解消された場合。`status:done`に到達したタスクが
  まだロック中だった場合も解除する。解除時、`status:done`でなければ
  `status:queued`へ戻す。
- 他のライフサイクルとは独立に、任意のタイミングで付与・解除され得る
  横断的な状態。

- 人の確認待ち（`status:blocked-human-review` / `status:manual-merge-required`）の
  タスクでは、解除時の通知は「自動では起動しません」と書きます（[#1654](https://github.com/Saltmu/orchestune/issues/1654)）。
  ロックが解除されてもラベルは `status:blocked-human-review` のまま残り、
  孤立PRの採用は人が `orchestune claim --apply --adopt-pr` で行います。

### 14. 親Issue → `status:blocked-human-review`（子レビューゲートによる停止）
- 発生元: `orchestune/integrator/steps.py`の`AutoMergeChildIntegrationStep._handle_review_gate_block`
- 対象: 子Issueではなく**親Issue**（`--parent-issue`）。
- 条件: `child-review-gate`が`required`（既定）で、統合対象の子のうち1件以上が、マージ対象のコミットに対する合格したレビュー証跡を持たない場合（理由は`legacy`・`skipped`・`not_pass`・`sha_mismatch`・`absent`・`lookup_unknown`・`integration_evidence_missing`）。親ブランチは更新されず、子Issueもクローズされない。
- 仕組み: `apply_human_review_escalation`へ委譲する（`status:blocked-human-review`を先に付与し（途中で失敗してもIssueがstatusを持たない状態にならないため）→現在の`status:*`ラベルを除去→マーカー`<!-- orchestune:child-review-gate digest=… -->`付きのコメント投稿）。冪等で、同じdigestのコメントは再投稿せず、ラベルだけが欠けている場合は復元する。
- ゲートは解除しない: 証跡が整い、後続のサイクルで子が統合された後も、この処理自身がラベルを外すことはない。再開・移行の手順は[ディスパッチ・統合・監視 §2.5](./usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)を参照。

### 15. `status:in-progress` → `status:blocked-human-review`（残存interactive claimの操作者復旧）（#1643）
- 発生元: `orchestune/recovery/release_review.py` の `apply_release_review_label`（`orchestune recover --release-to-review` 経由）
- 条件: footprint重複を引き起こしていた残存interactive claimを操作者が明示的に確認し、人手レビューへ解放したとき。
- 検証: IssueがOPENであることを確認し、footprintが存在する場合は `claim_id` の一致を検証し、完了・不要・他の終端エスカレーション状態のIssueを拒絶したうえで、`status:blocked-human-review` へ安全に遷移させる。

### 16. `status:in-progress` → `status:queued` / `status:blocked-human-review`（孤立 `in-progress` IssueのFail-Closed復旧）（#2025）
- 発生元: `orchestune/recovery/release_review.py` の `apply_abandoned_in_progress_label`（`orchestune recover --release-abandoned-in-progress` 経由）
- 条件: 別環境・別セッションの中断により `status:in-progress` のまま孤立したIssueを、ローカル状態・Open PR・リモートタスクブランチがいずれも不在であることを確認したうえで再投入（`status:queued`）または人手レビュー（`status:blocked-human-review`）へ解放するとき。
- 検証: ローカル `run_state.json` のアクティブclaim/未完了completion予約、ローカルGit worktree、Open PR、リモート `origin` タスクブランチがすべて0件であること、およびIssueが `OPEN` かつ `status:in-progress`（完了/不要/終端エスカレーションなし）であることをFail-Closedで検証し、監査コメント（`<!-- orchestune:abandoned-in-progress-recovery -->`）を投稿する。


## Issueのクローズ（子Issue・親Issue）

上記の遷移は、いずれもオープンなIssue上での`status:*`ラベルの変化を扱っている。
本節では、通常完了した（`status:not-needed`ではない）サブタスクについて、
Orchestuneが実際にIssueをクローズする2箇所を説明する。いずれも
[#170](https://github.com/Saltmu/orchestune/issues/170)で追加されたもので、
ディスパッチャーが`--parent-issue <N>`付きで実行されていることが前提となる
（[統合パイプライン (architecture/integration.md)](./architecture/integration.md)参照）。

### 子Issue: `status:done`（オープン） → クローズ（`completed`）
- 発生元: `orchestune/integrator/`の`AutoMergeChildIntegrationStep`
- 条件: 子ブランチの統合PR（一時ブランチ → `parent/issue-{N}`）がCIを
  通過し、統合対象のすべての子が子レビュー証跡ゲートに合格し（既定の
  `required`の場合。遷移14を参照）、Integratorによって自動マージされた場合。マージ直後、人間を
  介さず`reason=completed`で子Issueをクローズする。自動マージ自体が
  失敗した場合（一時ブランチのCIでは検出できなかったコンフリクト等）は、
  PRはオープンのまま残り、Issueは**クローズされない**。

### 親Issue: オープン → クローズ（`completed`）
- 発生元: `orchestune/integrator/parent_completion.py`の`process_parent_completion`。
  `--parent-issue`指定時、apply モードの各ディスパッチサイクルで1回呼ばれる。
- 条件: `parent/issue-{N}`が`main`へマージされたこと
  （`github.is_branch_merged_into`で確認）——すなわち、親Issue配下の
  全子Issueがクローズされた時点で`ensure_parent_final_pr`
  （`orchestune/integrator/pr.py`）が作成した最終PRを、人間がマージした
  ことを意味する。親Issueは`reason=completed`でクローズされる。既に
  クローズ済みの親Issueは（`github.get_issue_state`で確認の上）そのまま
  にし、二重のクローズ呼び出しを避ける。
- クローズ責務の単一所有者（#699）: 最終PR本文は親Issueへの非closing参照
  `Parent issue: #{N}`を保持するが、GitHubがマージ時に親Issueを自動クローズする
  closing keywordは含めない。したがって、親Issueをクローズできるのは上記の
  `process_parent_completion`だけである。openな子Issueがある場合は、古い最終PRが
  マージ済みでも親Issueをクローズしない。旧版が作成したオープン最終PRの先頭
  `Closes #{N}`も、この非closing参照へ移行する。
- 本文には併せて、子Issue番号・タイトル・マージ済みサブタスクPR番号・
  レビュー結果（Outcome Record優先、無ければPRの`reviewDecision`）の一覧
  テーブルが自動生成される。最終レビュアーが各サブタスクの変更とAIレビュー
  結果を辿るための導線であり、収集に失敗した場合はテーブルのみ省略して
  最終PRの確保自体は継続する。

## 関連ラベル（`status:*`ではないが密接に関わるもの）

- `not-needed-review:passed` / `not-needed-review:failed`:
  `status:not-needed`の独立検証レビュー結果（`orchestune/integrator/coordinator.py`）。
  検証済みIssueのクローズ判定にのみ使われ、`status:*`の状態遷移には含まれない。
- `integration:included`:
  Integrator（`orchestune/integrator/`）が、統合ブランチへのforce pushおよび
  統合PRの確保（新規作成または既存PRの再利用）に成功した時点で付与する記帳用
  ラベル。`status:done`は変更しない（依存解決判定・外部ロック解除条件・monitor
  表示など他サブシステムが引き続き`status:done`を参照するため）。統合ブランチは
  `base_branch`の前進に追従するため毎回ベースから再構築され、既に本ラベルを持つ
  タスクもre-merge対象からは除外されない（除外すると再構築のたびに統合ブランチ
  からその変更が消えてしまう）。本ラベルは、Integrator実行結果のうち「今回新たに
  含めたタスク」（`newly_included`）と「既に統合済みのタスク」を区別するための
  シグナルとしてのみ使われる。
- `integration:parent-branch-stale`:
  Integratorが親branchへのpushでnon-fast-forward（CAS）拒否を検知した際に
  親Issueへ付与するマーカーラベル（`orchestune/integrator/steps.py`）。
  ローカルのstate fileではなくGitHub上のラベルとして持たせることで、GitHub
  Actionsのスケジュール実行のようにサイクルごとに異なるランナーが使われる
  構成でも判定が失われない（#437）。次サイクルで押下pushが成功すれば除去される。
  既に本ラベルが付いた状態でさらに陳腐化を検知した場合（＝2サイクル連続）は、
  設定または運用構成の異常の可能性が高いとみなし、対象の子Issueを
  `status:blocked-human-review`へエスカレーションしたうえで本ラベルを除去する。
- `integration:finalization-blocked`:
  子ブランチの削除がリモートのポリシー（ルールセット・ブランチ保護・
  pre-receive hookなど）に拒否され続けたとき、Integratorが**子Issue**へ付与する
  補助ラベル（`orchestune/integrator/finalization_retry.py`、#827）。拒否は
  統合サイクルごとに1回だけ数え、子Issueのコメントに保存する（ランナーが
  替わっても復元できる）。3回目の拒否でこのラベルを付け、親Issueと子Issueへ
  コメントする。`status:*`は変更しない（`status:done`に別のlifecycleラベルを
  併記するとconsistencyが競合として報告し、`status:done`を外すと依存解決に
  影響するため）。付与後は削除を再試行せず、子ブランチの状態を読み取るだけで
  見守る。ブランチが手動で削除されれば自動で確定してラベルを外し、tipが
  動いていれば再統合へ戻す。ルールセットを緩和した場合は、運用者がこのラベルを
  外すと次サイクルから削除を再試行する（回数は0から数え直す）。
- `ci:base-branch-red`:
  ベースブランチ由来のCI失敗（`outcome.result=blocked` / `reason=base-branch-red`）を検知した際に付与されるマーカーラベル（#555）。通常の依存関係解決による誤昇格（livelock）を防ぎ、ベースブランチのコミット（`base_sha`）が前進した時点でマーカーが解除され`status:queued`へ自動再キューされる。3回連続で失敗した場合は`status:blocked-human-review`へエスカレーションされる。
- `priority:high` / `priority:medium` / `priority:low`:
  起動順序の優先度付けに使われるが、ライフサイクル遷移には関与しない。
- `risk:flagged` / `progress:partial`:
  可視化目的のラベルであり、追加の承認ゲートとしては機能しない
  （[アーキテクチャ §2.3](./architecture.md#human-approval-points)参照）。

### replanによる世代置換

`orchestune replan` が自動廃止する旧子Issueは、openかつstatusが厳密に
`status:queued` または `status:blocked` のものだけです。廃止markerを記録して
`status:not-needed` へ遷移させ、履歴として保持します。作業中・完了・closed・status競合・
merged成果物ありのIssueは置換せず、manual reviewとしてpreviewに表示します。

## ラベル手動付け替えと`in-progress`の運用の目安

| 操作 | dispatchの反応 | 評価 |
| :--- | :--- | :--- |
| `queued`と`blocked`の間で付け替える | 次のサイクルで依存関係・昇格保留ラベルに応じて再判定されます。依存解決済みの`blocked`は`queued`へ、未解決の`queued`は`blocked`へ戻ることがあります。 | 手動変更を恒久的な状態指定や停止手段として扱わないでください。 |
| dispatch起動の実行中タスクから`in-progress`を外す（`queued`へ戻す場合も含む） | 次の適用サイクルで古い台帳エントリの後始末対象になります。ローカル実行ではWIP退避成功後にPIDの停止とworktree削除を試みます。退避失敗時は後始末を見送ります。外部実行の停止未確認時は枠とハンドルを保持して`status:blocked-human-review`へ送ります。 | ローカル実行の強制中断を引き起こし得ます。即時停止・停止成功は保証されません。 |
| 対話型claim中のタスクから`in-progress`を外す | 対話型claimは自動回収の対象外のため`active_worktrees`に残り、枠も占有したままです。 | ラベルと台帳が食い違います。 |
| claimも起動もしていないIssueに`in-progress`を付ける | 起動候補から外れます。整合性チェックが`status.in-progress-without-execution`として報告しますが自動修復はしません。 | 宙に浮いた状態になります。 |

推奨操作:

- dispatch起動タスクを止めたいとき: ローカル実行の`in-progress`を外すと、次の適用サイクルでWIP退避と停止・削除が
  試みられます。即時停止や成功を保証する操作ではないため、実行状態と診断結果を確認してください。
  クラウド実行はクラウド側で停止し、停止を確認してください。ラベル除去だけでは外部実行は止まらず、
  停止未確認の枠は保持されます。
- 対話型claimをやめたいとき: ラベルは触らず`orchestune recover`（既定はプレビュー）を使います。
  終わった作業は`orchestune complete`で完了させます。
- ラベル更新だけを行いたいとき: `max-launches-per-window = 0`を使います。
- タイムアウトと外部実行: `task-timeout-seconds`（既定7200）が有効なため、停止を確認できない
  dispatch起動の外部実行は枠を保持したまま`status:blocked-human-review`へ送られます。クラウド側の実行状態と
  成果物と停止を確認後、primary checkout から `recover --confirm-external-stopped` を使います。
  台帳と一致する claim/external ID、記録があれば attempt ID、空白だけでない理由を指定し、preview 後に
  `--apply` を追加します。このコマンドは実行停止やラベル変更を行いません。fresh な running は拒否し、
  stopped は provider、unknown は同じ世代の操作者停止確認を根拠にします。pending／handed_off は active を
  保持して completion 再開／GC へ委譲し、invalid は拒否します。再送は初回記録を保持し、解放済み・保持・
  active 消失を区別します（[復旧とランタイムメンテナンス](./usage/recovery-and-maintenance.md#操作者が停止を確認した外部実行の復旧)参照）。
- 終了したが停止未確認の外部実行: PR/Outcomeで成果物の完了を検出しても停止を確認できない場合
  （Cloud Routine等）は、枠を占有したままラベルは変更せず、理由をIssueへ1度コメントします。
  `max-concurrent`が埋まって新規起動が止まったときは、まずこのコメントを確認してください。

<!-- launch-identity-protection -->
### 起動identityの本番照合と経路保護表（#1286）

`CycleContext.record_launch` の期待値は、productionの戻り値から生成せず、Issueの分岐表から独立に固定します。同じactive factはNOOP、別factは`launch-mismatch`、確認済み回収後の同一・別factはAPPLIEDです。モデルが保持するretired identityは、旧LAUNCHを本番より強く拒否する根拠にしません。

以下は `EVENT_BY_SOURCE` の全source/conditionを列挙した保護境界です。LAUNCHを発行するsourceでは identity/generation guard と旧入力時の効果を記録し、それ以外のsourceは実行identityの対象外である理由を記録します。

| Source | Condition | Event / Kind | Identity input | Guard | Scope | Old input: expected result / effect | Test node | Excluded path reason |
|---|---|---|---|---|---|---|---|---|
| remediation/operations.py::ensure_initial_label | `no-deps` | `queue` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| remediation/operations.py::ensure_initial_label | `has-deps` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| claim/service.py::_apply_status_label | `queued` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| claim/service.py::_apply_status_label | `blocked` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| claim/service.py::_apply_status_label | `aux-force-serial` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| claim/service.py::_apply_status_label | `aux-recompute-lock` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| claim/service.py::_apply_status_label | `no-lifecycle` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| claim/service.py::_apply_status_label | `replay` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| claim/service.py::_apply_status_label | `queued-and-blocked` | `launch` / `claim` | no: this is a user-driven label claim, not a LaunchFact | no execution-identity guard at this source | none; status mutation is governed by the claim operation | old launch identity is unavailable to this call; the label effect may occur; claim label mutation can take effect without CycleContext.record_launch | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | candidate: decide separately whether manual claim needs a generation guard |
| dispatch/launch/service.py::_apply_yaml_error_blocking | `queued` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_apply_yaml_error_blocking | `replay` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_apply_yaml_error_blocking | `stale-both` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_apply_invalid_footprint_blocking | `queued` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_apply_invalid_footprint_blocking | `replay` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_handle_launch_failure | `claim-failed` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_handle_launch_failure | `agent-failed` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_handle_launch_failure | `blocked-again` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_handle_launch_failure | `aux-recompute` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_handle_launch_failure | `invalid-after-claim` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_handle_launch_failure | `invalid` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/launch/service.py::_record_successful_launch | `queued` | `launch` / `plain` | yes: normalized LaunchFact projected to ExecutionIdentity | CycleActionAdapter.record_launch -> _CycleState.record_launch | full active fact within the current cycle; same fact is idempotent | same active fact: NOOP; other active fact: CONFLICT / launch-mismatch; NOOP preserves state; CONFLICT leaves launch fact and labels unchanged | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for launch identity |
| dispatch/launch/service.py::_record_successful_launch | `blocked` | `launch` / `plain` | yes: normalized LaunchFact projected to ExecutionIdentity | CycleActionAdapter.record_launch -> _CycleState.record_launch | full active fact within the current cycle; same fact is idempotent | same active fact: NOOP; other active fact: CONFLICT / launch-mismatch; NOOP preserves state; CONFLICT leaves launch fact and labels unchanged | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for launch identity |
| dispatch/launch/service.py::_record_successful_launch | `queued-and-blocked` | `launch` / `plain` | yes: normalized LaunchFact projected to ExecutionIdentity | CycleActionAdapter.record_launch -> _CycleState.record_launch | full active fact within the current cycle; same fact is idempotent | same active fact: NOOP; other active fact: CONFLICT / launch-mismatch; NOOP preserves state; CONFLICT leaves launch fact and labels unchanged | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for launch identity |
| dispatch/launch/service.py::_record_successful_launch | `replay` | `launch` / `plain` | yes: normalized LaunchFact projected to ExecutionIdentity | CycleActionAdapter.record_launch -> _CycleState.record_launch | full active fact within the current cycle; same fact is idempotent | same active fact: NOOP; other active fact: CONFLICT / launch-mismatch; NOOP preserves state; CONFLICT leaves launch fact and labels unchanged | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for launch identity |
| dispatch/launch/service.py::_record_successful_launch | `confirms-reservations` | `launch` / `plain` | yes: normalized LaunchFact projected to ExecutionIdentity | CycleActionAdapter.record_launch -> _CycleState.record_launch | full active fact within the current cycle; same fact is idempotent | same active fact: NOOP; other active fact: CONFLICT / launch-mismatch; NOOP preserves state; CONFLICT leaves launch fact and labels unchanged | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for launch identity |
| dispatch/launch/attempts.py::reconcile_attempt | `queued` | `launch` / `recovery` | yes: recovered LaunchFact plus attempt and claim generation | reconcile_attempt preconditions and _CycleState.record_launch | attempt/claim generation before recording; full active fact in current cycle | wrong attempt or released claim is skipped; active fact mismatch is CONFLICT / launch-mismatch; skipped or conflicted launch does not replace current active fact | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for accepted recovered launches; release/stale-attempt exits are listed in the source driver |
| dispatch/launch/attempts.py::reconcile_attempt | `blocked` | `launch` / `recovery` | yes: recovered LaunchFact plus attempt and claim generation | reconcile_attempt preconditions and _CycleState.record_launch | attempt/claim generation before recording; full active fact in current cycle | wrong attempt or released claim is skipped; active fact mismatch is CONFLICT / launch-mismatch; skipped or conflicted launch does not replace current active fact | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for accepted recovered launches; release/stale-attempt exits are listed in the source driver |
| dispatch/launch/attempts.py::reconcile_attempt | `replay` | `launch` / `recovery` | yes: recovered LaunchFact plus attempt and claim generation | reconcile_attempt preconditions and _CycleState.record_launch | attempt/claim generation before recording; full active fact in current cycle | wrong attempt or released claim is skipped; active fact mismatch is CONFLICT / launch-mismatch; skipped or conflicted launch does not replace current active fact | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for accepted recovered launches; release/stale-attempt exits are listed in the source driver |
| dispatch/launch/attempts.py::reconcile_attempt | `queued-and-blocked` | `launch` / `recovery` | yes: recovered LaunchFact plus attempt and claim generation | reconcile_attempt preconditions and _CycleState.record_launch | attempt/claim generation before recording; full active fact in current cycle | wrong attempt or released claim is skipped; active fact mismatch is CONFLICT / launch-mismatch; skipped or conflicted launch does not replace current active fact | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for accepted recovered launches; release/stale-attempt exits are listed in the source driver |
| dispatch/launch/attempts.py::reconcile_attempt | `no-lifecycle` | `launch` / `recovery` | yes: recovered LaunchFact plus attempt and claim generation | reconcile_attempt preconditions and _CycleState.record_launch | attempt/claim generation before recording; full active fact in current cycle | wrong attempt or released claim is skipped; active fact mismatch is CONFLICT / launch-mismatch; skipped or conflicted launch does not replace current active fact | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for accepted recovered launches; release/stale-attempt exits are listed in the source driver |
| dispatch/launch/attempts.py::reconcile_attempt | `aux-force-serial-kept` | `launch` / `recovery` | yes: recovered LaunchFact plus attempt and claim generation | reconcile_attempt preconditions and _CycleState.record_launch | attempt/claim generation before recording; full active fact in current cycle | wrong attempt or released claim is skipped; active fact mismatch is CONFLICT / launch-mismatch; skipped or conflicted launch does not replace current active fact | `tests/test_status_event_identity_conformance.py::test_record_launch_identity_matrix; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | none for accepted recovered launches; release/stale-attempt exits are listed in the source driver |
| dispatch/reconciliation.py::_resolve_one_blocked_recompute_issue | `aux-recompute-removed` | `queue` / `recompute` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/reconciliation.py::_release_recompute_for_promotion | `pending-dependencies` | `release_hold` / `recompute` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/reconciliation.py::_apply_base_branch_red_requeue | `blocked` | `queue` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/reconciliation.py::_apply_base_branch_red_requeue | `replay` | `queue` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/reconciliation.py::_apply_base_branch_red_unmark | `unmark` | `release_hold` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/reconciliation.py::_apply_base_branch_red_escalate | `third-attempt` | `block` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::notify_recompute | `aux-added-directly` | `block` / `recompute` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::notify_recompute | `aux-replay` | `block` / `recompute` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_apply_forced_serial_event | `over-budget` | `recompute` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_apply_recomputed_event | `within-budget` | `recompute` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_apply_recomputed_event | `last-within-budget` | `recompute` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_prepare_wip_backup_for_rebase | `in-progress` | `escalate` / `manual_merge` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_prepare_wip_backup_for_rebase | `replay` | `escalate` / `manual_merge` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_handle_rebase_failure | `in-progress` | `escalate` / `manual_merge` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/rebase.py::_handle_rebase_failure | `replay` | `escalate` / `manual_merge` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/phase/rebase.py::_apply_external_lock_sync | `lock` | `hold` / `external_lock` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/phase/rebase.py::_apply_external_lock_sync | `unlock-queued` | `queue` / `external_lock` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/phase/rebase.py::_apply_external_lock_sync | `unlock-restores-queued` | `queue` / `external_lock` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/phase/rebase.py::_apply_external_lock_sync | `unlock-blocked` | `release_hold` / `external_lock` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/zombies.py::_notify_requeued_reclaim | `in-progress` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/zombies.py::_notify_requeued_reclaim | `blocked` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/zombies.py::_notify_requeued_reclaim | `both` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/zombies.py::_notify_requeued_reclaim | `stale-snapshot` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/zombies.py::_notify_requeued_reclaim | `first-reclaim` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/zombies.py::_notify_requeued_reclaim | `pending-reclaim-resumed` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_apply_verified_repair | `queued` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_apply_verified_repair | `blocked` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_apply_verified_repair | `in-progress` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_apply_verified_repair | `queued-and-blocked` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_apply_verified_repair | `replay` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_normalize_closed_issue_label | `queued` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_normalize_closed_issue_label | `no-lifecycle` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_normalize_closed_issue_label | `terminal-done-cleanup` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::_normalize_closed_issue_label | `terminal-not-needed-cleanup` | `not_needed` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/prior_parent_merge.py::reconcile_prior_parent_merges | `dry-run` | `complete_without_label` / `prior_merge` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_apply_blocked_hold | `in-progress` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_apply_blocked_hold | `queued` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_apply_blocked_hold | `aux-added-directly` | `block` / `recompute` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_publish_requeue | `in-progress` | `requeue` / `early_death` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_publish_requeue | `blocked` | `requeue` / `early_death` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_publish_requeue | `replay` | `requeue` / `early_death` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_publish_requeue | `early-death-retry` | `requeue` / `early_death` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_publish_requeue | `review-timeout-retry` | `requeue` / `review_timeout` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/usage_limit.py::_requeue | `in-progress` | `requeue` / `usage_limit` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/usage_limit.py::_requeue | `blocked` | `requeue` / `usage_limit` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/usage_limit.py::_requeue | `replay` | `requeue` / `usage_limit` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/usage_limit.py::_requeue | `usage-limit-retry` | `requeue` / `usage_limit` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_apply_done_worktree_cleanup | `in-progress` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_apply_done_worktree_cleanup | `both` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_apply_escalated_base_branch_red | `third-attempt` | `block` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_finalize_not_needed_worktree | `labelled` | `not_needed` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_finalize_not_needed_worktree | `outcome-only` | `not_needed` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_finalize_not_needed_worktree | `in-progress` | `not_needed` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/completion.py::_finalize_not_needed_worktree | `cloud-review-dispatched` | `await_review` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/cloud_completion.py::_handle_abandoned_cloud_reclaim | `in-progress` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/cloud_completion.py::_handle_abandoned_cloud_reclaim | `blocked` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `review-timeout-requeue` | `requeue` / `review_timeout` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `review-timeout-exhausted` | `requeue` / `review_timeout` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `base-red-hold` | `block` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `base-red-escalate` | `block` / `base_branch_red` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `review-rejected` | `review_reject` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `cloud-review-rejected` | `review_reject` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `review-launch-timeout` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_effects.py::reconcile_labels | `cloud-review-timeout` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_review.py::reconcile_review | `cloud-review-passed` | `complete_without_label` / `review_passed` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/policy_review.py::reconcile_review | `review-passed` | `complete_without_label` / `review_passed` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/rule_chain.py::_rule_not_needed | `outcome-only` | `not_needed` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/gc/rule_chain.py::_rule_not_needed | `cloud-review-dispatched` | `await_review` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `dependency-resolved` | `queue` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `add-missing-queued` | `queue` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `remove-conflicting-blocked` | `queue` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `dependency-unresolved` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `add-missing-blocked` | `block` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `interrupted-rollback` | `merge_revert` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `remove-stale-queued-from-done` | `complete` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/status_repair.py::_apply_command | `remove-stale-in-progress` | `requeue` / `recovery` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/recovery/service.py::execute_recovery_requeue_command | `in-progress` | `requeue` / `recovery` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/recovery/service.py::execute_recovery_requeue_command | `also-blocked` | `requeue` / `recovery` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/recovery/service.py::execute_recovery_requeue_command | `aux-force-serial-kept` | `requeue` / `recovery` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/cycle/context_state.py::_CycleState.record_completion | `in-progress` | `complete_without_label` / `cycle` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/cycle/context_state.py::_CycleState.record_completion | `duplicate` | `complete_without_label` / `cycle` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| dispatch/cycle/context_state.py::_CycleState.record_completion | `already-done` | `complete_without_label` / `cycle` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-from-in-progress` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-keeps-force-serial` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-repair` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-replay` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-escalated-conflict` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-auxiliary-conflict` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-stale-generation` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `done-remove-fails-then-retried` | `complete` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `not-needed-from-in-progress` | `not_needed` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `not-needed-unknown-status-conflict` | `not_needed` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `not-needed-local-active` | `not_needed` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `not-needed-review-unclaimed` | `not_needed` / `completion_review` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `not-needed-review-cloud` | `not_needed` / `completion_review` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| complete/status_labels.py::_completion_mutate | `blocked-from-in-progress` | `block` / `completion` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| replan/operations.py::_transition_to_not_needed | `queued` | `not_needed` / `replan` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| replan/operations.py::_transition_to_not_needed | `blocked-with-recompute` | `not_needed` / `replan` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| replan/operations.py::_transition_to_not_needed | `in-progress-force-serial` | `not_needed` / `replan` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| replan/operations.py::_transition_to_not_needed | `escalated` | `not_needed` / `replan` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| replan/operations.py::_transition_to_not_needed | `replay` | `not_needed` / `replan` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| integrator/pr.py::handle_merge_failure | `done` | `merge_revert` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| integrator/pr.py::handle_merge_failure | `partial-rollback` | `merge_revert` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| integrator/pr.py::handle_merge_failure | `add-fails-then-retried` | `merge_revert` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| integrator/pr.py::handle_merge_failure | `remove-fails-then-retried` | `merge_revert` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `in-progress` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `queued` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `blocked` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `not-needed-timeout` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `in-progress-and-queued` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `replay` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `no-lifecycle` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `reclaim-over-budget` | `reclaim` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `early-death-exhausted` | `requeue` / `early_death` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| ledger/escalation.py::apply_human_review_escalation | `usage-limit-exhausted` | `requeue` / `usage_limit` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| recovery/release_review.py::apply_release_review_label | `in-progress` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| recovery/release_review.py::apply_release_review_label | `replay` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| recovery/release_review.py::apply_release_review_label | `in-progress-and-blocked` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| recovery/release_review.py::apply_abandoned_in_progress_label | `in-progress-to-queued` | `requeue` / `recovery` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| recovery/release_review.py::apply_abandoned_in_progress_label | `in-progress-to-human-review` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| integrator/steps.py::AutoMergeChildIntegrationStep._restore_blocked_label | `in-progress` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
| integrator/steps.py::AutoMergeChildIntegrationStep._restore_blocked_label | `queued-and-blocked` | `escalate` / `plain` | no execution identity is passed as a launch fact at this event source | source-local status, operation, or freshness guards; no record_launch guard | not an execution launch; any operation/generation protection is source-specific | N/A: no launch identity enters this event source; the source-specific event effect is covered by its EVENT_BY_SOURCE case | `tests/test_status_event_identity_conformance.py::test_source_protection_inventory_is_complete; tests/test_status_events.py::TestEventModelConformance::test_production_driver_matches_apply_event` | launch identity does not apply to this Event/Kind route |
