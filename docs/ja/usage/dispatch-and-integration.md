# ディスパッチ・統合・監視

[English](../../en/usage/dispatch-and-integration.md) | [日本語](dispatch-and-integration.md)

`orchestune-dispatch`、統合とレビューゲート、起動制御の既定値、`orchestune status` の詳細リファレンスです。[使用方法とコマンドリファレンス](../usage.md)へ戻る。

---

## 1. ディスパッチャーの実行（`orchestune dispatch`）

準備が整い、計画が承認されたら、ディスパッチャーを起動してサブタスクをエージェントに割り振り、実装を開始します。

```bash
# ドライラン（対象へ適用せず、ローカル結果を保存する）
orchestune-dispatch

# 実際に適用して並列ワークスペースを起動し、エージェントを起動する
orchestune-dispatch --apply
```

### 進捗と結果ファイル

stdoutはrun ID・親Issue・apply/dry-run・phase付きの進捗を改行・flush付きで表示します。pipeでも表示されます。最終JSONはatomicに保存され、絶対パスの `report saved` で確認できます。`report target` は予定パスです。`dispatch | jq` やstdoutのJSONリダイレクトは結果ファイル読取りへ移行してください。JSONスキーマとGitHub Step Summaryは維持します。

TOML `report-dir` の既定は `.orchestune/reports/dispatch` で、linked worktreeでもprimary checkout基準です。実行ごとに `parent-<N>/<UTC YYYYMMDDTHHMMSSZ>-<UUID>/result.json` へ保存します。環境変数 `ORCHESTUNE_DISPATCH_REPORT_PATH` は未使用ファイルへの明示指定で優先され、相対値は呼出し時cwd基準、絶対値はそのままです。既存結果・symlink・空値・ディレクトリ・業務状態/lockと重なる指定は拒否します。再実行は新しいパスを使い、最新mtime検索や前回結果の流用はしません。

既定のプレビューはdispatch対象へ適用せず、ローカル結果と報告用ディレクトリ/lockを作ります。`planned` はdry-runの選定、`launched` は起動手順の成立で、タスク完了を意味しません（`local` はダミー起動）。進捗表示障害でも保存を継続します。

専用の `<result-name>.report.lock` は明示パスでも結果の隣に残ります。排他の保証は協調するdispatch間に限り、無関係な外部writerは対象外です。他の実行が利用する可能性のあるlockは削除しないでください。

機械処理では終了コードを先に保持して今回のファイルを確認します。以下はBashの `set -e` とPowerShellのnativeエラー昇格でも非ゼロ終了後の結果を読める例です。

```bash
session_dir=$(./scripts/create-session-dir.sh dispatch-result 100)
result_path="$session_dir/dispatch-result.json"
dispatch_code=0
ORCHESTUNE_DISPATCH_REPORT_PATH="$result_path" orchestune-dispatch -p 100 || dispatch_code=$?
if [ -f "$result_path" ]; then jq . "$result_path"; else echo "report not created" >&2; fi
# dispatch_code remains available under set -e; file existence alone is not success.
```

```powershell
$sessionDir = .\scripts\create-session-dir.ps1 dispatch-result 100
$resultPath = Join-Path $sessionDir 'dispatch-result.json'
$env:ORCHESTUNE_DISPATCH_REPORT_PATH = $resultPath
$savedPreference = $PSNativeCommandUseErrorActionPreference
try {
    $PSNativeCommandUseErrorActionPreference = $false
    orchestune-dispatch -p 100
    $dispatchCode = $LASTEXITCODE
} finally {
    $PSNativeCommandUseErrorActionPreference = $savedPreference
    Remove-Item Env:ORCHESTUNE_DISPATCH_REPORT_PATH
}
if (Test-Path -LiteralPath $resultPath -PathType Leaf) { Get-Content -Raw $resultPath | ConvertFrom-Json }
else { Write-Warning 'report not created' }
```

非ゼロ終了でも失敗を含むJSONが保存される場合があります。引数/設定不正、出力予約失敗、完全なcycle reportが返る前の例外ではファイル未生成（`report not created`）となり得ます。終了コード（0:成功、1:fatal/保存失敗、2:retryableまたは引数/設定エラー）とJSONを併用し、ファイルの存在だけで成功と判断しないでください。自動削除は行わず、このリポジトリでは `.orchestune/reports/` をignoreします。

### 主要なオプション

日常のディスパッチ実行で使用する主要なCLIオプションは以下のとおりです。詳細な動作パラメータ（レート制限、トークン予算、タイムアウト、パス等）は設定ファイル（`orchestune.toml`）または環境変数で設定します。

