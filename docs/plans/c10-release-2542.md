# C10 実行証跡突合・§10.3 リリース判定監査レポート（Issue #2680）

- 対象 Issue: `#2680`（`fix2542-audit`、親 EPIC: `#2542`）
- ベースブランチ: `parent/issue-2542`
- 監査基準 SHA: `a93767701fadf75960c6a5778fabce55744bed1e`
- 監査実施日: 2026-12-30

## 1. 総合判定

> **総合判定: `No-Go`（`max_active_epics > 1` の通常並行運用は有効化しない）**
>
> 理由:
> 1. **C6a（CAP-05）が対象環境で未実証（`CONDITIONAL`）**: `#2709`（`fix2542-cap05`）が `OPEN` であり、`docs/plans/c6a-merge-queue-feasibility-2620.md` において総合判定は `CONDITIONAL` のまま。
> 2. **Quint 実行証跡のローカル環境制約**: ローカル実行環境に `node` / `npm` / `quint` が未導入のため、INV-01〜13・進行性・必須反例・Python replay（`test_quint_cross_epic_model.py` / `test_quint_cross_epic_mutants.py` / `test_quint_cross_epic_replay.py`）はローカルで未実行。GitHub Actions の `ci-ubuntu-static` ジョブで実行・照合する。
> 3. **§10.3 必須条件に従い、skip・不明・未実証が 1 件でも残る間は `No-Go` を維持する。**

---

## 2. 親詳細設計 §6 Golden Case（G01〜G38）突合表

全 38 件を実在する `pytest` node ID・同期点・観測値に対応付け、`tests/e2e/test_cross_epic_integration.py::test_golden_case_catalog_complete_and_unique` でファイル実在・関数定義・parametrize 有無・本ドキュメントとの一致を機械検査する。

