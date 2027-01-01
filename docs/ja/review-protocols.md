# レビュープロトコル

Step 11 のレビューループにおける低頻度・例外プロトコルです。通常経路を簡潔に保つため [review-loop.md](../../skills/local-ci-developer/references/review-loop.md) から切り出しています。入口は `review-loop.md` であり、以下のプロトコルの正本は本ドキュメントです。

## 待機プロセスのアンチパターンと PID 管理

アンチパターン: `pgrep -f` / `pkill -f`（例: `pgrep -f "wait_for_review.py"`）は呼び出し元自身のコマンドラインにも一致してしまい、シェルがハングまたは強制終了します。シェルでのプロセス検索ではなく、ツールのセッション／タスク ID を使用してください。
シェルでの PID 管理が避けられない場合は、同一の親シェル内で `$!` を保存し、`wait "$PID"` で終了コードを取得してください。別シェルから `wait` は実行できず、`kill -0` は生存確認のみで完了や成功を判定できません。

## 終了コードと SHA 検証

`wait_for_review.py` の終了コードは取得・制御のみを表し、合否判定ではありません:

- **Exit 0**: 当該ラウンドの内容を取得完了（指摘の有無を問わない）。指摘ごとの判断手順を適用します。
- **Exit 11**: レビュアー処理中。`--no-post --round <n>` で再取得（MCP 経路は再取得・再評価）し、`done` に進めません。
- **Exit 20 / 21**: タイムアウト（`--timeout`、既定 1800 秒）または停滞（`--stall-grace`、既定 600 秒）。`--output-file` に `unavailable` 診断が記録されます。プロセス終了を確認後、`--no-post --round <n>` で 1 回再開してください。レビュアー切替は人間の明示指示（`--switch-reviewer`）がある場合のみ行い、それ以外は `orchestune agent complete --apply --issue <N> --result blocked --reason review-timeout`（または `review-stalled`）を実行します。
- **Exit 30**: スナップショットに対象ラウンド結果がない、または部分取得・古い・レガシー（"ambiguous" ではない）。オンライン Codex の内容なし Completed はテレメトリであり合格ではありません。判断せず `--no-post` で再実行します。
- **Exit 2**: 引数または判断表の不正。記録・修正し、解決できなければエスカレートします。
- **Exit 12**: ラウンド上限到達。[最終ラウンドの判断投稿（ラウンド上限）](#最終ラウンドの判断投稿ラウンド上限)に従ってください。

SHA 検証: GitHub Review コミットがあれば `review_commit`、コメントのみ取得時はトリガーの head マーカーが `current_head_sha` と一致する場合のみ `trigger_head_verified`、それ以外は `unknown` となります。`requested_head_sha` や `current_head_sha` で無条件に代用せず、`reviewed_head_sha` は review-commit 専用の意味を維持します。

## MCP 投稿（GitHub MCP / App）

オフライン CLI ではなく MCP クライアントが、前ラウンドの判断結果と次ラウンドのトリガーを 1 件の通常の PR コメント（`issue_comments`）としてまとめて投稿します。インライン返信・GitHub Review・2 件の別コメントには分割しないでください。CLI は検証と評価のみを行い、投稿・ポーリング・`gh` 呼び出しは一切行いません。

1. Snapshot v1: `snapshot_version` を `1`（結果 JSON の `schema_version` とは別）とし、`repository`、`pr_number`、`acquisition`（`started_at`、`observed_at`、`head_before` / `head_after` は `{sha, fetched_at}`）を設定します。
   PR の HEAD、`issue_comments`・`reviews`・`inline_comments` の全ページを生の MCP レコードとして取得した後、再度 HEAD を取得し、全ページ取得できたセクションのみ `completeness` を `complete` と宣言します。
   HEAD の不一致、部分取得、`--max-snapshot-age`（既定 300 秒）超過はいずれも再取得が必要です。ローカル Git の HEAD や CLI の SHA で代用してはいけません。
   `snapshot_version` のないスナップショットはレガシー扱いとなり、従来の読み取りは維持されますがラウンド・トリガー・HEAD を証明できないため、`--round`・`--body-file`・`--validate-request` では Exit 30 を返します。
2. 投稿前（テスト・local CI・commit・push 完了後）に最新スナップショットを取得し、`uv --cache-dir .orchestune/uv-cache run python scripts/wait_for_review.py --pr <PR_NUMBER> --bot-name <bot> --review-state-file <session-dir>/review-state.json --validate-request [--body-file <session-dir>/review-reply.md] --output-file <session-dir>/review-request.json` を実行します。
   次ラウンド `n` は PR 上の最大トリガーラウンド + 1（上限 5、`--max-rounds` 1〜5 で上限を引き上げることは不可、超過時は Exit 12：「最終ラウンドの判断投稿」を参照）となり、レビュアーは引き継がれます（`--switch-reviewer` は明示的なユーザー指示がある場合のみ）。
   `n = 1` では判断表は不要です。`n >= 2` では、`round` が直前の判断対象ラウンド `r` と一致し、ラウンド `r` のすべての current ソース（自身の境界まで）を網羅する `orchestune-review-judgments` ブロックを 1 つだけ含む `review-reply.md` が必要です。Exit 2 の場合は表を修正し、投稿は行いません。
   受領レシート（`operation: validate_request`）が投稿許可となるのは `validation_status: valid` のときだけです。`already_posted` は該当トリガーが既存または未取得であることを意味するため、再投稿せずそのラウンドで再開します。それ以外のステータスでは投稿しません。
3. レシートの `trigger_body` を通常の PR コメントとして 1 回だけ投稿します：`@<bot> review`、返信本文（`n = 1` では省略）、続いて `<!-- orchestune:review-trigger bot=<bot> -->`、`<!-- orchestune:review-round <n> -->`、`<!-- orchestune:review-head <40-hex HEAD SHA> -->`。
   投稿直前に HEAD と PR 上の同一 bot・ラウンド `n` の既存コメントを再確認します。既存があれば再投稿せず（HEAD や本文が異なる場合は調査）、HEAD・スナップショット・前ラウンドのソースが変化していれば再検証します。
   返却された `id`・URL・`created_at` を保存し、再取得して本文・bot・ラウンド・HEAD を検証します。不明な失敗が発生した場合は先に再取得し、未確認のまま再送しないでください。再開やリトライでも同じ `n` を使います。
   この操作はクライアント間でアトミックではなく、権限エラーは再投稿しても解消しません。
4. 評価: 最新スナップショットを再取得し、`uv run python scripts/wait_for_review.py --pr <PR_NUMBER> --bot-name <bot> --review-state-file <session-dir>/review-state.json --round <n> --output-file <session-dir>/review-result.json` を実行します（`--round` 省略時は最新の投稿済みラウンドを評価。再実行しても投稿やラウンド加算は行われません。`--no-post` やタイムアウトオプションは渡さないでください）。
   `repository`、`reviewer`、`round`、`trigger_id`、`triggered_at`、`requested_head_sha`、`current_head_sha`、`reviewed_head_sha`、`review_target_sha` は投稿済みトリガーと MCP 証跡からオンライン時と同じ意味で算出されます（`review_commit`、トリガーの head が取得した current head と一致する場合のみ `trigger_head_verified`、それ以外は `unknown`）。
   過去ラウンド、後の編集、過去レビューのインラインコメント、トリガーコメント、テレメトリは当該ラウンドの結果には含まれません。ラウンド `n >= 2` では投稿済みトリガー本文内の判断表も検証します（`reply_validation`。任意の `--body-file` を渡す場合は一致が必須です）。
   Exit 0 は取得完了のみを意味します。Exit 11/30 の場合は新規トリガーを打たずに再取得・再評価してください。過去ラウンドは参考情報であり、完了証跡には使えません。
   Step 5/6 の条件を満たさない場合やスナップショット後に PR HEAD が進んだ場合は `done` に進めないでください。`orchestune agent complete` 自身が最新証跡を再検証するため、この JSON 単体でゲートは通過しません。

## 最終ラウンドの判断投稿（ラウンド上限）

判断対象ラウンド `r` が `MAX_REVIEW_ROUNDS`（5）以上の場合が最終ラウンドであり、それ以降のトリガーは発行できません（超過時は Exit 12。`--max-rounds` 1〜5 は上限を下げることしかできず、回避には使えません）。
最終ラウンドでは、完了ゲートの HEAD 一致検証を通すため、PR をレビュー済み HEAD で凍結します（新規の commit / push や adopt 指摘の修正を行わない）。レビュー対象ラウンド `r` は保持されます（例: Round 5/5、`round: 5`）。

1. 最終ラウンドで未解決のまま残る各行（未修正の `judgment: adopt`、`judgment: needs_information`、または `status: unresolved`）について、独立したフォローアップ Issue を起票します（footprint が重なる行は 1 Issue に集約可）。各指摘の出典リンク・根拠・修正計画を明記してください。
   新しい `subtask_id`、残作業に限定した Footprint、`parent_issue_number: null`、`depends_on: []` を設定します。元の親 Issue 番号、元の `subtask_id`、`owner_kind`、`claim_id`、`reservation_kind` はコピーしないでください。
   元に `subtask_id` がある場合でも、関連づけは `blocked-by #<元 Issue>` と元 PR／指摘 URL で記録します。`depends_on` の ID は同一 DAG 内の別タスクのみを指します。
   元の親 EPIC のネイティブ sub-issue や親マニフェストへの追加は行わないでください（親計画への編入は別の明示的な計画変更です）。
   queued ラベルは親子関係を決定せず、自動ディスパッチへの組み込みは別の明示的登録が必要です。最小 Footprint 例:

```yaml
subtask_id: followup-unique-id
footprint:
  - path/to/affected-file.py
symbols: []
depends_on: []
parent_issue_number: null
```

   作成後に Issue 本文とネイティブ親を読み戻し、`parent_issue_number: null` かつネイティブ親が存在しないことを確認できた場合のみ `evidence` として使用します。
   読み戻しに失敗した場合は未検証として停止し、最終判断表の投稿や `done` への進行を行わないでください。作成レスポンスが不明な場合は再検索し、重複起票しないでください。
2. 判断表: 上記の行を `status: deferred` とし、`evidence` にフォローアップ Issue（同一リポジトリの `https://github.com/<owner>/<repo>/issues/<N>` URL または `#<N>`）を指定します。必ずオープンな Issue とし、PR・クローズ済み Issue・別リポジトリ・当該タスク自身の Issue/PR は不可です。
   `adopt` および `needs_information` 行を `deferred` にできるのは最終ラウンドのみで、`status: unresolved` 行は残せません。
3. コメント投稿: まず全ページにわたり既存 PR コメントを確認し、最終ラウンド用の返信がすでにあればそれを再利用して再投稿しません。
   未投稿の場合は、`review-reply.md` の最初の非空行を `<!-- orchestune:review-reply -->` とし、続けて `Round X/5` とラウンド `r` の `orchestune-review-judgments` ブロックを記述します。再レビューを誘発しないよう、`@<bot> review` や trigger・round・head・selection マーカーは絶対に含めないでください。
   1 回だけ投稿します：CLI/gh では `gh pr comment <PR_NUMBER> --body-file <session-dir>/review-reply.md`、GitHub MCP バックエンドでは同ファイル本文を `issue_comments` へ投稿します。
4. 検証と完了: 返却されたコメント ID と URL を保存します。投稿レスポンスが不明な場合は次の操作の前に再取得して確認し、未確認のまま再送しないでください。
   投稿確認後、`orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md` を実行します。ゲートが各フォローアップ Issue を再検証し（参照失敗時は `evidence_missing`）、`required_deferred` を記録します。`complete` が失敗してもコメントを再投稿しないでください。
5. Round 5 後の HEAD 進行（`--post-limit-followup`）: Round 5 を発火する前にローカル・リモート CI の通過を確認し、CI 失敗中の HEAD で Round 5 を消費しないようにしてください。それでも Round 5 完了後に HEAD が進んだ場合（CI 修正コミット等）で、祖先関係（`reviewed_head_sha` が現 `HEAD` の祖先）を保っている場合は、新 HEAD での CI 通過を確認し、手順 1 の独立性要件（`parent_issue_number: null`・`depends_on: []`・読み戻し確認）に従って未レビュー差分（`reviewed_head_sha..HEAD`）の独立 OPEN フォローアップ Issue を起票し、Round 5 の `<!-- orchestune:review-reply -->` コメントを投稿したうえで、`orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <session-dir>/review-reply.md --post-limit-followup <ISSUE_NUMBER>` を実行します。
   ゲートは実際の Round 5 SHA を `reviewed_head_sha` に保持しつつ `post_limit_followup_issue` を記録し、round < 5・HEAD 未進行・祖先関係不成立（force-push）・無効/クローズ済み/PR/自 Issue のフォローアップ・`--reviewer skip` / `--local-review-evidence` 併用はいずれも fail-closed で拒否します。
   手動の Round 6+ レビュー（ユーザー許可のもと `gh pr comment` 等で依頼した clean レビューを含む）: `MAX_REVIEW_ROUNDS`（5）は意図的なハードクランプのため、`wait_for_review.py` は Exit 12 で停止し Round 6 以降の構造化トリガーマーカーを発行できません。完了検証は引き続き最新の構造化トリガーである Round 5 の `reviewed_head_sha` と比較するため、手動 Round 6+ レビュー単独では HEAD 一致を満たせず `review_head_mismatch` になります。後続に異なる `commit_id` に紐づく GitHub レビューが存在しない場合は、上記と同様に `--post-limit-followup <ISSUE_NUMBER>` 経由で閉じます（`review-reply.md` は Round 5 を参照し、手動 Round 6+ の結果はフォローアップ Issue に補足情報として記録できます）。一方、手動 Round 6+ の結果が進んだ HEAD の `commit_id` に紐づく GitHub レビューである場合は、`_acquire()` が終了境界なしで Round 5 以降を `current` として収集するため、`_resolve_post_limit_target()` が `--post-limit-followup` 併用時でも `review_head_mismatch` で拒否します（返信で Round 5 を参照しても除外されません）。その場合は項目 6 の `blocked --reason review-round-limit` フォールバックを使用してください。
6. フォールバック（blocked）: 上記 2 つの Round 5 `done` 経路がいずれも適用できない場合（`--max-rounds < 5` で上限を引き下げた場合・CI 未解決・履歴書き換えで祖先関係不成立・フォローアップ Issue 起票不可時）に限り、最終判断表を投稿したうえで `orchestune agent complete --apply --issue <N> --result blocked --reason review-round-limit` を実行してください。
