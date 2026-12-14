# タスク着手・ワークフローチェック・完了・GC

[English](../../en/usage/claim-and-complete.md) | [日本語](claim-and-complete.md)

`orchestune agent claim`、`orchestune agent complete`、`orchestune agent workflow next`、`orchestune agent workflow check`、`orchestune gc` の詳細リファレンスです。[使用方法とコマンドリファレンス](../usage.md)へ戻る。

---

## 1. タスクの着手とワークツリー準備（`orchestune agent claim`）

起票されたサブタスクに着手する際は、`orchestune agent claim` コマンドを使用します。タスクの前提条件（依存タスクの完了など）の事前検証、ベースブランチの取得、作業用 worktree の作成、進行中台帳の記録、および GitHub Issue のステータスラベル更新を安全に一括実行します。

```bash
# 対象のIssue番号を指定して着手
orchestune agent claim --apply 123
```

着手前の fetch は `FETCH_HEAD` を更新しませんが、refs と取得した objects のために Git 管理領域への書き込みは必要です。失敗した場合は表示された Git エラーを確認してください。権限拒否または読み取り専用エラーの場合は、チェックアウトと共有 Git 管理領域（`git rev-parse --git-dir --git-common-dir`）の権限を確認し、Git 管理領域へ書き込める環境で元の claim コマンドを再実行してください。worktree 作成にも書き込み権限が必要なため、fetch 単独の成功は claim 完了を保証しません。

成功すると、Issue番号、Claim ID、ブランチ名、作成された worktree のパス、ベースブランチ等が表示され、終了コード `0` を返します。出力された worktree パスへ移動（`cd <worktree_path>`）して実装作業を開始します。

### 主要なオプション

| オプション | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `--apply` | 無効 | タスクを予約し、worktree と状態を更新する。 |
| `--next` | 無効 | 着手可能な次の `status:queued` タスクを自動選定して取得する（Pull 型参加ワーカー向け）。 |
| `-p` / `--parent-issue <番号>` | 現在の `parent/issue-<N>` ブランチから推定 | `--next` で対象にする親 EPIC Issue 番号を指定する。`--any-parent` とは併用不可。 |
| `--any-parent` | 無効 | すべての open な EPIC Issue から着手可能な子タスクを横断発見する（`--next` が必須、`-p` と併用不可）。 |
| `--parent-label <LABEL>` | なし | `--any-parent` の探索対象 EPIC をラベルで絞り込む（複数指定可・AND 条件、`--any-parent` が必須）。 |
| `--json` | 無効 | 結果を単一の JSON オブジェクトとして標準出力へ出力する。 |
| `--ttl <seconds>` | `14400` | リモート CAS リースの有効期限（正の整数秒）。エフェメラル VM の定期巡回では短め（例: `3600`）を推奨。 |
| `--resume <claim_id>` | なし | 途中停止した既存の claim を、期待する世代と登録worktreeを照合して再開する。 |
| `--adopt-pr <番号>` | なし | 検証済みの孤立 PR または duplicate-pr 通知の PR を `status:blocked-human-review` から claim する。`--resume`、`--amend-footprint` とは併用不可。 |
| `--amend-footprint` | 無効 | 保持中の claim のファイル予約を拡張する。`--resume` とは併用不可。詳細は後述。 |
| `--add-path <path>` | なし | 保持中の claim のファイル予約に追加するパス（複数指定可。`--amend-footprint` と併用）。 |
| `--state <path>` | `run_state.json` | 実行状態台帳ファイルのパスを指定。 |
| `--timeout <seconds>` | なし | 台帳ロックのタイムアウト秒数。 |

### 孤立 PR の復帰

ワーカーが claim を完了せずに終了すると、GC が `completed_orphaned_pr` と報告することがあります。Issue を再キューせず既存 PR を引き継ぐには、主チェックアウトで次を実行します。

```bash
orchestune agent claim <issue> --adopt-pr <pr>
orchestune agent claim --apply <issue> --adopt-pr <pr>
cd <表示されたworktree>
./scripts/local-ci.sh
orchestune agent complete --apply --issue <issue> --pr <pr> --result done --reviewer <bot> --review-reply <file>
```

最新の信頼できる通知が現在の PR 番号と HEAD に一致すること、同一リポジトリの一意な open PR、正規 head ブランチ、親 base、リモート HEAD の一致を確認します。`orphaned-pr` 通知では旧実行の一意な記録と停止確認を必須とします。`duplicate-pr` 通知に対応する孤立 receipt がない場合は、競合する claim や未完了 completion などの通常の admission gate を通れば引き継げます。孤立 receipt が残っている場合は `orphaned-pr` と同じ厳密な検証と停止確認を行います。receipt がない duplicate-pr では台帳外の旧実行が止まっていることを `--adopt-pr` の前に運用者が確認してください。通知や証跡の欠落・曖昧さ、他の claim、未完了の completion、fork、HEAD の変更があれば拒否します。PR 番号と HEAD は claim に結び付けられ、その後 HEAD が変わると完了できません。通常のローカル CI とレビュー証跡のゲートも必要です。手動マージは Layer-1 ゲートを通らない代替手段です。

