# ローカル自律実行と起動コンテキスト

[English](../../en/usage/local-and-context.md) | [日本語](local-and-context.md)

`orchestune local` および `orchestune agent context` の詳細リファレンスです。[使用方法とコマンドリファレンス](../usage.md)へ戻る。GitHub Issue / PR 連携の設定は[セットアップガイド](../setup.md)を参照してください。

---

## 1. ローカル自律実行 (`orchestune local`)

`local` サブコマンド群は、GitHub設定やリモートリポジトリなしで、単一タスクの計画・承認・実装・検証・別セッションレビュー・採用判断をローカル完走できる機能です。

`status` と `result` の人向け表示、および `start` / `resume` のテキスト出力は、workflow next と同じ案内を出します。承認 digest、作業ツリー digest、attempt ID が無い操作はコマンドにしません。停止未確認では、プロセスと成果物の確認を先に示し、確認前の `--confirm-stopped` は実行可能なコマンドにしません。`--json` にはこの案内を混ぜません。

### CLI 構文 (Grammar)

```text
orchestune local start [--request TEXT | --request-file FILE] [--repo PATH] [--agent claude|codex] [--ci-command TEXT] [--json]
orchestune local status [ID] [--repo PATH] [--verbose] [--json]
orchestune local resume [ID] [--repo PATH] [--approve-plan DIGEST] [--confirm-stopped ATTEMPT_ID] [--confirm-worktree DIGEST] [--request-file FILE] [--ci-command TEXT] [--json]
orchestune local result [ID] [--repo PATH] [--json]
orchestune local result [ID] --decision keep|adopted [--repo PATH] [--json]
```

- `--repo`: 対象リポジトリのパス（既定はカレントディレクトリ `cwd`）。
- `--request`: 依頼文を直接指定します。`--request-file` との同時指定不可。空白のみ、UTF-8でない、UTF-8で1MiBを超える入力は、エージェント起動前に拒否されます。
- `--request-file`: タスク依頼文のファイルパス。UTF-8 strict、最大1MiB、空・読取不能・ディレクトリは終了コード1。`--request` との同時指定不可。※作業ツリーをクリーンに保つため、リポジトリ外（例: `../local-request.txt`）または無視設定されたパスに配置してください。
- `--request` と `--request-file` の両方を省略した場合: 対話 TTY では依頼文を1行で入力するプロンプト（`依頼を入力してください (1行): `）が出ます。非対話実行では標準入力を読まずに終了コード1で失敗します。プロンプトでの EOF は終了コード1、`Ctrl+C` は終了コード130です。
- `ID`: ジョブを一意に識別する32桁のhex文字列（`--confirm-stopped` の ATTEMPT_ID も32桁hex）。完全な32桁の ID は `start` の出力、`orchestune local status --verbose`、または `orchestune local status --json` から取得できます（`status` 一覧の8文字表示は表示専用でありプレフィックス指定はできません）。
  - **複数ジョブの選択**: `ID` を省略して `status` を実行すると未クローズのジョブ一覧（`<8文字ID> | phase=<p> | reason=<r> | next=<cmd> | <summary>`）を表示し、`--verbose` で各ジョブの詳細状態を表示します。`resume` / `result` で `ID` を省略した場合、対話 TTY では未クローズが1件なら自動選択・複数なら `番号を選択してください [1-N]: ` で選択でき、非対話モードでは常に32桁の `ID` 明示指定が必要となり終了コード1で失敗します。
  - 判断の記録（`--decision`）により未クローズ一覧から外れるため、終了したジョブの再表示は明示の `ID` で行います。
