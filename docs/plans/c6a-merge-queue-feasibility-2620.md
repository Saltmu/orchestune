# C6a 調査結果・方式成立性レポート（Issue #2620）

- 対象 Issue: `#2620`（親 EPIC: `#2542`、SubIssue ID: `C6a`）
- ベースブランチ: `parent/issue-2542`
- 基準リビジョン（調査時点）: `951f7d90`（`main`） / `b640298`（`parent/issue-2542`）
- 調査実施日: 2026-12-23〜2026-12-25
- 保護設定・権限・通常マージ経路の変更: **未実施**（読み取り専用調査および後方互換の能力検査・条件付きマージ基盤のみ追加）

## 1. 総合判定

| 項目 | 判定 |
| --- | --- |
| 第一候補: GitHub マージキュー（`merge_group`） | **`UNSUPPORTED`**（現行の個人所有公開リポジトリ `owner.type: User` では利用不可。組織移管すれば再評価可能） |
| 第二候補: Ruleset `required_status_checks` + `strict_required_status_checks_policy: true` + `bypass_actors: []` + `--match-head-commit` | **`CONDITIONAL`**（組織移管なしで成立見込み。現行リポジトリの ruleset 設定変更・CAP-05 独立実証が未完了） |
| **C6a 総合判定** | **`CONDITIONAL`** |

> **リリース・運用ゲート判断（#2620 受入条件）**
>
> 判定が `SUPPORTED` ではなく **`CONDITIONAL`** のため、**複数 EPIC の通常並行運用は解放しない**。
> C6b 本実装および通常並行運用の有効化に進む前に、下記「6. `SUPPORTED` 昇格に必要な設定変更・実証項目」の承認・実施・再判定を行う。

---

## 2. 現行設定・調査対象コードの実測結果

### 2.1 GitHub リポジトリ設定（`gh api` 読み取り確認）

- `Saltmu/orchestune`: `visibility: public`, `owner.type: User`, `default_branch: main`
- マージ方式: `allow_merge_commit: true`, `allow_squash_merge: true`, `allow_rebase_merge: true`, `allow_auto_merge: false`, `delete_branch_on_merge: false`
- classic branch protection（`repos/Saltmu/orchestune/branches/main/protection`）: **404（未設定）**
- Ruleset `18755948`（`default branch protection`, `active`, `~DEFAULT_BRANCH`）:
  - `deletion` 禁止、`non_fast_forward` 禁止
  - `pull_request` 必須（`required_approving_review_count: 0`, `dismiss_stale_reviews_on_push: false`, `require_code_owner_review: false`, `require_extra_approval_for_unattributed_changes: true`, `allowed_merge_methods: ["merge", "squash", "rebase"]`）
  - `bypass_actors: []`, `current_user_can_bypass: "never"`
  - `merge_queue` ルール: **なし**
  - `required_status_checks` ルール: **なし**
- 参照プローブ（2026-12-22 `Saltmu/orchestune-c6a-probe` ruleset `30191841`、アーカイブ済み）:
  - `bypass_actors: []`, `current_user_can_bypass: "never"`
  - `required_status_checks`（`strict_required_status_checks_policy: true`, `context: "check"`）で、古い `base` の PR マージ拒否（`the head branch is not up to date with the base branch`）→ `update-branch` → check 再実行通過 → マージ成功を実測済み。

### 2.2 調査対象ファイル（Footprint 全 10 件）