新しい不一致通知、信頼できない通知、PR/HEAD と一致しない marker が後から追加された場合は、最新通知が一致しないため拒否されます。

### 失敗時の対応

前提条件の未達（先行タスク未完了など）や競合、環境エラーが発生した場合は、非ゼロの終了コードとともにエラー理由と推奨される次のアクションが標準エラー出力に表示されます。指示に従って競合を解消するか、中断された claim を `--resume` で復旧してください。なお、すでに着手済みで作業ツリー内にいる場合は、再度の claim は不要です。

子タスクの claim で基点ブランチ `parent/issue-<N>` がまだ存在しない場合、親が EPIC Issue であれば claim は worktree 作成前に origin 上の `main` から `parent/issue-<N>` を自動作成します。親が EPIC でない場合やブランチ作成に失敗した場合は、台帳への予約やラベル変更を残さずに `base_resolution_failed` で終了します。また、新規 claim で `git worktree add` が例外で失敗しディスク上に worktree ディレクトリが残らなかった場合は、初期予約が自動的に取り消されるため、`--resume` を介さずにそのまま claim を再試行できます。

すでに保持している Issue に対して `orchestune agent claim <N>` を再実行すると `existing_claim_unrecovered` で失敗し、次のアクションとして worktree のパス、`--resume` コマンド、`--amend-footprint` コマンドが表示されます。

GitHub GraphQL が使えない環境（例: Claude Code のクラウドセッションは HTTP 403 を返す。古い `gh` は `parent` / `blockedBy` フィールドを受け付けない）では、claim は REST API（`gh api`）で Issue を読み書きします。対象は Issue の本文・状態・ラベル・ネイティブの親と blocked-by 依存、リポジトリ名です。依存は、REST API が件数を返し、取得した一覧がその件数と一致した場合にだけ受け入れます。確認できない場合は「依存なし」とはみなさず、`forge_unavailable`（終了コード `35`）で止まります。それ以外の想定外のエラーは従来どおり詳細を出さずに `generic_error` と表示し、例外のクラス名だけを `error_type=` として出します。`orchestune agent complete` も、PR の証跡（head・base・状態・マージコミット・変更ファイル・CI のチェック）を REST で取得します。REST API は「その PR が閉じる Issue」とレビュー判定を返さないため、レビュー判定は記録されません。マージ済みの PR で完了する場合は、対象の Issue のタイムラインで、そのマージが Issue を閉じたことを確かめます。条件は、PR 本文の closing keyword（`Closes #N` など、同じリポジトリの `#N` の形）がその Issue を指し、GitHub がその PR と Issue を結び付けていて（`cross-referenced`）、マージした人がマージ直後にその Issue を閉じ、その後に再オープンされていないことです。確かめられない場合（サイドバーでの手動リンク、既定以外のブランチ宛ての PR、マージから時間がたってから手で閉じたなど）は拒否されるので、GitHub GraphQL が使える環境で完了してください。なお、REST の `closed` イベントは誰が閉じたか（PR かどうか）を返さないため、マージした人がマージ直後に手で閉じた場合は、自動クローズと区別できません。

### footprint 重複の警告

interactive の claim では、他の **interactive** な予約と `footprint` が重なるだけなら claim は成功します。その場合、相手の Issue 番号・ブランチ・worktree・重なったファイルが `Warning:` として標準エラー出力に表示されます（プレビューでも表示されます）。警告が出たら、相手のタスクとマージの順序を決め、後からマージする側がリベース時にコンフリクトを解消してください。

次の場合は、interactive の claim でも従来どおり `claim_conflict` で拒否されます。

- 重なる相手が dispatch（Dispatcher が起動した自律エージェント）の予約である場合
- どちらかがリポジトリ予約である場合（`repository_reservation`）
- 重なる相手が `forced_serial` の場合
- 同じ `shared_contract` への書き込み同士の場合（`shared_contract`）

dispatch の claim は、footprint が重なれば相手の種類に関わらず拒否されます。

### 予約の拡張（`--amend-footprint`）

保持中のファイル予約の外にあるファイルの変更が必要になった場合は、次を実行します。

```bash
orchestune agent claim <N> --amend-footprint  # プレビュー
orchestune agent claim --apply <N> --amend-footprint
# パスを明示して追加する場合
orchestune agent claim --apply <N> --amend-footprint --add-path path/to/file.py
```

新しい footprint は、保持中の footprint・Issue 本文の footprint・`--add-path` で指定されたパス・claim の基点以降に worktree で変更済みのすべてのファイル（コミット済み・未コミット・未追跡）の和集合です。縮小はしません。

interactive タスクおよびローカル実行の dispatch タスクで利用できます。dispatch タスクでは Issue 本文を手で編集する必要はなく、`--add-path` を指定して実行することで、amend が Issue 本文の footprint を自動的に更新します（既存の他のフィールドは保持されます）。また、dispatch タスクにおける `--timeout` 未指定時の台帳ロック待機タイムアウトは既定で 600 秒です（interactive タスクの既定値は 0 秒）。

