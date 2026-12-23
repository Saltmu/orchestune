# セットアップガイド

[English](../en/setup.md) | [日本語](setup.md)

> **ドキュメント構成**: [クイックスタート](quickstart.md)（5分で試す） | [Operator Guide](operator-guide.md)（日常運用・トラブルシューティング） | **Reference**（**セットアップガイド（本ページ）** / [使用方法とコマンドリファレンス](usage.md)）

Orchestuneのインストール、AIアシスタントへのスキル登録、クラウド実行環境・ローカルCLI・GitHub Actions定期実行の設定手順を説明します。

---

## 0. 導入要件（Prerequisites）

Orchestuneは、標準的な開発手順に沿ってエージェントが実装し、CIと子レビュー証跡ゲート（既定有効）を通過した子タスクを自動統合する前提で設計されています。導入前に以下を確認してください。

1. **(a) 開発規律を定義したファイルまたはワークフロー用スキルが存在すること**: `AGENTS.md` / `CLAUDE.md` などの規律文書、またはカスタム開発スキルを用意します。未整備の場合は `orchestune skills install --target all --scope project`（§2）で汎用の `workflow-template` が自動導入され、既存文書に `orchestune agent complete` が欠けている場合は既存ファイルを保持したまま追記提案が出力されます。
2. **(b) 自動マージを信頼できる品質ゲート（CI）があること**: 子タスク単位の人手レビューゲートはありません。既定の `child-review-gate = "required"` が統合前に `verdict=pass` のレビュー証跡（統合対象SHA一致）を検証します（[Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート) / [アーキテクチャ](architecture.md)）が、最終的な機械的正当性はCIに依存するためスモークテストのみでは不十分です。
3. **(c) `ci-command` にリポジトリ固有のCIエントリポイントが設定されていること**: `orchestune.toml` トップレベルまたは `pyproject.toml` の `[tool.orchestune]` に `ci-command = "make ci"` 等を設定します（`--ci-command` CLIオプションはなし）。未設定時は `scripts/local-ci.sh`（POSIX）/ `scripts/local-ci.ps1`（Windows）がある場合のみ既定値が使われ、それ以外は `--apply` 実行前に終了コード `2` で停止します。Windowsパスはスラッシュ区切り（`"./scripts/local-ci.ps1"`）または配列形式（`["powershell", "-File", ".\\scripts\\local-ci.ps1"]`）で指定してください。`orchestune agent complete` はプライマリチェックアウトの設定を読み、worktreeで実行して証跡を記録します。

導入可否は `orchestune doctor --execution-mode local`（GitHub認証も確認する場合は `--online`）で一括診断できます。`orchestune-readiness` の事前チェックのみ省略したい場合は設定ファイルで `skip-readiness-check = true`（既定: `false`）を指定してください（`doctor` や `dispatch` の事前検査は有効のままです）。

### 設定ファイルの作成・編集

プロジェクト固有の `orchestune.toml` はローカル設定や機密値を含み得るためGit管理外とし、共有変更は `orchestune.toml.example` で管理してください。

- **対話ウィザード（推奨）**:
  ```bash
  orchestune config init                              # 新規作成（pyproject.toml の [tool.orchestune] を移行）
  orchestune config edit                              # 既存設定の編集
  orchestune config init --project-dir /path/to/repo  # 対象ディレクトリ指定
  ```
  保存時は `orchestune.toml` が `pyproject.toml` より優先されます。`.orchestune/config-write.lock` で排他制御し、更新時は `orchestune.toml.bak.<UTC>.<uuid>` を作成して原子的に置換します（競合時は終了コード `3`、`Ctrl+C` は `130`）。
- **手動コピー**:
  ```bash
  cp orchestune.toml.example orchestune.toml
  ```
  ```toml
  ci-command = "make ci"
  ```

### Stale-Read Gate

`stale-read-gate` は完了時に記録したファイル読み取り履歴と統合時の変更を比較します。既定の `advisory` は候補やカバレッジ不足を報告するのみで統合要件を変えず、`off` はスキップ、`required`（`semantic-review-mode = "required"` かつ第2層有効時のみ）は未知入力・カバレッジ不足・未解決候補がある場合に親ブランチ更新を停止します。

```toml
stale-read-gate = "advisory" # advisory / required / off
```

既存の親を `required` へ切り替える前に、過去の子統合分のスナップショットを再構築できるか確認してください（欠落履歴は `unknown` 扱い）。手順と `complete --read-evidence` 形式は [Dispatch & Integration §2.5](usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート) を参照してください。

### 複数EPIC実行の設定契約 (`max-active-epics`)

`max-active-epics` は同時に実行対象とするEPIC数の上限です（1以上の整数、既定値: `1`）。未指定および `1`（共有管理対象外）では既存の直列モードと `stale-read-gate = "advisory"` 既定値を維持します。`max-active-epics` が `max-concurrent` を超えても設定単体ではエラーになりません（Worker上限は `max-concurrent` で制限）。

```toml
# max-active-epics = 1 # 1以上の整数。2以上は安全条件と必須能力が必要
```

