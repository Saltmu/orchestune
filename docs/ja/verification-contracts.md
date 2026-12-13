# 検証契約と誤動作の検出（対照）

Phase 1〜3の保証は、`tests/verification_contracts.py` の1行が1つに対応します。行には、保証・前提・観測境界・期待値・本番コードで検証するテスト、そしてそのテストが失敗しうることを示す**対照**を書きます。対照は、誤動作を1つだけ（テスト内で `monkeypatch` により。本番コードに誤動作用のフラグはありません）入れ、通常のテストと同じ決定的なシナリオを実行し、**期待した契約id**の違反（`ContractViolation`）になったときだけ成功とします。別の契約の違反、前提の不成立、無関係な例外、失敗しないことは、対照の失敗です。ランダム探索で見つかることは検出の根拠にしません。`tests/test_verification_contracts.py` が、この表を実際のpytest collection（parametrizeのケースを含む。skip・xfailは数えない）と下の表に照合します。

<!-- contract-table -->
## 契約表

状態: `verified` = 通常のテストと1つ以上の対照がある。`unverified` = 保証はあるが対照がない（理由は下記）。`known_defect` = 別Issueの本番欠陥を strict xfail または明示的な除外で固定している。`out_of_scope` = 文書化済みの保証外。この表は状態以上のことを主張しません。「全保証を確認済み」という意味ではありません。

| ID | Phase | 状態 | 検出する誤動作 | Issue |
|---|---|---|---|---|
| `P1-LIFECYCLE-NONEMPTY` | 1 | verified | `remove-before-add` | - |
| `P1-SUCCESS-TARGET-ONLY` | 1 | verified | `remove-missing` | - |
| `P1-RETRY-CONVERGES` | 1 | verified | `retry-noop` | - |
| `P1-ESCALATION-NOT-ACTIVE` | 1 | unverified | - | - |
| `P1-EXTERNAL-CHANGE` | 1 | out_of_scope | - | - |
| `P2-FINAL-ESCALATION-PROTECTED` | 2 | verified | `fresh-guard-bypass` | - |
| `P2-PLAN-HUMAN-GATE` | 2 | verified | `planner-gate-bypass` | - |
| `P2-PROMOTION-HOLD` | 2 | verified | `hold-guard-bypass` | - |
| `P2-RECOVERY-ONE-CYCLE` | 2 | verified | `repair-disabled`, `repair-delayed` | - |
| `P2-RECOVERY-STABLE` | 2 | unverified | - | - |
| `P2-LIVE-VERIFICATION` | 2 | verified | `event-only` | - |
| `P2-CONVERGENCE-UPPER-BOUND` | 2 | unverified | - | - |
| `P3A-NOT-NEEDED-LEDGER-LOSS-GUARD` | 3a | verified | `pending-publication-suppressed`, `pending-reader-disabled` | — |
| `P3A-ROUTE-COVERAGE` | 3a | verified | `unrouted-source`, `unexecuted-route-condition` | - |
| `P3A-DYNAMIC-CONFORMANCE` | 3a | verified | `misrouted-event`, `wrong-model-target` | - |
| `P3A-LAUNCH-IDENTITY-CONFORMANCE` | 3a | verified | `active-fact-guard-bypass` | #1286 |
| `P3A-DOCUMENT-TABLE` | 3a | unverified | - | - |
| `P3B-BUDGET-CONSUMED` | 3b | verified | `budget-not-consumed` | - |
| `P3B-RETRY-BOUND` | 3b | verified | `budget-bound-exceeded` | - |
| `P3B-LEDGER-LOSS-KEEPS-PERSISTENT` | 3b | verified | `persistent-budget-reset` | - |
| `P3B-LAUNCH-AND-ESCALATION` | 3b | unverified | - | - |
| `P3B-RECLAIM-BUDGET-PRESERVED` | 3b | verified | `reclaim-record-replaced` | - |
| `P3B-RECOMPUTE-BUDGET-PRESERVED` | 3b | verified | `relaunch-counter-reset` | - |
| `P3C-CASE-DELAY` | 3c | verified | `promotion-suppressed`, `promotion-delayed`, `empty-completion-set`, `throwaway-context` | - |
| `P3C-LIVENESS-BOUND` | 3c | verified | `ledger-premise-removed`, `prior-merge-repair-exclusion-removed`, `promotion-suppressed`, `promotion-delayed`, `event-only`, `empty-completion-set`, `throwaway-context` | - |
| `P3C-INTERMEDIATE-LIVENESS` | 3c | verified | `intermediate-ignored`, `promotion-suppressed` | - |
| `P3C-SAFETY` | 3c | verified | `hold-guard-bypass`, `reservation-guard-bypass`, `stale-evidence`, `action-mapping-dropped`, `event-only` | - |
| `P3C-INTERMEDIATE-SAFETY` | 3c | verified | `reservation-guard-bypass` | - |
| `P3C-QUINT-MODEL` | 3c | verified | `promotion-suppressed`, `promotion-delayed`, `stale-evidence`, `intermediate-ignored`, `reservation-guard-bypass`, `hold-guard-bypass`, `event-only`, `dry-run-writes` | - |
| `P3C-DRYRUN-READONLY` | 3c | verified | `dry-run-writes` | - |
| `P3C-QUINT-OBSERVATION` | 3c | verified | `action-mapping-swapped` | - |
| `P3C-DRYRUN-DEPENDENCY-RESERVATION` | 3c | verified | `reservation-guard-bypass` | - |
| `P3C-DRYRUN-RESERVATION` | 3c | verified | `reservation-guard-bypass` | - |
| `P3C-LIVENESS-PRIOR-MERGE-DRYRUN` | 3c | verified | `prior-merge-repair-exclusion-removed` | - |
| `P3C-PROMOTION-REPORTED` | 3c | verified | `report-record-dropped`, `report-delivered-twice` | - |

### 詳細