| ファイル | 確認内容・現行制約 | 本 PR での対応 |
| --- | --- | --- |
| `orchestune/forge/prs.py` | `merge_pull_request()` は `gh pr merge <number> --merge` を実行しており、従来は `--match-head-commit` を未指定。 | **CAP-04 基盤**: 省略可能な `match_head_commit: str | None = None` 引数を追加（既定 `None` で通常経路は不変）。40 桁 hex SHA 検証後に `--match-head-commit` を付与。 |
| `orchestune/forge/prs_rest.py` | GraphQL 不可時の REST フォールバック。`commit_checks()` は 40 桁 SHA 完全一致でページング欠落検出付き。`merge_commit_sha` は `merged_at` がある場合のみ採用。 | 変更なし（調査確認のみ）。 |
| `orchestune/forge/pr_merge_state.py` | `list_required_status_checks()` は classic branch protection API のみ参照し、Ruleset 構成では `404` → `()` を返す。 | **CAP-11 基盤**: `MergeProtectionCapabilities` と読み取り専用の `inspect_merge_protection_capabilities(branch)` を追加。Rulesets API（`/rules/branches/{branch}`, `/rulesets/{id}`）と classic fallback を fail-closed に検査。既存 `list_required_status_checks()` は後方互換維持。 |
| `orchestune/forge/pr_reviews.py` | `list_commit_checks(sha)` は REST 専用で PR HEAD 移動による混入を防止。レビュー・コメントは全ページ取得し欠落時は例外。 | 変更なし（調査確認のみ）。 |
| `orchestune/integrator/parent_completion.py` | `is_current_parent_branch_merged()` が真なら `_close_merged_parent()` で親 Issue を自動 close。`MERGED_VERIFIED` 照合は C6b 対象。 | 変更なし（調査確認のみ）。 |
| `orchestune/integrator/parent_branch_state.py` | `get_merged_pr_timestamp()` + `reopened_at` + `is_current_branch_tip_merged_into()` で既反映・再オープン判定。検証世代・証跡 digest 照合は C6b 対象。 | 変更なし（調査確認のみ）。 |
| `orchestune/integrator/pr.py` | `_is_reusable_integration_pr()` で `head_ref`・`base_ref`・`is_cross_repository is False` を必須化。legacy PR 移行失敗は `ParentFinalPrMigrationError`。 | 変更なし（調査確認のみ）。 |
| `orchestune/integrator/semantic_claim.py` | `refs/orchestune/semantic-claims/parent-issue-{N}` と `--atomic --force-with-lease` で所有権・ref 更新・能力確認を実装。 | 変更なし（調査確認のみ）。 |
| `orchestune/integrator/attempt.py` | `publish_parent_under_claim()` で親ブランチ・snapshot ref を claim 配下で原子的に公開。`main` 反映境界は PR マージ（別経路）。 | 変更なし（調査確認のみ）。 |
| `.github/workflows/ci.yml` | トリガーは `push`（`main`）と `pull_request`（`main`, `parent/**`）。`merge_group` トリガーなし。集約ジョブ名は `ci (ubuntu-latest)` と `ci (windows-latest)`。 | 変更なし（調査確認のみ）。 |

---

## 3. CAP-01 〜 CAP-12 判定一覧

| ID | 確認事項 | 判定 | 根拠・確認方法 | 現設定 → 必要変更 |
| --- | --- | --- | --- | --- |
| CAP-01 | 対象環境の利用可否 | `CONDITIONAL` | 第一候補 `merge_queue` は `owner.type: User` のため `UNSUPPORTED`。第二候補（ruleset `required_status_checks` + `strict`）はプローブ実証済み。 | Ruleset `18755948` に `required_status_checks` 未設定 → 人間承認・設定追加が必要。 |
| CAP-02 | 実候補取得 | `CONDITIONAL` | 第二候補には `merge_group` 固有 SHA がなく、実候補は `(main tip SHA, PR head SHA)` の組。 | `update-branch` 追随→CI 実行→マージの組を候補世代として扱う。Orchestune 専用必須チェックの設計（C6b）が必要。 |
| CAP-03 | main 更新 | `SUPPORTED`（設定適用前提） | `Saltmu/orchestune-c6a-probe` で古い `base` の PR マージがサーバー側拒否されることを実証済み。 | Ruleset `18755948` に `strict_required_status_checks_policy: true` を追加。 |
| CAP-04 | PR HEAD 更新 | `CONDITIONAL` | `merge_pull_request(..., match_head_commit=...)` 基盤を本 PR で追加済み。C6b での必須呼び出し・契約試験が未完了。 | C6b で最終マージ経路から `match_head_commit` を必須渡しし、PR HEAD 変更時の拒否を実証。 |
| CAP-05 | 証跡世代更新 | **`CONDITIONAL`（未実証）** | Ruleset `strict` は `base`/`HEAD` のみ保証し、同一 `base`・`HEAD` 上での外部証跡世代更新は自動失効しない。 | C6b で §5 C6a の 3 方式のいずれか（推奨: 証跡世代検証を紐づけた必須 status check）を実装・独立実証。 |
| CAP-06 | 必須検証強制 | `CONDITIONAL` | `required_status_checks` による未実行・失敗・pending 拒否はプローブ実証済み。本番リポジトリ未登録。 | Ruleset `18755948` に `ci (ubuntu-latest)`・`ci (windows-latest)`・Orchestune 証跡ゲート check を登録。 |
| CAP-07 | 反映直列化 | `SUPPORTED`（設定適用前提） | GitHub が `main` マージを直列化し、`strict: true` で後続 PR の追随・再検証を強制。先行の `MERGED_VERIFIED` 確定待ちは C6b 側責務。 | Ruleset `strict` + C6b の統合先単位ロック・未確定操作チェック。 |
| CAP-08 | 承認維持 | `SUPPORTED` | 既存 Ruleset `18755948`（PR 必須、unattributed 変更追加承認、`deletion`/`non_fast_forward` 禁止）を維持したまま追加可能。 | 既存ルールを変更せず追加のみ実施。 |
| CAP-09 | 外部操作・迂回防止 | `CONDITIONAL` | `bypass_actors: []` / `current_user_can_bypass: "never"` を実測確認済み。ただし (a) 所有者は ruleset 自体を変更可能、(b) 証跡ゲート check 導入前は手動/旧 client マージが通る。 | Ruleset 変更の運用統制 + CAP-05 と連動する必須 check 導入。 |
| CAP-10 | 応答喪失 | `CONDITIONAL` | `get_pull_request`（`merged_at`, `merge_commit_oid`）・`compare/{oid}...main`・`commit_checks(sha)` で事後復元可能。要求前永続化は C6b 対象。 | C6b で要求前永続化と `MERGE_UNKNOWN` → `MERGED_EVIDENCE_PENDING` → `MERGED_VERIFIED` 照合を実装。 |
| CAP-11 | 能力喪失 | `CONDITIONAL`（基盤追加済み） | 本 PR で `inspect_merge_protection_capabilities()` を追加し、Rulesets の `strict`・必須チェック・`bypass_actors`・`current_user_can_bypass` を fail-closed 取得可能にした。C6b のゲート接続が未完了。 | C6b で実行前・許可前に `inspect_merge_protection_capabilities("main")` を必須照合し、`unknown`/欠落時に停止。 |
| CAP-12 | 検証環境 | `SUPPORTED` | 使い捨て公開リポジトリ `Saltmu/orchestune-c6a-probe` で本番履歴を汚さずに実証済み（アーカイブ済み）。 | CAP-05・CAP-04 の契約試験時も使い捨てリポジトリまたはモック境界試験を使用。 |