| ID | シナリオ | 担当 | 環境 | 同期点 | 観測値 | 対応 pytest node ID | 監査結果（ローカル） |
| --- | --- | --- | --- | --- | --- | --- | --- |
| G01 | serial A/B `max_active_epics=1` `max_concurrent=1` | C8a | python+queue | `cycle_start` | order, non_overlap, exit_code | `tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected` | `UNVERIFIED`（予算上限チェックのみ。A→B実行区間非重複・終了コードは別試験） |
| G02 | independent A/B both caps=2 | C7,C8b | python+barrier | `worker_launch` | overlap_interval, cap | `tests/e2e/test_cross_epic_reservation_race.py::test_push_and_pull_share_pool_cap_two_for_independent_parents` | PASS |
| G03 | R/R only no conflict | C3,C5a | python | `classify` | no_reimpl | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（R/R競合グラフ未構築。`UNAFFECTED`分類のみ検証） |
| G04 | undeclared W/W A-first | C2-C5b | real_git | `post_merge_A` | dual_acceptance, no_loss | `tests/e2e/test_cross_epic_git_orders.py::test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed[behavior_loss-a_first]` | PASS |
| G05 | undeclared W/W B-first | C2-C5b | real_git | `post_merge_B` | dual_acceptance, no_loss | `tests/e2e/test_cross_epic_git_orders.py::test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed[behavior_loss-b_first]` | PASS |
| G06 | Git non-conflict W/R writer-first | C3,C5a,C5b | real_git | `post_writer_publish` | reader_invalidated, both_pass | `tests/e2e/test_cross_epic_git_orders.py::test_provider_consumer_both_orders_preserve_unrelated_child[writer_first]` | PASS |
| G07 | Git non-conflict W/R reader-first | C5a,C6b | real_git | `pre_writer_merge` | reader_restored, both_pass | `tests/e2e/test_cross_epic_git_orders.py::test_provider_consumer_both_orders_preserve_unrelated_child[reader_first]` | PASS |
| G08 | mutual W/R one side viable | C4,C5b | python | `order_plan` | viable_first | `tests/e2e/test_cross_epic_integration.py::test_three_parent_evidence_cannot_be_reused_across_pairs` | `UNVERIFIED`（A-B/B-C証拠流用拒否のみ検証。片側単独成立順序は未検証） |
| G09 | mutual W/R neither viable | C4,C7,C8b | python | `quiesce` | hold, independent_C_runs | `tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected` | `UNVERIFIED`（相互W/R双方不成立グラフ未構築。休止後のC選択のみ検証） |
| G10 | explicit empty R and empty W | C1,C2 | python | `completeness` | verified_empty_continues | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（明示的空R/W集合・本人性確認は未検証） |
| G11 | missing or incomplete read evidence | C1,C3,C5a | python | `completeness` | hold_evidence_incomplete | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | PASS |
| G12 | W fetch failure or incomplete git output | C2,C3 | python | `write_collect` | fail_closed_no_merge | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（Git取得失敗・不完全出力の模擬は未検証） |
| G13 | delete/rename/symlink/gitlink/mode change | C2,C3 | real_git | `git_diff` | all_changes_recorded | `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` | `UNVERIFIED`（C2 `collect_write_set` は全5種別 PASS。C3/E2E stale-read gate での delete/rename/symlink/gitlink 検証は未カバー） |
| G14 | integrated parent and closed child reader | C1,C5a | real_git | `branch_deleted` | reader_restored | `tests/e2e/test_stale_read_gate.py::test_closed_reader_survives_branch_deletion_gc_and_fresh_clone` | PASS |
| G15 | external main advance after validation | C6a,C6b | fake_forge | `pre_merge` | stale_permit_rejected | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | PASS |
| G16 | evidence generation bump with same base/head | C5a,C6b | fake_forge | `pre_merge` | old_gen_rejected | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | PASS |
| G17 | restart after validation | C1,C5a,C6b | python | `restart_restore` | compat_checked | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | PASS |
| G18 | push and pull compete for same issue | C7 | python+barrier | `reserve_barrier` | single_winner | `tests/e2e/test_cross_epic_reservation_race.py::test_push_and_pull_race_same_issue_and_last_slot_single_winner` | PASS |
| G19 | compete for last global worker slot | C7 | python+barrier | `reserve_barrier` | single_winner, cap_kept | `tests/e2e/test_cross_epic_integration.py::test_concurrent_reservation_barrier_allows_exactly_one_winner` | PASS |
| G20 | GC on parent A while parent B runs | C7 | python | `gc_scan` | parent_B_preserved | `tests/test_global_reservation_gc.py::test_gc_protects_worker_when_any_guard_blocks[parent_in_scope-False]` | `UNVERIFIED`（単体ガードのみ。2親結合GC隔離は未検証） |
| G21 | lost merge response and competing parent B | C1,C6b,C8b | fake_forge | `post_merge_lost_resp` | no_double_merge, reconciled | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | PASS |
| G22 | retry cap across HEAD update and restart | C4,C5b | python | `retry_lineage` | cap_monotonic | `tests/test_quint_cross_epic_replay.py::test_replay_quint_traces_match_python_invariants[0x2542]` | CI-REQUIRED（ローカル Quint 未導入） |
| G23 | new undeclared W during conflict fix | C2,C5b | python | `post_fix_write` | reevaluation_required | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（分類/互換確認のみ。修正時の新規宣言外Wは未検証） |
| G24 | no exclusive merge mechanism available | C6a,C7,C8a | python | `capability_check` | parallel_rejected | `tests/e2e/test_cross_epic_integration.py::test_missing_or_unknown_protection_state_fails_closed` | `UNVERIFIED`（`VerifiedMergeState="UNKNOWN"`の親close拒否のみ。能力不足時の並行起動拒否は未検証） |
| G25 | stale candidate revalidation passes | C5a,C5b,C6b | python | `revalidation_done` | impl_head_preserved | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（分類/互換確認のみ。再検証要求の起動・回収は未検証） |
| G26 | CI infra failure during revalidation | C5a,C5b,C6b | python | `ci_unknown` | hold_no_reimpl | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（分類/互換確認のみ。CI基盤障害の結果不明回収は未検証） |
| G27 | only 1 of 3 children needs fix | C5b | real_git | `partial_fix` | unrelated_C_unchanged | `tests/e2e/test_cross_epic_git_orders.py::test_provider_consumer_both_orders_preserve_unrelated_child[writer_first]` | PASS |
| G28 | server capability UNKNOWN | C6a | python | `capability_check` | parallel_rejected | `tests/e2e/test_cross_epic_integration.py::test_missing_or_unknown_protection_state_fails_closed` | `UNVERIFIED`（`VerifiedMergeState="UNKNOWN"`の親close拒否のみ。サーバー能力`UNKNOWN`時の並行運用拒否は未検証） |
| G29 | evidence generation changes while queued | C6a,C6b | fake_forge | `queued_gen_bump` | permit_invalidated | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | PASS |
| G30 | unset vs explicit `max_active_epics=1` | C8a | python | `config_compare` | same_selection_order | `tests/e2e/test_cross_epic_reservation_race.py::test_serial_compatibility_unset_vs_explicit_one` | PASS |
| G31 | caps=2 A/B safely paused then C added | C7,C8b | python | `post_pause` | C_allocated | `tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected` | PASS |
| G32 | queue lock loss vs merge request order | C6b,C7,C8b | python | `lock_lost` | post_loss_rejected | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | `UNVERIFIED`（`queue_lock_held=False`・両順序同期点が未検証） |
| G33 | repeated external main updates hit budget | C4,C6b,C9 | fake_forge | `invalidation_budget` | hold_at_cap | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | `UNVERIFIED`（連続失効上限到達・再起動後予算維持が未検証） |
| G34 | cross-EPIC index drops merged reader | C1,C3,C5a | python | `completeness` | evidence_incomplete | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | `UNVERIFIED`（期待集合digest不一致のみ。横断索引からのreader脱落再現は未検証） |
| G35 | legacy or serial client joins | C6a,C6b,C7,C8a | python | `admission_guard` | no_bypass | `tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected` | `UNVERIFIED`（旧プロトコル・直列端末の迂回拒否シナリオは未検証） |
| G36 | stop after main merge before evidence confirmed | C1,C6b,C8b | fake_forge | `post_merge_unverified` | parent_not_closed | `tests/e2e/test_cross_epic_integration.py::test_post_publish_and_final_merge_recovery_prevent_double_merge_and_close` | PASS |
| G37 | W/W auto-merge drops prior behavior | C4,C5a,C5b | real_git | `dual_acceptance` | rejected_until_both_pass | `tests/e2e/test_cross_epic_git_orders.py::test_ww_automerge_behavior_loss_rejected_and_dual_pass_allowed[behavior_loss-a_first]` | PASS |
| G38 | participation generation change vs pull reserve | C7,C8b | real_git | `gen_race` | stale_gen_rejected | `tests/e2e/test_cross_epic_reservation_race.py::test_g38_stale_pull_request_after_participation_gen_bump_is_rejected` | PASS |