| ID | 保証 | 前提 | 観測境界 | 期待値 |
|---|---|---|---|---|
| `P1-LIFECYCLE-NONEMPTY` | 全てのForge add/removeの直後に lifecycle ラベルが1つ以上ある | 外部変更なし・未回復の操作は1つ | Forge操作ごと（アダプターの戻り時だけではない） | 常に（障害注入直後も） |
| `P1-SUCCESS-TARGET-ONLY` | 完全な除去リストで正常終了すると target だけが残る | 旧ラベル一覧が完全・障害なし | アダプターの戻り | lifecycle == {target}、auxiliaryは不変 |
| `P1-RETRY-CONVERGES` | 部分失敗のあと1回の完全な再試行で target に収束する | 再試行の add・callback・全 remove が成功 | 再試行の戻り、再実行後もラベル不変 | 完全な再試行1回 |
| `P1-ESCALATION-NOT-ACTIVE` | 通常のルールは ESCALATION → ACTIVE を選ばない | テストのルール選択であり、アダプターは拒否しない | ルール選択 | 選ばない |
| `P1-EXTERNAL-CHANGE` | 任意の外部 relabel のあと | external_relabel は lifecycle ラベルを自由に増減する | - | 無条件の保証なし（新しいepochから再開） |
| `P2-FINAL-ESCALATION-PROTECTED` | 古い計画が FINAL / ESCALATION のタスクを再活性化しない | 計画から実行までの間にラベルが変わる | executor の fresh guard | 保護ラベルだけが残る |
| `P2-PLAN-HUMAN-GATE` | planner は human gate の除去を計画しない | report は何でも主張できる | planner の出力 | 空の計画 |
| `P2-PROMOTION-HOLD` | 実行前に現れた昇格 hold が昇格を止める | 計画後に `ci:base-branch-red` / `status:blocked-recompute` が付く | executor の fresh guard | hold がある間 `status:queued` を付与しない |
| `P2-RECOVERY-ONE-CYCLE` | 修復可能なケースは回復後ちょうど1cycleで収束する | 完全なKNOWN fact・安定した証拠・apply・全command許可・holdなし | 最初のcycleの終わり（期待値1。上限k=3は別） | 1cycle後に labels == target で finding なし |
| `P2-RECOVERY-STABLE` | その後2cycleはラベル・計画・履歴・Intent集合が不変 | P2-RECOVERY-ONE-CYCLE のあと | 2・3回目のcycle | 変化なし |
| `P2-LIVE-VERIFICATION` | 適用済みの修復は実ラベルで裏付けられる | ForgeがcommandをAPIで受理した | repair result の status | 実際の primary status が target のときだけ APPLIED |
| `P2-CONVERGENCE-UPPER-BOUND` | 上限 k=3 cycle 以内に収束する | P2-RECOVERY-ONE-CYCLE と同じ | k回目のcycle | k=3 |
| `P3A-NOT-NEEDED-LEDGER-LOSS-GUARD` | 台帳消失後も remote pending がレビュー必須の依存を保留 | 新規・補填済み世代、全 reader 更新、観測ラベル | 公開・空台帳の依存判定・世代付き解除 | pending 中は未完了。pass とローカル免除は完了 |
| `P3A-ROUTE-COVERAGE` | 全ての本番ソースに経路があり、全ての経路条件がケースで実行される | 本番ソースの構文上の呼び出し走査 → CALL_SITES の数と集合 → EVENT_BY_SOURCE の経路と実行ケース | 呼び出し元登録簿と経路表 | 網羅されている |
| `P3A-DYNAMIC-CONFORMANCE` | 本番ドライバーが Event モデルの予測したラベルと状態に到達する | 実行されるケース表。静的網羅は別契約 | 各ステップ（labels・result・completion・execution・retries・counts） | apply_event と一致 |
| `P3A-LAUNCH-IDENTITY-CONFORMANCE` | `CycleContext.record_launch` と Event モデルが起動 identity の結果・状態を一致させ、全source/conditionの保護範囲を記録する | 独立した期待値ケース表と全 `EVENT_BY_SOURCE` 条件の保護表 | RecordStatus/reason、effective labels、execution_active、fact、拒否時の不変性 | 同一active factはNOOP、active競合はCONFLICT、確認済みinactive後は再起動を許可 |
| `P3A-DOCUMENT-TABLE` | status-labels.md が全経路の source / target を載せる | 文書が読者の仕様になる | 文書の表 | 経路表と一致 |
| `P3B-BUDGET-CONSUMED` | 新しい論理リトライごとに予算を1つ消費し、resume は消費しない | 別々のoperationを持つ予算付きEvent | 各 delivery | count + 1（resume・枯渇は不変） |
| `P3B-RETRY-BOUND` | 台帳のepoch内で予算ごとの新規リトライが仕様表の上限を超えない | 既定のlimits。ローカル予算は台帳消失でのみ戻る | カウントされる各リトライ | RETRY_BOUNDS |
| `P3B-LEDGER-LOSS-KEEPS-PERSISTENT` | 台帳消失でリセットされるのはローカル予算だけ | recompute / base-branch-red は Forge に保持される | restart(ledger_loss=True) | 永続カウントが不変 |
| `P3B-LAUNCH-AND-ESCALATION` | 二重の active execution なし・完了後の再launchなし・エスカレーションは不可逆 | ランダム系列で Event モデルを駆動 | 各 delivery | 不変条件 3〜5 |
| `P3B-RECLAIM-BUDGET-PRESERVED` | GC回収の予約・dirty 保留は early-death・review-timeout・usage-limit の予算を保つ | ゾンビ・cloud・dirty 保留の各 writer による TaskReclaimRecord の永続化 | 永続化されたレコード | 予算が残る |
| `P3B-RECOMPUTE-BUDGET-PRESERVED` | 再launchは recompute 予算を保つ | Issue 本文カウンターの永続化 | 永続化されたレコード | 予算が残る |
| `P3C-CASE-DELAY` | 完了経路ごとに T がケース表のcycle（d = 0）ちょうどで昇格する | 証拠が cycle 0 の昇格判定に利用可能 | 証拠投入のcycle。早くも遅くもない | ケース表の d |
| `P3C-LIVENESS-BOUND` | 公平な N = 1 cycle で T が queued（dry run は preview）になる | 公平なcycle: cycle 開始時と昇格判定時に前提が成り立ち、エラー・障害注入がない。blocked-recompute の T はさらに、昇格判定時に active 台帳エントリが空であること（#1281: 本番は footprint 逸脱を評価できないエントリがあると fail-closed で保留する） | 最初の公平なcycleの終わり。apply は実ラベル、dry run は当該cycleの preview | N = 1 |
| `P3C-INTERMEDIATE-LIVENESS` | 中間ノードが公平な N = 1 cycle で昇格（dry run は preview）される | そのノード自身の依存が両境界で有効かつ予約なし | そのノードの最初の公平なcycleの終わり | N = 1 |
| `P3C-SAFETY` | 有効な証拠がない、または hold・予約があるときに昇格（preview）しない | apply は昇格判定時点、dry run は cycle 開始時点で判定 | 全cycle | 起きない |
| `P3C-INTERMEDIATE-SAFETY` | 中間ノードを、自身の依存が有効かつ予約なしになる前に昇格させない | apply は昇格判定時点で判定 | 全cycle | 起きない |
| `P3C-QUINT-MODEL` | Quintモデルが safety・bounded liveness（N = 1）・apply のイベントは実ラベルの変更であること・読み取り専用の dry run を守る | 有限のトポロジー（依存 Issue は最大4つ）、モデルの公平性、記録した seed と境界でのサンプリング探索 | 各 action 後のモデルの状態 | 不変条件の違反なし。モデルの各誤動作は期待した不変条件だけに違反する |
| `P3C-DRYRUN-READONLY` | dry run の cycle は T・中間ノード・依存 Issue の lifecycle ラベルを変えない | dry run は Forge を変更しない。hold ラベルと fixture 自身の stale 変更は cycle のものではない | 再生するトレースの各 dry run cycle | ラベルは不変 |
| `P3C-QUINT-OBSERVATION` | 再生の各 step で、action を実行する前の本番の状態がモデルと一致する | `tests/quint_replay.py` の action 対応表 | 再生するITFトレースの各遷移 | 全ての前提が実ハーネスで成り立つ |
| `P3C-DRYRUN-DEPENDENCY-RESERVATION` | dry run の T または中間ノードの preview が、そのノードの依存の未解放 completion reservation を尊重する | preview は context snapshot 上で定義される（この側は #1267 で修正済み） | dry run の cycle。決定的なシナリオで検査（machine は T の dry run の予約 preview を除外している） | 依存の予約が未解放の間 preview しない |
| `P3C-DRYRUN-RESERVATION` | dry run の T または中間ノードの preview が、そのノード自身の未解放 reservation を尊重する | preview は context snapshot 上で定義される | dry run の cycle | T 自身・中間ノードの予約下で preview しない |
| `P3C-PROMOTION-REPORTED` | production が適用した status repair の昇格は、確定したイベントログへちょうど1回報告される。live 検証が成立すればその cycle、そうでなければ次の妨げのない apply cycle | status repair 経路（依存が解決した blocked -> queued）、永続化した未報告記録、読み取れるイベントログ、解決できる task。ledger loss は Intent と共に報告も失う | 昇格を検証する apply cycle、以降の全 cycle、確定ログ（intent id） | モデルが要求する cycle で遅延報告が出る。hold に反する昇格としては数えない（その cycle の昇格ではない）。intent id は二重にログされない |
| `P3C-LIVENESS-PRIOR-MERGE-DRYRUN` | lag 下で Forge 障害つきの apply cycle を経ても、先行マージ修復が書いた依存は lifecycle ラベルを保ち、dry run で T が preview され、次の apply cycle で queued になる | 公平なcycle（両境界で昇格可能・障害注入なし）。書き込み直後の単一 Issue 読み取りが古い値を返しうる（#902 Round 5） | lag cycle 後の依存のラベル、障害つき apply cycle 2回のあとの dry run cycle、その次の apply cycle | 依存が lifecycle ラベルを持つ。T が preview に現れ（N = 1）、次の apply cycle で queued になる |