他のすべての active 予約との衝突を再判定し、衝突した場合は何も変更せずに相手の Issue を表示します。interactive な予約との footprint 重複は、新規 claim と同じく警告として表示し、拡張は行います。また、未 claim の `status:queued` タスクと追加パスが重複する場合は標準エラー出力に警告を表示します。成功すると Issue 本文の footprint を更新し、記録マーカー付きコメント（`<!-- orchestune:footprint-amend claim_id=<id> -->`）を投稿して台帳を更新します（同じ claim ID で追加パスが変わらない再実行では重複コメントは投稿されません）。worktree・ブランチ・claim ID・ラベルは変わりません。対象は、claim を作成したワークスペース（対応する claim marker がある場所）で完了済みのローカルなファイル予約のみです。リポジトリ予約への切り替えはサポートしません。

### レビュートリガーの再開と置換

同じラウンド・reviewer・HEAD の待機は、`scripts/wait_for_review.py --pr <PR> --bot-name <bot> --round <n> --no-post` で再開します。`--no-post` は常に読み取り専用です。投稿モードでも既存トリガーを再利用し、mention が欠落していても再投稿しません。Round 2 以降の再開では投稿済み本文の判断表を検証します。新ラウンドや置換では `--body-file` で判断表を渡してください。

HEAD 変更後に現在のラウンドを置換するには、投稿モードでその `--round <n>` を指定します。reviewer の変更には人間の明示指示と `--switch-reviewer` も必要です。新コメントの `<!-- orchestune:review-replaces trigger=<旧id> -->` から、同じ投稿者による一意な置換チェーンを検証します。新コメントを再取得して確認した後、旧コメントの trigger marker だけを `superseded-trigger` に変更し、判断表・round・HEAD を保持します。置換しても5ラウンド上限はリセットされません。チェーン内の過去と同じ reviewer・HEAD に戻る再投稿は、実行を区別できないため拒否します。

POST の成否が不明なら再取得し、未確認のまま再送しないでください。投稿確認後の旧 marker 編集に失敗した場合は、確認済みトリガーの待機を再開するか、`--round <n> --repair-trigger-markers` で旧 marker の編集だけを再試行します。このオプションは `--no-post` と併用できず、HEAD・reviewer の置換もしません。投稿状態の永続記録は `.orchestune/ci/review-replacements/` に保存します。

MCP の `--validate-request` は、`request_operation: replace`、置換元の id・reviewer・HEAD・投稿者、置換先の HEAD・reviewer・round、および結合済みの `trigger_body` を返します。置換 snapshot は置換元・置換先の `user.login` を保持してください。置換元の投稿者が欠けていれば投稿前に Exit 30 を返します。外部クライアントが同じ投稿・再取得・旧 marker 編集手順を実行し、offline 評価自体は POST/PATCH しません。無関係な重複、分岐、参照先欠落、別投稿者からの置換は停止します。置換後の結果は時刻だけでは現実行の証跡にせず、要求したコミットとの明示的な一致を必要とします。旧 HEAD の結果は履歴に残します。

### レビュー待機の timeout と stall

オンライン待機は必ず有限時間で終わります。Exit 20 は `--timeout`（既定1800秒）以内に結果が得られなかったこと、Exit 21 は現在のラウンド（同じ round・要求 HEAD）の進行中 tracker が `--stall-grace`（既定600秒）のあいだ同じ署名のままだったことを示します。tracker に変化があれば stall の猶予は計り直しますが、全体の timeout は計り直しません。前のラウンドや別 HEAD の tracker は stall とみなさないため、応答のないトリガーは Exit 20 のままです。どちらの期限も単調時計で測るため、壁時計の補正で短くも長くもなりません。sleep は残り時間を超えません。期限を超えうるのは実行中の1回の poll（`gh` 呼び出しはそれぞれ30秒まで）と、最後の HEAD 再取得（30秒まで）だけです。Exit 30（Completed だがレビュー本文なし）と Exit 11（単一 snapshot の評価）の意味は変わりません。

`--output-file` を指定すると、Exit 20/21 でもこの実行の診断でファイルを置き換えます。内容は `acquisition_status: unavailable`、`reason_code`（`review_timeout` / `review_stalled`）、`exit_code`、repository・PR・reviewer・round・trigger の ID と時刻・要求 HEAD、再取得した `current_head_sha`（取得失敗時は null。要求 HEAD で代用しません）、および `wait_diagnostics`（経過時間、timeout と猶予の設定、現在ラウンドで最後に見た tracker の ID・status・更新時刻・本文 SHA-256、トリガー以降に観測した bot 項目の出所情報）です。`reviewed_head_sha` と `review_target_sha` は null なので、`orchestune agent complete` のレビュー証跡にはなりません。各 section を `complete` とするのは最後の poll で取得できた場合だけです。ファイルを書き込めない場合は Exit 2 で終了し、以前の成功結果を残さないよう旧ファイルを削除します。

復旧も同じ単一の待機経路で行います。