- `DIGEST`: 計画または作業ツリーの承認・確認用64桁hexダイジェスト（SHA-256）。別ジョブ ID のダイジェストは拒否されます。
- `--ci-command`: shell構文を解釈せず直接引数リストへ展開する検証コマンド。Windows環境ではフォワードスラッシュとクォート（例: `"./scripts/local-ci.ps1"`）を案内します。
- `--confirm-stopped`: 中断したプロセスの停止確認ID。他の変更フラグとは同時指定不可。
- `--approve-plan`: `--request-file` や `--ci-command` との同時指定不可。`--confirm-worktree` とは対象ダイジェストが現在と一致する場合のみ併用可能。
- `--json`: 機械可読な JSON（`{"schema_version": 1, ...}`）を出力します。

### 終了コード表 (Exit Codes)

| 操作 / 結果 | 終了コード |
| :--- | :--- |
| `start` / `resume` で `ready` に到達、または `reason=approval_required`（または `None`）の `planned` | `0` |
| `start` / `resume` で `ci_missing`、規律不整合/未検証、`needs_attention`（検証失敗、予算枯渇等） | `1` |
| `TrialError`（未知・曖昧な ID、不正な入力やダイジェスト、実行中競合、エージェント利用不可、状態破損、ベース変更、`--decision` 拒否等）および `internal_error` | `1` |
| CLI 引数・フラグ構文エラー（`argparse`） | `2` |
| 実行中断として保存された `reason=interrupted`、または対話プロンプト待ちでの `Ctrl+C` | `130` |
| `status` / `result` の正常表示（ジョブが `needs_attention` の場合も表示成功として `0`） | `0` |
| `result --decision` の記録成功 | `0` |

### 対話・非対話フロー
- **対話モード** (`sys.stdin.isatty() and sys.stdout.isatty()`):
  `--request` と `--request-file` のどちらも指定がない場合、依頼文はプロンプト `依頼を入力してください (1行): ` から1行読み取ります。プロンプトでの EOF は終了コード1、`Ctrl+C` は終了コード130です。
  計画生成後、`phase=planned` かつ `reason=approval_required` の場合に確認プロンプトが表示されます:
  `この計画で実装しますか？ [y/N]: `
  `y`（または `yes`）と入力すると直ちに計画ダイジェスト付きで実装・検証・レビューを開始します。`N`・Enter・EOF の場合は `planned` 状態を保持して終了コード0で復帰します。
- **非対話モード**:
  `start` で `--request` と `--request-file` の両方を省略すると、標準入力を読まずに終了コード1で失敗します。
  計画生成後、入力を求めず `planned` 状態を保存して終了コード0で復帰し、再開コマンドを表示します:
  ```bash
  orchestune local start --request "小さな変更を追加する" --repo .
  orchestune local resume <ID> --repo . --approve-plan <DIGEST>
  orchestune local result <ID> --repo .
  ```

### 検証失敗・中断・作業ツリー変更からの再開
検証失敗またはレビューで修正要求が出た場合、ジョブは `needs_attention` 等に留まり、**採用候補としては表示されません**（`ready_is_current` は `false`、`effective_phase` は `ready` 以外になります）。

1. **状態と失敗理由の確認**:
   ```bash
   orchestune local status <ID> --verbose
   ```
2. **停止確認またはDirty Worktreeの確認（必要な場合）**:
   - **プロセス中断**: 前回の実行が異常終了した場合やコントローラが停止した場合、まず停止確認を記録します:
     ```bash
     orchestune local resume <ID> --confirm-stopped <ATTEMPT_ID> [--repo <PATH>]
     ```
     これにより停止確認レシートが保存され、pending attemptが解除されて安全に `needs_attention` で待機します（エージェントや検証コマンドは起動しません）。
   - **dirty作業ツリー**: 分離worktree内に未コミット変更がある場合、変更状態を確認・承認します:
     ```bash
     orchestune local resume <ID> --confirm-worktree <WORKTREE_DIGEST> [--repo <PATH>]
     ```
     これにより `approved_worktree_digest` と `approved_index_digest` が保存され、処理を実行せずに待機します。
3. **実行の再開**:
   原因解消後（必要に応じて `--ci-command` や `--request-file` を指定）、`resume` を実行してチェックポイントから実装・検証・レビューを再開します:
   ```bash
   orchestune local resume <ID> [--repo <PATH>]
   ```