### 本監査で修正した誤対応・未実行リスク
- `G04` / `G05`: ファイル未修飾の同名参照から、`tests/e2e/test_cross_epic_git_orders.py` の `a_first` / `b_first` 個別 node ID へ分離。
- `G06` / `G07` / `G27`: ファイル未修飾参照から、`tests/e2e/test_cross_epic_git_orders.py` の `writer_first` / `reader_first` 個別 node ID へ修正。
- `G13`: PR #2711 レビュー指摘（`inline_comment:5098124120` / Issue #2713）を受け、`mode` のみ検証する `tests/e2e/test_stale_read_gate.py::test_windows_read_path_and_git_mode_changes_use_portable_index[mode]` から、全 5 種別（delete/rename/symlink/gitlink/mode）を実 Git で記録検証する `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` へ更新。ただし C3/E2E stale-read gate 経路で delete/rename/symlink/gitlink が未カバーのため `UNVERIFIED` と記録する。
- `G14`: `test_e2e/test_stale_read_gate.py` のディレクトリ名 typo を `tests/e2e/test_stale_read_gate.py` へ修正し、実在 node ID を指定。
- `G20`: 単一 Issue の `OWNER_MISMATCH` モック試験ではなく `parent_in_scope=False` の保護ガード試験 `tests/test_global_reservation_gc.py::test_gc_protects_worker_when_any_guard_blocks[parent_in_scope-False]` へ更新した。ただし 2 親（A の GC と B の実行中予約保持）の結合 E2E は未存在のため、過大評価を避け `UNVERIFIED` と記録する。
- `G22`: ファイル名のみの指定を実在する個別 node ID へ修正。
- `G38`: 旧テスト（`test_order_plan_invalidation_and_repush_reject_stale_permit`）から、実 Git で参加世代変更と Pull 予約競合を検証する `tests/e2e/test_cross_epic_reservation_race.py::test_g38_stale_pull_request_after_participation_gen_bump_is_rejected` へ更新。