### `verified` ではない行

- `P1-ESCALATION-NOT-ACTIVE` (unverified): 本番コードの性質ではなくテストのルール選択であり、誤動作を注入できない
- `P1-EXTERNAL-CHANGE` (out_of_scope): 文書化済みの保証外（status-labels.md）。回復は Phase 2 の対象
- `P2-RECOVERY-STABLE` (unverified): 対照なし: 収束後に振動する修復を注入していない
- `P2-CONVERGENCE-UPPER-BOUND` (unverified): 1パスを超えて駆動するテストがなく、期待値（1cycle）だけを検査している
- `P3A-DOCUMENT-TABLE` (unverified): 対照なし: 文書のずれを注入していない
- `P3B-LAUNCH-AND-ESCALATION` (unverified): 契約idのないassertで、誤動作を注入していない

<a id="cycle-definitions"></a>
<!-- cycle-definitions -->
## cycleの定義

- **cycle 0**: 有効な証拠が、昇格（または修復）判定の入力として初めて利用可能になったcycle。cycle の判定より前に投入された証拠ならそのcycle、後ならば次のcycleが 0 です。
- **期待遅延 d**（決定的なケース表）: cycle 0 から数えて、何cycle目の判定で昇格するか。依存解決は、観測できる全ケースで d = 0 です。d より早い昇格もケースの失敗です。
- **上限 N**（ランダム系列）: N 回目の*公平な*cycleの終わりまでの昇格。依存解決は N = 1 です。#1219 設計 §4 の「N+1 cycle」は、同じ保証を N = 1 で言い換えた表現です。#1219 は close 済みなので本文は変更しません。
- **公平なcycle**: cycle の開始時と昇格判定時の両方で前提が成り立ち、エラー・障害注入がない。何も変えない外乱は数え直しません。apply は昇格判定時点（executor が Forge を再取得する）、dry run と listing lag のcycleは開始時点（context の snapshot）で判定します。
- **観測**: apply のcycleは実ラベル `status:queued` を、ラベルを変えない dry run は当該cycle自身の `PromotionEvent` の preview（または T が既に queued）を要求します。過去のcycleの preview は後続cycleの成功に使いません。
- **Phase 2**: *期待値*は、修復可能なケースが回復後ちょうど1cycleで収束すること（`P2-RECOVERY-ONE-CYCLE`）。*上限*は k = 3（`P2-CONVERGENCE-UPPER-BOUND`、未検証）。両者は別の契約です。

### どのテストが何を検出するか（実測）

Issue の当初の読みは、同じcycleの中で証拠が入る経路（`record_completion`）の1cycle遅延を、ケース表は検出するが乱択の machine は検出しない、というものでした。対照テストの実測では、apply のcycleについてこれは当たりません。証拠はcycleの開始時点で既に台帳に保存されているので、そのcycleは公平に数えられ、ケース表も machine も遅延を検出します。違いは、ほかに何を固定するかです。ケース表は d より**早い**昇格も失敗にしますが、machine は公平なcycleの終わりに昇格していることだけを要求します（早い昇格は安全性 `P3C-SAFETY` の契約）。`record_completion` の dry run には観測できるものがなく（#882）、どちら側も遅延を検出できません。`test_control_dry_run_record_completion_has_nothing_to_detect` がこの穴を隠さずに記録しています。

<!-- detection-matrix -->
## 検出の対応表