---

## 4. 各保証可否の整理

| 保証対象 | 第二候補での可否 | 理由・条件 |
| --- | --- | --- |
| 外部 `main` 更新時の旧検証失効 | **保証可能**（要設定） | Ruleset `strict_required_status_checks_policy: true` によりサーバー側で拒否（プローブ実証済み）。 |
| PR `HEAD` 更新時の旧検証失効 | **保証可能**（要 C6b 接続） | `gh pr merge --match-head-commit <sha>` と必須 status checks の組合せ。 |
| 外部証跡世代更新時の旧許可失効（CAP-05） | **単独では不可**（要 C6b 設計・実証） | Ruleset `strict` は `base`/`HEAD` のみ検査。証跡世代と必須 check の結合（または世代凍結・原子的検査）が必須。 |
| 先行結果・証跡未確定中の後続禁止 | **サーバー単独では不可**（要 C6b 設計） | GitHub は PR マージのみ直列化する。`MERGE_UNKNOWN` / `MERGED_EVIDENCE_PENDING` 中の抑止は Orchestune 側で保証。 |
| 旧クライアント・直列経路の迂回防止 | **条件付き**（要統制 + CAP-05 連動） | `bypass_actors: []` は有効だが、必須証跡ゲート check 導入前・所有者による ruleset 変更は統制外。 |

---

## 5. 操作・状態遷移対応表（採用候補: Ruleset `required_status_checks` + `strict: true` + `--match-head-commit`）