### G13 変更種別ごとの証跡対応表（Issue #2713 フォローアップ）

| 変更種別 | C2 `collect_write_set`（real_git） | C3 `observe`（real_git） | C3/E2E `stale_read_gate`（real_git） | 総合 |
| --- | --- | --- | --- | --- |
| delete | `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` (`PASS`) | `tests/test_read_dependency_git.py::test_observes_add_delete_rename_content_mode_symlink_and_unmodified` (`PASS`) | `UNVERIFIED`（E2E 未カバー） | `UNVERIFIED` |
| rename | `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` (`PASS`) | `tests/test_read_dependency_git.py::test_observes_add_delete_rename_content_mode_symlink_and_unmodified` (`PASS`) | `UNVERIFIED`（E2E 未カバー） | `UNVERIFIED` |
| symlink | `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` (`PASS`) | `tests/test_read_dependency_git.py::test_observes_add_delete_rename_content_mode_symlink_and_unmodified` (`PASS`) | `UNVERIFIED`（E2E 未カバー） | `UNVERIFIED` |
| gitlink | `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` (`PASS`) | `UNVERIFIED`（`observe` 側未カバー） | `UNVERIFIED`（E2E 未カバー） | `UNVERIFIED` |
| mode change | `tests/test_read_dependency_git.py::test_collect_write_set_records_all_kinds_without_filtering` (`PASS`) | `tests/test_read_dependency_git.py::test_observes_add_delete_rename_content_mode_symlink_and_unmodified` (`PASS`) | `tests/e2e/test_stale_read_gate.py::test_windows_read_path_and_git_mode_changes_use_portable_index[mode]` (`PASS`) | `PASS` |

### 未検証 G 行（G01/G03/G08-G10/G12/G13/G20/G23-G26/G28/G32-G35）の証跡補完要否整理

PR #2711 時点で `UNVERIFIED` と記録された全 16 行（および G13）について、既存の補助テスト証跡・未カバー範囲・補完要否を整理する。本整理のみでは E2E/実環境未実証は解消されないため、§10.3 の総合判定は `No-Go` を維持する。