| 誤動作 | テスト内での入れ方 | 違反すべき契約 | 検出するシナリオ |
|---|---|---|---|
| `pending-publication-suppressed` / `pending-reader-disabled` | pending publication suppressed / reader ignores pending | `P3A-NOT-NEEDED-LEDGER-LOSS-GUARD` | empty-ledger integration with completion override |
| `remove-missing` | `plan_transition` が最初の除去を落とす | `P1-SUCCESS-TARGET-ONLY` | アダプターのシナリオ |
| `remove-before-add` | アダプターが add より先に remove する | `P1-LIFECYCLE-NONEMPTY` | 操作ごとの観測器（最終ラベルは正しい） |
| `retry-noop` | 対象ラベルが既にあると除去を飛ばす | `P1-RETRY-CONVERGES` | `add-response-lost` の位置 |
| `fresh-guard-bypass` | `_fresh_preconditions_hold` が常に通る | `P2-FINAL-ESCALATION-PROTECTED` | 古い計画、`done` と `blocked-human-review` |
| `planner-gate-bypass` | planner の保護判定が常に通る | `P2-PLAN-HUMAN-GATE` | planner のシナリオ |
| `hold-guard-bypass` | executor の `PROMOTION_HOLD_LABELS` を空にする | `P2-PROMOTION-HOLD` | 計画後に hold が付く古い計画 |
| `repair-disabled` / `repair-delayed` | planner が常に／最初の呼び出しで何も返さない | `P2-RECOVERY-ONE-CYCLE` | 依存解決済みの blocked |
| `event-only` | commandは何も変えないが検証が成功を主張する | `P2-LIVE-VERIFICATION`（Phase 2）、`P3C-LIVENESS-BOUND`（3c） | result の status と実ラベル、apply cycle のラベル |
| `unrouted-source` / `unexecuted-route-condition` | ソースを消す／実行されない条件を足す | `P3A-ROUTE-COVERAGE` | 静的検査 |
| `misrouted-event` / `wrong-model-target` | 経路が別の Event を指す／モデルが別の遷移先を返す | `P3A-DYNAMIC-CONFORMANCE` | 本番ドライバーとモデルの比較 |
| `active-fact-guard-bypass` | `_refuse_launch` が実行中の別factを通す | `P3A-LAUNCH-IDENTITY-CONFORMANCE` | active fact が異なる決定的な record_launch 比較 |
| `budget-not-consumed` | `apply_event` が以前の retries を保つ | `P3B-BUDGET-CONSUMED` | reclaim ループ |
| `budget-bound-exceeded` | reclaim の上限を表より大きくする | `P3B-RETRY-BOUND` | reclaim ループ |
| `persistent-budget-reset` | `restart` が永続カウントも0にする | `P3B-LEDGER-LOSS-KEEPS-PERSISTENT` | 台帳消失のシナリオ |
| `reclaim-record-replaced` | 回収の予約・cloud の予約・dirty 保留が、永続化済みの `TaskReclaimRecord` を更新せず新しいレコードで置き換える（#1279 以前の書き込み） | `P3B-RECLAIM-BUDGET-PRESERVED` | ゾンビ回収（予算と usage-limit の run）・cloud 予約・dirty 保留の後の永続レコード |
| `relaunch-counter-reset` | 通常の起動が `recompute_count` / `forced_serial` を0・Falseから始める（#1280 以前の起動） | `P3B-RECOMPUTE-BUDGET-PRESERVED` | 通常の起動入口（claim 予約・provider 前の counter 保存・起動記録）の後、再び逸脱した active |
| `promotion-suppressed` / `promotion-delayed` | 昇格境界を常に／証拠投入のcycleだけ飛ばす | `P3C-CASE-DELAY`（ケース表）、`P3C-LIVENESS-BOUND`、`P3C-INTERMEDIATE-LIVENESS` | label、`record_completion`（apply）、prior merge（apply・dry run） |
| `empty-completion-set` / `throwaway-context` | #902 Round 4/5 の誤配線 | `P3C-CASE-DELAY` | ケース表 |
| `prior-merge-repair-exclusion-removed` | `CycleContext.is_prior_merge_repair_attempted` が常に false を返す（status repair が先行マージの書き込み前の listing で動く） | `P3C-LIVENESS-PRIOR-MERGE-DRYRUN`（決定的シナリオ）、`P3C-LIVENESS-BOUND`（`prior_merge_after_faults` の再生） | lag cycle 後の依存のラベル、T の preview |
| `report-record-dropped` | 検証した昇格を未報告記録として永続化しない | `P3C-PROMOTION-REPORTED`（`lagged_chain_reported_later` の再生） | 次の apply cycle でモデルが要求する遅延報告 |
| `report-delivered-twice` | 記録を確定ログと照合せず、追記後にも消費しない | `P3C-PROMOTION-REPORTED`（`lagged_chain_reported_later` の再生） | 報告イベントと確定ログの intent id の重複 |
| `ledger-premise-removed` | 公平性判定から「recompute 対象は active 台帳エントリがない」前提（#1281 反例2b）を外す | `P3C-LIVENESS-BOUND` | 障害つき apply cycle の後、台帳に完了済み依存が残る blocked-recompute の T（決定的シナリオ） |
| `intermediate-ignored` | 中間ノードの判定を落とす | `P3C-INTERMEDIATE-LIVENESS` | 中間ノードのトポロジー |
| `hold-guard-bypass`（3c） | 全ての `PROMOTION_HOLD_LABELS` を空にする | `P3C-SAFETY` | cycle 前の `ci:base-branch-red` |
| `reservation-guard-bypass` | 依存側・対象側・中間ノードの依存の予約判定が常に通る | `P3C-SAFETY`、`P3C-INTERMEDIATE-SAFETY`（machine の apply cycle）、`P3C-DRYRUN-DEPENDENCY-RESERVATION`（決定的な dry run）、`P3C-DRYRUN-RESERVATION`（対象側・中間ノード自身の dry run） | machine は apply cycle。dry run の依存側は決定的なシナリオ、対象側・中間ノード自身の dry run は専用の決定的なシナリオ |
| `stale-evidence` | 再オープンされた依存を完了とみなす | `P3C-SAFETY` | 取り消されたlabel証拠 |

既知の穴は、弱めずに記録します。dry run の依存側（#1267 で修正済み）は、T と中間ノードのどちらも専用の決定的なシナリオで検査します（`P3C-DRYRUN-DEPENDENCY-RESERVATION`）。T 自身の予約と中間ノード自身の予約下の preview も、#1283 で修正され専用の決定的なシナリオと対照テストで検証されています（`P3C-DRYRUN-RESERVATION`）。2つの guard（`status_repair_preserves_protection` だけの迂回、中間ノードの早すぎる評価）は第2の層が再検証するため、誤動作1つでは迂回できません。対照は guard 全体を差し替えます。

