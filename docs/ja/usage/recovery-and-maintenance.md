# 復旧とランタイムメンテナンス

[English](../../en/usage/recovery-and-maintenance.md) | [日本語](recovery-and-maintenance.md)

`orchestune recover` および `orchestune maintenance`（`compact` / `prune` / `stats`）の詳細リファレンスです。[使用方法とコマンドリファレンス](../usage.md)へ戻る。

---

## 1. ローカルclaimの復旧（`orchestune recover`）

ローカルのclaim再開・footprint変更・completeはowner tokenファイルを読み書きしません。
呼び出し元のclaim markerにある世代、Git common dir、登録worktree、checkout中のbranchを検証します。
旧tokenファイルは残っていても支障ありません。旧state/journalの`owner_token_digest`は
互換用メタデータとして読めるため、一括移行やstate全削除は不要です。Routine API認証は従来どおりです。

markerはworktreeの世代を識別し、OS processの認証は行いません。同じworktreeを再利用する前に
古いagentを停止してください。置換後のmarkerを読み直すprocessは、新agentと区別できません。
サービス呼び出し側は起動時に取得した期待claim IDを保持してください。古いIDによる操作は再割当て後も拒否します。

primary checkoutから診断してください。既定は変更を行わないpreviewです。

```bash
orchestune recover --issue <N>
orchestune recover --issue <N> --reason "worker停止を確認" --apply
# marker欠損時は修復し、未完了のcompleteを再開する:
orchestune recover --issue <N> --to restore-marker --apply
```

診断で対象の claim と世代が自動的に特定されます。適用時も共有state lockとworktree lock内で再検証します。
稼働中worker、不確かな起動・外部起動、世代変更、別repository、未完了のcompletion公開は保留します。
起動状況が不確かな場合はDispatcherで照合してください。公開途中ならmarkerを修復し、
元のcompletion IDでcompleteを再開します。停止確認後のinteractive / dispatch双方を扱えます。
`--state <path>`はDispatcherと同じ台帳を選択するために使用します。

解放は対象active予約だけを除去し、世代と理由を復旧receiptへ保存します。
dirtyな変更・commit・worktree・branch、他claim、回数、intent、completion証拠を保持します。
GitHubのラベルやIssue状態は変更しません。再queue・完了・closeは既存のengine / Outcome経路で行います。
Dispatcherは明示解放された旧世代を復元しません。同じ解放の再実行は冪等です。
`run_state.json`全体を削除する必要はありません。
同じ claim ID での再解放は `already_released` を返し、保存済み receipt から `release_operation`、`release_reason`、`released_at`、`worktree`、`worktree_action` と現在の `worktree_status`（`clean` / `dirty` / `unknown` / `absent`）を診断として表示します。worktree がまだあるか、誰が解放したかはこれで判断できます。Orchestune の GC が worktree を削除するたびに、削除の前に `worktrees/worktree-removals.jsonl` へ 1 行追記します（`removed_at`、`worktree_path`、`branch`、`claim_id`、`reason`、`pid`、`argv0`、`ignored_entries`。`ignored_entries` は、削除と同時に消える git 無視対象のセッションファイル `.orchestune/tmp/` 直下の件数です）。記録は best-effort です。書き込みに失敗しても警告を出して削除は続行され、ログは 1 MiB を超えると新しい半分だけを残します。そのため、worktree が無く該当行もない場合は結論を出せず、Orchestune GC の外で削除されたとは断定できません。

merge済みPRも通常のcompleteコマンドで事後完了できます。Issue、claim作成時刻、head、予定base、
repository、merge commitの到達性、Issue再open時刻を照合します。親branchへのmergeも対象です。
CIとOutcome公開の要件は維持し、必要証拠が不足する場合は保留します。


### 操作者が停止を確認した外部実行の復旧

provider 側で当該実行を停止し、実行 ID・終端状態・成果物を確認して、再開しない状態にします。
primary checkout から台帳に記録された ID でプレビューしてください。

```bash
orchestune recover --issue <N> --confirm-external-stopped \
  --reason "確認した実行URLと停止結果"
# 表示を確認後、同じ引数に --apply を追加して適用します。
```