1. 終了コード、診断 JSON、対象のトリガーと HEAD を確認します。
2. Exit 20: 同じ reviewer で `--no-post --round <n>` を1回だけ実行して待機を再開します。Round 2 以降の同ラウンド再開では `--body-file` の指定は任意です（投稿済み判断表を検証するため。渡す場合は投稿済み表と一致させます）。再開では投稿も新ラウンドの採番もしません。
3. Exit 21: tracker の最後の進行と、見える場合は関連する workflow run / job を確認します。Codex の内部 job は見えないため「不明」と記録し、GitHub Actions の実行がある前提にしません。その後は手順2と同じく再開します。
4. Exit 30: `--no-post` で再取得します。tracker の表はレビュー結果ではありません。
5. reviewer の切り替えは、人間が明示的に選んだ場合だけ `--switch-reviewer` で行います（検証付きの置換、または次のラウンド）。自動復旧の既定にはしません。Claude が起動しない場合は、再投稿せずに workflow の actor・`allowed_bots`・trigger marker・job の conclusion を確認します。
6. 有限回の再開でも完了しなければ、`orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout`（または `review-stalled`）で停止します。timeout をレビューの pass や skip に読み替えません。

待機プロセスは `wait_for_review.py` の1本のみとし、バックグラウンド実行をポーリングループで監視する二重構造や、コマンドライン文字列に自己一致してハング・異常終了を引き起こす `pgrep -f` / `pkill -f` は厳禁です。ツール呼び出しが yield した場合は新しいプロセスを起動せず、同一 session/task ID への再接続や完了通知を利用してください。ツールの実行上限を設定できる場合は、polling や最終 HEAD 取得の余裕を `--timeout` に加算して強制終了を防ぎます。`--no-post --round <n>` による再開は必ず元の待機プロセスの終了を確認後に行い、終了確認不能時の多重起動や内部投稿制御を根拠にした並行待機は行わないでください。

### Pull 型参加ワーカー（`orchestune agent claim --next` と `orchestune-worker`）

別マシン・別 clone・対話セッション・定期実行される Web AI（エフェメラル VM）から実行ワーカーとして参加する場合は、`orchestune agent claim --next` で次の着手可能タスクを取得できます。制御・統合側は単一所有者を維持したまま、タスク実行だけを複数マシンへ分散できます（Push / Pull ハイブリッド運用）。

```bash
# 単一 EPIC を指定してプレビュー（候補・スキップ理由のみ確認し、状態やリースは変更しない）
orchestune agent claim --next -p <parent_issue_number> --json

# 単一 EPIC から次の着手可能タスクを取得し、リモート CAS リースと worktree を確保
orchestune agent claim --next -p <parent_issue_number> --apply --json

# 全 open EPIC を横断する軽量 dry-run プリチェック（空振り時は Exit 23 で即終了）
orchestune agent claim --next --any-parent --json

# ラベルで EPIC を絞り込み、短め TTL（3600 秒）で自動巡回取得
orchestune agent claim --next --any-parent --parent-label <label> --apply --ttl 3600 --json
```

#### EPIC ボード自動発見（`--any-parent` / `--parent-label`）と空振りプリチェック

- **`--any-parent`（`--next` 必須、`-p` 併用不可）**: リポジトリ内の open な `orchestune:epic` Issue を自動収集し、横断的に次の着手可能タスクを選定します。保留系ラベル（`status:blocked-human-review`、`status:external-lock`、`status:manual-merge-required`、`status:blocked`）が付いた EPIC や、未解決・取得不能な `blocked_by` 依存を持つ EPIC は **Fail-Closed で除外**されます。
- **`--parent-label <LABEL>`（複数指定可、`--any-parent` 必須）**: 指定したすべてのラベルを持つ EPIC だけを対象に絞り込みます（AND 条件）。
- **決定論的な横断ランキング**: 着手済みの親を優先 → 親 EPIC の優先度（`high` > `medium` > `low`）→ 親 Issue 番号 → 子タスクの優先度 → `risk: true` 優先 → `created_at` → 子 Issue 番号の順で 1 件を選定します。
- **着手済みの判定**　対象のうち `origin` に `parent/issue-<N>` がある EPIC を未着手より先に選びます。`origin` 未登録時はローカルブランチを参照します。取得に失敗すると選出を中止します。着手済みなら `selection_reason` に `in_progress=true` が付きます。
- **空振り時の軽量プリチェック**: 定期起動の先頭で `--apply` を付けずに `orchestune agent claim --next --any-parent --json` を実行し、終了コード `23`（`NO_ELIGIBLE_TASK`）が返った場合は worktree 作成や追加の調査を行わず即座に終了します。
- **短め TTL と失効リース回収**: エフェメラル VM の定期セッションでは `--ttl 3600`（CLI 既定は `14400` 秒）を推奨します。セッション切断やタイムアウトでリースが失効した場合、制御側（`orchestune-dispatch --apply --integrate-only`）の GC が Fail-Closed で回収し、未マージの open PR がなければ `status:queued` へ自動復帰、open PR が残っていれば `--adopt-pr` 案内付きで `status:blocked-human-review` へ遷移します。