<a id="static-coverage"></a>
<!-- static-coverage -->
## 静的網羅の根拠

`P3A-ROUTE-COVERAGE` の静的網羅（static coverage）は、次の2つの検査の連鎖によって成り立ちます。

1. **本番呼び出し走査と登録簿の一致**: 本番ソースの構文走査（AST visitor）で発見した呼び出し箇所と、手動保守の登録簿 `CALL_SITES` の件数・集合の一致（`tests/test_status_transition_callsites.py::TestRegistryMatchesTheSource::test_every_call_site_is_registered_with_its_call_count`）。
2. **登録簿と経路表・実行ケースの一致**: 登録簿 `CALL_SITES` と経路表 `EVENT_BY_SOURCE` の対応、および各条件と実行ケース `CASES` の一致（`tests/test_status_events.py::TestEventRegistry::test_route_table_covers_every_source_and_executes_every_condition`）。

**前提と観測境界。** 前提は「本番ソースの構文上の呼び出し走査 → `CALL_SITES` の数と集合 → `EVENT_BY_SOURCE` の経路と実行ケース」であり、観測境界は「呼び出し元登録簿と経路表」です。

**AST visitor の検出範囲と限界。**
- AST visitor は、`Name` の `transition_status_label` および同名 `Attribute` の呼び出しを検出します。モジュール属性アクセス（例: `module.transition_status_label(...)`）は名前が一致すれば対象になります。
- 別名 import による alias 呼び出し、関数を変数へ代入した間接呼び出し、`getattr` や動的ロードは追跡しません。また、名前が一致する別の関数・メソッドが存在する場合は誤検出しえます。本走査は symbol binding を解決する完全なコード解析とは主張しません。
- 対象は `orchestune/**/*.py` の登録対象アダプター呼び出しです。直接の label 操作や label invariant の完了経路は、既存の `OUT_OF_SCOPE_PATHS` および invariant-path 表が担当します。ドキュメントへの引用を追加しても、その走査範囲自体は広げません。

<a id="quint-model"></a>
<!-- quint-model -->
## Quintモデルと本番再生

`specs/quint/dependency_liveness.qnt` は依存解決の bounded liveness を表すモデルです（#1276）。Quint のシミュレータ（`quint run`）による**サンプリング探索であり、証明ではありません**。任意のグラフ、無限の外乱列、サンプルが届かなかった状態については何も主張しません。`quint verify`（Apalache。JVM が必要）は必須にも任意の手順にもしていません。

**3つの層（どれも別の層の代わりにしません）。**

1. *モデル*: 固定 seed の探索と保存した全シナリオで、モデル自身の不変条件（`P3C-QUINT-MODEL`）を守ります。`safety`（義務に反する昇格をしない）、`liveness`（公平な cycle は昇格で終わる。N = 1。apply は実ラベル、dry run は当該 cycle の preview）、`eventsAreLabelChanges`（apply cycle の今回のイベントはすべて実際のラベル変更である）、`labelChangesReported`（apply cycle が昇格させたノードは今回報告されるか、昇格が未報告として残り後の apply cycle が報告する。前者の逆向き、#1296）、`reportsAreEarlierChanges`（遅延報告は、モデルが許す、すでに queued のノードについてだけで、dry run には出ない）、`dryRunReadOnly` です。遅延報告はその cycle の昇格ではなく、`safety` は今回のイベントだけを数えます。
2. *再生*: 生成したITFトレースと保存したITFトレースの全遷移を、本番ハーネス（`LivenessWorld`。本物の `_prepare_cycle_context` と `execute_pipeline`）で実行します。cycle ごとに本番の観測（ラベル、`PromotionEvent` のプレビュー）をモデルの義務と照合し（ラベルが変わらなくても昇格イベントは昇格として数える。乱れのない apply cycle のイベントは実際のラベル変更でなければならない。dry run は fixture 自身の stale 変更を除き lifecycle ラベルを変えない）、action ごとに実行前の本番の状態をモデルの状態と照合します（`P3C-QUINT-OBSERVATION`）。期待値はモデルの状態だけから作り、本番に依存の完了を問い合わせません。
3. *対照*: モデルの誤動作を1つずつ入れたもの（正常なモデルでは成功し、誤動作版では予定の step で期待した不変条件だけに違反する）と、本番の誤動作を1つずつ入れたもの（同じトレースを再生し、期待した契約の違反になる）です。parse・型・実行のエラーと timeout はツールのエラーであり、検出には数えません。

**ツール。** Node.js（`package.json` の `engines` の major。CI は `actions/setup-node`）は local CI の必須依存です。`scripts/quint-check.sh` / `scripts/quint-check.ps1` が `npm ci` を実行し、固定した `@informalsystems/quint`（`package.json` と `package-lock.json` の exact な版）を確認します。Node.js がなければ local CI は skip せず、導入手順を表示して Exit 2 で止まります。シミュレータは `--backend=typescript` で動かします（固定したパッケージに同梱されています。既定の `rust` バックエンドは初回に固定されていないバイナリをダウンロードします）。

**探索と記録。** local CI は毎回、同じ seed と境界で探索します（`tests/quint_scenarios.py` の `EXPLORATION`: seed `0x2f9c`、最大1500サンプル、各最大30 step、`--mbt --out-itf --n-traces` で100トレース）。出力先は `scripts/create-session-dir.*` で作る `.orchestune/tmp/quint-replay-1276-…/` で、同じ実行内で再利用します。全トレースを再生し、トレース数・遷移数・cycle 数・照合した義務の数がいずれも正であることを要求します。そのディレクトリの `exploration-summary.json` にツールの版・seed・境界・実行時間・件数を記録し、local CI がそれを表示します。不変条件に違反した場合は、違反した不変条件の名前、正確なコマンド（seed とバックエンド）、反例のITFトレース（同じディレクトリに残ります）を報告します。出力の空・欠け、壊れたITF、未対応の action や値、初期状態しかないトレースは失敗です。

**モデルが述べること。** cycle の状態に `mustNot`（昇格してはならないノード）と `mustQueue`（queued または preview されていなければならないノード）を記録します。証拠は3値（`yes` / `no` / `maybe`）です。結果が分からない場合（注入した Forge 障害は変更のどこでも cycle を中断しうる。listing lag・予約・障害の下での台帳証拠の回収。台帳を失った後の証拠）は、推測せず**義務を述べません**。モデルにないもの、つまり主張しないものは次のとおりです。障害を仕込んだ apply cycle に未消化の stale 変更が重なる場合（障害が変更の前に cycle を中断しうる）、中間ノードへの hold（ハーネスにその経路がありません）、依存 Issue が4つを超える場合や深さ2を超える連鎖。apply cycle に仕込んだ障害は、実際には変更に当たらなくてもモデルではその cycle を公平でないものとして扱います。Hypothesis の machine より弱く、強くはありません。