外部実行の停止確認には空白だけでない `--reason` が必須です。active に記録された
claim ID・external ID・attempt ID は台帳から自動的に解決されます。このコマンドは
停止・取消要求や PID kill を行いません。`--to restore-marker` と併用できず、
worktree・branch・marker・GitHub は保持します。`--state` は既存の共有ワークスペースの
パス解決に従います。

`runtime_state`、`stop_evidence_source`、`provider_observation_reason` で根拠を確認してください。
fresh な `running` は必ず拒否し、`stopped` は provider、`unknown` は操作者の申告を根拠にします。
認証不足・状態取得非対応・provider 対応不明は unknown ですが、不正設定は `provider_config_invalid` で拒否します。
apply はプレビューを再利用せず、lock 下で世代・PID・marker・completion・runtime を再検証します。

completion がなければ停止確認と release receipt の保存・active 除去を原子的に行い、
`external_stop_confirmed_released` を返します。pending／handed_off／当該世代の journal があれば
停止確認だけを保存し、`external_stop_confirmed_active_retained` として全記録を保持します。
未完了なら既存 completion を再開し、handed_off 済みなら GC へ引き継ぎます。
journal だけの場合は `completion_resume_required` を表示します。`completion_state_invalid` は
既存の出版不整合調査へ進み、台帳直接編集・ラベル変更・force 解放で代替しないでください。
枠解放後は通常の再キュー、または完成成果物の complete／PR 統合手順へ進みます。

プレビューは `would_external_stop_confirm_release`／`would_external_stop_confirm_active_retained` です。
再送は初回の理由・日時・snapshot を保持し、`already_external_stop_confirmed_released`、
`already_external_stop_confirmed_active_retained`、または後続 GC 等で active が消えた場合の
`already_external_stop_confirmed_active_absent` を返します。最後の結果は recover による解放の証明ではありません。
新世代や曖昧・破損した証拠は拒否します。成功は終了コード 0、拒否は 43、不正な外部引数の組み合わせは引数エラーです。

GC は unknown の場合だけ、同じ repository と固定実行 identity に限定された操作者 receipt を使えます。
completion の進行では失効せず、所有権・claim 時刻・branch・attempt・起動時刻が変われば使用できません。
TTL は設けず、fresh な running を覆しません。Outcome・マージ・所有権・completion・WIP 保全の条件も維持します。

### handed_off 済み done 予約の解放（#2381）

`complete` が `handed_off` まで進んだ done 予約は通常 GC が最終化しますが、
成果が別 PR 経由で main に入った場合など、GC が merge を検証できないと
予約が残り続け、以降の claim を塞ぎます。Issue が終端（CLOSED または
`status:done`）で worktree が不在の場合に限り、操作者の明示確認で
台帳上の予約だけを解放できます（ラベル遷移は行いません）。

```bash
orchestune recover --issue <N> --confirm-external-stopped --apply
```

worktree が残っている場合や Issue が終端でない場合は従来どおり拒否します。
解放は release receipt として記録されます。

### 人手レビューへの明示的解放（`--to blocked-human-review`）（#1643）

残存 interactive claim による footprint 重複（`ClaimConflictReason.FOOTPRINT_OVERLAP`）でディスパッチがブロックされている場合、Dispatcher の GC フェーズは未監視の interactive claim を診断（`InteractiveClaimInspectionRequired`）しますが、自動解放や状態変更は行いません。操作者は明示的に対象を確認し、人手レビューへ解放できます:

```bash
# プレビュー
orchestune recover --issue <N> --to blocked-human-review
# 適用
orchestune recover --issue <N> --to blocked-human-review --apply
```

これは対象の Issue が `OPEN` であることを確認し、Issue 本文に `claim_id` がある場合は一致を検証し、完了済み（`status:done`）、不要（`status:not-needed`）、他の終端エスカレーション状態の Issue は拒絶します。検証通過後、ラベルを `status:blocked-human-review` へ遷移させ、active worktree エントリを削除して理由 `operator:release-to-review` の recovery receipt を記録します。すでに claim が解放済みの場合でも、`--to blocked-human-review --apply` は GitHub のラベル更新と receipt の突合をエラーなく完了します。

### 放置された `status:in-progress` Issue の安全な解放（`orchestune recover`）（#2025）

ローカルの `run_state.json`・worktree・リモートブランチ・オープン PR のいずれも存在しないにもかかわらず、GitHub 側に `status:in-progress` ラベルだけが孤立して残った Issue を、Fail-Closed 検証つきで安全に解放できます:

```bash
# プレビュー（デフォルトの遷移先は status:queued）
orchestune recover --issue <N> --reason "orphaned in-progress issue after crashed worker"

# 適用（status:queued へ戻す）
orchestune recover --issue <N> --reason "orphaned in-progress issue after crashed worker" --apply

# 人手レビューへ遷移させたい場合（JSON 出力にも対応）
orchestune recover --issue <N> --to blocked-human-review --reason "requires manual check" --json --apply
```

このコマンドは適用前に以下をすべて検証し、1 つでも該当すれば状態を変更せず `held` で停止します:
- 対象 Issue が `OPEN` であり、`status:in-progress` ラベルが付与されていること。
- ローカル `run_state.json` に当該 Issue のアクティブな claim、未完了の completion reservation、または未 handoff の completion journal エントリが存在しないこと（存在する場合は `--to blocked-human-review` を案内）。
- ローカルに当該 Issue のタスクブランチ用 Git worktree が存在しないこと。
- 当該 Issue またはタスクブランチに紐づくオープン PR が存在しないこと（存在する場合は `orchestune agent claim <N> --adopt-pr <PR> --apply` を案内）。
- `origin` に当該 Issue のリモートタスクブランチが存在しないこと。

すべての前提条件を満たした状態で `--apply` を実行すると、`status:in-progress` を `--target-status`（既定 `queued`、または `blocked-human-review`）へ遷移させ、確認済み前提条件を記録した監査コメント（`<!-- orchestune:abandoned-in-progress-recovery -->`）を Issue に投稿します。

---

## 2. ランタイム台帳の圧縮と古い成果物の整理（`orchestune maintenance`）

肥大化する `events.jsonl`・`run_state.json` の安全な圧縮と、古いディスパッチレポート・`.orchestune/tmp/`・完了済み `logs/` の整理を、単一所有者ロック下で実行します。既定は読み取り専用のプレビューで、`--apply` を指定したときのみアーカイブ書き出し・更新・削除を行います。

```bash
# 圧縮プレビュー / 適用
orchestune maintenance compact [--target all|events|run-state] [--keep-days 14] [--keep-lines 500] [--no-archive] [--json] [--apply]

# 古いレポート・tmp・ログ整理のプレビュー / 適用
orchestune maintenance prune [--target all|reports|tmp|logs] [--keep-days 14] [--keep-latest 5] [--json] [--apply]

# ローカルログの定量集計（任意で GitHub 情報も補完）
orchestune maintenance stats [-p PARENT] [--days 14] [--format markdown|json] [--include-github]
```

### `orchestune maintenance compact` オプション

| オプション | 既定値 | 説明 |
| :--- | :--- | :--- |
| `--target` | `all` | 圧縮対象（`all` / `events` / `run-state`）。 |
| `--keep-days` | `14` | 保持する日数（`0` 以上の整数）。`events` では `--keep-lines` との和集合を保持し、`run-state` では完了済み旧世代履歴の基準日数として使う。 |
| `--keep-lines` | `500` | `events.jsonl` の末尾から常に保持する行数（`0` 以上の整数）。 |
| `--no-archive` | 無効 | `--apply` 時の `.orchestune/archives/` への `.gz` アーカイブ書き出しを省略する。 |
| `--json` | 無効 | 結果を JSON 形式で出力する。 |
| `--apply` | 無効 | 実際に圧縮・アーカイブを適用する（未指定時はプレビューのみ）。 |

- `events.jsonl` の圧縮では、対象行に含まれるすべての `promotion_events` の `intent_id` を先頭 1 行の `compaction_checkpoint` レコードへ重複除去・ソート済みで集約し、原子的置換前に `confirmed_promotion_intent_ids` の完全一致を自己検証します（1 行でも破損 JSON や不正形式があれば fail-closed で中止し元ファイルを変更しません）。

### `orchestune maintenance prune` オプション

| オプション | 既定値 | 説明 |
| :--- | :--- | :--- |
| `--target` | `all` | 整理対象（`all` / `reports` / `tmp` / `logs`）。 |
| `--keep-days` | `14` | 削除対象とする経過日数のしきい値（`0` 以上の整数）。 |
| `--keep-latest` | `5` | 親 Issue ごとに必ず残す最新レポート件数（`1` 以上の整数）。 |
| `--json` | 無効 | 結果を JSON 形式で出力する。 |
| `--apply` | 無効 | 対象ファイルを実際に削除する（未指定時はプレビューのみ）。 |