主な終了コードは次のとおりです。

- `0`: 選出成功。`issue_number` / `parent_issue_number` / `claim_id` / `branch` / `worktree_path` / `base_ref` が出力されます。該当 `worktree_path` へ移動して実装・CI・PR・レビューを進め、完了時は `orchestune agent complete --apply` で Outcome Record 投稿とリモートリース解放を行います。
- `23` (`NO_ELIGIBLE_TASK`): 依存関係・3 層分散 Footprint 競合・既存リモートリース・対象 EPIC 不在等により着手可能なタスクがない場合の正常終了です（`skips` にスキップ理由が含まれます）。
- `24` (`REMOTE_LEASE_CONFLICT`): 同一タスクのリモートリース取得で他者と競合した場合の安全停止です（手動でのラベル操作やリース削除は行いません）。

参加マシン向けの薄いラッパースキルとして `skills/orchestune-worker/SKILL.md` が提供されており、制御側の親マシンが `orchestune-dispatch --apply --integrate-only -p <parent_issue_number>`（必要に応じて `--loop` を併用）で統合と GC に専念する構成と組み合わせて運用できます。Web AI 定期タスクの 3 ステップ導入手順は [Operator Guide](../operator-guide.md) を参照してください。

---

## 2. ローカルCI証跡の保存と完了処理 (`orchestune agent complete`)

`orchestune agent complete` の成功は、固定したOutcome Recordの投稿、結果に対応するIssueラベル（`status:done` / `status:blocked` / `status:not-needed`）の確認、および共有台帳へのhandoffとreplay receiptの永続保存が成立したことを意味します。PRマージ、対応不要の独立レビュー承認、worktree回収の完了までは意味しません。`done` は公開前にローカルCI、PR/head、子レビュー証跡（[ディスパッチ・統合・監視 §2.5](dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)）、トークン上限の証跡を検証し、GCはその証跡を消費します。予約なしの旧完了経路ではGC側のトークン上限判定を維持します。

claim済みworktreeから `orchestune agent complete --apply --issue <N> --pr <PR> --result done` を実行します。`blocked` は `--reason` が必要です。`not-needed` は未claimのIssueにもworktreeを作らず予約できます。コマンドは外部操作前にcompletion IDを表示します。途中から再開するには、対応する claim marker を保持したまま、同一引数に `--completion-id <ID>` を付けて再実行してください。引数・所有者・generationが変わると固定済み要求を上書きできません。handoff後の再実行は、後続ポリシーがIssueをqueuedにした後やactive回収後でも保存結果を返し、古いラベルへ戻しません。

### CI証跡の保存場所とGit管理
- **既定保存先**: 各worktree内の `.orchestune/ci/ci_evidence.json`
- **Git ignore**: `.orchestune/ci/` は `.gitignore` に登録されており、証跡ファイルや一時ファイル（`.tmp.*`）の生成によってGitのclean判定が汚されることはありません。
- **環境変数による上書き**: `ORCHESTUNE_CI_EVIDENCE_PATH` を指定することで、任意のファイルパスへ保存先を変更できます。
- **権限分離とサンドボックス対応**: Git metadata directory（`.git` や `.git/worktrees/<name>`）が読み取り専用のサンドボックス環境やlinked worktreeであっても、worktree内が書き込み可能であれば証跡の無効化・保存・検証が正常に動作します。
- **移行時の注意**: 旧バージョンで `.git` 配下に保存されていた古い証跡は新しい既定経路では再利用されません。移行後はローカルCI（`./scripts/local-ci.sh` または `.\scripts\local-ci.ps1`）を再実行して新たな証跡を生成してください。

### ローカル CI モード（fast / full）と 2 CPU VM 推奨プロファイル

`scripts/local-ci.sh`（Linux/macOS）および `scripts/local-ci.ps1`（Windows）は `--mode full|fast`（PowerShell: `-Mode full|fast`、環境変数 `ORCHESTUNE_LOCAL_CI_MODE`）に対応しています。CLI 指定が環境変数より優先され、どちらも未指定の場合は既定で `full` モードになります（`full`/`fast` 以外の値は終了コード `2` で Fail-Closed 停止します）。