### 予算制御 (Budget Constraints)
無限ループや過剰なAPI消費を防ぐため、ジョブごとに有限の予算が設定されています:
- 実装・修正サイクル: 最大3回まで。
- レビューサイクル: 最大3回まで。
上限に達した場合は `phase=needs_attention`、`reason=budget_exhausted` となり停止します。

### `keep` と `adopted` の意味と手動採用手順
`orchestune local` が作成した変更は隔離ブランチ `orchestune/local/<ID>` 上にのみ存在し（worktree は `.orchestune/local/worktrees/<ID>/{impl,review}`、状態は `.orchestune/local/jobs/<ID>/state.json`）、元のブランチは自動変更されません。

- **`adopted`**: 隔離ブランチ `orchestune/local/<ID>` を元のブランチへ手動マージしたことを記録します（元のブランチの `HEAD` が隔離ブランチ先端を含んでいる必要があります）。
- **`keep`**: 元のブランチへマージせずにジョブを終了し、`orchestune/local/<ID>` ブランチと成果物を後から参照・取り込みできる状態で保持します。

```bash
# 1. 元のリポジトリがcleanかつbaseであることを確認
git -C "<source_root>" status

# 2. ローカルブランチを手動でff-onlyマージ
git -C "<source_root>" merge --ff-only "orchestune/local/<ID>"

# 3. 採用判断を記録してジョブを安全にクローズ
orchestune local result <ID> --decision adopted --repo "<source_root>"

# （取り込まずに成果物だけ保持してクローズする場合）:
orchestune local result <ID> --decision keep --repo "<source_root>"
```

GitHub Issue / PR や複数タスクの DAG 連携に進む場合は[セットアップガイド](../setup.md)を参照してください。

---

## 2. 起動コンテキスト（`orchestune agent context`）

`orchestune agent context` は、ローカル索引を再構築して JSON で書き出します。`--apply`、`--no-apply`、`--dry-run` は無いので、冒頭のプレビューと適用の早見表には入れません。対話セッションへ自動では渡しません。dispatch が worktree に書く `context.json` とは別の経路です。

### 再構築と書き出し

```bash
orchestune agent context rebuild --repository OWNER/REPO --issue 7
orchestune agent context export
orchestune agent context export --issue 7
```

`--db` の既定は、どちらのサブコマンドも `.orchestune/context-index.sqlite3` です。`rebuild` には `--repository` と、`--parent-issue`、`--issue`（繰り返し可）、`--since` のいずれかが必要です。セレクタが無いときは終了コード 2 です。取得または書き込みに失敗したときは終了コード 1 です。取得に失敗したときは索引の置き換えを呼ばないので、既存ファイルは残ります。`--indexed-at` を省くと、実行時の UTC 時刻を使います。`--max-pages` は 1 以上です。

`export` は、公開済みの索引を JSON で標準出力へ出します。`--issue <N>`（必要に応じて `--parent-issue`、`--tier2-limit`、`--max-bytes`、`--repository`）を指定すると、対象 Issue の Tier 1〜3 を同じ構成・予算ルールで絞り込んだ JSON を書き出します。ファイルが無い、または読めないときは終了コード 0 のまま、`status` は `unavailable`、`artifacts` は空です。壊れたファイルは `<db>.corrupt.<ナノ秒>` へ移します。

### Tier 1〜3

予算は UTF-8 bytes です。トークナイザのトークン上限は保証しません。

| 層 | 内容 | 収まらないとき |
| :--- | :--- | :--- |
| Tier 1 | 子 Issue の目的、受け入れ、footprint、symbols。親の目的と受け入れ。直接依存の確定した成果 | 検索順位では落とさない。索引を経由せず、正本から読む |
| Tier 2 | ローカル索引に対する BM25。対象 Issue 自身は除く。上位から、予算に入る件数だけ残す | 末尾から落とす。0 件でもよい |
| Tier 3 | 残した Tier 2 の出典 URL | 本文と diff は注入しない |