| 論理操作 | 状態 | 対応する API / イベント / 必須チェック | 権限・原子的確定時点 | 取消し・復旧方法 |
| --- | --- | --- | --- | --- |
| PR 準備 | `PR_PREPARED` | `ensure_parent_final_pr`（`parent/issue-{N}` → `main`）。PR 番号・`head_sha`・`main` tip SHA を記録 | Orchestune / GitHub Token | 既存 PR 再利用または close |
| 候補生成要求 | `QUEUE_REQUESTED` | 最新 `main` より遅れている場合、`update-branch`（REST `PUT /pulls/{n}/update-branch`）等で追随要求。要求だけではマージ不可 | GitHub Actions 起動契機 | 新規 commit/追随で上書き |
| 実候補取得 | `CANDIDATE_READY` | 追随後の `(main_tip_sha, pr_head_sha)` を候補世代として固定 | `get_pull_request` / `ls-remote` | `main` 移動時は即 `INVALIDATED` |
| 必須検証 | `VALIDATING` → `VALIDATED` | CI（`ci (ubuntu-latest)`, `ci (windows-latest)`）+ CAP-05 用証跡ゲート check を `list_commit_checks(pr_head_sha)` で照合 | Check Run 発行主体 | 失敗・pending・世代不一致時は `INVALIDATED` / C5b へ |
| 要求記録・世代固定 | `MERGE_AUTHORIZED` 遷移条件 | 検証世代・証跡 digest・操作 ID・期待 `main_tip_sha` / `pr_head_sha` を通知・許可より前に永続化 | Orchestune 永続記録 | 永続化失敗時は許可を出さない（fail-closed） |
| 最終許可 | `MERGE_AUTHORIZED` | CAP-05 ゲート check の `success` 発行および `merge_pull_request(pr, match_head_commit=pr_head_sha)` | GitHub Ruleset（`strict: true`, `bypass_actors: []`） | 許可失効時はゲート check 差し替え + 再要求抑止 |
| 反映待ち | `MERGE_PENDING` | `gh pr merge --match-head-commit <sha>` 応答待機 | サーバー側で `base` 最新性・必須 check・`head_sha` を原子的検査 | 拒否時は `INVALIDATED`（または `HELD`）へ遷移 |
| 失効 | `INVALIDATED` | `main` 前進・`pr_head_sha` 変更・証跡世代変更を検知。旧許可を無効化し連続失効カウンタを増算 | Ruleset 拒否 + Orchestune 照合 | 収束・予算内なら `QUEUE_REQUESTED` から再評価 |
| 結果照合 | `MERGE_UNKNOWN` → `MERGED_EVIDENCE_PENDING` | 応答喪失・中断時に `get_pull_request`（`merged_at`, `merge_commit_oid`）・`compare/{oid}...main`・操作 ID で復元 | 読取専用 API 照合 | 結果不明の間は後続禁止・二重反映禁止 |
| 証跡確定 | `MERGED_VERIFIED` | 実反映 SHA・親/子証跡・期待集合・索引の一致を確認後、親 Issue close および後続解放 | Orchestune 永続確定 | 証跡確定失敗時は再反映せず `MERGED_EVIDENCE_PENDING` から再試行 |

---

## 6. `SUPPORTED` 昇格に必要な設定変更・実証項目（C6b 着手前の前提）

1. **リポジトリ設定変更（人間承認後）**: `Saltmu/orchestune` の ruleset `18755948` に `required_status_checks`（`strict_required_status_checks_policy: true`, `ci (ubuntu-latest)`, `ci (windows-latest)`, および CAP-05/CAP-09 用の必須証跡ゲート check）を追加し、`bypass_actors: []` を維持する。
2. **CAP-11 ゲート接続（C6b）**: 実装済みの `inspect_merge_protection_capabilities("main")` を C6b の能力喪失検出ゲートへ接続し、`source == "unknown"` や必須ルール欠落・`bypass_actors` 追加時に fail-closed 停止する。
3. **CAP-04 必須指定（C6b）**: 実装済みの `merge_pull_request(..., match_head_commit=...)` を最終 PR マージ経路から必須呼び出しし、PR HEAD 変更時の拒否を契約試験で実証する。
4. **CAP-05 独立実証**: 同一 `base`・`HEAD` 上で外部証跡世代のみを更新した際に旧許可でのマージが拒否されることを使い捨てリポジトリ等で実証し、C6a を `SUPPORTED` へ再判定する。
5. **将来の選択肢（任意）**: 組織アカウントへ移管する場合は、第一候補（GitHub マージキュー + `merge_group` トリガー）を再評価できる。

---

## 7. C6a-3 再実証手順・結果記録（Issue #2654）

- **判定報告の完成**: 完了（`docs/plans/c6a-merge-queue-feasibility-2620.md`、`tests/test_c6a_capability_verdict.py`、`tests/e2e/test_c6a_merge_queue.py`）
- **C6b 着手許可**: **未許可**（総合判定が `CONDITIONAL` のため、`#2621` と通常並行運用は引き続き保留）
- **実測日（読取専用確認）**: `2026-12-27T09:21:00Z`
- **基準リビジョン**: `parent/issue-2542@515acfb2`
- **設定変更・本番反映**: 未実施（承認済みの隔離環境が未指定のため、破壊的・変更系の実操作は保留。既存のアーカイブ済み `Saltmu/orchestune-c6a-probe` は無断再開しない）

### 7.1 読取専用スナップショット（対象環境 `Saltmu/orchestune`）