### `orchestune maintenance stats` オプション

| オプション | 既定値 | 説明 |
| :--- | :--- | :--- |
| `-p`, `--parent` | なし | 親 Issue 番号で `events.jsonl`・アーカイブ・dispatch report・GitHub 子 Issue を絞り込む。 |
| `--days` | `14` | 集計対象期間の日数（`0` で全期間）。 |
| `--format` | `markdown` | 出力形式（`markdown` または `json`）。 |
| `--include-github` | 無効 | GitHub から子 Issue の `blocked-human-review` コメント（`blocked_report.py` 分類）および PR 完走メトリクスを補完する。 |

- 既定では `orchestune maintenance stats` は完全にオフラインで動作し、`events.jsonl`・`.orchestune/archives/*.jsonl.gz`・`.orchestune/reports/dispatch/parent-*/**/result.json` を集計します（欠損フィールドや旧フォーマット・`partial` レコードはクラッシュせず安全にスキップ／注記します）。
- 出力セクション: `window`、`blocked_human_review_top5`、`integrator_retry_breakdown`、`cycle_latency`（`elapsed_seconds` / `lock_hold_seconds` / `gh_calls` の p50・p95 と phase 別時間ランキング）、`completion_metrics`（データ不足時は `null`＋注記）。

### `orchestune maintenance sync`

`orchestune maintenance sync` は、新規送信レコード数と Cloud Storage の送信予定パスを表示します。送信には `--apply` を付けます。新規バッチの UUID は実行時に確定し、再試行中のバッチは同じパスを使います。

リポジトリルートの `orchestune.toml` に次の両方を設定します。

```toml
telemetry-bucket-uri = "gs://your-telemetry-bucket"
telemetry-key-path = "../secrets/telemetry-service-account.json"
```

環境変数 `ORCHESTUNE_TELEMETRY_BUCKET_URI` と `ORCHESTUNE_TELEMETRY_KEY_PATH` は、対応する TOML 設定より優先されます。相対鍵パスの基準は主チェックアウトです。対象バケットに `roles/storage.objectCreator` を付与した専用の Google サービスアカウントを使い、JSON 鍵は Git の外に保管してください。実行時はサービスアカウントの JWT に署名し、Cloud Storage JSON API で送信します。プレビューでは鍵の読み込みや通信は発生しません。

`events.jsonl` とその gzip アーカイブ、適用モードの `result.json` が対象です。gzip 内の各 JSONL 行は `schema_version: 1` を持ち、サイクルの計測値、エスカレーション・リトライの分類コード、完了タスク数、統合ステータス・失敗数など、許可した項目だけを含みます。生ログ、理由の自由記述、Issue 本文、認証情報は送信対象外です。破損した入力は警告を出してスキップします。

オブジェクトはレコードの UTC 日付で分割します。

```text
gs://<bucket>/telemetry/repo=<owner>__<repo>/dt=<YYYY-MM-DD>/<YYYYMMDDTHHMMSSZ>-<source>-<uuid>.jsonl.gz
```

リポジトリ名は `origin` リモートから取得します。送信元の既定値は CI では `ci`、それ以外は `local` です。環境変数 `ORCHESTUNE_TELEMETRY_SOURCE` で `vm`、`local`、`ci` を指定できます。

`.orchestune/telemetry-sync/` にバケットとリポジトリごとのチェックポイントを保持します。送信前に対象バッチを保存し、応答を受け取れなかった場合も同じパスへの新規作成条件付きリクエストで再試行します。CI でも、複数のジョブで同じ入力を扱う場合はチェックポイントを引き継いでください。同期は専用ロックを使い、ディスパッチの台帳は読み取り専用で扱います。

終了コード `0` はプレビュー・送信成功・設定不足や新規レコードなしによる no-op です。設定が一部だけの場合は警告を表示します。終了コード `1` は I/O または Google API エラー、`2` は設定・鍵・チェックポイントの不備、または同期ロックの競合です。

### 保護対象（削除・改変禁止）