`max-active-epics >= 2` を有効化する際は、以下すべてが必須です（不足時は Worker 起動前に fail-closed で拒否し、暗黙の直列フォールバックや警告通過は行いません）。

- `stale-read-gate = "required"`、`semantic-review-mode = "required"`、かつ第2層セマンティックレビュー有効（`ORCHESTUNE_SEMANTIC_REVIEW != "0"`）
- C6a（`SUPPORTED`）、C6b、C7、C8b の成立（C8b 未完成時は並行実行不可）
- 旧クライアント・直列経路の排除（§4.6）および既存予約・反映状態の照合完了
- 共有管理状態（モード、予約プロトコル世代、実効設定世代、上限、`stale_read_gate`）との一致（別端末による緩和・旧プロトコル・世代不一致は拒否）

直列復帰時は新規配分を停止し、未確定予約・反映待ち・結果不明・未確定証跡・未解消競合・所有権がすべて維持・照合できた後にのみ新世代へ切り替えます。

---

## 1. インストール方法

既存プロジェクトへのGitHub連携導入には Python 3.12+、uv、認証済み GitHub CLI（`gh auth status`）が必要です。`orchestune local` によるローカル自律実行ではGitHub CLI・認証は不要です（[ローカル自律実行のセットアップ](#ローカル自律実行のセットアップ)参照）。

### GitHub認証とトークンの要件

- `gh auth login` または PAT でのユーザー認証を推奨します（`GET /user` とリポジトリコラボレーター情報によりPRリンク通知の送信元信頼性を検証するため）。
- `GITHUB_TOKEN` や GitHub App トークンでは `GET /user` が使えず `identity_unresolved`（縮退モード）となり、通知確認やIssueクローズが遅延します。
- **必要なスコープ**: `repo`（Issue/PR/ブランチ操作）、`read:org`（Organizationリポジトリでコラボレーター確認を行う場合）。

### 別プロジェクトでの利用

```bash
uv tool install "orchestune==<RELEASE_VERSION>"   # 推奨
# または pipx install "orchestune==<RELEASE_VERSION>" / uv add --dev orchestune
```

Windows（NT/10/11）もネイティブ対応しています（`msvcrt` ファイルロック、開発・ローカルCI用 `.\scripts\setup-git-hooks.ps1` / `.\scripts\local-ci.ps1`、詳細は [CONTRIBUTING.md](../../CONTRIBUTING.md)）。

### 2-CPU Linux VM 向け自動セットアップ（`scripts/setup-vm-env.sh`）

```bash
./scripts/setup-vm-env.sh              # 依存関係を冪等に検証・導入
./scripts/setup-vm-env.sh --check-only # 読み取り専用チェック（準備完了: 0 / 未導入あり: 1）
```

`uv sync`、SHA-256検証済み Node.js（`package.json` の `engines.node` 一致）、Quint（`./scripts/quint-check.sh`）、Git pre-commit フックと `gitleaks`（`./scripts/setup-git-hooks.sh`）、`gh` 認証確認を実行します。`ORCHESTUNE_NODE_VERSION`（既定 `v24.21.0`）、`ORCHESTUNE_NODE_DIST_BASE`、`ORCHESTUNE_NODE_LIB_DIR`、`ORCHESTUNE_NODE_BIN_DIR` で上書き可能です。

---

## 2. エージェントへのスキル配布と管理

対象リポジトリのルートで `orchestune skills install --target all --scope project` を実行し、標準スキル（`orchestune`, `orchestune-provision`, `orchestune-dispatch`, `orchestune-worker`, `orchestune-readiness`）を配布します。

| エージェント | プロジェクトスコープ | ユーザースコープ |
| :--- | :--- | :--- |
| **Codex CLI** | `.agents/skills/` | `~/.agents/skills/` |
| **Antigravity IDE** | `.agents/skills/` | `~/.gemini/config/skills/` |
| **Antigravity CLI** | `.agents/skills/` | `~/.gemini/antigravity-cli/skills/` |
| **Claude Code** | `.claude/skills/` | `~/.claude/skills/` |
| **Grok CLI** | `.grok/skills/` | `~/.grok/skills/` |

> [!NOTE]
> Codex・Antigravity IDE/CLI はプロジェクトスコープで `.agents/skills/` を共有し、重複コピーは自動排除されます。Grok CLI は `~/.agents/skills/` と Claude Code スキルも参照するため、Grok のみに配布したい場合は `--target grok` を指定してください。

### スキルのインストール（`orchestune skills install`）

```bash
orchestune skills install --target all --scope project --dry-run  # プレビュー
orchestune skills install --target all --scope project            # プロジェクト配布（チーム共有推奨）
orchestune skills install --target all --scope user               # ユーザーグローバル配布
orchestune skills install --target codex --scope project          # 特定エージェントのみ
```

プロジェクトスコープのスキルはGitコミット可能です（`.orchestune-installer/` のロック/状態ファイルはgitignore維持）。

- **開発規律未整備時の自動オンボーディング**: `--scope project` 実行時、開発規律文書（`AGENTS.md` / `CLAUDE.md` / `.agents/AGENTS.md`）もカスタム開発スキルも無ければ `workflow-template` を自動導入します。既存文書に `orchestune agent complete` が無い場合は既存ファイルを保持したまま追記提案を出します（`--with-workflow-skill` / `--no-workflow-skill` で制御可、`--scope user` では不可）。

### スキルの管理と検査・スクラッチ作成

```bash
orchestune skills status --target all --scope project
orchestune skills update --target all --scope project
orchestune skills uninstall --target all --scope project
orchestune skills doctor --target all --scope project --offline
```

> [!TIP]
> 従来の手動シンボリックリンク/コピーから移行する場合は `orchestune skills install --target all --scope user --migrate-legacy` を実行してください。

計画・分解・レビューの一時ファイル置き場には `orchestune agent scratch create plan <issue_or_task>` を使用します（`.orchestune/tmp/` のgitignore登録を自動検証してパスを出力）。

---

## 3. Claude Code Cloud Routine のセットアップ手順

> [!NOTE]
> GitHub Actions環境（`GITHUB_ACTIONS=true`）では `--dispatch-target` 省略時に `cloud-routine` が自動選択されます。

> [!IMPORTANT]
> 起動前にタスクブランチを `origin` へ push して到達確認を行うため、Actions等のGit認証には **`contents: write`** 権限が必要です（既定の `contents: read` では失敗し、`status:blocked` になります）。

1. [claude.ai/code/routines](https://claude.ai/code/routines) で「New routine」を作成（本文は簡易説明で可）。
2. 「Repositories」に対象GitHubリポジトリを追加し、「Select a trigger」→「Add another trigger」で **API** トリガーを追加して保存。
3. 表示URL（`.../routines/<routine_id>/fire`）から `routine_id` を控え、「Generate token」でAPIトークンを発行。
4. 環境変数（Actionsの場合はSecrets）に設定:
   ```bash
   export ORCHESTUNE_ROUTINE_ID="<routine_id>"
   export ORCHESTUNE_ROUTINE_TOKEN="<token>"
   ```

> [!NOTE]
> `cloud-routine` はルーチンの既定push制限に合わせ、ブランチ名を自動で `claude/issue-<Issue番号>-<subtask_id>` にします（制限解除不要）。

---

## 4. Codex Cloud のセットアップ手順

`--dispatch-target codex-cloud` は Codex CLI 経由で Codex Cloud environment にサブタスクを投入します。

1. [Codex Cloud](https://chatgpt.com/codex) でリポジトリを接続し environment を作成。
2. ローカルの `codex` CLI を同じ ChatGPT アカウントで認証。
3. environment ID を環境変数またはオプションで指定して実行:
   ```bash
   export ORCHESTUNE_CODEX_CLOUD_ENV="<environment_id>"
   orchestune dispatch --apply --dispatch-target codex-cloud
   # または --codex-cloud-env "<environment_id>"
   ```

投入前にブランチを `origin` へ push し、`codex cloud exec --env <environment_id> --branch <branch>` を非対話実行して実タスクID/URL・PR/Outcome Recordで完了判定します（ID未設定時は警告の上ダミー起動へフォールバック）。

---

## 5. ローカルの`claude` / `agy` / `codex` / `grok` CLIへのディスパッチ設定

> [!NOTE]
> GitHub Actions以外で `--dispatch-target` を省略すると `auto` が選択され、PATH上の `claude` → `agy` → `codex` → `grok` の優先順で自動ディスパッチします（未検出時はダミー起動）。固定したい場合は明示指定してください。

前提CLI（例: `npm install -g @anthropic-ai/claude-code` → `claude --version`）を導入の上、プリセットを指定します:

```bash
orchestune dispatch --apply --dispatch-target claude-cli   # または agy-cli / codex-cli / grok-cli / auto
```

各サブタスク専用worktree内で非対話・承認バイパスフラグ付き（`claude -p ... --permission-mode bypassPermissions`、`agy -p ... --add-dir . --dangerously-skip-permissions`、`codex exec ... --dangerously-bypass-approvals-and-sandbox`、`grok -p ... --always-approve --no-plan --no-auto-update --output-format streaming-json`）で起動します。

- **レビュアー自動決定**: PATH上に `claude` と `codex` の片方だけがある場合の無指定 `auto` はその単一ベンダーを使用します。両方ある／両方ない場合はクロスベンダー既定（`claude-cli`/`cloud-routine` → Codex、`codex-cli`/`codex-cloud`/`agy-cli`/`grok-cli` → Claude）となります。`orchestune.toml` の `reviewer-bot = "claude"|"codex"` で全体固定、`[reviewer_by_target]`（`reviewer-bot = "auto"` 時）でターゲット別上書きが可能です（カスタム `local-cmd` では `{reviewer_bot}` 利用可）。
- **レビューバックエンド（`review-backend`）**: `"github-app"`（`scripts/wait_for_review.py` 経由の `@claude`/`@codex`）、`"local-cli"`（`orchestune review local`）、`"subagent"`（`orchestune review record-subagent`）、`"auto"`（`github-app` が Exit 20/21 のとき累積ラウンドとレビュアーを引き継いで `local-cli` へフォールバック。Exit 2/11/12/30 は禁止）。

> [!IMPORTANT]
> **信頼モデルとセキュリティ上の危険性**: ローカルCLIターゲットは承認・サンドボックスをバイパスするため、`--apply` 実行には `--allow-unsafe-agent-execution` フラグが必須です（設定ファイル指定禁止・Fail-Closed、プレビューはフラグ不要）。`git worktree` はOSレベルのサンドボックスではないため、信頼できないリポジトリや共有環境ではコンテナ/VM隔離を併用してください。

### `grok-cli`（Grok Build）を使う場合

- **認証**: 事前に `grok login`（ヘッドレスでは `--device-auth`）または `XAI_API_KEY` を設定。
- **権限・plan review**: `--allow-unsafe-agent-execution` 必須。`~/.grok/config.toml` や `.grok/config.toml` の deny / `PreToolUse` は維持され、`--no-plan` により無人停止を防ぎます。
- **プロファイル**: `[execution_profiles.<name>.grok-cli]` で `model` と `reasoning_effort`（`--model` / `--effort`）を指定可能（`--profile X` 明示時にテーブル欠落は検証エラー）。
- **ログ・制限**: NDJSON を `logs/<branch-slug>.log` へ出力。`usage.input_tokens` / `output_tokens` が無い場合、`max_tokens_per_task` 判定は `unknown` となります。セッション上限検知（#1270）は `claude-cli` 専用のため対象外です。

`orchestune doctor --fix` で必要に応じた空リポジトリ初期化と必須GitHubラベル起票を行えます。

### CLIを持たないエージェントへの橋渡し（Muse bridge、実験的）

アプリ/チャットランタイム経由でCLIを持たないエージェント向けスーパーバイザです:

```toml
dispatch-target = "local"
local-cmd = "python3 scripts/muse_bridge.py --issue {issue_number} --branch {branch_name} --worktree {worktree_path} --context {context_json}"
task-timeout-seconds = 0
```

1. スーパーバイザが `~/.orchestune-muse/inbox`（`--inbox-dir` / `ORCHESTUNE_MUSE_INBOX_DIR`）へ `request-<issue>.json` を原子的に書き、`heartbeat-<issue>.txt` を更新しつつ待機します。
2. 外部エージェントはworktreeで作業し、PR作成後に `orchestune agent complete` を実行してから `done-<issue>.json`（`{"status": "done"}` または `{"status": "blocked", "reason": "..."}`）を書き込みます。
3. スーパーバイザは `done` で終了コード `0`、`blocked` で `1`、タイムアウトで `2` を返します（`early-death-window-seconds` 誤検知を防ぐためスーパーバイザは完了まで生存し、`task-timeout-seconds = 0` を推奨）。

---

## 6. GitHub Actions上での定期実行とcross-runner直列化

ローカルのファイルロックは別マシン/CIランナー間の同時実行を防げません（[統合パイプライン §3](architecture/integration.md#3-排他制御と設計前提)）。定期実行時は以下の単一エグゼキューター契約を満たす必要があります。

### 6.1 単一エグゼキューター契約（サポート対象）

標準サポート構成は **対象リポジトリごとに同時実行する制御エグゼキューターを1つに直列化すること** です（親Issue単位の並列制御やアカウント横断のクオーター保護は対象外）。

| リソース / 処理 | 必要な運用条件 | 既存機構の保証範囲 |
| :--- | :--- | :--- |
| 候補取得、依存/footprint判定、起動予約、ラベル/本文更新、起動、復旧、GC | 同一リポジトリの制御処理を直列化する | `run_state.lock` は同一ローカルパスのみ排他し、別clone/別マシンは保護しない |
| 不要レビュー、Integrator、Semantic Review起動/復旧、親ブランチ更新、Issue完了 | dispatch開始から後処理完了まで直列性を維持する | 各ローカルロックやref競合検知は局所防御のみ |
| run-state、intent journal、review state、worktree、稼働中PID | 1つの運用主体が継続管理し、移管時は状態を引き継ぐ | 同時実行を止めるだけでは他マシン上のローカル状態やPIDは復元されない |

- 単一エグゼキューター契約は **制御・統合プレーン（`dispatch` / `gc` / Integrator）** 向けです。実行ワーカーは Git ref CASリース（`refs/orchestune/leases/issue-<N>`）と3層分散Footprintチェックにより別マシン/別cloneからのPull参加（`orchestune agent claim --next`）に対応しています。
- 定期 `orchestune gc --apply` は dispatch と同一の直列化スコープに配置し、`orchestune recover --apply` は制御エグゼキューター停止確認後に実行してください。
- **ロック責務境界（3層）**:

  | ロック層 | 対象スコープ | 用途と役割 |
  | :--- | :--- | :--- |
  | **Git ref リモート排他ロック** (`refs/orchestune/dispatch-locks/parent-issue-{N}`) | ホスト横断および単発 `dispatch --apply` と `--loop` 間 | `origin` あり時の正規排他機構（`dispatch-remote-lock = "auto"`/`"required"`）。Git ref CAS + TTL更新で保持（ドライラン時は非取得）。 |
  | **`.dispatch-loop.lock`** (`run_state_path` 由来) | 同一ローカルclone内の `--loop` 重複起動 | `origin` なし時または `dispatch-remote-lock = "off"` 時のローカルフォールバック（重複 `--loop` を終了コード `2` で拒否）。 |
  | **`run_state.lock`** | 同一ホスト上の `run_state.json` 更新 | `dispatch`/`claim`/`complete`/`gc` 間のローカルmutex。`--loop` 待機中は解放されるため `claim`/`complete`/`status` をブロックしません。 |

### 6.2 所有単位と移管

- 所有単位は `run_state_path` の解決先（linked worktreeからも `claim/workspace.py:resolve_claim_workspace` によりプライマリチェックアウトへ解決）です。別cloneや別マシンは独立した所有者となります。
- 移管手順: (1) 新規起動停止 → (2) 旧制御プロセスと後処理の終了確認 → (3) 稼働タスク・予約・worktree確認と状態引き継ぎ → (4) 新所有者開始。ActionsとローカルCLI/外部cron等の併用は保護されないため禁止です。

### 6.3 GitHub Actionsでの構成要件

標準 `concurrency` 設定（文字列短縮形は禁止）:

```yaml
concurrency:
  group: orchestune-control-${{ github.repository }}
  cancel-in-progress: false
```

- `group` に親Issue番号・`github.workflow`・ref・run ID・ランナー名を含めず、`schedule` / `workflow_dispatch` および同一対象を制御する全ワークフローで共通化してください。
- 診断からdispatch・後処理まで1ジョブ・1ステップで直列処理し、バックグラウンド化・子ワークフロー非同期起動・`matrix` 複製は禁止です。
- 待機中の後続runは最新runで置換され得るため、1回の実行で `ORCHESTUNE_PARENT_ISSUES`（空白区切り正整数）の全親を順次処理します（手動 `parent_issue` は置換時再実行されないため継続運用親は変数へ登録）。
- ジョブに `timeout-minutes`（「親数 × Integratorタイムアウト」以上の余裕）を明示し、タイムアウト時は復旧手順で確認してください。
- ターゲットは外部実行系（`cloud-routine` / `codex-cloud`）のみ使用可（ローカル系ターゲットはランナー終了でworktree/プロセスが失われるため禁止）。認証情報は `env:` 経由で渡し、`inputs`/`vars` を `run:` 本文へ `${{ }}` 直展開しないでください。

**ランナー終了で失われるローカル状態**: `actions/cache` や artifact での持ち越しは不可。許容できない場合は自己ホストランナーまたはローカル単一運用を使用してください。

| ローカル状態（既定パス） | 失われると何が起きるか |
| :--- | :--- |
| `run_state.json`（`run_state_path`）の `task_reclaim_counts` | 再回収回数（`count` / `pending`）、early-death再キュー回数（`early_death_retry_*`）、AIレビュータイムアウト再キュー回数（`review_timeout_retry_*`）、claude-cliセッション上限再キュー回数（`usage_limit_retry_*`）が毎回0に戻り、`--max-task-reclaims` や再キュー上限が複数回実行を跨いで効かなくなります。ターゲット別クールダウン（`usage_limit_cooldowns`）も失われるため、上限解除前に再起動されることがあります（上限超過で `status:blocked-human-review` になったタスクはラベルが残り再キューされません）。 |
| 同ファイルの `active_worktrees` / `completed_worktrees` / `launch_history` | GitHubのラベル・PR・ブランチ・親Issue本文から毎回再構築されます（起動枠予約履歴も親Issue本文に保存）。 |
| 同ファイルの `pending_lock_release_notices` | 未送信の外部ロック解放通知の再送が失われます。 |
| 同ファイルの `completion_journal` / `completion_reservations` / `completion_replay_receipts` / `recovery_receipts` | complete途中再開用ジャーナルやGC突合用レシートが失われます。正本Outcome RecordはIssueコメントに残りますが、ジャーナルからの冪等再開・再発行は保証されないため異常終了時は `orchestune recover` と [状態回復](architecture/state-recovery.md) で確認してください。 |
| `run_state.status-intents.json` | 進行中status修復のintent journalが失われ、次回再観測で再計画されます。 |
| `not_needed_review_state.json` | 依頼済み不要レビューの待機一覧が失われ、`not-needed-review:passed`/`failed` の自動クローズが止まります（対象Issueを手動確認）。 |
| `run_state.promotion-reports.json` | 未報告のstatus修復昇格が失われます（ラベル自体は不変。ファイル破損時は修復まで報告保留）。 |
| `events.jsonl`（`events_log_path`） | サイクル履歴と報告済み昇格（`promotion_events` の `intent_id`）の確定記録。削除/ローテートすると未報告扱いで二重報告され得ます。 |
| `logs/`、`report_dir`、`worktrees/` | ログ・レポート履歴およびローカルターゲット用worktree/hold記録が失われます。 |

#### 6.3.1 ワークフロー例

[`examples/dispatch-single-executor.yml`](../examples/dispatch-single-executor.yml) を `.github/workflows/orchestune-dispatch.yml` へコピーし、`ORCHESTUNE_VERSION`・cron・`timeout-minutes`・Secrets・ターゲット（`codex-cloud` 時はCLI導入と認証も追加）を環境に合わせて更新してください。ジョブ冒頭で `orchestune doctor --execution-mode actions --workflow <自身パス>` が走り、異常や空Secrets時はdispatch前に停止します。

#### 6.3.2 リモート排他ロックの運用（Cloud Run Jobs / GitHub Actions）

```toml
dispatch-remote-lock = "required"   # 既定: "auto"
dispatch-lock-ttl-seconds = 900     # 最小: 60（秒）
```

複数ホストや Actions / Cloud Run Jobs では `dispatch-remote-lock = "required"` を推奨します。稼働中は残りTTLが `ttl_seconds / 2` 未満になると自動更新され、OOM等で強制終了しても `expires_at` 経過後に次サイクルがGit ref CASで自動奪還します。競合（`CONFLICT`）・通信障害（`FAILED`）・権限不足（`DENIED`）・破損（`CORRUPT`）・横取り検知（`OWNER_MISMATCH` / `ALREADY_ABSENT`）時は `.dispatch-loop.lock` へフォールバックせず終了コード `2` で即停止（Fail-Closed）します。`holder_id` は `CLOUD_RUN_EXECUTION` → `gha-<GITHUB_RUN_ID>[-<GITHUB_RUN_ATTEMPT>]` → `<hostname>-<PID>` の順で記録されます。

### 6.4 既存導入先の移行

旧来の親ごとのグループ（`orchestune-integrate-…-${{ inputs.parent_issue }}`）から移行する場合は、グループ名衝突を防ぐため以下を順に実施します:

1. 旧ワークフローを無効化（`gh workflow disable` 等）して新規起動を止める。
2. 実行中・待機中の旧runが無いことを確認する（実行中は完了待ちし、キャンセルしない）。
3. `.github/workflows/` から旧ファイルを削除する（残存時は `dispatch.repository.other_entrypoints` でエラー停止）。
4. 新ワークフローを配置し、`orchestune doctor` のエラー0を確認してから有効化する。

### 6.5 `orchestune doctor` による診断

```bash
orchestune doctor                                                               # 環境からモード自動判定（オフライン）
orchestune doctor --online                                                      # GitHub認証（dispatch.readiness.auth）も検証
orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml [--json]
orchestune doctor --execution-mode local [--online]
```

`--execution-mode` 省略時は `GITHUB_ACTIONS == "true"` のみ `actions`、それ以外は `local`（`actions` には `--workflow` 必須、`local` での `--workflow` 指定は終了コード `2`）。終了コードは `0`（errorなし、`warning`/`not_checked` のみ含む）、`1`（構成エラーあり）、`2`（引数不正）です。

| コード | 意味（error / warning / not_checked の要約） |
| :--- | :--- |
| `dispatch.config.readable` | `orchestune.toml`/`pyproject.toml` 読込・検証失敗時に error |
| `dispatch.workflow.readable` | 指定ファイルの不在・読込不可・YAML不正・重複キー時に error |
| `dispatch.actions.group` | 標準式 `orchestune-control-${{ github.repository }}` 一致で ok。文字列短縮形・未設定・分割・不一致は error |
| `dispatch.actions.cancel` | 明示 `cancel-in-progress: false` のみ ok。欠落・true・文字列・動的表式は error |
| `dispatch.actions.parallelism` | matrix・ジョブ単位concurrency・複数制御ジョブ・バックグラウンド起動は error |
| `dispatch.actions.entrypoint` | 直列な直接dispatch入口を特定できれば ok、検出不能時は not_checked |
| `dispatch.actions.target` | 外部ターゲット（`cloud-routine`/`codex-cloud`）は ok、ローカル系は error、判定不能は not_checked |
| `dispatch.actions.credentials` | 制御ステップの `env:` から必要認証名を参照できれば ok、欠落は error |
| `dispatch.readiness.discipline` | `AGENTS.md` / `CLAUDE.md` / `.agents/AGENTS.md` が存在すれば ok、なければ warning |
| `dispatch.readiness.ci_definition` | `.github/workflows/*.yml|yaml`・CI候補・明示 `ci-command` ファイルがあれば ok、なければ warning |
| `dispatch.readiness.ci_command` | 設定済み `ci-command`（または既定スクリプト）が実行可能なら ok、なければ warning |
| `dispatch.readiness.executor` | 実行ターゲット（ローカル/CLI/クラウド）が利用可能・設定済みなら ok、なければ warning |
| `dispatch.readiness.reviewer` | レビュー用CLIが利用可能なら ok、未解決/不在は warning |
| `dispatch.readiness.ignore` | `.gitignore` に `orchestune.toml`・`.orchestune/`・有効なランタイムパスが含まれれば ok、不足時は warning |
| `dispatch.readiness.auth` | `--online` 時のみ評価。GitHub認証確認で ok、未確認時は warning |
| `dispatch.local.serialization` | `local` モードでは常に not_checked（CLI全体の単一所有・直列起動を運用で確認） |
| `dispatch.repository.other_entrypoints` | 指定外ワークフローの直接dispatch。標準グループは warning、非標準/欠落（旧ファイル残存含む）は error（localモードでは warning） |
| `dispatch.repository.other_control_entrypoints` | `orchestune gc --apply`/`recover --apply` の検出。標準グループは ok、それ以外は warning |
| `dispatch.external_ownership` | 別マシン・別clone・Actions外エントリポイントは常に not_checked |
| `dispatch.state.continuity` | 永続状態・worktree・PIDの連続性は常に not_checked（§6.3の表参照） |

### 診断コードから対処手順への引き当て

| 確認項目 | 確認するコード・出力 | 対処方法 |
| :--- | :--- | :--- |
| 設定読込と導入準備 | `dispatch.config.readable`, `dispatch.readiness.*` | 該当行の根拠と対処に従い設定ファイル・CI・実行ターゲット・レビュアーを整備 |
| GitHub認証 | `dispatch.readiness.auth`（`--online` 時） | `gh` の導入・認証と想定ユーザーを確認 |
| 対象リポジトリ確認 | `git remote -v`, `gh repo view --json nameWithOwner` | 想定 `owner/repo` と書き込み権限を確認 |
| Actions静的構成 | `dispatch.workflow.readable`, `dispatch.actions.*`, `dispatch.repository.*` | §6.3と[ワークフロー例](../examples/dispatch-single-executor.yml)に照らし、`env:`（`cloud-routine` は `ORCHESTUNE_ROUTINE_TOKEN` と必要に応じ `ORCHESTUNE_ROUTINE_ID`、`codex-cloud` は必要に応じ `ORCHESTUNE_CODEX_CLOUD_ENV`）やグループを修正 |

直接dispatch入口の検出対象は `orchestune dispatch`、`orchestune-dispatch`、`python -m orchestune.dispatch.dispatcher`（`--apply` 実行分のみ）です。変数展開・`uses:` 内・呼び出しスクリプト内は `not_checked` になるため手動確認してください。本リポジトリ自体はGitHub Actions定期実行を有効にしておらず、上記は導入先リポジトリ向け構成です（詳細は [状態ラベル移行](status-labels.md) も参照）。

### 6.6 ローカル継続ループ（`--loop`）と GitHub Actions 定期実行の選択

| 観点 | ローカル継続ループ（`orchestune dispatch --apply -p <N> --loop`） | GitHub Actions 定期実行（§6.3） |
| :--- | :--- | :--- |
| 向いている用途 | 個人開発、ローカルCLI（`claude-cli` / `codex-cli` / `agy-cli` / `grok-cli`）による無人バッチ | チーム共有の継続運用、クラウドターゲット（`cloud-routine` / `codex-cloud`） |
| 直列化スコープ | 同一clone内を `.dispatch-loop.lock` で排他（サイクル内は `run_state.lock`） | Actions内を `concurrency.group`（`orchestune-control-${{ github.repository }}`）で排他 |
| 併用可否 | **併用禁止**（定期Actionsと同時稼働させない） | **併用禁止**（ローカル `--loop` と同時稼働させない） |
| 切り替え確認（§6.2） | Actionsワークフローを無効化し、実行中runの完了を確認してから `--loop` を開始 | `--loop` を `Ctrl+C` で安全停止し完了確認後にActionsを有効化 |

### 6.7 `.orchestune/runtime/` 配下へのランタイム状態集約と手動移行

新規導入リポジトリでは `.orchestune/runtime/` 配下にランタイム状態を集約する構成を推奨します（`orchestune.toml.example` の既定値であり、新規 `orchestune config init` 時にも自動生成されます）。

```toml
run-state-path = ".orchestune/runtime/run_state.json"
events-log-path = ".orchestune/runtime/events.jsonl"
not-needed-review-state-path = ".orchestune/runtime/not_needed_review_state.json"
log-dir = ".orchestune/runtime/logs"
worktree-root = ".orchestune/runtime/worktrees"
report-dir = ".orchestune/reports/dispatch"
```

サイドカーファイル（`.lock`, `.status-intents.json`, `.promotion-reports.json`, `.dispatch-loop.lock`）も `run-state-path` と同じディレクトリに配置され、`.gitignore` には `orchestune.toml` と `.orchestune/` の2行のみで済みます。`dispatch`・`maintenance`・`agent claim`・`complete`・`gc`・`recover` は `resolve_claim_workspace()` により設定値を共通解決します（`orchestune status` のみ既定が `run_state.json` のため `--run-state-path` を指定）。

#### ルート直下配置からの手動移行手順

既存リポジトリのルート直下配置も後方互換で維持され、暗黙移行は行われません。移行する場合は以下を手動実行します:

1. **制御停止とclaim消化**: `dispatch --loop` や Actions を停止し、`orchestune gc --apply` 等で `active_worktrees` を空にする。
2. **ファイル移動**: `.orchestune/runtime/` を作成し、`run_state.json`（サイドカー含む）・`events.jsonl`・`not_needed_review_state.json`・`logs/`・`worktrees/` を移動する（linked worktree 移動後はプライマリから `git worktree repair .orchestune/runtime/worktrees/<name>` を実行）。
3. **設定更新**: 上記6パスを `orchestune.toml`（または `[tool.orchestune]`）へ追記し、`.gitignore` に `orchestune.toml` と `.orchestune/` があることを確認。
4. **診断確認**: `orchestune doctor --execution-mode local` で `dispatch.config.readable` と `dispatch.readiness.ignore` が `ok` になることを確認。

---

## ローカル自律実行のセットアップ

使い捨てのサンプルディレクトリを作成し、計画承認・CIおよび別セッションレビュー済み差分の確認・採用判断までをGitHub不要で体験します（コマンド詳細は [ローカル自律実行 §1](usage/local-and-context.md#1-ローカル自律実行-orchestune-local)）。

### 前提条件

- Orchestune、Git、`python` として実行できる対応 Python
- PATH上の認証済みオンライン `codex` または `claude` CLI（`--version` が成功すること、オフラインモデル呼び出し不可）
- 開始前のチェックアウトがクリーン（`git status --porcelain` と `git remote -v` が空）で初期CIが通ること

### サンプルの作成

`calc.py`、`test_calc.py`、`AGENTS.md`、`.gitignore`（`__pycache__/`, `*.pyc`, `/.serena/`）を初回コミットし、要求文をリポジトリ外（`../local-request.txt`）に用意します（`/.orchestune/` は開始時にGitの `info/exclude` へ自動追加）。

POSIX シェル:

```bash
mkdir trial-sample
cd trial-sample
git init -b main
git config user.name "Trial User"
git config user.email "trial@example.com"
cat > calc.py <<'EOF'
def add(a, b):
    return a + b
EOF
cat > test_calc.py <<'EOF'
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)


if __name__ == "__main__":
    unittest.main()
EOF
cat > AGENTS.md <<'EOF'
# Agents

Verification command: `python -m unittest test_calc.py`
EOF
cat > .gitignore <<'EOF'
__pycache__/
*.pyc
/.serena/
EOF
git add calc.py test_calc.py AGENTS.md .gitignore
git commit -m "Add the trial sample"
test -z "$(git status --porcelain)"
test -z "$(git remote -v)"
python -m unittest test_calc.py
printf '%s\n' 'calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。' > ../local-request.txt
```

PowerShell:

```powershell
New-Item -ItemType Directory -Name trial-sample | Out-Null
Set-Location trial-sample
git init -b main
git config user.name "Trial User"
git config user.email "trial@example.com"
function Write-Sample([string]$Name, [string]$Body) {
    [System.IO.File]::WriteAllText((Join-Path (Get-Location) $Name), $Body)
}
Write-Sample calc.py @"
def add(a, b):
    return a + b

"@
Write-Sample test_calc.py @"
import unittest

from calc import add


class CalcTest(unittest.TestCase):
    def test_add(self):
        self.assertEqual(add(1, 2), 3)


if __name__ == "__main__":
    unittest.main()

"@
Write-Sample AGENTS.md @"
# Agents

Verification command: ``python -m unittest test_calc.py``

"@
Write-Sample .gitignore @"
__pycache__/
*.pyc
/.serena/

"@
git add calc.py test_calc.py AGENTS.md .gitignore
git commit -m "Add the trial sample"
if (git status --porcelain) { throw "checkout is not clean" }
if (git remote -v) { throw "a remote is configured" }
python -m unittest test_calc.py
[System.IO.File]::WriteAllText((Join-Path (Split-Path (Get-Location) -Parent) "local-request.txt"), "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。`n")
```

### 計画の承認

```bash
# Codex CLI の例（Claude Code は --agent claude、ファイル指定は --request-file ../local-request.txt）
orchestune local start --repo . --request "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。" --agent codex --ci-command "python -m unittest test_calc.py"
```

TTYでは `trial_id`・`goal`・`write_paths`・`ci_argv`・`plan_digest` を確認して `y` を入力します。非TTYでは標準出力をリポジトリ外（`> ../local-start.txt`）へ保存し、`effective_phase: planned`・`reason: approval_required` を確認後に `resume` で承認します:

```bash
orchestune local resume "$job_id" --repo . --approve-plan "$digest"
```

### 結果の確認と決定

```bash
orchestune local status "$job_id" --repo . --verbose
orchestune local result "$job_id" --repo .
```

終了コードではなく出力の `effective_phase: ready (ローカルの採用候補)`、`approved_plan_digest`、同一 `head_sha` でのCI・レビュー通過、`diff:`（または `git diff "$base_sha" "$head_sha"`）を確認して判断します。

```bash
# 変更を保持する場合
orchestune local result "$job_id" --repo . --decision keep

# 元のクリーンなブランチへ fast-forward 採用して完了記録する場合
git merge --ff-only "orchestune/local/$job_id"
orchestune local result "$job_id" --repo . --decision adopted
```

`--decision` で判断を記録して終了したジョブも、`orchestune local status` の一覧に表示され、対話 TTY では `orchestune local result` で選択できます。