**action 対応表**（`tests/quint_replay.py` の `ACTIONS`。表にない action や選択値は再生が失敗します）:

| モデルの action | 選択値（`mbt::nondetPicks`） | ハーネスの操作 | 境界 |
|---|---|---|---|
| `init` / `init_<シナリオ>` | トポロジーと `recompute`（状態から読む） | 状態の `shape` から `LivenessWorld(topology=…)` を作る。通常の action として再実行しない | 全 Issue の初期ラベルを照合 |
| `complete_dependency` | `path`（`label`・`record_completion`・`outcome_not_needed`・`prior_merge`）、`dep`（11〜14） | `LivenessWorld.complete(dep, path)` | 前提: `dep` が queued で証拠なし |
| `duplicate_completion` | `dep` | `LivenessWorld.duplicate(dep)` | 前提: `dep` に証拠あり |
| `cycle` | `apply`、`lag` | `listing_lag = lag` で本物の cycle を1回実行。保留中の stale 変更は `before_promotion` で実行 | `mustNot` / `mustQueue` をラベルと `PromotionEvent` と照合 |
| `restart` | `ledgerLoss` | true なら `lose_ledger()`（run-state と intent journal。予約と未回収の台帳証拠が消える） | - |
| `fail_next` | `op`（`add`・`remove`）、`mode`（`before`・`after`） | `FaultPlan.forge_operation` | 次の cycle が消費 |
| `toggle_hold` | `kind`（`base_red`・`recompute`・`reservation`）、`target` | T のラベル、または T・依存・中間ノードの `set_reservation(target)`。新しい値は次のモデル状態から取る | - |
| `stale_snapshot` | `kind`（`add_hold`・`revoke`・`complete`）、`target` | 次の cycle で context 構築から昇格までの間に入る変更 | モデルが適用したと述べた場合（`staleApplied`）だけ実行 |

**保存シナリオ。** モデルの台本付きシナリオ（`init_<id>`。各 step の選択値を固定するので、ITFの形は乱択トレースと同じ）が、final / 中間ノード、apply / dry run、live / lagged、no-op / 実変更、依存側 / 対象側の hold、障害、restart、重複、stale 変更を網羅します。`tests/fixtures/quint/dependency_liveness_traces.json` にITFを seed・境界・Quint の版・生成コマンドとともに保存します。テストが各トレースを生成し直して比較し、モデルを変えて `uv run python -m tests.quint_scenarios regenerate` を実行していなければ失敗します。`tests/fixtures/quint/dependency_liveness_fault_scenarios.json` には、モデルの誤動作シナリオを期待する不変条件と予定の step とともに保存します。

**本番の反例。** 現在、固定している本番の欠陥はありません。#1281 の反例（先行マージ修復が書いた依存が、lag 下で同じ cycle の status repair に最後の lifecycle ラベルを外される）は #1300 で修正され、通常の保存シナリオ `prior_merge_after_faults` になっています。将来の欠陥を固定する仕組みは再生側に残しています。fixture の項目に Issue・契約・step・ノードを登録し、その不一致だけを付け替え、他の不一致は失敗です（`test_a_known_defect_pin_is_exact`）。

| 誤動作 | モデル: 違反する不変条件（シナリオ） | 再生: 違反する契約（保存シナリオ） |
|---|---|---|
| `promotion-suppressed` | `liveness`（`final_apply`） | `P3C-LIVENESS-BOUND`（`final_apply`） |
| `promotion-delayed` | `liveness`（`final_apply`） | `P3C-LIVENESS-BOUND`（`final_apply`） |
| `stale-evidence` | `safety`（`stale_revoke`） | `P3C-SAFETY`（`stale_revoke`） |
| `intermediate-ignored` | `liveness`（`chain_apply`） | `P3C-INTERMEDIATE-LIVENESS`（`chain_apply`） |
| `reservation-guard-bypass` | `safety`（`dependency_reservation_apply`） | `P3C-SAFETY`（`dependency_reservation_apply`） |
| `hold-guard-bypass` | `safety`（`base_red_apply`） | `P3C-SAFETY`（`base_red_apply`） |
| `event-only` | `eventsAreLabelChanges`、`liveness`（`final_apply`） | `P3C-LIVENESS-BOUND`（`final_apply`）。義務に反してイベントだけが出る場合は `P3C-SAFETY`（`base_red_apply`） |
| `dry-run-writes` | `dryRunReadOnly`（`final_dry`） | `P3C-DRYRUN-READONLY`（`final_dry`） |
| `empty-completion-set` | - | `P3C-LIVENESS-BOUND`（`recompute_release`） |
| `throwaway-context` | - | `P3C-LIVENESS-BOUND`（`lagged_apply`） |
| `report-record-dropped` | - | `P3C-PROMOTION-REPORTED`（`lagged_chain_reported_later`） |
| `report-delivered-twice` | - | `P3C-PROMOTION-REPORTED`（`lagged_chain_reported_later`） |
| `prior-merge-repair-exclusion-removed` | - | `P3C-LIVENESS-BOUND`（`prior_merge_after_faults`） |
| `action-mapping-swapped` | - | `P3C-QUINT-OBSERVATION`（`duplicate_completion`） |
| `action-mapping-dropped` | - | `P3C-SAFETY`（`restart_loses_ledger`） |

## 保証の範囲と限界

verified は、上の表の誤動作を、記述した決定的なシナリオで検出できることを意味します。ほかの誤動作がないこと、任意のグラフや無限の外乱列を網羅していること、ランダム探索が全状態に届くことは意味しません。監査で見つかった本番の欠陥は、反例付きの別Issueへ切り出し、strict xfail で固定します。監査を通すために期待値・公平性・上限を弱めることはしません。

### ローカル CI 証跡契約（`ci_evidence` v2 と `fast`/`full` ゲート）

`orchestune/complete/ci_evidence_models.py` / `ci_evidence.py` および `service.py` は、`ci_evidence.json` を `schema_version = 2`（旧 `schema_version = 1` は `CiEvidenceInvalidError` で拒否）として検証し、以下の不変条件を Fail-Closed で強制します：