- `GET /repos/Saltmu/orchestune/rules/branches/main`: ruleset `18755948` のみ（`deletion`, `non_fast_forward`, `pull_request`）。`required_status_checks`・`merge_queue` なし。
- `GET /repos/Saltmu/orchestune/rulesets/18755948`: `enforcement: "active"`, `bypass_actors: []`, `current_user_can_bypass: "never"`。
- `GET /repos/Saltmu/orchestune/branches/main/protection`: HTTP `404`（`Branch not protected`）。
- 隔離環境: 承認済みリポジトリ未指定（`ORCHESTUNE_C6A_PROBE_REPO` 未設定）。`Saltmu/orchestune-c6a-probe`（ruleset `30191841`）はアーカイブ済みの参照実績として分離管理し、対象環境の判定へ混在させない。

### 7.2 対象環境 CAP-01〜CAP-12 再判定結果表

| CAP | 環境・設定識別子 | 実行日時 | 権限区分 | base/head/候補 | 証跡世代 | 期待値 | 実測 | 確認先 | 判定 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CAP-01 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 必須ルール構成が有効 | `merge_queue` なし、`required_status_checks` 未設定 | `gh api rules/branches/main` | `CONDITIONAL` |
| CAP-02 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | `(main_tip_sha, pr_head_sha)` 候補固定 | 必須チェック・専用ゲート未登録 | `gh api rulesets/18755948` | `CONDITIONAL` |
| CAP-03 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | `strict: true` で旧 base を拒否 | ruleset に `strict` 未設定（隔離プローブ実績のみ） | `gh api rulesets/18755948` | `CONDITIONAL` |
| CAP-04 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | `--match-head-commit` 不一致を拒否 | CLI 基盤は実装済み。対象環境での実反映拒否実証は未実施 | `orchestune/forge/prs.py` | `CONDITIONAL` |
| CAP-05 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / fixed | G1→G2 | 同一 base・HEAD のまま G2 更新で旧 G1 許可をサーバー側拒否 | 外部証跡世代に結合された必須 check 未導入・実環境未実証 | `tests/e2e/test_c6a_merge_queue.py`（契約試験のみ） | `CONDITIONAL` |
| CAP-06 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 必須 CI・証跡チェック未完を拒否 | `required_status_checks` 未登録 | `gh api rulesets/18755948` | `CONDITIONAL` |
| CAP-07 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 同時要求の直列化・後続旧 base 拒否 | GitHub 側の直列マージ前提。`strict` 未設定のため再検証必須 | `gh api rulesets/18755948` | `CONDITIONAL` |
| CAP-08 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | PR 必須・non-ff・deletion 禁止を維持 | ruleset `18755948` で 3 ルールとも `active` を実測確認 | `gh api rulesets/18755948` | `SUPPORTED` |
| CAP-09 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 旧経路・迂回権限での反映を拒否 | `bypass_actors: []` / `never` は確認済み。必須証跡 check 未導入のため旧経路迂回は未遮断 | `gh api rulesets/18755948` | `CONDITIONAL` |
| CAP-10 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 応答喪失時に PR・main 履歴照合を先に行い再送しない | 照合用 API は存在。C6b 永続化・実環境試験は未実施 | `orchestune/forge/prs_rest.py` | `CONDITIONAL` |
| CAP-11 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 保護喪失・取得失敗時に fail-closed 停止 | `inspect_merge_protection_capabilities()` 基盤あり（#2653 完了）。C6b 接続未完了 | `orchestune/forge/pr_merge_state.py` | `CONDITIONAL` |
| CAP-12 | target: Saltmu/orchestune#ruleset-18755948 | 2026-12-27T09:21:00Z | repo-owner (read-only) | `main` / n/a | n/a | 承認済み隔離環境で再実証可能 | 承認済み隔離環境が未指定（既存 probe はアーカイブ済みで再開せず） | 環境確認ログ（2026-12-27） | `CONDITIONAL` |

### 7.3 隔離環境の参照記録（対象環境の判定には混在させない）

| 環境識別子 | 状態 | 確認済み内容 | 制約 |
| --- | --- | --- | --- |
| `isolated: Saltmu/orchestune-c6a-probe#30191841` | アーカイブ済み（無断再開しない） | 2026-12-22 時点で `strict_required_status_checks_policy: true` により古い `base` のマージ拒否を確認 | 対象環境 `Saltmu/orchestune` の `SUPPORTED` 根拠へ流用禁止。CAP-05 実証は未実施 |
| `isolated: Saltmu/orchestune-c6a-probe-v2#30659167` | 有効（人間承認済み: #2675） | 2026-12-29 時点で CAP-01〜CAP-12 を実サーバー上で検証（下記表） | 対象環境 `Saltmu/orchestune` ruleset `18755948` は未変更のため、対象環境の判定は `CONDITIONAL` を維持。`SUPPORTED` 根拠へ流用禁止 |