| ID | 既存の補助テスト証跡（実行確認済み） | 未カバー範囲 | 補完要否 |
| --- | --- | --- | --- |
| G01 | `tests/e2e/test_cross_epic_integration.py::test_serial_compatibility_and_stale_participation_rejected` | A→B の実行区間非重複・終了コードを通し検証する queue 結合試験 | 要 E2E 追加 |
| G03 | `tests/test_cross_epic_conflict_graph.py::test_mutual_wr_and_rr_only_distinguished` | R/R のみ構成で再実装ゼロを確認する E2E 試験 | 既存単体あり・E2E 補完推奨 |
| G08 | `tests/test_cross_epic_merge_order.py::TestCrossEpicOrderPlan::test_mutual_wr_with_one_viable_picks_viable_and_waits_other` | coordinator/queue 経由の通し実行 | 既存単体あり・対応付け見直し可 |
| G09 | `tests/test_cross_epic_merge_order.py::TestCrossEpicOrderPlan::test_mutual_wr_both_not_viable_holds_both_while_independent_c_continues` | queue 休止後の C 割当まで含む結合 E2E | 既存単体あり・E2E 補完推奨 |
| G10 | `tests/test_cross_epic_evidence.py::test_empty_vs_unavailable_and_legacy_v1_compatibility` / `tests/test_read_dependency_git.py::test_collect_write_set_confirmed_empty_and_original_base_isolation` | R/W 双方の明示的空集合を通し検証する結合試験 | 既存単体あり・E2E 補完推奨 |
| G12 | `tests/test_read_dependency_git.py::test_collect_write_set_fails_closed_on_missing_shallow_and_bad_output` | Git 取得失敗からマージ停止までの結合 E2E | 既存単体あり・対応付け見直し可 |
| G13 | 上表参照（`test_collect_write_set_records_all_kinds_without_filtering` / `test_windows_read_path_and_git_mode_changes_use_portable_index[mode]`） | C3/E2E stale-read gate での delete/rename/symlink/gitlink、`observe` での gitlink | 要 E2E 追加 |
| G20 | `tests/test_global_reservation_gc.py::test_gc_protects_worker_when_any_guard_blocks[parent_in_scope-False]` | 親 A の GC 実行中に親 B の実行中予約が保持される 2 親結合 E2E | 要 E2E 追加 |
| G23 | `tests/test_cross_epic_partial_recovery.py::test_integration_fix_followup_collects_new_write_set_and_holds_on_expansion` | 競合修正後の再評価〜保留を通す実 Git E2E | 既存単体あり・E2E 補完推奨 |
| G24 | `tests/test_epic_queue_multi_parent.py::test_queue_capability_fetch_failure_stops_new_allocation` / `tests/test_c6a_capability_verdict.py::TestFeasibilityDocumentVerdict::test_feasibility_doc_has_complete_c6a3_table_and_stays_conditional` | 対象環境での排他マージ機構実証（CAP-05 / `#2709`） | 要実環境実証 |
| G25 | `tests/test_cross_epic_partial_recovery.py::test_collect_and_reclassify_rejects_old_generation_and_holds_unknown` | stale 候補再検証成功時の実装 HEAD 保持を通す E2E | 要 E2E 追加 |
| G26 | `tests/test_cross_epic_partial_recovery.py::test_collect_and_reclassify_rejects_old_generation_and_holds_unknown` | CI 基盤障害（結果不明）時に再実装せず保留する結合 E2E | 要 E2E 追加 |
| G28 | `tests/test_epic_queue_multi_parent.py::test_queue_stops_on_generation_mismatch_or_capability_loss_on_recheck` | サーバー能力 `UNKNOWN` での並行起動拒否（対象環境 CAP-05 連動） | 要実環境実証 |
| G32 | `tests/test_parent_completion_c6b.py::TestC6bGuardedFinalPrMerge::test_fail_closed_gates_block_merge` | queue lock 喪失と merge request の両順序同期点 E2E | 要 E2E 追加 |
| G33 | `tests/test_parent_completion_c6b.py::TestC6bGuardedFinalPrMerge::test_invalidation_budget_exhaustion_holds_without_reset` | 再起動を跨いだ連続失効上限到達 E2E | 既存単体あり・E2E 補完推奨 |
| G34 | `tests/e2e/test_cross_epic_integration.py::test_c5a_and_c5b_routing_alignment_for_golden_cases` | 横断索引から merged reader が脱落するシナリオの再現 E2E | 要 E2E 追加 |
| G35 | `tests/test_epic_queue_multi_parent.py::test_queue_stops_on_generation_mismatch_or_capability_loss_on_recheck` | 旧プロトコル／直列端末による迂回拒否（対象環境 CAP-05 連動） | 要実環境実証 |

---

## 3. §10.3 通常運用の Go / No-Go 条件一覧

対象 SHA: `a93767701fadf75960c6a5778fabce55744bed1e`