| オプション | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `--parent-issue <int>` / `-p <int>` | - | 開発対象をまとめている親の GitHub Issue 番号を指定。`--parents` とは併用できません。双方未指定時は現在ブランチが `parent/issue-<N>` なら単一親推論、それ以外なら自動 EPIC キューモードになります。 |
| `--parents <n1,n2,...>` | - | カンマ区切りの親 EPIC Issue 番号リストを指定し、明示キューモードで厳密に直列実行します。`-p` / `--parent-issue` とは併用できません。 |
| `--apply` | `False` | 実際にタスク割り当てやGitブランチ作成を実行するか、プレビュー（ドライラン）のみにするかを選択。 |
| `--dispatch-target {local,cloud-routine,codex-cloud,claude-cli,agy-cli,codex-cli,grok-cli,auto}` | 自動選択（非CI: `auto` / GitHub Actions: `cloud-routine`） | エージェントの起動先。未指定時は設定ファイルの値、または実行環境（`GITHUB_ACTIONS`環境変数）から自動選択されます。`auto`はPATH上のローカルCLIを検出します。`local`は後方互換のダミー起動（no-op、テスト・dry-run用途）になります。 |
| `--max-concurrent <int>` | `2` (設定ファイル未指定時) | 同時に実行（起動）できるサブタスクエージェントの最大数。設定ファイルの値よりもCLI引数が優先されます。 |
| `--profile <name>` | - | この実行全体で使用するタスクプロファイル（例: `balanced`, `fast-code`, `complex-code`, `deep-reasoning`）をオーバーライドします。タスクメタデータのプロファイルより優先されます。 |
| `--dispatch-profile <name>` | - | `[dispatch_profiles.<name>]` で定義されたディスパッチ運用プロファイル（同梱: `integrate-loop`, `integrate-once`, `worker-loop`）を適用します。実行プロファイル（`--profile`）とは独立しており併用できます。 |
| `--child-review-gate {required,off}` | - | 子サブIssueのレビュー合否検証モード（`required` または `off`）。未指定時は設定ファイル（`child-review-gate`）または環境変数（`ORCHESTUNE_CHILD_REVIEW_GATE`）、既定値は `required`。`off` 指定時は検証をスキップし警告を出力。[§2.5](#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)を参照。 |
| `--final-acceptance-review {advisory,off}` | - | 最終PRの受け入れレビュー依頼（既定 `advisory`）。Layer 1/2と独立。§4.5参照。 |
| `--semantic-review-mode {required,advisory,off}` | - | 統合PRの第2層セマンティックレビューモード（`required`、`advisory`、または `off`）。未指定時は設定ファイル（`semantic-review-mode`）または環境変数（`ORCHESTUNE_SEMANTIC_REVIEW_MODE`）、既定値は `required`。`off` でスキップ。[§2.5](#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)を参照。 |
| `--force-integration-review` | - | 単一タスクFast-Pathをバイパスし、子タスク1件の場合でも統合PRセマンティックレビュー（第2層）を強制実行するフラグ。 |
| `--allow-unsafe-agent-execution` | `False` | ローカルCLI（`claude-cli`、`agy-cli`、`codex-cli`、`grok-cli`、および `auto` がローカルCLIを検出した場合を含む）に対する承認・サンドボックスのバイパス（完全権限実行）を明示的に許可するフラグ。`--apply` で起動するときに必要です。プレビューはフラグなしでも成功し、エージェントは起動しません。フラグ未指定のプレビューは、apply にはこのフラグが必要だと警告します。プレビューの成功は、その後の apply の許可や成功を保証しません。安全のためCLI引数でのみ指定可能（設定ファイルでの指定は禁止）です。`--apply` で未指定の場合は設定エラーで拒否され（Fail-Closed）、選択理由と代替ターゲットが通知されます。 |

### EPIC キューモード（単一親・`--parents`・自動キュー）

`orchestune dispatch` は、以下の優先順位で親ターゲットと実行モードを解決します：

1. **`-p <N>` と `--parents` を同時指定**: 設定エラー（終了コード `2`）で停止します。
2. **`-p <N>` / `--parent-issue <N>` 指定あり**: `#N` に対する単一親モードで実行します。
3. **`--parents <n1,n2,...>` 指定あり**: 明示 EPIC キューモードで、未クローズの親 EPIC を厳密に直列消化します。
4. **双方未指定かつ現在ブランチが `parent/issue-<N>`**: `#N` の単一親モードで実行します（従来のブランチ推論が自動キューより優先されます）。
5. **双方未指定かつ `main` や detached HEAD など上記以外のブランチ**: 自動 EPIC キューモードで実行します。

#### 自動キュー探索・ログ・`--stop-at-final-pr` 連携

- **探索順序**: まず `orchestune:epic` ラベル付きの OPEN Issue を 1 リクエストで取得し、0 件のときのみ本文マーカー検索へフォールバックします。各グループ内の候補は `priority:high` > `priority:medium` > `priority:low`（未設定時は `medium`）、同順位は Issue 番号昇順で並び替え、OPEN な `blocked_by` 依存先や保留ラベル（`status:blocked-human-review`、`status:external-lock`、`status:manual-merge-required`）を持つ EPIC はスキップします。
- **着手済みの判定**　対象のうち `origin` に `parent/issue-<N>` がある EPIC を未着手より先に選びます。`origin` 未登録時はローカルブランチを参照します。取得に失敗すると選出を中止します。着手済みなら `auto_selected=#<N>` に `in_progress=true` が付きます。
- **ドライラン（`--apply` なし）**: 自動発見された先頭 EPIC 1 件について `[orchestune:queue] auto_selected=#<N>` を表示してドライランを実行します（OPEN な EPIC が 0 件のときは `[orchestune:queue] auto_queue_empty exit_code=0` を出力して終了コード `0` で終了します）。
- **単発実行と `--loop`**: `--loop` なしでは先頭 1 件に対して 1 サイクルのみ実行して終了します。`--loop` 指定時は、実行中の EPIC が `parent_closed` / `already_closed` で完了するたびに `git fetch origin main` を実行したうえで再度 `discover_next_open_epic` を呼び出し、ループ中に新規起票・優先度変更・`blocked_by` 解消された EPIC を動的に反映します。
- **`--stop-at-final-pr` との組み合わせ**: 統合 PR が作成済み（`final_pr_ready`）になった時点で停止します。後続の実行可能 EPIC がなければ終了コード `0`、後続 EPIC が残っている場合は最終 PR のマージを促すため終了コード `3`（`HUMAN_INTERVENTION_REQUIRED`）で終了します。
- **`[orchestune:queue]` ログ**:
  - `[orchestune:queue] auto_selected=#<N>` — 自動探索で選択された先頭 EPIC
  - `[orchestune:queue] auto_queue_empty exit_code=0` — 実行可能な OPEN EPIC が 0 件
  - `[orchestune:queue] skipped=#<N> reason=<already_closed|blocked_by_open|hold_label>` — スキップされた EPIC と理由
  - `[orchestune:queue] active=#<N> (1/<M>) remaining=[...]` — 実行中の EPIC と残りの実行可能キュー
  - `[orchestune:queue] completed=#<N> -> next=#<M>` / `rediscovering` — 次 EPIC への遷移

#### キューリモート排他ロックと Cloud Run Jobs 無人運用

`--apply` 実行時、`--parents` 明示キューおよび自動キューはキュー全体のリモート排他ロック（`refs/orchestune/dispatch-locks/queue`）を取得してアクティブな親 EPIC 番号を記録します（`dispatch-remote-lock = "auto"` かつ `origin` 不在時のみローカル `.dispatch-queue.lock` へフォールバック）。ドライラン時はロックを取得しません。

Cloud Run Jobs 等で `-p` を毎回書き換えずに無人運用する例：

```bash
# 定期ジョブ1回あたり1サイクル実行（最優先のアンブロック済み EPIC を1件進める）
orchestune dispatch --apply --allow-unsafe-agent-execution

# あるいはキューが空・上限・人手介入待ちになるまで連続ループ実行
orchestune dispatch --apply --loop --allow-unsafe-agent-execution
```

複数ジョブの同時起動を防ぐため、`orchestune.toml` で `dispatch-remote-lock = "required"` を設定してください（競合時は終了コード `2` で Fail-Closed 停止します）。

### ローカル継続運転（`--loop`）

1コマンドで親 Issue 完了・上限到達・人間介入待ちまでサイクルを自動継続するモードです。

```bash
orchestune dispatch --apply -p <N> --loop
```

#### ループ関連オプション（トップレベル `orchestune.toml` 設定不可、`[dispatch_profiles.<name>]` で指定可）

| オプション | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `--loop` | `False` | 親 Issue 完了・上限到達・人間介入待ちまでサイクルを継続実行します。 |
| `--interval <int>` | - | サイクル間の待機秒数（1以上の整数。既定値 `180`）。 |
| `--max-cycles <int>` | - | 最大実行サイクル数（1以上の整数。既定値 無制限 / `None`）。 |
| `--max-duration-seconds <int>` | - | 最大実行時間（秒、1以上の整数。既定値 `28800` = 8時間）。 |
| `--max-consecutive-errors <int>` | - | 連続エラー許容回数（1以上の整数。既定値 `3`）。 |
| `--bell` | `False` | 終了時にターミナルベル（`\a`）を鳴らします。 |
| `--stop-at-final-pr` | `False` | 親 Issue のクローズ（`parent_closed` / `already_closed`）を待たず、統合 PR 作成済み（`final_pr_ready`）の時点でループを終了します。 |

#### Fail-Closed 制約

- `--loop`（または `--dispatch-profile` で `loop = true` が有効になる場合）は `--apply` 必須です（dry-run 不可）。読み取り専用で監視したい場合は `orchestune status -p <N> --watch` または `orchestune status -p <N> --dispatch-report <path>` を使用してください。
- `--interval` / `--max-cycles` / `--max-duration-seconds` / `--max-consecutive-errors` / `--bell` / `--stop-at-final-pr` は、`--loop` または `loop = true` のプロファイルなしでは指定できません。
- 環境変数 `ORCHESTUNE_DISPATCH_REPORT_PATH` は `--loop`（および `loop = true` のプロファイル）と併用できません。

#### 監視・状態確認コマンドとの使い分け

- 親 Issue・worktree のリアルタイム監視: `orchestune status -p <N> --watch`（全体の worktree のみなら `orchestune status --watch`）
- 保存済みレポートによる親統合状態確認: `orchestune status -p <N> --dispatch-report <result.json>`（`--dispatch-report` と `--watch` は併用不可）
- 人手介入待ちタスクの詳細確認: `orchestune status -p <N> --detail`

#### 終了コード一覧

| 終了コード | 意味 |
| :--- | :--- |
| `0` | 親 Issue 完了（`parent_closed` / `already_closed`、後続なし時の `--stop-at-final-pr` による `final_pr_ready`、または自動キュー空時の `auto_queue_empty`） |
| `1` | 認証エラー（`ForgeAuthError` で即停止）または連続エラー上限到達（`--max-consecutive-errors`） |
| `2` | 設定・引数不正、親 Issue 以外の指定（子 Issue・子 0 件の単独 Issue・存在しない Issue）、リモート排他ロック（`refs/orchestune/dispatch-locks/parent-issue-{N}` または `refs/orchestune/dispatch-locks/queue`）の競合・通信失敗・権限不足（`DENIED` / `FAILED`）・破損ペイロード（`CORRUPT`）・renew 時の他者奪取検知（`OWNER_MISMATCH` / `ALREADY_ABSENT`、Fail-Closed）、またはローカル `.dispatch-loop.lock` / `.dispatch-queue.lock` 競合 |
| `3` | 人間介入待ち（`final_pr_conflict` / `unsafe_final_pr` / 子 Issue 0 件 / 進行可能・稼働中タスク 0 件で介入待ちのみ / 自動キューで全 OPEN EPIC がブロック中 / 後続 EPIC ありで `--stop-at-final-pr` 停止） |
| `4` | 上限到達（`--max-cycles` または `--max-duration-seconds`、クールダウン解除時刻が期限超過する場合を含む） |
| `130` | `SIGINT` / `SIGTERM`（Windows は `SIGBREAK`）1 回目による安全停止（2 回目で `KeyboardInterrupt` 強制停止） |

#### 運用上の挙動

- **`usage_limit_cooldowns` 連携**: 実行中 `active_worktrees` が 0 件のときのみクールダウン解除時刻まで待機を自動延長し、実行中タスクがある間は完了回収を遅らせないよう `--interval` を維持します。
- **`Ctrl+C` 安全停止**: 1 回目で進行中サイクルを破壊せず安全停止（待機中なら即時終了）、2 回目で強制停止します。
- **通知連携**: 外部通知コマンドフックは提供していません。上記終了コードを用いたシェル側合成（例: `orchestune dispatch --apply -p <N> --loop; code=$?; ...`）と `--bell` で対応してください。

### 設定ファイル (`orchestune.toml`) による詳細設定

日常オプション以外の設定（ストレージパス、レート制限、タイムアウト、レビュアー、整合性ループ等）は、リポジトリの設定ファイル（`orchestune.toml` または `pyproject.toml` の `[tool.orchestune]` セクション）に集約して定義します。`cp orchestune.toml.example orchestune.toml` でテンプレートをコピーして使用してください。実ファイルはローカル設定としてGit管理外にし、共有する変更は `orchestune.toml.example` へ反映します。

#### 廃止されたモデルランクからの移行

`model_tier` は廃止されました。計画から削除し、代わりに `execution_profile` を選択してください。モデルは `[execution_profiles.<profile>.<target>]` の下で、ディスパッチ先ごとに設定します。

- **モデルランクのみを指定していた場合:** 以前のランクに対応する専用プロファイル（例: `tier-strong`）を作り、タスクを実行する各ターゲットに意図した `model` を設定して、タスクの `execution_profile` にそのプロファイルを指定します。各ターゲットの `reasoning_effort` は、旧環境の `default_execution_profile` が選ぶプロファイルにある同じターゲットの値を、専用プロファイルへ明示的に写します。プロファイルのフィールドは継承されないため、`reasoning_effort` を書かなければ未設定となり、その実行先の既定動作に委ねられます。旧 default profile にそのターゲットの `reasoning_effort` がなければ、未設定のままで構いません。旧 default profile を編集・削除する前に、その値を記録してください。以前のターゲット別デフォルトは[廃止前の `model_tiers` テーブル](https://github.com/Saltmu/orchestune/blob/95822058eec1243bdec3d13b710a64dee05597ab/orchestune.toml.example#L145-L164)で確認できます。
- **プロファイルとモデルランクを併用していた場合:** 他タスクの設定を変えないよう既存プロファイルを複製し、専用プロファイルを作ります。各ターゲットで `model` だけを以前のランクに対応するモデルへ置き換え、既存の `reasoning_effort` はそのまま維持します。タスクの `execution_profile` に新しいプロファイルを指定します。

dry-run dispatchを使って各ターゲットの解決結果を確認します。たとえば `orchestune-dispatch -p <N> --dispatch-target claude-cli --allow-unsafe-agent-execution` を実行し、その実行で保存された `result.json` の `execution_selections` を開きます。対象タスクの `profile`、`model`、`reasoning_effort` を確認し、計画で使う各ターゲットについて繰り返します。
`Luna`の高推論やGemini Flashの`HIGH`を意図する場合も、対象ターゲットごとの実効 `model` / `reasoning_effort` をdispatch結果で確認してください。`agy-cli`のプロファイルに `reasoning_effort = "high"` を記載しただけでは、Flashの`HIGH`が有効になったことの確認にはなりません。

#### 設定ファイル項目一覧

| 設定キー | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `reviewer-bot` | `"auto"` | 実装後に依頼するレビュアー（`"auto"`, `"claude"`, `"codex"`）。`auto`はレビュー用CLIがPATHに片方だけあればその担当を使い、それ以外はClaude系にCodex、Codex/agy/Grok系にClaudeを割り当てます。割り当ては`[reviewer_by_target]`でターゲットごとに上書きできます（下記）。`"claude"`/`"codex"`の固定指定が常に優先されます。 |
| `ci-command` | `"./scripts/local-ci.sh"` | Integratorが統合ブランチ上で実行するCIコマンド（shlex構文の文字列または文字列リスト。例: `"make ci"`）。プラットフォームの既定スクリプトが無い場合は設定が必要です。未設定のapply dispatchはレポート予約前に終了コード2で停止します。 |
| `ci-evidence-source` | `"local"` | `orchestune agent complete` が受け入れるCI証跡ソース（`"local"`, `"remote"`, `"local-or-remote"`, `"local-fast-and-remote"`）。`"local-fast-and-remote"` はローカル `fast` 証跡を前提としつつ `orchestune agent complete` でリモート Required Checks（`full`）通過を必須検証します（オフライン・リモート未設定時はローカル `full` 必須へ Fail-Closed フォールバック。なお Branch Protection がない `parent/**` 向け子 PR では `required-ci-checks` の明示指定が必要）。 |
| `required-ci-checks` | `[]` | `ci-evidence-source` が `"remote"` / `"local-or-remote"` / `"local-fast-and-remote"` のときに `orchestune agent complete` が必須検証するリモート CI チェック名のリスト（空でない文字列の配列）。Branch Protection が未設定の `parent/**` 向け子 PR でも必要なチェックを明示指定できます。 |
| `child-review-gate` | `"required"` | 子タスクのレビュー合格証跡（`verdict=pass`、SHA一致）を検証するゲート（`"required"`, `"off"`）。`"off"`で検証をスキップし警告を出力。 |
| `final-acceptance-review` | `"advisory"` | 最終PR/headごとに、そのheadのCI完了後に1件依頼。`"off"` で無効。CLI > TOML > `ORCHESTUNE_FINAL_ACCEPTANCE_REVIEW` > 既定。 |
| `semantic-review-mode` | `"required"` | 統合PRの第2層セマンティックレビューモード（`"required"`, `"advisory"`, `"off"`）。既定値は`"required"`。 |
| `stale-read-gate` | `"advisory"` | 記録済みreadと統合変更の照合モード（`"advisory"`, `"required"`, `"off"`）。`required` は第2層レビューがrequiredかつ有効な場合だけ設定可能。 |
| `max-active-epics` | `1` | 同時実行対象EPIC数の上限（1以上の整数）。`2`以上は `stale-read-gate = "required"`・第2層レビュー有効・C6a/C6b/C7/C8b 成立・旧経路排除・状態照合完了が必須。共有管理中の旧プロトコル／世代不一致／端末差緩和は拒否。 |
| `force-integration-review` | `false` | 単一タスクFast-Pathをバイパスし、子タスク1件の場合でも統合PRセマンティックレビュー（第2層）を強制実行するかどうか。 |
| `semantic-review-provider` | `"auto"` | 第2層セマンティックレビューのレビュアープロバイダ（`"auto"`, `"claude"`, `"codex"`）。 |
| `semantic-fix-provider` | `"auto"` | 第2層セマンティック修正のプロバイダ（`"auto"` または設定されたディスパッチターゲット）。 |
| `semantic-review-trigger` | `"pr-comment"` | 第2層セマンティックレビューのトリガー方式（`"pr-comment"`）。 |
| `max-semantic-review-rounds` | `3` | 第2層セマンティックレビューの最大ラウンド数（1〜5）。超過時はエスカレーション。 |
| `max-semantic-fix-retries` | `2` | 第2層セマンティック修正の最大リトライ数（0で自動修正無効化）。 |
| `semantic-review-timeout-seconds` | `1800` | 第2層セマンティックレビュー1回のタイムアウト秒数（既定30分）。 |
| `semantic-review-ack-timeout-seconds` | `600` | レビュー依頼から reviewer の活動が一切ない状態を許す秒数。超えると `review_not_acknowledged` で停止します（既定10分。`semantic-review-timeout-seconds` を超えません）。 |
| `semantic-review-auto-retry` | `false` | 誰も応答していない依頼に限り、追加で1回だけレビューを再依頼します（明示 opt-in）。reviewer の活動が一度でもあれば再依頼しません。 |
| `semantic-review-retry-backoff-seconds` | `300` | ack 期限から opt-in の再依頼を投稿するまでの待ち秒数（0 なら期限と同時）。 |
| `semantic-fix-timeout-seconds` | `1800` | 第2層セマンティック修正1回のタイムアウト秒数（既定30分）。 |
| `semantic-ci-timeout-seconds` | `1800` | 修正後HEADに束縛したローカルCI検証のタイムアウト秒数（既定30分）。 |
| `semantic-attempt-timeout-seconds` | `7200` | 第2層統合PRの試行全体（全ラウンド・修正・CI）のタイムアウト秒数（既定2時間）。下記の再開条件に該当しない場合はエスカレーション。 |
| `max-launches-per-window` | 未設定（上限なし） | 時間窓（`window-seconds`）あたりの起動数上限。未設定: 時間単位の上限なし（並行数 `max-concurrent` が主軸。トークン予算・競合などの制約は維持）。`0`: 起動禁止（ラベル更新・GCなどの処理は行う）。`1`以上: 時間窓あたりの起動数上限。TOMLにnullはないため、未設定にするにはキーを省略します。 |
| `window-seconds` | `7200` | 起動数上限・`max-tokens-per-window`の集計・aging正規化・起動履歴の保持に使う時間窓の秒数（既定は2時間）。 |
| `deviation-buffer-lines` | `5` | ライブロックを防止するための、フットプリントから逸脱したファイルの変更行数の許容バッファ値。 |
| `max-recompute-retries` | `2` | フットプリント逸脱を検知した際のruntime Conflict Graph再計算のリトライ上限。超過した場合は強制直列化（force-serial）へフォールバックします。 |
| `task-timeout-seconds` | `7200` | dispatch起動タスクをタイムアウトとみなすまでの秒数。`0`でタイムアウト回収を無効化します。対話型claimはタイムアウトの対象外です（GCのゾンビ回収が除外）。ローカル実行はWIP退避後に回収し、停止を確認できない外部（クラウド）実行は`active_worktrees`の枠と実行ハンドルを保持したまま`status:blocked-human-review`へ送ります。2時間を超える正常なタスクも回収・再投入（`max-task-reclaims`超過で`status:blocked-human-review`）の対象になるため、長時間タスクがある環境では`orchestune.toml`で延長してください。 |
| `max-task-reclaims` | `3` | ゾンビ・タイムアウトGCが同一タスクを`status:queued`へ差し戻せる回数の上限。超過したタスクは`status:blocked-human-review`へ遷移します。 |
| `early-death-window-seconds` | `120` | 起動からこの秒数以内にローカルプロセスがコミットなしで終了した場合、一時的な起動障害として扱います。 |
| `max-early-death-retries` | `2` | 一時的な起動障害を自動で再キューイングする上限。次のコミットなし終了は`status:blocked-human-review`へエスカレーションします。 |
| `early-death-backoff-seconds` | `60` | 起動直後の異常終了を再キューイングする際の基準待機秒数。再試行ごとに待機時間を2倍にします。 |
| `max-usage-limit-retries` | `2` | `claude-cli` がセッション上限（`You've hit your session limit` / `usage_limit_reached`）で終了した後に、追加で起動する最大回数。通常の回収・early-death・review-timeoutの回数とは別枠です。`0` は自動再投入なし。使い切ると使用上限による停止として`status:blocked-human-review`へエスカレーションします。 |
| `usage-limit-backoff-seconds` | `900` | リセット時刻が確定できない場合の基準待機秒数（再試行ごとに2倍）。1以上。 |
| `usage-limit-reset-grace-seconds` | `30` | 確定したリセット時刻に加える猶予秒数。この後にタスクを再投入します。 |
| `usage-limit-timezone` | `None` | `resets 1pm` のような壁時計表記を解釈するIANAタイムゾーン（例: `Asia/Tokyo`）。未指定の場合、この表記はUTCとは解釈せず「リセット不明」としてバックオフを適用します。オフセット付き時刻があれば常にそれを優先します。上限が有効な間は、同じ台帳の `claude-cli` タスクを新規に起動せず、他のtargetには影響しません。 |
| `zombie-gc` | `true` | ゾンビプロセスの検出・回収を有効にするフラグ。 |
| `dispatch-remote-lock` | `"auto"` | Git ref CAS（`refs/orchestune/dispatch-locks/parent-issue-{N}`、`--parents`／自動キュー時は `refs/orchestune/dispatch-locks/queue`）による Dispatcher リモート排他ロックのモード（`"auto"` \| `"required"` \| `"off"`）。`"auto"` は `origin` がある場合にリモートロックを使用し、`origin` なしの環境のみローカル `.dispatch-loop.lock` へフォールバックします。`"required"` はリモートロックを必須化し（Cloud Run Jobs / GitHub Actions 推奨）、`origin` 欠落やリモート障害時は終了コード `2` で Fail-Closed 停止します。`"off"` はリモートロックを無効化し `.dispatch-loop.lock` のみを使用します。dry-run（`--apply` なし）時は取得しません。 |
| `dispatch-lock-ttl-seconds` | `900` | Dispatcher リモート排他ロックの TTL（60 以上の整数、秒）。残り TTL が `ttl_seconds / 2` を下回るとフェーズ境界・サイクル開始時（および長時間フェーズ中のバックグラウンド heartbeat）で自動 renew し、renew 失敗や他者奪取検知時は終了コード `2` で Fail-Closed 停止します。dry-run 時は取得・延長しません。 |
| `skip-readiness-check` | `false` | `orchestune-readiness` による規律文書・CI設定の事前診断を省略するかどうか。単独の `orchestune doctor` やディスパッチ事前チェックには影響しません。 |
| `max-tokens-per-window` | `None` | 指定した時間窓内で消費できるトークン数の総上限。累計消費量が上限に達した場合、新規タスクの起動を一時停止します。 |
| `max-tokens-per-task` | `None` | 単一サブタスクが消費できるトークン数の上限。完了時にこの上限を超過していた場合、自動完了を見送りエスカレーションします。 |
| `local-cmd` | `None` | ローカルターゲットへディスパッチするコマンドテンプレート。使用可能な変数: `{issue_number}`, `{subtask_id}`, `{branch_name}`, `{worktree_path}`, `{model}`, `{reasoning_effort}`, `{profile}`, `{reviewer_bot}`。 |
| `routine-id` | `None` | Cloud Routine ターゲットで使用するルーチンID。環境変数 `ORCHESTUNE_ROUTINE_ID` が優先されます。 |
| `codex-cloud-env` | `None` | Codex Cloud ターゲットで使用する環境ID。環境変数 `ORCHESTUNE_CODEX_CLOUD_ENV` が優先されます。 |
| `consistency-mode` | `"off"` | 追加のrepository-wide整合性loop（`"off"`, `"shadow"`, `"repair"`）。 |
| `consistency-repair-code` | `[]` | 追加の`repair` loopで許可するfinding codeまたはcommand codeのリスト。 |
| `consistency-max-repair-passes` | `1` | dispatch cycleあたりのguarded repair／再観測pass上限（1〜5）。 |
| `report-dir` | `.orchestune/reports/dispatch` | primary checkout基準の自動結果保存root。実行単位の `ORCHESTUNE_DISPATCH_REPORT_PATH` が優先。 |
| `run-state-path` | `"run_state.json"` | ディスパッチサイクル間で引き継ぐ実行状態の永続化先。相対パスはprimary checkoutルート基準で解決されます。 |
| `worktree-root` | `"worktrees"` | agent worktreeのルートディレクトリ。相対パスはprimary checkoutルート基準で解決されます。 |
| `log-dir` | `"logs"` | エージェント実行ログの出力先ディレクトリ。 |
| `events-log-path` | `"events.jsonl"` | ディスパッチイベントログの出力先パス。 |
| `not-needed-review-state-path` | `"not_needed_review_state.json"` | Cloud Routine の not-needed レビュー状態記録パス。 |
| `not-needed-review-timeout-seconds` | `86400` | not-needed レビューのタイムアウト秒数。 |
| `integration-dependency-timeout-seconds` | `600` | Integratorの依存準備（`uv sync`）1回の待機上限（秒）。正の整数のみ。 |
| `integration-ci-timeout-seconds` | `1800` | IntegratorのCIコマンド1回の待機上限（秒）。実際の上限は`min(この値, サイクルの残り時間)`。 |
| `integration-cycle-timeout-seconds` | `3600` | 親Issue1件の統合サイクル全体（lock待機・準備・仮マージ・依存準備・CI・PR処理・finalization）の実行予算（秒）。サイクル開始時に単調時計で1回だけ作られます。 |
| `integration-cleanup-timeout-seconds` | `30` | 期限超過後のプロセス停止・出力回収・rollback・記録に使う独立した総予算（秒）。段階ごとに取り直しません。 |
| `integration-command-timeout-seconds` | `60` | サイクル内の補助`git`/`gh`コマンド1回の待機上限（秒）。 |
| `max-integration-timeout-retries` | `2` | **確認済み**の統合timeout後に許可する自動再試行回数（既定で合計3試行）。`0`なら最初のtimeoutが終端です。 |
| `integration-timeout-backoff-seconds` | `60` | 1回目の再試行までの待ち（秒）。2回目はその2倍（既定で60秒、次に120秒）。 |
| `default_execution_profile` | `"balanced"` | タスクでプロファイルが指定されていない場合に使用するデフォルトプロファイル名。 |

**統合PRの修正後にリモートCIが中断した場合**　対象の親に属する `integration/temp-parent-issue-<親番号>-<12桁のID>` で、失敗した必須チェックがすべて `cancelled`、`timed_out`、`stale` のチェックランなら、コード修正を依頼せず既存の期限内で再実行結果を待ちます。自動で再実行はしません。GitHub Actions で該当ジョブを再実行してください。同じ HEAD の必須チェックが成功するまで統合は進みません。通常の `failure` が混在する場合、親の最終PR、子PRの判定は従来どおりです。

`review retry` と `review override` は、PR の HEAD と保存済みの記録が一致しないときに一度だけ再取得します。同じ HEAD に対応する信頼済みの記録がない場合や、投稿前に対象が変わった場合は停止します。`orchestune review status --pr <番号>` で確認してください。

default self-healing allowlistは`consistency-repair-code`から意図的に分離されています。内容は`status.blocked-with-resolved-dependencies`、`status.primary-status-conflict`、`execution.requeue`、`execution.update-bookkeeping`、`execution.reclaim`であり、追加loopより前から存在するstatus promotion／reconciliation、state recovery、GCの動作を維持します。組み込みrepair passへ到達したcodeを後段のrepository-wide repair loopが再試行することはなく、Planner候補に現れただけのcommandはuser allowlistの対象に残ります。opt-inしたexecution commandは、組み込み境界と同じguard付きGC／recovery handlerを使用します。

既存動作を保つ場合は`off`、開始／終了findingを追加確認する場合は`shadow`、新規policyを有効にせず最終dispositionを確認する場合はrepair codeなしの`repair`、有効化する場合は限定した`consistency-repair-code`を使用します。`--apply`は既存修復とopt-in policyの変更を許可し、プレビューは外部への修復や永続的な書き込みを行いません（GC出力はpreviewとなり、recoveryは一時的なmemory上のpreview bookkeepingだけを更新する場合があります）。

保存したdispatch JSONまたは`events.jsonl`の`consistency.scans`、`consistency.repair_passes`、`consistency.repair_outcomes`を確認してください。Outcomeは`resolved`、`unresolved`、`deferred`、`failed`、`observation-unknown`を区別します。unknown／staleな観測とnon-repairable findingは変更されずreportに残ります。dry-runまたはlive precondition不成立によるcommand単位のskipped resultはfindingの最終dispositionで表され、旧phase所有の修復経路へfallbackすることはありません。status遷移が途中で失敗した場合はIntent journalが`run_state.json`の隣に残り、次cycleが外部副作用を重複させず再開できます。

### クラウド環境変数とシークレット

クラウドターゲット連携用の認証情報および環境識別子は、環境変数経由での設定を基本とします。

| 環境変数名 | 用途 | 優先順位・制約 |
| :--- | :--- | :--- |
| `ORCHESTUNE_ROUTINE_TOKEN` | Claude Code Cloud Routine の API 認証トークン | **環境変数のみ**（セキュリティ保護のため設定ファイルへの記述は厳格に禁止） |
| `ORCHESTUNE_ROUTINE_ID` | Claude Code Cloud Routine のルーチンID | 環境変数 > 設定ファイル（`routine-id`） |
| `ORCHESTUNE_CODEX_CLOUD_ENV` | Codex Cloud の環境識別子 | 環境変数 > 設定ファイル（`codex-cloud-env`） |

### CLI引数から設定ファイル／環境変数への移行対応表

以前のバージョンでCLI引数として提供されていた非日常オプションは、以下のように設定ファイル項目または環境変数へ集約されました。従来のCLIオプションを指定した場合は起動時エラーとなります。

| 旧CLIオプション | 移行先設定 | 備考 |
| :--- | :--- | :--- |
| (旧) `--parent-issue <int>` | `-p <int>` / `--parent-issue <int>` または ブランチ推論 | CLIオプションとして存続（`-p` 短縮形追加、設定ファイルへの記述は禁止） |
| (旧) `--model <name>` | `[execution_profiles.<name>.<target>] model` | プロファイル配下のターゲット別テーブルに定義 |
| (旧) `--reasoning-effort <effort>` | `[execution_profiles.<name>.<target>] reasoning_effort` | プロファイル配下のターゲット別テーブルに定義 |
| (旧) `--reviewer-bot <bot>` | 設定ファイル `reviewer-bot = "..."` | 設定ファイルのみに集約 |
| (旧) `--local-cmd <cmd>` | 設定ファイル `local-cmd = "..."` | 設定ファイルのみに集約 |
| (旧) `--routine-id <id>` | `ORCHESTUNE_ROUTINE_ID` または 設定ファイル `routine-id` | 環境変数優先 |
| (旧) `--routine-token <token>` | `ORCHESTUNE_ROUTINE_TOKEN` | 環境変数のみ（設定ファイルへの記述禁止） |
| (旧) `--codex-cloud-env <id>` | `ORCHESTUNE_CODEX_CLOUD_ENV` または 設定ファイル `codex-cloud-env` | 環境変数優先 |
| (旧) `--ci-command <cmd>` | 設定ファイル `ci-command = "..."` | 設定ファイルのみに集約 |
| (旧) `--max-launches-per-window` | 設定ファイル `max-launches-per-window` | 設定ファイルのみに集約 |
| (旧) `--window-seconds` | 設定ファイル `window-seconds` | 設定ファイルのみに集約 |
| (旧) `--max-tokens-per-window` | 設定ファイル `max-tokens-per-window` | 設定ファイルのみに集約 |
| (旧) `--max-tokens-per-task` | 設定ファイル `max-tokens-per-task` | 設定ファイルのみに集約 |
| (旧) `--deviation-buffer-lines` | 設定ファイル `deviation-buffer-lines` | 設定ファイルのみに集約 |
| (旧) `--max-recompute-retries` | 設定ファイル `max-recompute-retries` | 設定ファイルのみに集約 |
| (旧) `--task-timeout-seconds` | 設定ファイル `task-timeout-seconds` | 設定ファイルのみに集約 |
| (旧) `--max-task-reclaims` | 設定ファイル `max-task-reclaims` | 設定ファイルのみに集約 |
| (旧) `--early-death-window-seconds` | 設定ファイル `early-death-window-seconds` | 設定ファイルのみに集約 |
| (旧) `--max-early-death-retries` | 設定ファイル `max-early-death-retries` | 設定ファイルのみに集約 |
| (旧) `--early-death-backoff-seconds` | 設定ファイル `early-death-backoff-seconds` | 設定ファイルのみに集約 |
| (旧) `--zombie-gc` | 設定ファイル `zombie-gc` | 設定ファイルのみに集約 |
| (旧) `--consistency-mode` | 設定ファイル `consistency-mode` | 設定ファイルのみに集約 |
| (旧) `--consistency-repair-code` | 設定ファイル `consistency-repair-code` | 設定ファイルのみに集約 |
| (旧) `--consistency-max-repair-passes` | 設定ファイル `consistency-max-repair-passes` | 設定ファイルのみに集約 |
| (旧) `--run-state-path` | 設定ファイル `run-state-path` | 設定ファイルのみに集約 |
| (旧) `--worktree-root` | 設定ファイル `worktree-root` | 設定ファイルのみに集約 |
| (旧) `--log-dir` | 設定ファイル `log-dir` | 設定ファイルのみに集約 |
| (旧) `--events-log-path` | 設定ファイル `events-log-path` | 設定ファイルのみに集約 |
| (旧) `--not-needed-review-state-path` | 設定ファイル `not-needed-review-state-path` | 設定ファイルのみに集約 |
| (旧) `--not-needed-review-timeout-seconds` | 設定ファイル `not-needed-review-timeout-seconds` | 設定ファイルのみに集約 |
| (旧) `--allow-unsafe-agent-execution` | `--allow-unsafe-agent-execution` | CLIオプションとして存続（設定ファイルへの記述は禁止） |

#### 設定ファイルの記述例 (`orchestune.toml`)
```toml
max-concurrent = 2
dispatch-target = "claude-cli"
reviewer-bot = "auto"
consistency-mode = "shadow"
consistency-repair-code = []
consistency-max-repair-passes = 1
run-state-path = "run_state.json"
default_execution_profile = "balanced"

[execution_profiles.balanced.claude-cli]
model = "sonnet"
reasoning_effort = "medium"

[execution_profiles.balanced.codex-cli]
model = "gpt-5.6-terra"
reasoning_effort = "medium"

[execution_profiles.deep-reasoning.claude-cli]
model = "opus"
reasoning_effort = "high"

[execution_profiles.deep-reasoning.codex-cli]
model = "gpt-5.6-sol"
reasoning_effort = "high"

[execution_profiles.deep-reasoning.cloud-routine]
model = "claude-opus-5"

[execution_profiles.fast-code.claude-cli]
model = "haiku"

[execution_profiles.fast-code.codex-cli]
model = "gpt-5.6-luna"
reasoning_effort = "medium"

[execution_profiles.complex-code.codex-cli]
model = "gpt-6.2-sol"
reasoning_effort = "high"
```

#### 設定ファイルの記述例 (`pyproject.toml`)
```toml
[tool.orchestune]
max-concurrent = 2
dispatch-target = "claude-cli"
reviewer-bot = "auto"
consistency-mode = "shadow"
consistency-repair-code = []
consistency-max-repair-passes = 1
run-state-path = "run_state.json"
default_execution_profile = "balanced"

[tool.orchestune.execution_profiles.balanced.claude-cli]
model = "sonnet"
reasoning_effort = "medium"

[tool.orchestune.execution_profiles.balanced.codex-cli]
model = "gpt-5.6-terra"
reasoning_effort = "medium"

[tool.orchestune.execution_profiles.deep-reasoning.claude-cli]
model = "opus"
reasoning_effort = "high"

[tool.orchestune.execution_profiles.deep-reasoning.codex-cli]
model = "gpt-5.6-sol"
reasoning_effort = "high"
```

> [!NOTE]
> 設定項目名は、CLI オプションに対応するケバブケース（例: `max-concurrent`）と、内部変数名に対応するスネークケース（例: `max_concurrent`）のどちらの形式でも記述可能です。
> コマンドライン引数で明示的にオプションが指定された場合は、設定ファイルの値よりもコマンドライン引数の値が優先されます。
> 未知のキーや不正な値がある場合は、既定値へフォールバックせず起動時にエラーで停止します。親Issue（`parent_issue`）、安全バイパス（`allow_unsafe_agent_execution`）、ルーチントークン（`routine_token`）、およびトップレベルの `model`/`reasoning_effort` は設定ファイルへの記述が禁止されています。真偽値は TOML の bool、パス・文字列の設定は文字列、整数の設定は TOML の整数で指定してください。`consistency-repair-code`は空でない文字列のlistです。`max-concurrent`、`max-launches-per-window`、`deviation-buffer-lines`、`max-recompute-retries`、`task-timeout-seconds`、`max-task-reclaims`、`early-death-window-seconds`、`max-early-death-retries`、`early-death-backoff-seconds`、`not-needed-review-timeout-seconds`、`max-integration-timeout-retries` は `0` 以上、`window-seconds` と`integration-*-seconds`の各設定（`integration-timeout-backoff-seconds`を含む）は `1` 以上、`consistency-max-repair-passes`は`1`～`5`です。
>
> `[execution_profiles]`（または `[tool.orchestune.execution_profiles]`）では、各プロファイル名（例: `balanced`, `fast-code`, `complex-code`, `deep-reasoning`）配下にターゲット名（`claude-cli`, `agy-cli`, `codex-cli`, `grok-cli`, `cloud-routine`, `codex-cloud`）別のテーブルを定義します。各ターゲット設定では `model`（文字列）および `reasoning_effort`（`"low"` / `"medium"` / `"high"`）が指定可能です。`execution_profiles` テーブルを定義する場合、`default_execution_profile`（未指定時は `"balanced"`）のエントリが必ず含まれている必要があります。
>
> 推奨プロファイルの用途目安は `fast-code` → `balanced`（既定）→ `complex-code` → `deep-reasoning` です。`complex-code` は実装方針が決まっていて複数モジュールにまたがる変更や慎重な回帰確認が必要な Codex CLI 向けタスクを想定しており、設計案の比較や要件の整理が必要なタスクには `deep-reasoning` を使います。既存インストールでは、ローカルの `orchestune.toml` に `[execution_profiles.complex-code.codex-cli]`（`model = "gpt-6.2-sol"`、`reasoning_effort = "high"`）を追加してください。タスクのメタデータに `execution_profile: complex-code` を指定するか、Codex CLI 向け dispatch で `--profile complex-code`（例: `orchestune-dispatch -p <N> --dispatch-target codex-cli --profile complex-code`）を指定して選択します。設定例は `codex-cli` を対象としているため、他ターゲットで使う場合は対応する `[execution_profiles.complex-code.<target>]` マッピングを追加してください。

#### ターゲット別のレビュアー（`[reviewer_by_target]`）

PATH 上の `claude` と `codex` が片方だけの場合、上書きのない `auto` は子タスクと第2層レビューでその担当を使い、変更理由を表示します。両方ある場合と両方ない場合は従来のクロスベンダー既定です。明示の provider とターゲット別設定はそれぞれ優先され、上書きのない `local` は未解決のままです。子レビューと第2層の必須ゲートは変わりません。ローカル CLI の検出は GitHub レビューワークフローの存在を保証しません。`config init` は reviewer-bot が未設定の場合だけ単一ベンダーを候補の既定値にし、既存値は保持します。

`reviewer-bot = "auto"` と `semantic-review-provider = "auto"` が使う「実行ターゲット → レビュアー」の対応は、`[reviewer_by_target]` で上書きできます。

```toml
reviewer-bot = "auto"

[reviewer_by_target]
agy-cli    = "claude"
claude-cli = "codex"
grok-cli   = "codex"
```

- 書いたターゲットだけが既定から変わります。書かなかったターゲットは既定（`claude-cli`・`cloud-routine` → `codex`、`codex-cli`・`codex-cloud`・`agy-cli`・`grok-cli` → `claude`）のままです。
- 汎用の `local` は既定では解決できませんが、`local = "claude"` のように書けば解決できます。
- `reviewer-bot = "claude"` / `"codex"` と `semantic-review-provider = "claude"` / `"codex"` の固定指定は、この表より常に優先されます。
- キーは実行ターゲット名をそのまま書きます（`auto` は不可。`grok_cli` のような綴り替えも不可）。値は `"claude"` か `"codex"` です。同じベンダーの組み合わせ（`claude-cli = "claude"`）も書けます。
- 不正なキーや値は起動時に設定エラーになります。テーブル名は `reviewer-by-target` とも書けますが、同時に両方は書けません。
- 設定ウィザードはこの表を質問しません。手で書いてください。

対話モードの初回レビュー担当は、次の読み取り専用コマンドで決めます。GitHubへは書き込みません。標準出力は `claude`、`codex`、`skip` のいずれか1つです。`--json` は `target`、`reviewer`、`source`、`config_source` を出します。`--override` は設定より優先されます。設定が壊れているとき、または `local` のように解決できないターゲットのときは、推測した担当を出さずに終了コード1で止まります。ただし `--override` を渡したときはその値を出します。後続ラウンドは、投稿済みtriggerの担当を継承し、設定を読み直して切り替えません。

```bash
orchestune review resolve-bot --target codex-cli
orchestune review resolve-bot --target grok-cli --override skip
orchestune review resolve-bot --target codex-cli --json
```

### ディスパッチ運用プロファイル（`--dispatch-profile` / `[dispatch_profiles.*]`）

よく使う運用フラグの組み合わせを `orchestune.toml`（または `pyproject.toml` の `[tool.orchestune.dispatch_profiles.*]`）に名前付きで定義し、`--dispatch-profile <name>` で呼び出せます。自動選択や否定フラグ（`--no-loop` 等）はありません。モデルや推論強度を決めるタスク実行プロファイル（`--profile` / `[execution_profiles.*]`）とは役割が異なり、自由に併用できます。

#### 同梱プロファイル（TOML 未定義でも利用可能）

| プロファイル名 | 同梱設定値 | 補足 |
| :--- | :--- | :--- |
| `integrate-loop` | `integrate_only = true`, `loop = true` | 単体では `dispatch_target` を固定しません（トップレベル設定または環境既定値を使用）。 |
| `integrate-once` | `integrate_only = true` | 単発の統合専用サイクルを実行します。 |
| `worker-loop` | `loop = true` | 通常のワーカー＋統合サイクルをループ実行します（`--apply` 必須）。 |

#### 許可キー（全9項目）と禁止キー

`[dispatch_profiles.<name>]` では `snake_case` / `kebab-case` のどちらも指定できます（同一テーブル内での重複エイリアスはエラー）。

- **許可キー（9項目）**: `integrate_only`（bool）、`dispatch_target`（str: `local`, `cloud-routine`, `codex-cloud`, `claude-cli`, `agy-cli`, `codex-cli`, `grok-cli`, `auto`）、`loop`（bool）、`interval`（1以上の整数、ループ有効時の既定 `180`）、`max_cycles`（1以上の整数）、`max_duration_seconds`（1以上の整数）、`max_consecutive_errors`（1以上の整数）、`bell`（bool）、`stop_at_final_pr`（bool）。
- **禁止キー（CLI 専用・Fail-Closed）**: `apply` および `allow_unsafe_agent_execution`（`allow-unsafe-agent-execution`）は安全境界のためプロファイル内への記載を禁止しています（`ConfigError` で停止）。`allow_unsafe_agent_execution` はトップレベル TOML への記載も禁止です。一方、トップレベルの `apply` は既存設定との互換性のため受理されますが、実行許可としては使われません（`--apply` の指定が別途必要です）。上記9項目以外の未知キーも拒否されます。

#### 項目マージ規則と優先順位

- **項目単位マージ**: 同梱プロファイルと同じ名前を `[dispatch_profiles.<name>]` に書くと、指定した項目だけを上書きマージします。
- **`integrate_only` の解除禁止**: 同梱プロファイルまたはトップレベル設定で `integrate_only = true` の場合、プロファイル側で `integrate_only = false` を指定して解除することはできません（`ConfigError`）。
- **優先順位**:
  - `dispatch_target`: CLI `--dispatch-target` ＞ プロファイル ＞ トップレベル `dispatch-target` ＞ 環境既定値（GitHub Actions は `cloud-routine`、それ以外は `auto`）。
  - ループ設定（`loop`, `interval`, `max_cycles`, `max_duration_seconds`, `max_consecutive_errors`, `bell`, `stop_at_final_pr`）: CLI フラグ ＞ プロファイル ＞ ループ既定値（`interval = 180`）。
  - `integrate_only`: CLI `--integrate-only` / プロファイル / トップレベルのいずれかが `true` なら有効。
- **`orchestune doctor` 連携**: `orchestune doctor` はワークフローファイル（`.github/workflows/*.yml`）内の `orchestune dispatch --dispatch-profile <name>` 指定を解析し、同じ優先順位で `dispatch_target` を解決・検証します。

```toml
# 例1: 同梱 `integrate-loop` に対し `dispatch_target` のみ上書き
# （`integrate_only = true` と `loop = true` は維持され、`interval` は既定の 180 秒）
[dispatch_profiles.integrate-loop]
dispatch_target = "claude-cli"

# 例2: カスタムプロファイルで `interval = 60` を明示し、既定の 180 秒を上書き
[dispatch_profiles.fast-worker]
dispatch_target = "codex-cli"
loop = true
interval = 60
max_cycles = 20
stop_at_final_pr = true
```

---

## 2. 統合（Integration）と自動リベース

`orchestune-dispatch` コマンドは、**タスクの割り振りだけでなく、完了したタスクの統合処理も同時に行います。**

### 2.1 共通の統合サイクル

1. エージェントがタスクを完了してプルリクエスト（PR）を作成し、Issueに `status:done` ラベルが付くと、ディスパッチャー（Integrator）がそれを検知します。
2. Integratorは統合先ブランチ（後述の base ブランチ）から一時統合ブランチを作成し、対象の子ブランチを順にマージした上でローカルCI（既定では `./scripts/local-ci.sh`）を実行します。
3. CIが成功すれば一時統合ブランチを `origin` へpushし、base ブランチへの統合PRを作成（または既存PRを再利用）します。
4. 統合対象として取り込まれた子Issueには `integration:included` ラベルが付与されます。

必須の `--parent-issue` が統合先（base）と一時統合ブランチを決めます。

| `--parent-issue` | base ブランチ | 一時統合ブランチ |
| :--- | :--- | :--- |
| `N` | `origin/parent/issue-{N}` | `integration/temp-parent-issue-{N}` |

### 2.2 親ブランチによる二層統合

統合は「子ブランチ → 親ブランチ」「親ブランチ → main」の二層構造です。

1. **子ブランチ → 親ブランチ（自動）**: 子PRは `parent/issue-{N}` ブランチへ自動的に統合されます。CIを通過した統合PRは人間の確認を待たずに自動マージされ、対象の子Issueは自動的にクローズされます。したがって、エージェントが作成した個別の子PRを人間がマージする必要はありません（レビュー用の記録として残ります）。
   - 自動マージに失敗した場合（ブランチ保護・権限設定など）は、対象Issueへその旨がコメントされ、次のディスパッチサイクルで自動的に再試行されます。
2. **親ブランチ → main（人間がマージ）**: 親Issue配下の全子Issueがクローズされると、`parent/issue-{N}` から `main` への最終統合PRが自動的に用意されます。**この最終PRをマージするかどうかの判断とマージ操作は、常に人間が行います。** 最終PRのマージが検知されると、親Issueは自動的にクローズされます。
   - 最終PRを用意する前に、Orchestuneは `origin/main` と `parent/issue-{N}` の試しマージ（merge-tree）を行い競合を事前検証します。マージ競合が検出された場合は、最終PR作成と受け入れレビューを保留し、競合ファイル一覧を添えた通知コメントを親Issueに投稿して `final_pr_conflict` を報告します。`main` を親ブランチに取り込んで競合を解消すると、次サイクルで解消を検知して自動的に最終PRの準備を再開します。

### 2.3 自動リベース

下流の依存タスクのブランチは、依存先タスクの完了状況に応じて自動でリベースされます。リベース先は「最新の main」ではなく、**CIを通過済みの依存先タスクのブランチ**です（スタッキング）。依存先が単一に絞り込めない場合や、依存先がまだCIを通過していない場合、自動リベースは行われません。

### 2.4 IssueとPRの相互リンク通知

GitHubの `Closes #N` による自動リンクとIssueサイドバーの「Development」欄は、PRのbaseが既定ブランチ（`main`）の場合にのみ機能します。そのため親ブランチ運用では、子Issueだけを見てもどのPRで作業されたのかを辿れません。Orchestuneはこれを次のコメントで補完します。

1. **PR作成時**: ディスパッチャーがオープンPRを検知すると、対応する子Issueへ「PR #XXX が作成されました」という通知コメントを投稿します。対象Issueは、PR本文の `Closes #N` 参照とheadブランチ名（`task/issue-{N}-{subtask_id}`）の双方から解決され、**PRのbaseがそのIssue自身の親ブランチ（`parent/issue-{親Issue番号}`）と完全に一致する場合にのみ**通知します（別の親ブランチ宛てのPRが `Closes` でこのIssueを参照しているだけの場合は通知しません）。また、upstreamリポジトリ上のブランチを head とするPRに限られ、forkからのPRおよびheadの出所を確認できないPRは、なりすまし防止のため通知しません。エージェントが自分で起票したPRも同じ経路で通知されます。
2. **PRマージ時**: Integratorが統合PRを親ブランチへマージして子Issueをクローズする際、クローズの**直前**に「PR #XXX が親ブランチにマージされました」という完了通知コメントを投稿します。クローズと同じコメントに載せないのは、クローズだけが失敗した場合に次サイクルの再試行が統合PR番号を復元できず、リンクが恒久的に失われるためです。

いずれのコメントにも `<!-- orchestune:pr-link:{created|merged}:{PR番号} -->` 形式のマーカーが埋め込まれます。Orchestuneはマーカー文字列の一致だけでなく、その投稿者が正規の実行者（`GET /user` による自己 identity）またはリポジトリのコラボレーター（`triage`/`push`/`maintain`/`admin` 権限保持者）であることを検証します（[Issue #686](https://github.com/Saltmu/orchestune/issues/686)）。
第三者による未認証マーカーや、API障害等で投稿者・権限の検証が解決できない場合（`UNKNOWN`）、および通知コメントの投稿に失敗した場合は、安全のためIssueのクローズを保留（defer）し、次サイクルの再試行に委ねます（クローズコメントへの同梱フォールバックは廃止されました）。統合receiptにPR番号が永続化されているため、マージ後の再試行サイクルでもリンクを復元して安全にクローズ処理が行われます。

---

<a id="45-子レビュー証跡ゲート"></a>
### 2.5 子レビュー証跡ゲートと第2層セマンティックレビューゲート

Orchestuneでは、子タスクから親ブランチ（`parent/issue-{N}`）への統合において、**第1層（子PRレビュー証跡ゲート）**と**第2層（統合PRセマンティックレビュー・修正ループゲート）**の二段構えゲートを採用しています。

- **第1層（子PRレビュー証跡ゲート）**: Integratorが統合一時ブランチを作成する前に、統合対象の各子が合格したレビュー証跡（`verdict=pass`、HEAD SHA一致）を持つことを検証します（既定: `required`）。
- **第2層（統合PRセマンティックレビューゲート）**: 複数タスクの統合PRに対し、結合特化のセマンティックレビュー・修正ループ（レビュー収集 → 判断兼修正ジョブ → claim付き昇格 → ローカルCI → 再レビュー）を実行します（既定: `required`）。子タスクが1件のみで第1層を通過している場合は、単一タスクFast-Path（`fast_path_passed`）により第2層レビューをバイパスして即時統合されます（`--force-integration-review` で強制可能）。詳細なアーキテクチャは [architecture/integration.md](../architecture/integration.md) を参照してください。
  > [!NOTE]
  > `semantic_review_mode = "required"` のもとでは、Integratorの第2層ゲート検証はディスパッチターゲット種別（クラウド／ローカル）や旧環境フラグによらず常に有効です。第2層レビューの実行（ループ進行）はRunnerが担当し、第2層が完了（`passed` または `skipped_by_human`）するまでIntegratorによる親ブランチ確定は保留されます。

**複数の子をまとめる場合のレビュー省略**　中間統合PRでは、子レビューが必須で全子の完了記録・承認・レビュー済みSHAが実際の各先端と一致し、読み取り依存の検査が完全かつ新鮮（`complete` / `fresh`）な場合に限り、統合差分を検証します。全子が親の基点を含み、統合HEADが全子を含み、各子の変更パスが重ならず、その合計が統合差分とファイルモード・内容まで一致すると、第2層の再レビューを省略します。判定不能時や `--force-integration-review` 指定時には省略しません。必須CI・親の最終判定は維持します。

**長時間の中断からの再開**　リモートCIを使う同一の中間PRで試行全体と現在のフェーズの期限が両方切れたときは、CI待ち、または同じHEADのレビュー結果を取得済みの場合に限り、一度だけ待機期限を更新して再判定します。試行開始時刻・修正回数・ラウンドはリセットしません。既に期限を更新した試行、手動スキップ、再開済み・エスカレーション済みの試行は対象外です。

**陳腐化readゲート (`stale-read-gate`)**

このゲートは同じ親Issue配下のタスクについて、完了時に固定したread証跡と親の変更を順方向・同一試行内・逆方向に照合します。`candidate_stale` はpathと内容が交差する候補で、意味的な不整合の断定ではありません。候補は既存の第2層レビューへ渡します。`advisory`（既定）は候補・coverage不足・縮退理由を報告するだけです。`off` は検出を省略します。`required` は `semantic-review-mode = "required"` かつレビュー有効時だけ許可され、unknownやpartial coverageでは親更新を止め、候補の全件が同じheadとreport digestに束縛された検証で判断されるまで進みません。read証跡はCI・子PRレビュー・第2層レビューの代わりにはなりません。

#### read証跡の提出

タスク開始時に保存された `orchestune-read-checkpoint` の `input_base_sha` を使い、完了するレビュー済みHEADについてJSON artifactを作ります。判定対象readは `declared_reads` と `observations` の和集合です。`--read-evidence` は `done` にだけ指定でき、repository・Issue・claim・checkpoint・snapshot object・`head_sha` が現在のclaimとレビュー済みHEADに一致しなければ完了は拒否されます。`source` が `adapter_observed` はツールで観測したread、`agent_reported` は自己申告、`declared_only` は宣言だけ、`unavailable` は観測不能を表します。これらを同じ保証として扱わず、観測漏れや未追跡ファイルのreadがあり得る場合は `coverage` を `partial` / `unavailable` にします。

```json
{
  "schema": "read-evidence-v1",
  "version": 1,
  "repository": "owner/repo",
  "issue_number": 123,
  "claim_id": "claim-abc123",
  "input_base_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "head_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "declared_reads": ["src/registry.py"],
  "observations": [
    {
      "path": "src/registry.py",
      "snapshot_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
      "presence": "present",
      "blob_oid": "cccccccccccccccccccccccccccccccccccccccc",
      "file_mode": "100644",
      "source": "adapter_observed"
    }
  ],
  "source": "adapter_observed",
  "coverage": "complete"
}
```

`digest` は省略可能で、CLIがpayloadから計算します。含める場合は正規化済みpayloadのSHA-256と一致する必要があります。提出例:

```bash
orchestune agent complete --apply --issue 123 --pr 456 --result done --reviewer codex \
  --review-reply .orchestune/tmp/task-123/review-reply.md \
  --read-evidence .orchestune/tmp/task-123/read-evidence.json
```

**ローカル CLI / サブエージェントレビューバックエンド（`review-backend`）**

GitHub App が未導入の環境や、`review-backend` に `"local-cli"`・`"subagent"`・`"auto"`（`wait_for_review.py` の Exit 20 または Exit 21 時にフォールバック。Exit 2・11・12・30 でのフォールバックは禁止）を設定している場合は、ローカルでレビューを実行し、`orchestune agent complete` に `--local-review-evidence` を渡します。

- **ローカル CLI（`local-cli`）**:
  ```bash
  orchestune review local --pr 456 --reviewer codex --output .orchestune/tmp/task-123/local-review-evidence.json
  ```
- **サブエージェント（`subagent`）**:
  ```bash
  orchestune review record-subagent --pr 456 --input .orchestune/tmp/task-123/subagent-review-input.json \
    --output .orchestune/tmp/task-123/local-review-evidence.json --reviewer subagent --expected-head <head_sha>
  ```
  （入力 JSON に `reviewed_head_sha` を含めるか、`--expected-head <head_sha>` の指定が必須です。）
- **ローカルレビュー証跡を用いた完了申告**（`--reviewer` は証跡に記録されたレビュアーと一致させる必要があります。例: `local-cli` なら `codex`、`subagent` なら `subagent`）:
  ```bash
  orchestune agent complete --apply --issue 123 --pr 456 --result done --reviewer <codex|subagent> \
    --review-reply .orchestune/tmp/task-123/review-reply.md \
    --local-review-evidence .orchestune/tmp/task-123/local-review-evidence.json
  ```

`orchestune review local` と `orchestune review record-subagent` はいずれも `reviewed_head_sha` と `diff_digest` を PR の HEAD に拘束してローカル JSON 証跡に記録します。修正コミットで HEAD が進んだ場合は、再度レビューを実行して証跡を再生成してから `orchestune agent complete` を実行してください。

rebaseやpushでHEADが変わった後は、古い証跡を付け替えず、新しいHEADをレビューし、そのHEADに対応するread証跡を再生成してください。`unknown` になった場合は、checkpoint、Issue Outcome、snapshotとGit objectの対応を調べます。既存parentへrequiredを導入する際は統合済み子のreceipt・Outcomeからsnapshotを復元できることを先に確認します。不足が残る場合は不足を解消するまで `advisory` のままにし、`unknown` をreadなしとみなしてはいけません。

**人間による2段階のスキップ方法**

1. **実行全体スキップ**: `--semantic-review-mode off`（設定キー `semantic-review-mode = "off"`、環境変数 `ORCHESTUNE_SEMANTIC_REVIEW_MODE=off`）を指定すると、第2層セマンティックレビューをオフにして統合を進めます。
2. **個別統合PRの明示スキップ**: `status:blocked-human-review` やエスカレーション（`escalated`）状態の統合PRに対し、コラボレーター権限を持つ人間が有効なJSONペイロードを含むoverrideコメント（`<!-- orchestune:semantic-review-override:v1 {"attempt_id": "<attempt_id>", "head_sha": "<head_sha>", "reason": "人間による確認完了"} -->`）をPRに投稿することで、試行を `skipped_by_human` に遷移させて安全に親ブランチへ確定・統合できます。

**第1層の責務分担**

| 担当 | 責務 |
| :--- | :--- |
| 開発スキル（レビューループ・Step 11） | 対話モードでは着手依頼の直後（claim前）に `orchestune review resolve-bot` の結果を記録し、PR作成後はその値で子PR上のレビューを実行する。後続ラウンドは投稿済みtriggerの担当を継承し、設定の再読込では切り替えない。指摘ごとにLLMの判断（`adopt` / `decline` / `already_addressed` / `needs_information` / `duplicate`）を判断表へ記録する。 |
| `orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <bot> --review-reply <file>` | PRのレビュー状態を取得し直し、判断表が現在の全指摘を網羅していること、`unresolved`が残っていないこと、`needs_information`と必須指摘（`adopt`）の`deferred`は最終巡（`MAX_REVIEW_ROUNDS`＝5巡以上）に限り、`evidence`がこのリポジトリのOPENなフォローアップIssue（PR・CLOSED・別リポジトリ・タスク自身は不可）を指す場合だけ許可されること（`required_deferred`として件数を記録。参照の取得に失敗した場合は`evidence_missing`）、レビュー対象SHAがPRのheadおよびローカルHEADと一致することを確認する。`verdict`・`reviewed_head_sha`・判断表のdigestをdone Outcome Recordへ保存する。不一致の場合はcompleteを拒否し（`review_evidence_invalid`・`review_head_mismatch`・`evidence_missing`）、何も投稿しない。`skip`は`verdict=skipped`として記録され、合格にはならない。 |
| Integrator | 保存済みの証跡を検証するだけで、レビュー自体は実行しない。 |

**合格条件（子ごと）**: 子Issueの最新のOutcome Recordが`result=done`かつ`verdict=pass`で、`head_sha`がマージ対象のコミットSHAと一致し、かつ`reviewed_head_sha`が同SHAと一致するか post-limit フォローアップ条件（`rounds >= 5`・非 null の `reviewed_head_sha`・`--post-limit-followup <N>` で検証済みの `post_limit_followup_issue`）を満たすこと。通常時はレビュー後のリベースやpushでSHAが変わるため再レビューが必要です。

**ゲートが統合を停止したとき**: 親ブランチは更新されず、子Issueのクローズも子ブランチの削除も行われません。**親Issue**が`status:blocked-human-review`へ遷移し、各子と理由を列挙したコメント1件（マーカー`<!-- orchestune:child-review-gate digest=… -->`）が付きます。同じ失敗の組み合わせは以降のサイクルで再コメントされず、ラベルが外れている場合に限り復元されます。ゲートは統合サイクルごとに再評価されるため、証跡が整えば同じ統合がそのまま進みます。このゲート自身は、親Issueの`status:blocked-human-review`を外しません（[status-labels.md](../status-labels.md)を参照）。

| 理由 | 意味 | 再開方法 |
| :--- | :--- | :--- |
| `legacy` | Outcomeにレビュー証跡がない（ゲート導入前に記録された） | 下記「再開」を参照 |
| `skipped` | レビューが明示的にスキップされた | 下記「再開」を参照 |
| `not_pass` | `verdict`が`pass`でない、または`result`が`done`でない | 指摘を解消してレビューを合格させ、下記「再開」を参照 |
| `sha_mismatch` | `complete`後に子のheadが動いた（リベース・push） | 新しいheadを再レビューし、下記「再開」を参照 |
| `absent` | 子IssueにOutcome Recordがない | 子について`orchestune agent complete`を実行する |
| `lookup_unknown` | 子Issueのコメント取得に失敗した（API障害等） | dispatchを再実行する（子側の対応は不要） |
| `integration_evidence_missing` | 統合証跡または子との対応がない | 統合証跡を復旧して再実行する |

**再開**

- **完了がhandoffされる前**（`complete`が拒否され、何も投稿されていない場合）: 原因（現在のheadの再レビュー、判断表の補完）を解消して`orchestune agent complete`を再実行します。証跡が記録され、次のサイクルで子が統合されます。
- **証跡が不足したままcompleteがhandoff済みの場合**（`legacy`・`skipped`・`not_pass`・`sha_mismatch`）: 同じclaimで`complete`を再実行しても証跡の追加・差し替えはできません。同一リクエストは保存済みの結果を再生するだけで、レビュー引数を変えたリクエストは`request_fingerprint_mismatch`で拒否されます。進める必要がある実行に限り、ゲートを明示的にOFFにして再開します（下記）。OFFはその実行の**すべての**子で検証を行わないため、レビュー証跡なしで受け入れる子に限って使ってください。
- **親Issueのラベルの解除（どちらの経路でも）**: ゲートは親Issueの`status:blocked-human-review`を外さないため、証跡を整えた、または受け入れた後に自分で外してください。再実行の前に外しても安全で、ゲートが再び統合を停止した場合は、同じコメントを重複投稿せずにラベルだけを復元します。再実行前に外さない場合は、統合の成功後、親Issueがクローズされる前に外してください。

**設定**: `--child-review-gate {required,off}`、設定キー`child-review-gate`、環境変数`ORCHESTUNE_CHILD_REVIEW_GATE`。既定値は`required`です。`off`はその実行のすべての子で検証をスキップし、警告を出力します。明示的なオプトアウトであり、自動で選ばれることはありません。

**移行**: このゲート導入前に投稿されたOutcome Recordにはレビュー証跡がなく、`legacy`として停止します。移行期間中は、(a) 進行中の子の統合が終わるまで明示的に`off`を指定する、または (b) 停止を前提に、まだhandoffされていない子は子PRで再レビューして`orchestune agent complete`を再実行し、すでにhandoff済みの子は (a) を使います。legacyの子の統合が済んだら`required`へ戻してください。

**第2層ゲートの移行と注意点**: 第2層セマンティックレビューは既定で `required` です。セマンティックレビューbotやワークフローが未導入のリポジトリでは、複数タスクの統合PRが `review_not_acknowledged` でエスカレーションします。未導入環境では `--semantic-review-mode advisory` または `--semantic-review-mode off` を指定して運用してください。なお、統合PRのCI検証はリポジトリの `ci-command`（ローカルCI）によって検証され、修正出力は一時ブランチ（`integration/semantic-fix/*`）へ安全に退避・昇格されます。トークン上限管理は本レイヤのスコープ外（未対応）です。

#### 応答しない第2層 reviewer への対応（#1436）

- **どの reviewer に依頼するか**: `semantic-review-provider = "claude"` / `"codex"` は明示指定です。`"auto"` はPATHにレビュー用CLIが片方だけあればその担当を使い、それ以外はdispatch targetから別ベンダーを選びます（`claude-cli`・`cloud-routine` → `codex`、`codex-cli`・`codex-cloud`・`agy-cli`・`grok-cli` → `claude`。汎用の `local` は `[reviewer_by_target]` に書かない限り解決できません）。この対応は `[reviewer_by_target]` で `reviewer-bot = "auto"` と共通に上書きできます。`issue_comment` で動くワークフローは常に**デフォルトブランチ**の定義で動くため、そこでワークフローや App が有効でない reviewer は応答しません。
- **早期停止**: 依頼から `semantic-review-ack-timeout-seconds` の間、reviewer の活動がなければ、`semantic-review-timeout-seconds` を待たずに `review_not_acknowledged` で停止します。PR と親 Issue の通知に、attempt・head・round・reviewer とその決まり方・依頼コメント・経過時間と期限・再開コマンドを載せます。通知は attempt と理由ごとに1回だけです。
- **`orchestune review`**（`--pr` は統合 PR）:
  - `orchestune review status --pr <PR> [--json]` は読み取り専用で、同じ情報をいつでも表示します。
  - `orchestune review retry --pr <PR> --reason "<理由>"` は停止した attempt を再開して reviewer に再依頼し、`orchestune review override --pr <PR> --reason "<理由>"` はこの head のゲートをスキップします。どちらも `--apply` を付けない限りマーカーの**プレビューだけ**で、`--apply` で1回だけ投稿します。理由が空、書き込み権限を持つ人間ではない実行者、head の移動、invalidated／終了済みの attempt、複数の open attempt、読めない state は拒否し、投稿の直前にも再検証します。override は人間の判断に限り、自動では使いません。
- **opt-in の再依頼**: `semantic-review-auto-retry = true` のとき、誰も応答していない依頼を `semantic-review-retry-backoff-seconds` 後に1回だけ繰り返します。再依頼にも独自の ack 期限があり、超えれば同じ停止になります。回数はその round・head で PR 上に既にある依頼の数なので、再起動や同時実行でも繰り返されません。別 bot への自動切替は未対応です。`semantic-review-provider` を変えたうえで `retry` を使ってください。

#### 無効化された第2層 attempt の後始末（#1440）

親ブランチが進む、または子の集合が変わると、runner は旧 attempt を `invalidated` として保存し、再利用しません。post-cycle はこの attempt を、再開できる段階に分けて片付けます（結果は semantic review レポートの `cleanup` リスト。プレビューは計画の報告だけです）。

1. **通知**: 旧 PR に1回だけコメントします。attempt・理由・構築時の base・現在の親ブランチ先頭・この attempt の head を示し、レビューとマージの対象外になったと伝えます。後続の有無は書きますが、PR 番号は推測しません。
2. **クローズ**: PR を閉じます（REST。冪等で、結果を読み戻します）。merged の PR は破壊的な清掃を止め、閉じた PR を再オープンすることもありません。
3. **後続の案内**: 同じ親に正当な置き換え attempt がちょうど1つ確定したら、旧 PR に別のコメントで1回だけ案内します。旧 PR が閉じられブランチが消えた後でも追記し、重複させません。候補が複数なら案内しません。
4. **ブランチ**: `integration/temp-parent-issue-<N>-<id>` を、信頼済みの `invalidated` 状態に記録された head を lease にして削除します。対象は、attempt ID から導いた名前が信頼済み state と一致し、本リポジトリ内で、PR が閉じており、他の open PR が使っていないブランチだけです。tip が進んでいる、fork、信頼できない state の場合は残します。

各段階は毎サイクル、通知コメント・PR の状態・リモートのブランチから導き直すので、どこで中断しても最初の未完了の段階から再開し、人が先に閉じた PR の取り残しブランチも回収します。旧 fix ジョブの停止を（ポーリングで）確認してから、semantic claim の下で書き込みます。失敗した段階は `failed` として報告され（post-cycle の phase は警告）、次のサイクルで再試行します。新しい attempt の作成は止めず、レビュー結果も変えません。status は `cleaned`・`planned`・`pending`（claim 保持中・ジョブ実行中・クローズ未確認）・`blocked`（merged・tip 移動・共有ブランチ）・`failed` です。

#### 最終統合PRの受け入れレビュー（advisory）

直属の全子Issueがクローズされ最終PRが用意されると、既定の `final-acceptance-review = "advisory"` はPR番号とhead SHAの組ごとに1件、レビューを依頼します。親・全子の条件と、最終PR本文と同じ子PR・レビュー結果、そのhead自身のCI結果をコメントに埋め込みます。レビュアーは `semantic-review-provider` と解決済みdispatch targetから選択します。Layer 1/2のモード、旧semantic環境変数、Fast-Pathとは独立しており、`semantic-review-trigger = "dispatch-target"` の場合も通常のPRコメントで依頼します。

設定は `--final-acceptance-review {advisory,off}`、`orchestune.toml` のトップレベル／`pyproject.toml` の `[tool.orchestune]` に置く `final-acceptance-review`（underscore表記も可）、または `ORCHESTUNE_FINAL_ACCEPTANCE_REVIEW` で指定します。優先順位はCLI > TOML > 環境変数 > 既定advisoryです。TOMLと環境変数の不正値は上位指定で隠れる場合も拒否し、`off` またはレビュアー未解決では投稿しません。

依頼の投稿はheadのCI完了を待ちますが、待機は投稿を見送ることで行います。head SHAのcheckが1件でも未完了（`waiting_for_ci / ci_pending`。未完了のcheck名は `pending_checks`）、またはcheckがまだ1件もない（`waiting_for_ci / no_checks`）間は投稿せず、次のDispatcherサイクルで再評価します。サイクルをブロックすることはありません。check一覧の取得失敗や不完全な `total_count` は `indeterminate / ci_status_unavailable` となり、やはり投稿しません。全checkが完了すれば結論にかかわらず投稿し、失敗したcheckも（advisoryのため）判断材料として埋め込みます。CI節にはcheckごとの名前・種別（`check_run` / `status`）・結論・URLを決定的な順序で載せ、名前と結論はエスケープし、URLは通常の `https://` のものだけを残します。依頼文はbotのsandboxでテストを実行させるのではなく、この結果を引用するよう求めます。CIのないリポジトリでは依頼が投稿されないため、`final-acceptance-review = "off"` を使ってください。他のcheckの完了後に作られるcheck（CodeQLの集約checkなど）は埋め込み一覧に含まれない場合があり、投稿後にCIを再実行しても同じheadへ再依頼はしません。

結果の待機・解析、修正、ラベル操作、マージのブロックは行いません。人間が最終マージし、親Issueは既存の条件でクローズします。ネストした `final_acceptance_review` reportには `posted`、`already_requested`、`waiting_for_ci`、`skipped_off`、`reviewer_unresolved`、`not_applicable`、`indeterminate`、`failed` と理由、取得済みのPR/head/comment識別子を記録します。関数の直接dry-runは `skipped_dry_run`、dispatch のプレビューはpostcycle全体を省略します。

条件は「受け入れ」または大小文字を区別しない「Acceptance」を含むレベル2～4のATX見出しから、同じか上位の次の見出しまでを抽出します。コード・引用・リスト内の見出しを除き、複数節、節なし、空の節を区別します。完成コメントはUTF-8で60,000 bytes以内とし、親の条件・CI結果と全子の識別情報・レビュー結果を確保したうえで、子の条件だけをIssue番号順に省略します。出典と省略通知を残し、必須情報だけで超過する場合は `indeterminate / payload_budget_exceeded` として投稿を見送ります。条件の欠落や省略を合格と見なすことはできません。

既存のmarkerがあればCIを読む前に `already_requested` とします。全ページのコメントと既存 `TrustContext` の作成者検証で、専用 `final-acceptance-review:v1` markerを照合します。信頼判定不明、取得失敗、古い子テーブル、head変更では投稿しません。投稿結果が不明なら即座に再送せず、次サイクルの全件取得で確認します。新しいheadでは再依頼しますが、条件文・設定・レビュアーだけの変更では再依頼しません。親ごとに単一writerで運用してください。`run_state_lock` 外のコメント確認は分散排他ではなく、marker削除後は重複防止の証跡も失われます。

投稿成功はbot起動を保証しません。現在の `claude.yml` はbot actorを `claude[bot]` かつ通常のreview-trigger marker付きに限定しており、本機能はそのmarkerを付けないため、Claude自身を含むbot投稿では起動しません。人間actorのメンションは起動対象です。Actionsの `GITHUB_TOKEN` によるコメントも通常の後続workflowを起動しません。起動可能なレビュアー・投稿主体を用意するか `off` を指定してください。bot許可方針の変更は別作業です。

### 2.6 統合実行の期限とtimeoutからの復旧

依存準備（`uv sync`）・CIコマンド・親Issue1件の統合サイクル全体に期限を設けています（#820）。7つの設定（`integration-*`と`max-integration-timeout-retries`）は[設定表](#設定ファイル-orchestunetoml-による詳細設定)にあります。専用のCLIフラグや環境変数はなく、`0`が「無期限」を意味することもありません。

**1サイクルの流れ**: 親単位の実行ロック（`worktrees/.locks/integration-parent-issue-<N>-execution.lock`。結果の記録まで保持）を取得 → 子を一時ブランチへマージ → 親Issueへ`reserved`イベントを保存して読み戻し → 依存準備とCIを各1回だけ実行 → timeoutなら管理下のプロセス群全体を停止し、マージ前SHAへrollbackして`HEAD`を確認し、`finished`イベントを記録します。サイクル期限は親のサイクル開始時に単調時計を1回読んだ値で、各段階は`min(段階の上限, サイクルの残り時間)`だけ待ち、期限後に新しい処理は始めません。停止・出力回収・rollback・記録は`integration-cleanup-timeout-seconds`の単一の予算を共有します。

| status | 意味 | 次の動作 |
| :--- | :--- | :--- |
| `execution_timed_out` | 段階がtimeout（または期限超過）し、停止とrollbackが**確認済み**。 | push・included付与・Issueクローズ・ブランチ削除は行わず、子Issueは`status:done`のままです（再投入は**しません**）。バックオフ（`integration-timeout-backoff-seconds`、次回は2倍）後のサイクルで、`max-integration-timeout-retries`まで自動再試行します。 |
| `execution_retry_exhausted` | 許可された最後の試行（既定で3回目）もtimeout。 | `terminal`イベントを保存し、**親Issue**を`status:blocked-human-review`へ送ります。ラベル更新が失敗してもCIは起動せず、ラベルと通知だけを再試行します。 |
| `execution_cleanup_failed` | 停止・rollback・`HEAD`確認・cleanup予算のいずれかを確認できない。 | worktreeと診断情報を**保持**（再利用・削除・回収しない）し、新しいCIを起動せず、親を人間確認へ送ります。 |
| `execution_indeterminate` | push/PRの書き込みがtimeoutして結果不明、履歴の読み取り失敗・不整合、予約や結果の保存を確認できない、または結果が未記録の過去の試行がある。 | 推測・再試行・リモートの巻き戻しは行わず、結果不明の書き込みは照合のため保持します。 |

通常の非ゼロ終了や起動失敗はtimeoutでは**ありません**。既存どおり（CI出力付きで子を再投入）に処理し、timeout回数へ加算も消去もしません。通常成功が確認できると現在のgenerationが閉じて回数が戻ります。回数は親Issueとgenerationに結び付き、run ID・タスク集合・CIコマンド・設定には依存しないため、ランナーの再作成や上限の引き下げで消えません。最終レポートとDispatcherの結果には、原因・対象・段階・設定上限と有効上限・試行・次回可能日時・停止/rollback/書き込みの確認状態・出力末尾が残ります。Dispatcherが再試行するのは`execution_timed_out`だけで、残る3つは人間確認の警告として扱います。

**holdや終端状態の解除（運用者の手順）**

1. そのrunのCIプロセスが残っていないことを確認し、保持されたworktree（`worktrees/integration-temp-*`）とリモートref（`parent/issue-<N>`、`integration/temp-*`）を点検します。結果不明の書き込みは、実際のrefと既存の統合証跡に照らして先に照合してください。
2. **親Issue**へ、理由付きの**reset**コメントを1件投稿します（実行主体、または`write`/`maintain`/`admin`権限のユーザー）。`generation`は現在のgeneration+1、`references`は過去のイベントコメントにあるterminalまたは未確定の`attempt_id`（GitHub上の試行を持たないholdなら`local-hold:<holdファイル名から.jsonを除いたもの>`）です。

<!-- orchestune:integration-execution:v1 -->
```json
{
  "parent_issue_number": 123,
  "generation": 2,
  "attempt_id": "reset-2026-01-01-ops",
  "event": "reset",
  "targets": [],
  "executed_at": "2026-01-01T00:00:00Z",
  "reason": "Processes, worktree and remote refs verified by <operator>",
  "references": "<attempt_id of the terminal or unconfirmed attempt, or local-hold:<hold file name without .json>>"
}
```

3. worktreeとholdの記録（`worktrees/.holds/<key>.json`）は運用者が削除します。holdは、resetで新しいgenerationが開かれるまで親の新しいCIを止め、自動では回収されません。

`status:blocked-human-review`を外すだけでは何もリセットされません。回数はラベルではなくイベントコメントに保存されているためです。

**保証と限界。** 待機は有界で、timeoutの再試行には停止の確認が前提です。Linux/macOSでは専用のsession/process groupで起動し（`SIGTERM`、最大5秒の猶予、`SIGKILL`）、Windowsでは suspended で生成してkill-on-closeのJob Objectへ割り当ててからresumeします（Job割り当てに失敗したらコマンドは実行しません）。出力は並行して有限の末尾バッファへ読み出し、回収待ちにも同じcleanup予算を使います。補助`git`/`gh`の呼び出しは直接の子プロセスのtimeoutだけで有界化され、スコープ内`git`のhook・SSH・credential helperが起こす子孫プロセスは所有も停止もしません。対象外: OSのプロセス生成APIと割り込み不能なカーネルI/O（厳密な壁時計上限は保証しません）、プロセスグループから意図的に離脱するPOSIXのdaemon、別ホストから同じ親への同時apply（GitHubコメントに原子的なcompare-and-swapはなく、競合を検出したら停止します）、そしてワーカーの`task-timeout-seconds`（別の実行予算で、Integratorを有界にはしません）。LinuxとWindowsはCIマトリクスで検証し、macOSはPOSIX実装を共有します。

---

## 3. 起動制御の既定値と移行（#1154）

起動制御の主軸は並行数 `max-concurrent`（既定`2`。対話型claimを含む`active_worktrees`の件数）です。
`max-launches-per-window` は既定で未設定となり、「1時間に1起動」には制限されません。未設定でも
起動履歴は記録され続けるため、後から`0`や正数を設定すると直近の起動が即座に判定へ反映されます
（短いwindowで刈り込まれた履歴は、windowを戻しても復元されません）。

従来の挙動（1時間に1起動・トークン集計1時間・タイムアウト無効）を維持するには、次の3つを明示します。

```toml
max-launches-per-window = 1
window-seconds = 3600
task-timeout-seconds = 0
```

`max-launches-per-window`を明示して`window-seconds`を省略すると「2時間あたり」に変わります。
`window-seconds`は`max-tokens-per-window`の集計、aging正規化、起動履歴の保持にも使われます。
上限`0`は新規起動だけを止める設定で、GC・タイムアウト・ラベル同期は止まりません。完全に止める場合は
dispatch自体を止めてください。

### 外部実行は停止を確認するまで枠を保持

外部（クラウド）実行の枠を解放するのは、provider が当該実行の再開不能な終端状態を返した場合、または
unknown に対して同じ実行世代の有効な操作者停止確認 receipt がある場合です。
PR/Outcomeの完了判定（MERGED/closed PR、handoff-ready）は成果物の状態であり、クラウド側の実行が
まだコードを実行し得るかの証拠ではありません。実行中・状態不明・未対応・状態取得失敗の場合、GCは
`active_worktrees`と実行ハンドルを保持し、Issueを`status:blocked-human-review`へ送って自動再投入しません。
これはタイムアウト、`status:in-progress`除去に伴う古い台帳エントリの後始末、完了回収のすべてに適用されます。
成果物の完了（マージ済みPRやOutcome）を検出したが停止を確認できない場合は、完了結果のラベルを変えず、
枠を保持している理由をIssueへコメントします（理由が変わったときだけ再投稿します）。
現在、停止状態を返せるのはCodex Cloudのみです（`codex cloud list`の`ready`・`applied`・`error`を停止、
`pending`を実行中と扱います）。それ以外の外部ターゲット（Cloud Routine等）は、操作者の停止確認がなければ終了後も保持されます。
クラウド側の実行状態と成果物を確認し、必要なら停止して、上記の停止確認付き `recover` を使ってください。

---

## 4. ディスパッチ状態（`orchestune status`）

`orchestune status` は、現在の active worktree について、既存の表示状態に加えて同じ案内を出します。対象は snapshot に載る active worktree だけです。`blocked` ラベルだけでは依存待ちとは断定しません。ラベル取得の失敗や期限切れキャッシュは根拠の状態として示し、自動再開・停止済み・完了は断定しません。dispatcher の稼働は観測しないため、queued などは条件付きの可能性として示します。

`--watch` で詳細が画面に収まらないときは、対象と要対応の有無を残し、詳細の入口として `orchestune status` を示します。TTY でも plain でも案内の意味は同じです。status に JSON 出力は追加しません。

### 親ダッシュボード

`orchestune status -p <N>` または `orchestune status --parent-issue <N>` は、`--dispatch-report` を付けないとき、その親の最新 `result.json` を自動検出し、子 Issue の進捗、稼働中セッション、統合状態、次の操作を表示します。`--report-dir` は任意です。省略すると設定のレポートディレクトリを使い、設定が無ければ `.orchestune/reports/dispatch` を使います。`--watch`（または `-w`）と併用でき、GitHub API から取得する子 Issue と統合試行の情報は 30 秒 TTL キャッシュで更新します。取得に失敗して期限切れキャッシュを使った場合は `stale`、キャッシュも無い場合は `unavailable` として表示します。

```text
orchestune status -p 100
orchestune status -p 100 --watch
```

`--watch` で詳細が画面に収まらないときは、親の要約、要対応、詳細の入口 `orchestune status -p <N>`、更新フッターを残します。読み取り専用です。status に JSON 出力（`--json`）はありません。

### 親統合の最後の観測

`orchestune status --parent-issue <N> --dispatch-report <result.json>` は、dispatch が保存した一つの結果ファイルから、その親の統合停止理由と次の操作を表示します。結果ファイルは dispatch の stdout に出る `report saved:` の絶対パスです。`--report-path` を省略したときの既定は `.orchestune/reports/dispatch/parent-<N>/<run-id>/result.json` です。

```text
orchestune status --parent-issue 100 --dispatch-report .orchestune/reports/dispatch/parent-100/<run-id>/result.json
```

`--dispatch-report` は `--parent-issue` と同時に指定し、`--watch` とは併用できません。`--parent-issue` だけ、または `--parent-issue` と `--watch` は親ダッシュボードです。親を指定しない `orchestune status` と `orchestune status --watch` は active worktree の表示のままです。

この表示は最後の観測です。経過時間だけでは再試行済みや解消済みとは判断しません。active worktree が無くても結果ファイルだけで判断します。子 Issue 番号、対象 SHA、統合 PR、次回可能日時が記録に無ければ、表示もしません。preview、別の親、別のリポジトリ、旧形式、未知の版、破損、統合未実行、対象外の理由は「現在の状態は不明」とし、その親の apply 結果を確認するよう案内します。読み取りは Issue を更新せず、復旧もワーカー起動も状態保存もしません。

---

## 5. 人手レビュー停止のトリアージ（`orchestune status --detail`）

`orchestune status --detail`（`-d`）は、オープンかつ `status:blocked-human-review` の Issue コメントに現れた既知マーカーを分類し、原因カテゴリと推奨復旧コマンドを表示します。読み取り専用であり、Issue、ラベル、コメントは変更しません。

```bash
orchestune status --detail
orchestune status -d -p 100
orchestune status --json
orchestune status -p 100 --json
```

`-p`（`--parent-issue`）を指定した場合は親ダッシュボードに詳細トリアージを追加表示し、未指定の場合はリポジトリ横断で `status:blocked-human-review` Issue のトリアージを表示します。`--json` はカテゴリ別合計（`totals`）と Issue ごとの推奨コマンド（`issues`）を JSON で出力します。`--detail` および `--json` は `--watch` や `--dispatch-report` と併用できません。一覧やコメントの取得失敗、コメント本文の型の異常、一覧が 1,000 件に達したときは終了コード 1 で終了します。