#### 7.3.1 `Saltmu/orchestune-c6a-probe-v2`（ruleset `30659167`）実測結果（Issue #2675）

- 対象 PR: [PR #3 (`probe/cap-c`)](https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/3)（旧 base 参照）、[PR #4 (`probe/cap-2675`)](https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4)（CAP-04/05/06/09/10 検証）、[PR #5 (`probe/cap-2675-a`)](https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/5)・[PR #6 (`probe/cap-2675-b`)](https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/6)（CAP-03/07 独立実証）
- **重要な制約（CAP-05）**: `orchestune/evidence-gate` を `success (gen=G1)` → `pending (gen=G2 invalidated G1)` に更新した後は GitHub サーバー側で REST / `gh pr merge --admin` の双方が拒否されることを確認した。ただし **ステータス更新前の窓（`orchestune/evidence-gate` がまだ `success` の間）は GitHub Ruleset 単独では外部証跡世代の変更を検知できない**。したがって、C6b 実装では `G1` 発行前に世代失効時の同期チェック無効化（または同等の同期ゲート）を強制する必要がある。
- **CAP-03 / CAP-07 の独立実証補足**: 同一 `base=3553c443` から PR #5・PR #6 を作成し、**双方とも `mergeable_state=clean` かつ 3 必須チェック全 `success`** を確認したうえで PR #5 のみをマージして `main` を `ff4cf7f2` へ前進させた。PR #6 の HEAD (`5744fc3e`) の 3 必須チェックは依然すべて `success` のままだったが、`main` 前進のみで GitHub Ruleset が `HTTP 405`（`3 of 3 required status checks are expected.`）で拒否することを確認した（CAP-06 の未実行拒否と異なり、`strict_required_status_checks_policy: true` による旧 base 失効の挙動として分離実証済み）。

| CAP | 環境・設定識別子 | 実行日時 | 権限区分 | base/head/候補 | 証跡世代 | 期待値 | 実測 | 確認先 | 判定 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| CAP-01 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:26Z | repo-owner | `main` / n/a | n/a | 必須ルール構成が有効（`merge_queue` は個人所有で不可） | `source='ruleset'`, `strict=True`, `requires_pull_request=True`, `merge_queue_enabled=False`, `bypass_actors_count=0`, `current_user_can_bypass='never'` | https://github.com/Saltmu/orchestune-c6a-probe-v2/rules/30659167 | `SUPPORTED` |
| CAP-02 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:40Z | repo-owner | `base=a2605ec4` / `head=20baef52` | n/a | `(main_tip_sha, pr_head_sha)` の組を固定して PR 作成 | PR #4 で `(a2605ec4a5ee7be55028d52095bffb961c3ce3b8, 20baef52ac43be78f7d51293c314222e890fea9e)` を取得 | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4 | `SUPPORTED` |
| CAP-03 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:54:17Z | repo-owner | `base=3553c443` / `head=5744fc3e` (`main=ff4cf7f2`) | G1 | 全必須チェック `success`・`clean` の PR #6 が `main` 前進のみによりサーバー側で拒否 | 00:54:09Z 時点で `mergeable_state=clean`・3 チェック全 `success`。PR #5 マージ（`ff4cf7f2`）後も PR #6 の 3 チェックは `success` のまま `HTTP 405`: `Repository rule violations found / 3 of 3 required status checks are expected.`（`main=ff4cf7f2` 不変） | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/6 | `SUPPORTED` |
| CAP-04 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:53Z | repo-owner | `base=a2605ec4` / `sha=a2605ec4` (不一致) | G1 | `sha` / `--match-head-commit` 不一致をサーバー側で拒否 | `HTTP 409`: `Head branch was modified. Review and try the merge again.`（`main=a2605ec4` 不変） | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4 | `SUPPORTED` |
| CAP-05 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:55Z | repo-owner | `base=a2605ec4` / `head=20baef52` (固定) | G1→G2 | 同一 base・HEAD で `evidence-gate` 失効後に旧 G1 許可を拒否し、G2 再検証後に反映 | `pending (gen=G2 invalidated G1)` で `HTTP 405`: `Required status check "orchestune/evidence-gate" is pending.`（`main` 不変）。`success (gen=G2)` 更新後の 00:50:18Z にマージ成功（`3553c443`）。ただし更新前の同期失効は Ruleset 単独では不可 | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4 | `CONDITIONAL` |
| CAP-06 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:48Z | repo-owner | `base=a2605ec4` / `head=20baef52` | none | 必須チェック未実行時のマージをサーバー側で拒否 | `HTTP 405`: `Repository rule violations found / 3 of 3 required status checks are expected.`（`main=a2605ec4` 不変） | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4 | `SUPPORTED` |
| CAP-07 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:54:17Z | repo-owner | 先行 PR #5 (`ff4cf7f2`) 反映後の後続 PR #6 (`head=5744fc3e`) | G1 | 先行 PR マージ後、同一 base 上で `clean` かつ全チェック `success` だった後続 PR #6 を拒否 | PR #5 マージ（00:54:11Z → `ff4cf7f2`）直後に PR #6 は 3 チェック `success` を維持したまま `HTTP 405`: `Repository rule violations found / 3 of 3 required status checks are expected.` で拒否（`main=ff4cf7f2` 不変） | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/5 | `SUPPORTED` |
| CAP-08 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:26Z | repo-owner | `main` / n/a | n/a | PR 必須・`non_fast_forward`・`deletion` 禁止を維持 | `requires_pull_request=True`, `non_fast_forward_blocked=True`, `deletion_blocked=True` を実測確認 | https://github.com/Saltmu/orchestune-c6a-probe-v2/rules/30659167 | `SUPPORTED` |
| CAP-09 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:50:01Z | repo-owner | `base=a2605ec4` / `head=20baef52` | G1→G2 (pending) | 旧クライアント / `--admin` 迂回での反映をサーバー側で拒否 | `gh pr merge 4 --admin --match-head-commit 20baef52...` が GraphQL で拒否（`Required status check "orchestune/evidence-gate" is pending.`、`main=a2605ec4` 不変） | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4 | `SUPPORTED` |
| CAP-10 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:50:23Z | repo-owner | `merge=3553c443` / `main=3553c443` | G2 | `GET /pulls/{n}` と `compare/{sha}...main` で反映結果を読取専用照合 | `merged=true`, `merged_at=2026-12-29T00:50:23Z`, `compare` は `status=identical`, `ahead_by=0`, `behind_by=0` | https://github.com/Saltmu/orchestune-c6a-probe-v2/pull/4 | `SUPPORTED` |
| CAP-11 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:26Z | repo-owner | `main` / n/a | n/a | `inspect_merge_protection_capabilities("main")` が `ruleset` かつ `is_unbypassable=True` | `source='ruleset'`, `ruleset_ids=(30659167,)`, `is_unbypassable=True`, `errors=()` | https://github.com/Saltmu/orchestune-c6a-probe-v2/rules/30659167 | `SUPPORTED` |
| CAP-12 | isolated: Saltmu/orchestune-c6a-probe-v2#30659167 | 2026-12-29T00:49:26Z | repo-owner | `main` / n/a | n/a | 人間承認済みの隔離環境で再実証可能 | `Saltmu/orchestune-c6a-probe-v2`（非アーカイブ・公開）で PR #3 / #4 の実測を完了 | https://github.com/Saltmu/orchestune-c6a-probe-v2 | `SUPPORTED` |

### 7.4 再実証手順（承認済み隔離環境および対象環境適用時）

1. 人間承認済みの隔離リポジトリを作成し、pytest の隔離フィクスチャ（`github_access_isolation`）を弱めずに、別途承認されたシェル実行（`gh api`）から実プローブを実行する（既存アーカイブ環境は再開しない）。
2. `required_status_checks`（`strict_required_status_checks_policy: true`、`ci (ubuntu-latest)`、`ci (windows-latest)`、および `orchestune/evidence-gate`）と `bypass_actors: []` を設定し、`inspect_merge_protection_capabilities("main")` が `source == "ruleset"` かつ `is_unbypassable is True` であることを確認する。
3. **正常系 & CAP-05**: 独立した候補 PR で許可 `G1` を取得後、`base`・`HEAD` を固定したまま外部証跡を `G2` へ更新し、非同期チェック更新前を含め旧許可 `G1` でのサーバー側反映が拒否され `main` が不変であることを確認する。`G2` 再検証後の正常反映も確認する。
4. **CAP-03/04/06/07/09/10/11**: `base` 更新、`HEAD` 更新（`--match-head-commit`）、必須チェック pending/未実行、旧経路マージ、保護喪失、同時要求、応答喪失（再送前に PR 状態・`main` 履歴を照合）をそれぞれ実行し、本表の `target` 行を更新する。
5. `uv --cache-dir .orchestune/uv-cache run pytest -q tests/test_c6a_capability_verdict.py tests/test_c6a_merge_capabilities.py` が全件成功し、全 CAP-01〜12 が対象環境で `SUPPORTED` になった場合のみ C6a を `SUPPORTED` へ昇格させる。単体試験・契約試験の成功で実環境実証を代替しない。

### 7.5 `#2621`（C6b）への引継ぎ事項（未許可のまま保持）

- **採用候補方式**: Ruleset `required_status_checks` + `strict_required_status_checks_policy: true` + `bypass_actors: []` + `--match-head-commit` + 証跡世代結合必須チェック（`orchestune/evidence-gate`）。
- **候補同一性**: `(main_tip_sha, pr_head_sha, evidence_generation, evidence_digest)` の 4 点組。
- **失効方法**: `main` 前進（Ruleset `strict`）、`pr_head_sha` 移動（`--match-head-commit`）、外部証跡世代変更（`evidence-gate` 同期照合）。
- **結果照会方法**: `get_pull_request`（`merged_at`, `merge_commit_oid`）と `compare/{oid}...main` による読取専用照合を先に行い、結果不明時は再送しない。
- **未完了の前提**: 対象環境での ruleset 設定変更承認、CAP-05 サーバー側拒否の実証、`inspect_merge_protection_capabilities("main")` の C6b ゲート接続。これらが完了するまで `#2621` は着手保留とする。

### 7.6 CAP-05 競合窓の検証結果と保留・再開条件（Issue #2709）

- **読取専用再確認（対象環境 `Saltmu/orchestune`）**: `2026-12-30` 時点で `gh api repos/Saltmu/orchestune/rules/branches/main` と `rulesets/18755948` を再確認し、`deletion`・`non_fast_forward`・`pull_request` のみ（`bypass_actors: []`、`current_user_can_bypass: "never"`、`required_status_checks`・`merge_queue` ともに未設定）で変化がないことを確認。
- **総合判定の維持**: 保護設定・権限変更および実環境の変更操作は未承認のため、§7.2 の対象環境判定は **`CONDITIONAL`**（CAP-05 未実証）を維持する。隔離環境（`Saltmu/orchestune-c6a-probe-v2`）の結果は対象環境の `SUPPORTED` 根拠へ流用しない。
- **競合窓（TOCTOU）の技術的結論**: 同一 `base`・`HEAD` で外部証跡世代のみが `G1 -> G2` へ切り替わり、`orchestune/evidence-gate` がまだ `success (G1)` を示す間、GitHub Ruleset 単独では旧許可や手動・旧クライアント経由の反映を拒否できない。送信直前の再読込（`pre_send_reread_only`）だけではこの競合窓を閉じられないため、解決扱いとしない。
- **C6b 側の fail-closed 保留措置**: `orchestune/integrator/parent_completion.py` の `GuardedMergeContext.evidence_generation_binding` を追加し、`commit_bound` 以外（`pre_send_reread_only` / `unbound` / 未知値）が指定された場合は、`required_checks_passed=True`・`capabilities_ok=True` であっても反映を実行せず `HELD`（`hold_reason="evidence_generation_not_commit_bound"`）で保留する回帰テストを追加済み。
- **保留理由**: (1) `Saltmu/orchestune#ruleset-18755948` への `required_status_checks` / `strict` / `orchestune/evidence-gate` 設定変更が未承認、(2) 反映確定時点で証跡世代を原子的拘束できるサーバー側機構が対象環境に未導入。
- **再開条件**:
  1. 人間承認のもとで `Saltmu/orchestune` の保護設定（`strict_required_status_checks_policy: true`・必須 CI・`orchestune/evidence-gate`・`bypass_actors: []`）を適用するか、組織移管によりマージキューを再評価すること。
  2. 反映確定時点で `G1 -> G2` 切替（非同期チェック更新遅延中を含む）および手動・旧クライアント迂回をサーバー側で拒否できる機構を導入し、対象環境で CAP-01〜12 を全項目 `SUPPORTED` で再判定・記録すること。
  3. 再判定時の設定識別子・日時・候補 SHA・世代・操作・期待値・実測・証跡 URL を §7.2 に記録し、`tests/test_c6a_capability_verdict.py` で `SUPPORTED` 判定を確認すること。