- **ロック排他**: `.dispatch-loop.lock` または `run_state.lock` が保持されている間は変更せず終了コード `2` で拒否します。
- **`run_state.json` 保護対象**: `active_worktrees`、`pending_lock_release_notices`、`last_reconciled_at`、未完了（`handed_off` 以外、または未完了の後続ポリシーを持つ）`completion_journal` / `completion_reservations`、`InvalidLedgerRecord`、および未来時刻の `usage_limit_cooldowns` は常に保護されます。
- **`prune` 保護対象**: `active_worktrees` が参照する `launch_log_path`・`worktree_path`・`claim_id`・`issue_number` 関連ファイル、未完了 `completion_journal` / `completion_reservations` 関連ファイル、保持中の `.lock` / `.report.lock` および同一ディレクトリ、親 Issue ごとの最新 `--keep-latest` 件のレポート、シンボリックリンク、管理ルート外へ逸脱するパスは常に除外されます。

### 終了コード

| 終了コード | 意味 |
| :--- | :--- |
| `0` | 正常終了（プレビュー表示成功、または `--apply` 適用成功・no-op を含む） |
| `1` | I/O エラー、または破損データ・自己検証不一致による fail-closed 中止 |
| `2` | 引数・設定エラー（負の `--keep-days`、`1` 未満の `--keep-latest` 等）、または排他ロック競合（`.dispatch-loop.lock` / `run_state.lock` 保持中） |

### `RunState` の責務分類と再構築方針

`run_state.json` の全フィールドは次の 3 分類で管理し、常に **GitHub（Issue 状態・ラベル・PR）とローカル実体（worktree・生存 PID）を上位の事実（Source of Truth）** として扱います。

| 分類 | 主なフィールド | 扱いと方針 |
| :--- | :--- | :--- |
| 稼働中揮発リース | `active_worktrees`, `usage_limit_cooldowns` | 進行中リースと未来のクールダウンは常に保護。期限切れクールダウンは圧縮対象。将来的な Git ref リモートリース（#1952）移行時に差し替え可能な境界を維持する。 |
| 実行時キャッシュ | `launch_history`, `completed_worktrees`, `task_reclaim_counts`, `task_reclaim_lookup_cursor`, `last_reconciled_at` | 保持期間超過分・クローズ済み分を安全に圧縮・アーカイブし、`task_reclaim_lookup_cursor` は残件数範囲内へ丸める。 |
| クラッシュ再開・監査履歴 | `pending_lock_release_notices`, `completion_journal`, `completion_reservations`, `completion_replay_receipts`, `recovery_receipts` | 未完了・`InvalidLedgerRecord`・アクティブ参照分は常に保護。完了済み（`handed_off` 済み・保持期間超過または対象 Issue クローズ済み）の旧世代履歴はアーカイブ後に圧縮し、旧世代予約の残留が後続タスクや GC を永続ブロックする事象（#1972 型）を防ぐ。 |

## 3. 停止原因と最新状態からの復旧プラン生成・承認実行（`--plan`）

停止中の Issue に対して、停止原因・根拠・維持される成果・順序付き手順を読み取り専用で確認し、承認した digest と一致する場合だけ安全に適用できます:

```bash
orchestune recover --issue 2442 --plan --json
orchestune recover --issue 2442 --plan --approve-plan <DIGEST> --apply
```

- プレビューは GitHub・台帳・worktree を一切変更せず、`schema_version`・`target`・`cause`・`evidence`・`resume_point`・`preserved_artifacts`・`steps`（`executable` / `waiting` / `manual`）および表示時刻・文面を除外した正規化 `digest` を返します。
- `--plan` は従来の復旧先指定（`--to`、`--confirm-external-stopped`、`--allow-repo-mismatch`、`--reason`）との混用を拒否します。親 Issue 配下に複数の停止候補がある場合は、対象の子 Issue を個別指定するまで適用しません。
- 承認適用時はロック下で再観測し、SHA・世代変更、worker 再起動、API 障害、根拠の矛盾などで `digest` が不一致になった場合は終了コード `43` で無変更のまま再計画を求めます。初版の自動変更は欠損した claim marker の復元（`restore_marker`）に限定され、未コミット差分・他の予約・完了証跡を保持します。復元済み状態での再実行は二重適用せず no-op で収束します。
- handoff 後の `sha_mismatch` や `final_pr_conflict` は `manual` で停止し、`complete` の再送やゲート迂回は提案も実行もしません。停止条件の解消後に `--plan --json` を再実行して最新状態を確認してください。