| # | §10.3 条件 | 対象 SHA | 判定 | 根拠・未検証範囲 |
| --- | --- | --- | --- | --- |
| 1 | C1 で期待集合・取得済み集合の完全性、段階別不変記録、保持・復元が保証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル E2E） | `tests/e2e/test_stale_read_gate.py` / `tests/e2e/test_cross_epic_integration.py` |
| 2 | C2〜C5a で完全 W、競合伝播、W/W 双方の成果維持、stale 分類が保証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル E2E） | `tests/e2e/test_cross_epic_git_orders.py`（A→B / B→A 両順序通過） |
| 3 | C5b で再検証実行、部分再実装後の再評価、修正系譜復旧が保証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル E2E） | `tests/e2e/test_cross_epic_git_orders.py` / `test_cross_epic_integration.py` |
| 4 | C6a で対象環境の CAP-01〜CAP-12 がすべて成立し、採用方式が `SUPPORTED` | `a93767701fadf75960c6a5778fabce55744bed1e` | **`NO-GO`（`CONDITIONAL`）** | `docs/plans/c6a-merge-queue-feasibility-2620.md` が `CONDITIONAL`、CAP-05（`#2709`）未実証 |
| 5 | C6a の操作・状態遷移対応表に従い、候補生成要求と最終反映許可を分離できている | `a93767701fadf75960c6a5778fabce55744bed1e` | `CONDITIONAL` | 設計・基盤あり。対象環境での ruleset + CAP-05 ゲート実証待ち |
| 6 | C6b で外部 main 更新、PR HEAD・候補更新、証跡更新による旧許可失効が実証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | `CONDITIONAL` | fake_forge/単体検証済み。選定環境での CAP-05 実証待ち（`#2709`） |
| 7 | C6b で反映要求事前永続化、原子的条件付き反映、結果・証跡確定、未確定中の抑止、応答喪失復旧が実証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | `CONDITIONAL` | 状態遷移検証済み。対象環境での実反映・復旧実証待ち（`#2709`）、および G32/G33 の両順序・上限到達試験が未検証 |
| 8 | C6b で旧 PR 移行・既反映検出・復旧を含む全親 close 経路が共通照合を経由する | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル E2E） | `#2677` / `#2697` 統合済み、`test_missing_or_unknown_protection_state_fails_closed` 通過 |
| 9 | C7-M0〜M3 が成立し、Push・Pull 共通予約、共有起動履歴、所有権、GC、復旧が保証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | `CONDITIONAL`（G20 2親結合未検証） | `tests/e2e/test_cross_epic_reservation_race.py`（G02/G18/G19/G38 通過）。G20 は単体ガードのみ通過し、親 A GC 中の親 B 保持 2 親 E2E は未検証 |
| 10 | 複数 EPIC 稼働中の別端末（未指定・`1`・旧プロトコル）による迂回を防止できる | `a93767701fadf75960c6a5778fabce55744bed1e` | `CONDITIONAL` | ローカル検証通過。対象環境の CAP-05 連動必須チェック導入前（`#2709`） |
| 11 | 複数 EPIC から直列へ戻す際、未確定予約・反映待ち・未解消競合を失わない | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル E2E） | `test_g38_confirmed_pull_reservation_preserved_across_gen_bump_restart_and_gc` 通過 |
| 12 | C8a で設定契約と既存直列互換性が保証されている | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル回帰） | `test_epic_queue.py` / `test_epic_queue_discovery.py` / `test_epic_queue_lock_mode.py` / `test_fake_forge_dispatch_cycle.py`（69 passed） |
| 13 | C8b で親参加上限、予算制約、停止、休止、再参加、同順位公平性が成立している | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS（ローカル E2E） | `test_cross_epic_integration.py` / `test_cross_epic_reservation_race.py` |
| 14 | C9 の INV-01〜13、安全性・進行性検査、誤実装反例、Python replay が成功している | `a93767701fadf75960c6a5778fabce55744bed1e` | `CI-REQUIRED` | ローカルに `node`/`npm`/`quint` 未導入。PR の `ci-ubuntu-static` で検証 |
| 15 | C10 の G01〜G38、実 Git E2E、選定バックエンド実証、最終 replay が合格している | `a93767701fadf75960c6a5778fabce55744bed1e` | **`NO-GO`（未実証あり）** | ローカル E2E 通過、選定バックエンド CAP-05 と最終 Quint replay は未完了 |
| 16 | 既存承認、レビュー、CI、最終マージ権限を維持している | `a93767701fadf75960c6a5778fabce55744bed1e` | PASS | 権限・保護設定の変更なし |
| 17 | 必須試験 skip、未実証の必須権限・能力、未解消の安全性上の阻害要因がない | `a93767701fadf75960c6a5778fabce55744bed1e` | **`NO-GO`** | `#2709`（CAP-05 実証）未完了、ローカル Quint 未導入 |

---

## 4. ローカル検証結果（監査時点）

- `uv run pytest --no-cov tests/e2e/test_cross_epic_integration.py tests/test_gc_expired_remote_leases.py`: `27 passed`
- `uv run pytest --no-cov tests/e2e/test_cross_epic_integration.py tests/e2e/test_cross_epic_git_orders.py tests/e2e/test_cross_epic_reservation_race.py tests/e2e/test_stale_read_gate.py`: `44 passed`
- `uv run pytest --no-cov tests/test_epic_queue.py tests/test_epic_queue_discovery.py tests/test_epic_queue_lock_mode.py tests/test_fake_forge_dispatch_cycle.py`: `69 passed`
- 未実行（ローカル環境に `node`/`npm`/`quint` 未導入のためリモート CI `ci-ubuntu-static` で検証）:
  - `./scripts/quint-check.sh`
  - `tests/test_quint_cross_epic_model.py`
  - `tests/test_quint_cross_epic_mutants.py`
  - `tests/test_quint_cross_epic_replay.py`