- **`full` モード（既定）**: 全テスト（ユニット・統合テストのブランチカバレッジ 90% ゲート＋重量 Quint / Hypothesis stateful / `tests/e2e` の `--no-cov` フェーズ）、Quint ツールチェーン検証、`detect_bloat.py`、`gitleaks` を実行し、`ci_evidence.json`（v2）に `ci_mode: "full"`, `coverage_enforced: true`, `quint_executed: true` を記録します。オフライン環境やリモート CI 無効時は `full` が必須です。
- **`fast` モード**: `scripts/select_impacted_tests.py` による決定論的な変更影響テスト選定＋契約コアテストのみを `--no-cov` で実行し、`ci_mode: "fast"`, `coverage_enforced: false`, `selection_basis` を記録します。以下のいずれかに該当する場合は自動的に `full` モードへ昇格します：
  - `pyproject.toml`, `uv.lock`, `tests/conftest.py`（および `pytest_plugins` 登録モジュール）, `tests/suite_collection_support.py`, `scripts/local-ci.sh`, `scripts/local-ci.ps1`, `.github/workflows/ci.yml`, `scripts/select_impacted_tests.py`, 未マップの `tests/fixtures/` 配下ファイルが変更された場合、または `git diff` が失敗した場合。
  - Quint 検証は `scripts/select_impacted_tests.py` のドメイン別マッピングに従って条件付き実行されます。`scripts/quint-check.*`・`package.json`・`package-lock.json` の変更時は登録済みの全 Quint テストを実行し、個別ドメイン（例: `orchestune/dag/`・`orchestune/dependencies/`・`orchestune/ledger/` や `orchestune/dispatch/loop.py`、`specs/quint/*.qnt`、`tests/test_quint*.py`、`tests/*stateful*.py`）の変更時は該当ドメインの Quint テストのみを選定します。
- **2 CPU VM（Antigravity VM 等）向け推奨プロファイル**:
  - `ORCHESTUNE_TEST_WORKERS=2`: 2 CPU 環境での xdist ワーカー数を固定し、過負荷による遅延を防ぎます。
  - `ORCHESTUNE_SHARED_MYPY_CACHE=1`: worktree 間で `<git-common-dir>/mypy_cache` を共有します（既定で有効。無効化する場合は `ORCHESTUNE_SHARED_MYPY_CACHE=0`）。
  - `ORCHESTUNE_LOCAL_CI_TIMING=1`: 各フェーズの所要秒数を stderr へ `[local-ci-timing]` 形式で記録します。
  - `TMPDIR` 未指定時（Linux）は実行可能な `/dev/shm` を自動プローブして pytest 一時ディレクトリとして活用し、終了時に自動削除します。

---

## 3. 次のワークフロー操作（`orchestune agent workflow next`）

`next` にタスク固有のsession directoryを指定すると、最も早く未完了の段階と、
その確認項目・安全な操作候補・参照先・成果物を表示します。`check` と同じ証拠を
読み、claim、fetch、CI、レビュー依頼、コメント投稿、ラベル変更、workflow stateの
保存は行いません。JSONのstatusが終了コードを決めます。表示されたコマンドも実行しません。

```bash
orchestune agent workflow next --issue 1497 --session-dir .orchestune/tmp/task-example --json
orchestune agent workflow next --issue 1497 --session-dir .orchestune/tmp/task-example --pr 42 --json
```
MCP snapshotを明示する場合は `--snapshot PATH` を渡します。plan contextが未作成の間も
Issueとclaimを検証できるよう、この場合はstateにbackendが無くても指定できます。

操作を導出できれば `ready`、人間の判断が必要なら `waiting_human`、安全な判断を妨げる
証拠の不足・不正があれば `unmet` を返します。`terminal_blocked` は確定済みのblocked Outcomeを
確認した場合だけです。handoff済みは `ready` と `handed_off` を返し、操作候補はありません。
`prepare` でsessionディレクトリ、plan、plan marker、参照先stateのいずれかが未作成なら、
`next` は `ready` として `prepare` 操作および `context_recorded.missing` に作成案内を返します。
`check` は同じ案内を返しながら `unmet` のままです。どちらのコマンドもファイルを作成せず、
不正なcontextは引き続き `unmet` です。
`next` の通常表示には、対象・段階・理由・次の担当・自動進行の条件・次の操作・根拠が同じ案内として出ます。操作候補は既存の actions だけを使い、未解決の値はコマンドにしません。`check` の表示と、どちらの JSON もこの案内を足しません。

段階とJSON schemaの詳細は[workflow証拠契約](../../plans/local-ci-workflow-enforcement.md)を参照してください。
`complete`段階では、全体statusが`ready`でも`terminal_receipt` checkは`unmet`になります。
これは候補として表示された`complete`操作が作成するOutcome receiptを表します。

---

## 4. ワークフローの読み取り専用チェック（`orchestune agent workflow check`）

明示したタスクセッションの証拠を読み、4つのゲートを助言として判定します。
claim、Git fetch、CI実行、レビュー依頼、返信投稿、ラベル変更、state保存は行いません。
完了時には従来の `complete` の検証が適用されます。`ready` は構造と証拠の対応を
確認した結果であり、影響範囲の分類内容が妥当・網羅的であることまでは保証しません。

```bash
orchestune agent workflow check pre-claim --issue 1496 --session-dir .orchestune/tmp/task-example --json
orchestune agent workflow check pre-edit --issue 1496 --session-dir .orchestune/tmp/task-example --json
orchestune agent workflow check pre-pr --issue 1496 --session-dir .orchestune/tmp/task-example --pr-body .orchestune/tmp/task-example/pr-body.md --json
orchestune agent workflow check pre-complete --issue 1496 --session-dir .orchestune/tmp/task-example --pr 42 --review-reply .orchestune/tmp/task-example/review-reply.md --json
```