- **v2 必須フィールド**: `ci_mode`（`"full"` / `"fast"`）、`coverage_enforced`（bool）、`quint_executed`（bool）、`selection_basis`（`base_sha`, `changed_files_digest`, `fallback_to_full`, `selected_test_count`, `contract_suite_count` または `null`）。
- **`full` モード不変条件**: `ci_mode == "full"` のときは `coverage_enforced == true` かつ `quint_executed == true` でなければ無効。
- **`fast` モード不変条件**: `ci_mode == "fast"` のときは `selection_basis`（全 5 キー）が必須。`validate_ci_evidence()` の既定（`allow_fast=False`）は `fast` 証跡を `CiEvidenceMismatchError` で拒否します。
- **GitHub Actions・Integrator の強制契約**: `.github/workflows/ci.yml` は Linux で静的解析・Quint・stateful/e2e（`ci-ubuntu-static`）と `scripts/select_test_shard.py` による 2 シャードのカバレッジ付き pytest（`ci-ubuntu-shard`）を並列実行し、Fail-Closed な `ci (ubuntu-latest)` 集約ジョブで `coverage combine` と 90% 分岐カバレッジゲートを強制します。Windows では 3 シャード並列の pytest を Fail-Closed な `ci (windows-latest)` 集約ジョブ配下で実行します（Quint・mypy・カバレッジ等の OS 非依存ゲートは Linux のみ）。`./scripts/local-ci.sh --mode full` および `./scripts/local-ci.ps1 -Mode full` はローカル・Integrator 用の単一コマンド経路として維持されます。また `orchestune/integrator/ci_execution.py` の `_CI_RESOURCE_ENV` は `ORCHESTUNE_LOCAL_CI_MODE` を意図的に除外しており、Integrator 実行へ `fast` モードが漏洩しません。

| `ci_evidence_source` | ローカル `full` 証跡 | ローカル `fast` 証跡単独 | ローカル `fast` ＋ リモート Required Checks 通過 | オフライン／実効 Required Checks なし（設定・ブランチ保護とも空） |
|---|---|---|---|---|
| `local`（既定） | 受理 | 拒否（Fail-Closed） | 拒否（ローカル `full` 必須） | ローカル `full` のみ受理 |
| `remote` | 参照しない | 参照しない | リモート Required Checks 通過で受理 | 拒否（Fail-Closed） |
| `local-or-remote` | 受理 | 拒否（リモートへフォールバック） | リモート Required Checks 通過で受理 | ローカル `full` のみ受理 |
| `local-fast-and-remote` | 受理（リモート不要） | 拒否（Fail-Closed） | 受理（リモート `full` 必須検証） | ローカル `full` のみ受理（`fast` 単独は拒否） |

### `dispatch --loop` Quint モデルと本番リプレイ（Phase 1 / #1993）

`specs/quint/dispatch_loop.qnt` は `orchestune/dispatch/loop.py`（`run_dispatch_loop` / `_run_cycles` / `_after_cycle`）の有界状態機械をモデル化し、`tests/quint_dispatch_loop_replay.py` および `tests/test_quint_dispatch_loop_replay.py` が `_LoopRuntime` 注入と実 `FileLock` を通じて本番実装へ ITF トレースをリプレイ検証します。

| モデルアクション (`mbt::actionTaken`) | 本番対応箇所 (`orchestune/dispatch/loop.py`) | 検証する観測値 |
| :--- | :--- | :--- |
| `acquire_lock` | `FileLock(.dispatch-loop.lock, timeout=0.0).acquire()` | 競合時の `LOCK_CONTENDED`（終了コード `2`、0 サイクル） |
| `validate_parent` | `_validate_parent_issue` / `_describe_invalid_parent` | `INVALID_PARENT`（`2`）・事前 `AUTH_ERROR`（`1`）の優先順位とロック解放 |
| `run_cycle_step` | `_run_cycles` / `_after_cycle` / `_wait` | 待機秒数（`INTERVAL` vs `usage_limit_cooldowns` 延長）、`integrate_only` 時の延長抑止、`_TIME_BASED_SKIP_REASONS` による誤停止防止、`deadline` 超過クールダウンの無スリープ打ち切り（`LIMIT_REACHED` `4`）、割り込み（`130`） |
| `stutter_stopped` | 終了後（`finally: lock.release()`） | すべての終了経路での `.dispatch-loop.lock` 解放保証 |

- **主要不変条件**: `noHumanStopDuringTimeBasedSkip`, `activeWorktreesKeepInterval`, `cooldownExceedingDeadlineStopsWithoutSleep`, `preflightFailuresRunZeroCycles`, `lockAlwaysReleasedOnStop`, `exitCodeMatchesStopReason`。
- **欠陥注入コントロール**: (1) `active_worktrees > 0` でのクールダウン延長、(2) `_TIME_BASED_SKIP_REASONS` 存在下での `HUMAN_INTERVENTION_REQUIRED` 誤停止、(3) `deadline` 超過クールダウン時の未打ち切りスリープの 3 欠陥を注入し、リプレイ検証が確実に検出することを確認します。
- **再現コマンド**:
  ```bash
  uv run pytest tests/test_quint_dispatch_loop_replay.py -v --no-cov
  ```

### `integrator` 状態機械 Quint モデルと本番リプレイ（#2264 / #2287）

`specs/quint/integrator_attempt.qnt` は `orchestune/integrator/`（`TaskBranchSource.resolve_and_fetch`、`ExecutionFailure` / `timeout_retry`、`AutoMergeChildIntegrationStep` の親ブランチ CAS 拒否）の有界状態機械をモデル化し、`tests/quint_integrator_attempt_replay.py` および `tests/test_quint_integrator_attempt_replay.py` が git サブプロセスを用いないインメモリハーネスへ ITF トレースをリプレイ検証します。

| モデルアクション (`mbt::actionTaken`) | 本番対応箇所 (`orchestune/integrator/`) | 検証する観測値 |
| :--- | :--- | :--- |
| `resolve_branch` | `TaskBranchSource.resolve_and_fetch` | `ABSENT`＋検証済みマージ済み PR（#2253）での非差し戻し正常通過、reopen・非到達・TOCTOU 再出現・曖昧な複数 open PR の fail-closed |
| `run_merge_and_ci` | `ExecutionFailure.confirmed_safe` / `planned_retry` / `evaluate_history` | 確認不能ロールバック・未知副作用の `BudgetVerdict.HOLD`（`queued` へ差し戻さない）、リトライ上限超過時の `BudgetVerdict.EXHAUSTED` |
| `push_parent_cas` | `_is_parent_branch_cas_rejection` / `AutoMergeChildIntegrationStep._handle_parent_branch_staleness` | 1 回目 CAS 拒否での stale マーカー付与、2 サイクル連続 CAS 拒否での `status:blocked-human-review` エスカレーション、成功・非 CAS 失敗時のマーカー除去 |
| `stutter_terminal` | 終端状態 | 終端フェーズの維持 |