```text
context_status: ready | over_budget | unavailable
tier2_status: ready | reduced | unavailable | empty
reduction_reason: tier1_exceeds_budget | tier2_tail_dropped | null
Tier 2 missing: tier2_status=unavailable, hits=0, Tier 1 kept
defaults: tier2_limit=3 local_bytes=32768 cloud_bytes=8192
tier2: exclude target issue; min_score=1.0; min_score_ratio=0.5
acceptance: standard heading, then fallback heading, then checklist outside fences and Footprint
```

受け入れは、定型見出し（`受け入れ条件` など）を先に使う。それが空のときは、`期待される挙動` や `設計案・実装アプローチ` などの代替見出しを使う。どちらも無いときは、コードフェンスと `Footprint` を除いた Markdown チェックリスト行を使う。どれも無いときは空のままにし、目的は複製しない。

Tier 2 は対象 Issue 自身を検索前に除く。残ったヒットは絶対スコア 1.0 未満、および最高スコアの 50% 未満を落とす。該当が 0 件のときは `tier2_status` が `empty` であり、索引の欠損とは別です。

### 縮退

- `over_budget`: Tier 1 だけで予算を超えます。`reduction_reason` は `tier1_exceeds_budget` です。Tier 1 は切らずに残し、Tier 2 は空にします。
- `unavailable`: Tier 1 を読めません。Tier 1 は空になり、dispatch はこれまでの起動文のまま進めます。必須入力を取れた成功には数えません。
- Tier 2 の索引が無い、壊れている、または検索に失敗したときは、上の `Tier 2 missing` のとおり 0 件に縮退します。Tier 1 が予算に収まるときは `context_status` は `ready` のままです。索引が読めて該当が 0 件のときは `tier2_status` が `empty` であり、索引の欠損とは別です。
- 予算に収めるための末尾削減は、`tier2_status` が `reduced`、`reduction_reason` が `tier2_tail_dropped`、`context_status` が `ready` です。

対話実行では、実装の前に `orchestune agent context export --issue <issue_number>` の JSON を読みます。dispatch が書く `context.json` の代わりにはしません。`orchestune agent claim`、依存の完了、stale-read ゲートはこれまでどおり使います。

---

## 3. 対話的な設定管理（`orchestune config`）

TOML キーを手書きせずに、リポジトリの `orchestune.toml` を対話形式で作成・編集できます。

```bash
# 新しい orchestune.toml を対話形式で作成
orchestune config init

# 既存の orchestune.toml を対話形式で編集
orchestune config edit
```

`init`・`edit` 共通で以下のオプションを指定できます。

- `--project-dir <path>`: 対象リポジトリのディレクトリ（省略時は最寄りの Git ルート、見つからない場合はカレントディレクトリ）。
- `--tui` / `--no-tui`: Textual TUI を起動する（`orchestune[tui]` が必要）、または標準の行単位プロンプトを強制する。
- `--lang {ja,en}`: TUI モードの表示言語（`ja` または `en`）。

---

## 4. 一時セッションディレクトリの作成（`orchestune agent scratch`）

実装計画・PR 本文・レビュー返信・検証ログなどの一時成果物を格納するため、`.gitignore` 対象の一意なディレクトリ（`.orchestune/tmp/<artifact>-<issue_or_task>-<UTC timestamp>-<random>/`）を作成します。

```bash
orchestune agent scratch create planning my-task
orchestune agent scratch create task 123 --project-dir /path/to/worktree
```

- `artifact`: 成果物カテゴリ（例: `planning`, `task`, `pr`）。
- `issue_or_task`: Issue 番号または短いタスクスラッグ。
- `--project-dir <path>`: 対象プロジェクトまたは worktree のディレクトリ（省略時はカレントディレクトリの Git ルート）。