| ゲート | 確認する証拠 |
|---|---|
| `pre-claim` | 最新IssueのFootprint YAMLと依存解決、mode/backend、reviewerの選択根拠、適用されるプラン承認。 |
| `pre-edit` | Issue/state/台帳のclaim世代、repository/branch/worktreeと予約範囲の一致、影響範囲初版とSHA256 digest。 |
| `pre-pr` | clean worktree、現HEAD/tree/CI定義/lockfile/実行環境に合うCI証拠、claimのbase、PR本文の必須節。作成前は `--pr-body PATH`、既存PRは `--pr N` で本文を指定。 |
| `pre-complete` | 現PRの識別/base/head、従来の完了・レビュー検証、現ラウンドの判断表、review target SHA、必要な返信の投稿がちょうど1件であること。 |

planには `orchestune-workflow` YAMLフェンスを1つだけ置き、`schema_version: 1` と
`state: workflow-state.json` を記録します。stateのパスはplanからの相対指定で、
session外への逸脱（symlinkを含む）は拒否します。実行者が記録する項目は
[state契約](../../plans/local-ci-workflow-enforcement.md#persisted-workflow-context-and-plan-marker)
を参照してください。影響範囲の初版ファイルにはMarkdown表だけを保存し、列名を
`Reference` / `Decision` / `Rationale` とします。判断は `in scope` / `out of scope`
のいずれかで、各行に空でない根拠が必要です。後から判明した事項は別の照合記録へ追記します。

JSON schema v1は `issue_number`、`claim_id`、導出した `stage_id`、指定した
`gate_id`、`status`、`reason_codes`、`checks`、`actions`、`references`、`artifacts`、
`observed_head_sha` を返します。condition IDは同梱の `stages.toml` と対応します。
後段のゲートでは適用される先行段階も検証し、前段のゲートも現在の証拠で再判定します。
既知のゲートに適用可能な所有段階がない場合は `unmet` です。

| 終了コード | status |
|---:|---|
| 0 | `ready` |
| 1 | ツールエラー：同梱stage定義の不正、または予期しない実行エラー。結果JSONなし。 |
| 2 | `unmet`：証拠の不足・不正・古さ・矛盾・取得不能 |
| 3 | `waiting_human`：必要な承認・reviewer選択が未回答 |
| 4 | `terminal_blocked`：現claim世代の確定済みblocked Outcomeを確認 |

unknownなcheckは全体でunmetとし、人間待ちより不正な証拠を優先します。
成功したhandoffを確認できれば、操作提案なしのreadyを返します。終端証拠の矛盾はunmetです。
`reviewer=skip` はskippedとして扱い、passにはせず既存の人間レビュー統合ゲートを保持します。
CIの判定は従来の完了検証を再利用します。base SHAは監査用であり、baseが進んだだけでは
検証済みHEADの証拠を無効にしません。ツールエラーは終了1、引数エラーは終了2で、
どちらも結果JSONを出しません。有効なunmetのJSONと区別してください。

`backend=mcp` では `--snapshot PATH` を渡します。ghへの自動fallbackはありません。
UTF-8 JSONには `snapshot_version: 1`、`repository: "owner/repo"`、RFC3339形式の
`observed_at`、明示的な `claim_id`（claim前はnull）、`IssueRecord` 形式の `issue`、
同形式の `dependency_issues`、`dependencies_complete: true` を含めます。
`--pr` 指定時は `PrRecord` 形式の `pr` と、従来の
[review snapshot v1](../../../orchestune/review/snapshot.py) 形式の `review` も必要です。
reviewにはrepository/PR、取得期間、取得前後のHEAD、全ページの通常コメント・レビュー・
インラインコメント、各セクションの取得完全性を記録します。300秒より古いsnapshot、
取得中のHEAD変更、識別情報の不一致はunmetです。JSONの宣言だけでは取得完全性や権限を
証明できません。延期したfollow-up Issueの種別・状態を独立に検証できない場合も通しません。
返信の二重投稿は検出と案内だけを行い、修復や再投稿はしません。

---

## 5. handoff-readyタスクのGC（`orchestune gc`）

`orchestune agent complete` がOutcome Recordを記録し、対象PRがマージされた後、primary checkoutからGC専用コマンドを実行して予約を解放できます。親Issueなしの対話タスクにも使用できます。

PRのマージは、primary checkout から次のコマンドで行えます（merge commit を作り、ブランチを削除します）。

```bash
gh pr merge <PR> --merge --delete-branch
```

環境によっては、このコマンドが worktree も削除します。削除された場合も、`orchestune gc` は worktree を `absent` と表示して予約を解放します。

```bash
orchestune gc  # 判定を確認する（状態・worktree・lockは変更しない）
orchestune gc --apply             # 確認後に適用する
```

Dispatcherと `orchestune gc` の両方が、Issueの `status:in-progress` 一覧に依存せず、確定journalとpendingの後続ポリシーを探索します。新形式はラベル確認済みhandoffとreplay receiptの整合が必要です。公開途中、証跡不一致・取得不能、未検証の旧handoffは保留します。予約なしの従来PR/cloud/Outcome検出経路は維持します。

独立GCはinteractive所有、Dispatcherはdispatch所有のworktreeを共通の保護付き回収処理で扱います。`done` は同一Outcomeコメント、マージ済みPRのhead/base、merge commitの到達可能性、worktreeのheadと所有者を確認します。`blocked` / `not-needed` のcleanなworktreeは削除し、dirtyなworktreeは保持します。これらにdone履歴やGC CompletionReceiptは作りません。worktreeなし予約は後続ポリシーだけの対象であり、worktree削除へ渡しません。

active回収後もreplay receiptと後続処理の対象・設定情報を保持します。各ポリシーは `(repository, generation, completion_id, policy_kind)` の固定operation IDを持ち、判断・再試行回数を副作用前に保存します。ラベルとcloseはlive照合、コメントはmarkerで復旧します。review-timeoutのpending/count/backoff、base-branch-redのattempt/marker/エスカレーションを維持します。ローカルの対応不要はcloseし、cloud・未claimの対象は独立レビュー承認までclose・依存完了を保留します。

既定のプレビューは読み取り専用で、lockも作りません。applyモードではIssueのラベル・コメント・closeを更新し、独立レビューを起動する場合があります。Dispatcher不在でも `orchestune gc --apply` を再実行してpending処理を進められます。cloudレビューには `ORCHESTUNE_ROUTINE_ID` / `ORCHESTUNE_ROUTINE_TOKEN` が必要です。provider不在・起動結果不明ならレビューを保留します。保存済みlaunch/attempt IDをproviderのlookupで照合できる場合は復旧し、不明な起動を二重実行しません。設定されたレビューtimeoutまで起動結果を確認できない場合は人間の確認へ移行し、policyと依存は保留を維持します。レビュー結果コメントには当該operationのmarkerが必要で、一般的な結果ラベルだけではgenerationの承認にしません。

対象のIssueまたはPRがすでに `CLOSED` / `MERGED` のinteractive claim（overrideマージ後に `orchestune agent complete` が実行されなかった場合など）は、Dispatcherのgcフェーズと `orchestune gc --apply` のどちらでも解放され、後続claimの `footprint_overlap` の原因にならなくなります。解放するのは、interactive所有で、完了journal・stage・完了予約のいずれにも属さず、Forgeから取得した現在の状態が閉じており、`orchestune recover` と同じ検査（repository identity、markerの世代、launch phase、プロセス生存）に問題がない場合だけです。解放ではactiveエントリを削除し、理由 `closed-target:<CLOSED|MERGED>` の `release` recovery receiptを記録します。worktree・ブランチ・claim markerは残すため、未コミットの作業がないことを確認してから手動で削除してください。プレビューでは理由 `closed_target` の `would_release` を表示します。対象がOPENの場合は何もせず、Forgeの取得に失敗した場合は保留します。

台帳の解放に加えて、スタンドアロンの `orchestune gc` は孤立した Orchestune worktree（primary 以外、`worktree_root` 配下または claim マーカー／管理対象ブランチを持ち、`active_worktrees` 未登録で、対象 Issue が `CLOSED` または対応 PR が `MERGED` のもの）を削除し、消失済み worktree メタデータを `prune` します。続けて、対象がクローズ済み・マージ済みの管理対象ローカルブランチ（`task/issue-*`、`claude/issue-*`、`parent/issue-*`、`integration/temp-parent-issue-*`）を削除します。未マージの独自コミットが残るブランチ（デフォルト／親ブランチの祖先でなく、マージ済み PR の `head_sha` とも一致しないもの）、残存 worktree でチェックアウト中のブランチ、active claim が `base_branch` として参照中の `parent/issue-*`、dirty／locked／カレントの worktree、`.holds/` 保護対象、および Forge／Git 状態を検証できない対象は常に保護（`held`）し、強制削除は行いません。人間が作成したブランチ（`feat/*` や `fix/*` 等）や `integration/semantic-fix/*` は対象外です。ローカル掃除の項目がある場合のみ CLI 出力に `Local cleanup` セクションを追加し、空の場合は従来の出力を変えません。

同じ解決済みstate pathを使うwriterは、上限付き外部操作と保存を含めて共通の再入可能な台帳lockを保持し、物理回収はworktree別claim lockも保持します。異なるstate path間にはこの排他は成立しません。実行中/current worktree、所有者不一致の保護は維持します。`current_worktree` の場合はprimary checkoutから再実行してください。旧 `handed_off_to_gc` は自動昇格せず証跡移行まで保留します。再開可能な公開処理は元のcompletion IDと対応するclaim markerで `complete` から再開してください。

| オプション | デフォルト | 説明 |
| :--- | :--- | :--- |
| `--apply` | 無効 | 予約を解放して完了ポリシーを進める。 |
| `--state <path>` | primary checkoutの `run_state.json` | 台帳パスを指定する。相対パスはprimary checkout基準。 |
| `--timeout <seconds>` | `0` | 台帳とclaim lockの取得待ち秒数。負数・非有限値は引数エラー。 |