- **主要不変条件**: `noMergeOnAmbiguousOrUncertain`, `alreadyMergedAbsentNeverRequeues`, `absentMergedFailClosed`, `unconfirmedRollbackNeverRequeues`, `boundedTerminationOrHumanReview`。
- **欠陥注入コントロール**: `_synthetic_trace` で (1) #2253 退行（`ABSENT`＋検証済みマージ済み PR を解決失敗にする）、(2) 確認不能ロールバックを安全扱いする欠陥を注入し、`ContractViolation` として検出することを確認します。
- **再現コマンド**:
  ```bash
  uv run pytest tests/test_quint_integrator_attempt_replay.py -v --no-cov
  ```

### `dispatch/gc` 状態機械 Quint モデルと本番リプレイ（#2264 / #2288）

`specs/quint/dispatch_gc.qnt` は `orchestune/dispatch/gc/`・`orchestune/dispatch/cycle/cache.py`（#2269 `CycleCache`）・`orchestune/dispatch/locks.py`（#2254 外部ロック同期）の有界状態機械をモデル化し、`tests/quint_dispatch_gc_replay.py` および `tests/test_quint_dispatch_gc_replay.py` がインメモリハーネスへ ITF トレースをリプレイ検証します。

| モデルアクション (`mbt::actionTaken`) | 本番対応箇所 (`orchestune/dispatch/`) | 検証する観測値 |
| :--- | :--- | :--- |
| `prime_outcome_cache` | `_fetch_outcome_for_active` / `CycleCache` | `ABSENT` の現在 epoch キャッシュ化、`UNKNOWN`（Forge 障害）の非キャッシュ保証 |
| `worker_exit_and_cache` | `CycleCache.notify_execution_exited` | 終了時の epoch 更新と古い `ABSENT` キャッシュの自動無効化 |
| `gc_step` | `has_completion_reservation` / `_fetch_outcome_for_active` / `CycleCache.on_record_applied` / `exceeds_limit` | 完了予約・外部実行保留時の active エントリ保護、`done`/`not-needed` 確定とキャッシュ更新、回収上限超過時の `status:blocked-human-review` 終端 |
| `sync_external_locks` | `scan_external_locks` / `_apply_external_lock_sync` | 同一サイクル完了済み Issue（#2254）および着手済み（`status:in-progress`, #2319）タスクへの `status:external-lock` 非付与・ロック通知コメント非投稿・既存ロック解除時の `status:queued` 非再付与 |
| `stutter_terminal` | 終端・保留状態 | フェーズ維持 |

- **主要不変条件**: `noExternalLockOnSameCycleCompleted`, `noExternalLockOnInProgress`, `unknownOutcomeNeverCachedOrEscalated`, `staleAbsentDroppedAfterExit`, `reclaimBudgetBoundedAndHoldsRespected`。
- **欠陥注入コントロール**: `_synthetic_trace` で (1) #2254 退行（`scan_external_locks` の `completed_issue_numbers` 欠落）、(2) #2269 退行（`CycleCache.notify_execution_exited` 欠落）を注入し、`ContractViolation` として検出することを確認します。
- **再現コマンド**:
  ```bash
  uv run pytest tests/test_quint_dispatch_gc_replay.py -v --no-cov
  ```

#### Phase 2（将来拡張）: `gc/usage_limit.py` の 3 段階永続化モデル

`orchestune/dispatch/gc/usage_limit.py` が担うセッションリミット回収の 3 段階永続化（1. 起動ログ末尾の有界読取 → 2. 専用リトライ予約とターゲットクールダウンの永続化 → 3. WIP バックアップ・worktree 撤去・`status:queued` 公開）および、ステップ 3 途中でのクラッシュ後に同一 `run_identity` の `pending` 予約を再開してもリトライ枠を二重消費しない不変条件は Phase 2 として形式モデル化する計画です。

## 再現

```bash
uv run pytest tests/test_verification_contracts.py tests/test_status_machine_stateful.py tests/test_status_reconciliation_stateful.py tests/test_consistency_status_repairs.py tests/test_status_events.py tests/test_status_events_stateful.py tests/test_status_event_retry_resume.py tests/test_dependency_liveness_stateful.py tests/test_status_transition_callsites.py -n0 --hypothesis-profile ci
```

ランダムな失敗の再生は `--hypothesis-seed=<seed>` を使います。対照のシナリオにseedは不要です。

Quintモデルと再生（Node.js が必要です。`scripts/quint-check.sh` が固定したツールを導入します）:

```bash
./scripts/quint-check.sh                       # Windows: .\scripts\quint-check.ps1
uv run pytest tests/test_quint_dependency_replay.py -n0
uv run python -m tests.quint_scenarios regenerate   # モデルを変えたあと
```

1つのシナリオを手元で再実行するには、`tests/fixtures/quint/dependency_liveness_traces.json` のトレースの隣に保存した生成コマンド（`node_modules/.bin/quint run specs/quint/dependency_liveness.qnt --backend=typescript --init=init_<id> …`）を使います。探索のコマンド・seed・境界は `exploration-summary.json` にあります。

### 子の着手から最終 PR までの有界検証（#2445）

`specs/quint/workflow_liveness.qnt` は実行可能な工程に毎巡1回の機会を与える。正常系では外部処理が成功し、HEAD が安定していると仮定する。子ごとに着手、CI と完了処理、証跡引き渡し、統合の4巡、最後に親の PR 作成で1巡を要する。子1件は5巡、A → B は9巡。CI 反映待ちや競合解消は各1巡、再起動時は証跡再読と再巡回で2巡を加える。期限内に所定の終端が観測できない場合は失敗する。全スケジュールに対する無限時間の証明は行わない。

GitHub・Git 操作・外部 CI 応答はテスト用に制御する。claim の台帳と complete が生成したコメントを使い、子のレビューゲート、統合、親の PR 作成判断を検査する。HEAD 不一致、証跡欠落、CI 失敗は停止を期待する。再起動はコメントの永続化と再読で模擬する。実リモートへの push や main へのマージは行わない。

`./scripts/quint-check.sh` 実行後、`uv run pytest -n0 --no-cov tests/test_quint_workflow_liveness_replay.py -k chain` で依存ケースを再現できる。全件は `-k chain` を外す。固定8件と seed `0x2445` の探索（16サンプルから1件再生）を分離し、CI では `ORCHESTUNE_QUINT_REPLAY_DIR/workflow/` に ITF とケース別集計を記録する。
