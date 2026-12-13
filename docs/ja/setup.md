# セットアップガイド

[English](../en/setup.md) | [日本語](setup.md)

> **ドキュメント案内（3 層構成）**: [Quickstart](quickstart.md)（5 分で試す） | [Operator Guide](operator-guide.md)（日常運用・逆引きトラブルシュート） | **Reference**（**セットアップガイド（現在地）** / [使用方法とコマンドリファレンス](usage.md)）

Orchestuneのインストール方法、各種AIアシスタント（Claude Code, Codex CLI, Antigravity, Grok CLI）へのスキル登録方法、およびクラウド実行（Claude Code Cloud Routine）の設定手順について説明します。

---

## 0. 導入要件（Prerequisites）

Orchestuneは「エージェントが標準開発ワークフローに従って実装し、CIと子レビュー証跡ゲート（既定）を通過した子タスクが自動で統合される」ことを前提に設計されています。導入先のリポジトリが以下を満たしていない場合、期待通りのトレーサビリティ・品質は得られません。導入前に必ず確認してください。

1. **(a) エージェント規律を定義したファイルまたは開発ワークフロースキルが存在すること**
   `AGENTS.md` / `CLAUDE.md` やカスタム開発スキルなど、対象リポジトリでエージェントに遵守させたい開発ワークフロー（TDD、Issue起票、`orchestune agent claim`、`orchestune agent complete`、PR作成規約等）を明文化したファイルを用意してください。Orchestuneディスパッチャーが送るエージェントへの指示は「標準開発ワークフローに従って実装してください」という一文のみで、その実体の定義は導入先リポジトリ側の責務です。未導入の場合は、`orchestune skills install --target all --scope project` 実行時に汎用テンプレート `workflow-template` が自動で同時導入されます。既存の規律ファイル・開発スキルがある場合は上書きせず、不足している `orchestune agent complete` 等の手順マージが提案されます。
2. **(b) 自動マージを任せられる厚さの品質ゲート（CI）が存在すること**
   Orchestuneの子タスクレベルには人間によるレビューゲートが存在しません。CIに加え、子レビュー証跡ゲートが既定の `required` モードで自動ゲートとして働き、親ブランチ更新前に各子のレビュー合格証跡（`verdict=pass`、マージ対象SHAとの一致）を検証します（詳細は[ディスパッチ・統合・監視 §2.5](usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)および[Architecture & Design](architecture.md)を参照）。ただし、`child-review-gate = "off"` を明示すると証跡検証は省略され、ゲートが有効でもレビュー判断はLLMによるものです。機械的な正しさの担保はCIに依存するため、スモークテスト程度のCIだけでは、自動で統合されるコードの品質を十分に担保できません。
3. **(c) `ci_command` を自リポジトリのCIエントリーポイントに設定すること**
   `orchestune.toml` のトップレベル、または `pyproject.toml` の `[tool.orchestune]` に、例えば `ci-command = "make ci"` や `"npm run ci"` を設定してください。CLI の `--ci-command` はありません。未設定の場合、POSIX は `scripts/local-ci.sh`、Windows は `scripts/local-ci.ps1` があるときだけ既定値を使います。無い場合、apply の dispatch はレポート予約やタスク状態変更より前に終了コード 2 で停止します。プレビューは利用できます。`orchestune agent complete` は primary checkout の設定を読み、タスク worktree で実行し、成功して HEAD・tree が変わらず worktree が clean な場合に証跡を記録します。`config init` はローカルスクリプト、Makefile、package.json、pytest 設定から候補を提示し、候補コマンドは実行しません。Windows 環境のパスを指定する場合は、スラッシュ区切り（例: `"./scripts/local-ci.ps1"`）または配列形式（例: `["powershell", "-File", ".\\scripts\\local-ci.ps1"]`）を使用してください。文字列指定でのバックスラッシュ記法は POSIX エスケープによるパス破損を防ぐため早期検知・拒否されます。

導入前の準備状況（(a)〜(c)、実行先、レビュー担当、gitignore、認証）は、`orchestune doctor --execution-mode local`（認証確認を含む場合は `--online`）で一括診断できます。不足項目がある場合は warning として直すコマンドや設定例が提示されます。

タスク分解前の事前診断スキル `orchestune-readiness` を省略する場合は、設定ファイルで `skip-readiness-check = true`（既定値: `false`）を設定できます（ウィザード詳細設定でも変更可能）。この設定は `orchestune-readiness` による事前診断のみを省略し、単独の `orchestune doctor` やディスパッチ前の事前チェックは無効化されません。

### 設定ファイルの作成と編集

プロジェクト固有の `orchestune.toml` は、対話式ウィザードまたは手動コピーで作成できます。実ファイルはローカル設定や認証先を含み得るためGit管理外とし、共有する変更は設定例へ反映してください（別リポジトリへ導入する場合も `.gitignore` に追加してください）。

#### 方法A: 対話式設定ウィザード（推奨）

```bash
# 新規作成
orchestune config init

# 既存設定の対話式編集
orchestune config edit

# 対象ディレクトリを明示指定する場合
orchestune config init --project-dir /path/to/project
```

- **初期値の引き継ぎと優先順位**:
  - `orchestune.toml` がない場合、`pyproject.toml` の `[tool.orchestune]` から設定・コメント・テーブル構造を引き継いで新規作成します。
  - 保存後、新しく作成された `orchestune.toml` は `pyproject.toml` 側の設定全体に優先します。
- **安全な保存と競合防止**:
  - 保存直前にウィザード協調ロック（`.orchestune/config-write.lock`）を取得し、読み込み時点のファイルスナップショットと照合します。対話中に他プロセスによってファイルが変更・作成された場合は競合（終了コード3）として保存を中止し、元ファイルを保護します。
  - 既存ファイルを更新する際は、元の内容を `orchestune.toml.bak.<UTC timestamp>.<uuid>` として自動バックアップしてから、アトミックにファイルを置換します。
- **取消操作**:
  - プレビュー画面での取消、または対話中の `Ctrl+C`（終了コード130）や EOF では、設定ファイルおよびバックアップファイルは一切変更・作成されません。

#### 方法B: 手動コピー

```bash
cp orchestune.toml.example orchestune.toml
```

```toml
# orchestune.toml の例（リポジトリルートの orchestune.toml.example も参照）
ci-command = "make ci"
```

### 陳腐化読み取りゲート

`stale-read-gate` は同じ親Issue配下のタスク間で、完了時に記録されたGit管理ファイルのreadと統合時の変更を照合します。既定値 `advisory` は候補・coverage不足・縮退理由を表示しますが、統合条件は変えません。`off` は検出を省略します。`required` は `semantic-review-mode = "required"` かつ第2層レビューが有効な場合だけ設定でき、入力不明またはcoverage不足、候補の判断未完了では親ブランチを更新しません。

```toml
stale-read-gate = "advisory" # advisory / required / off
```

新しい親ではclaim checkpointとreader snapshotを作成します。既存の親でrequiredへ移行する前に、過去に統合した子のreceiptとOutcomeからreader snapshotを復元できることを確認してください。復元できない履歴は空のread集合とみなさず `unknown` になります。運用手順と `complete --read-evidence` のJSON形式は[ディスパッチ・統合・監視 §2.5](usage/dispatch-and-integration.md#25-子レビュー証跡ゲートと第2層セマンティックレビューゲート)を参照してください。read証跡はCIや子PRレビュー、第2層レビューの代替ではありません。

---

## 1. インストール方法

既存プロジェクトへ GitHub 連携を入れる場合、OrchestuneはPython 3.12以上、uv、およびGitHub CLI（`gh auth status` で認証済みであること）が必要です。`orchestune trial` のローカル試用では GitHub CLI と認証を使いません。試用の前提と手順は[ローカル初回体験のセットアップ](#ローカル初回体験のセットアップ)にあります。

### GitHub認証とトークン要件
既存プロジェクトで GitHub の Issue、PR、ラベルを操作する場合は、GitHub CLI（`gh auth login`）または個人用アクセストークン（PAT）による認証が必要です。

- **推奨構成（PAT / ユーザー認証）**:
  Orchestuneは、PRリンク通知（PR作成時・マージ完了時）の投稿者が信頼できるかを判定するために、GitHub API（`GET /user`）を用いて実行者自身の identity を取得・検証します（[Issue #686](https://github.com/Saltmu/orchestune/issues/686)）。そのため、`gh auth login` による個人アカウント認証、または個人用アクセストークン（PAT）による構成を強く推奨します。
  ※ `GITHUB_TOKEN` や GitHub App トークンの場合、`GET /user` エンドポイントが利用できないため、identity 未解決（`identity_unresolved`）として通知確認およびクローズが安全のため保留（縮退動作）となります。
- **必要なトークンスコープ**:
  - `repo`（Issue/PRの読み書き、ブランチ作成・プッシュ・マージ）
  - `read:org`（Organization配下のリポジトリでcollaborator一覧を取得・検証するために必要）

### 別のプロジェクトでOrchestuneを利用する場合
`orchestune-dag` / `orchestune-dispatch` を別のプロジェクト（例: `manuscriptune` というプロジェクト）内でエージェントに実行させたい場合は、以下の2ステップでセットアップを行います。

#### ステップA: CLIのインストール

```bash
# グローバルにインストール（推奨・uv tool使用）
uv tool install "orchestune==<RELEASE_VERSION>"

# またはpipxを使用
pipx install "orchestune==<RELEASE_VERSION>"

# または導入先プロジェクトの開発依存として追加（uv）
uv add --dev orchestune
```

これにより、導入先プロジェクトのディレクトリから、統一された `orchestune` コマンド、および個別の `orchestune-dag` / `orchestune-dispatch` コマンドを実行できるようになります。

#### Windows環境での動作サポート
OrchestuneはWindows NT/10/11環境をネイティブサポートしています:
- **排他ロック**: POSIX環境では `fcntl`、Windows環境では `msvcrt` を用いたクロスプラットフォームな排他ロック (`file_lock`) を提供します。
- **開発・ローカルCI**: Orchestune自体の開発時（クローンしたリポジトリ内）は、PowerShellから `.\scripts\setup-git-hooks.ps1` および `.\scripts\local-ci.ps1` を使用できます（詳細は [CONTRIBUTING.ja.md](../../CONTRIBUTING.ja.md) を参照）。

### 2 CPU Linux VM 向け環境セットアップ（`scripts/setup-vm-env.sh`）

リモート Linux VM（Ubuntu 24.04・2 CPU 環境や Antigravity VM 等）で Orchestune のローカル CI 要件を一括整備・診断する場合は、冪等なセットアップスクリプト `scripts/setup-vm-env.sh` を使用できます:

```bash
# 不足コンポーネントの確認と自動セットアップ（冪等）
./scripts/setup-vm-env.sh

# 書き込みなしの読み取り専用チェック（準備完了なら終了コード 0、不足があれば 1）
./scripts/setup-vm-env.sh --check-only
```

このスクリプトは、`uv sync` による Python 依存同期、`package.json` の `engines.node` に一致する Node.js の SHA-256 検証付き導入、`./scripts/quint-check.sh` による Quint ツールチェーン確認、`./scripts/setup-git-hooks.sh` による pre-commit フックおよび `gitleaks` の導入、ならびに `gh` 認証状態の診断（警告のみ）を行います。必要に応じて以下の環境変数で上書きできます:

- `ORCHESTUNE_NODE_VERSION`: 導入する Node.js バージョン（既定: `v24.21.0`）
- `ORCHESTUNE_NODE_DIST_BASE`: Node.js 配布ベース URL（既定: `https://nodejs.org/dist`）
- `ORCHESTUNE_NODE_LIB_DIR`: Node.js アーカイブの展開先ディレクトリ
- `ORCHESTUNE_NODE_BIN_DIR`: `node` / `npm` / `npx` のシンボリックリンク配置先ディレクトリ

---

## 2. エージェントへのスキル配布と管理

AIエージェントに `orchestune` / `orchestune-provision` / `orchestune-dispatch` / `orchestune-worker` / `orchestune-readiness` の各スキルの存在を認識させる必要があります（他リポジトリへ導入する場合は、対象リポジトリのルートディレクトリで `orchestune skills install --target all --scope project` を実行します）。Orchestuneはサポートされる各AIコーディングエージェント向けに専用のインストーラー（`orchestune skills`）を提供しています:
- **Codex CLI**: `.agents/skills/`（プロジェクト）または `~/.agents/skills/`（ユーザー）
- **Antigravity IDE**: `.agents/skills/`（プロジェクト）または `~/.gemini/config/skills/`（ユーザー）
- **Antigravity CLI**: `.agents/skills/`（プロジェクト）または `~/.gemini/antigravity-cli/skills/`（ユーザー）
- **Claude Code**: `.claude/skills/`（プロジェクト）または `~/.claude/skills/`（ユーザー）
- **Grok CLI**: `.grok/skills/`（プロジェクト）または `~/.grok/skills/`（ユーザー）

> [!NOTE]
> Codex、Antigravity IDE、Antigravity CLI はプロジェクトスコープにおいて `.agents/skills/` ディレクトリを共有します。Orchestune は同一物理ディレクトリへの重複配置を自動で集約します。
>
> Grok CLI は `~/.agents/skills/`（Codex のユーザー配置先）や Claude Code のスキルも読み込むため、Codex／Claude 向けに入れたスキルが Grok からも見えることがあります。同名スキルがある場合にどちらが優先されるかは公式ドキュメントに記載がなく、Orchestune は配置を自動的に省略しません。Grok だけに入れたい場合は `--target grok` を指定してください。`--target all` には Grok も含まれます。Grok 向けのスキル配置には `orchestune skills install --target grok` を使ってください。

### スキルのインストール (`orchestune skills install`)

```bash
# 変更内容を事前に確認（書き込みなし）
orchestune skills install --target all --scope project --dry-run

# プロジェクトへインストール（Gitでのチーム共有推奨）
orchestune skills install --target all --scope project

# ユーザー設定ディレクトリへグローバルにインストール
orchestune skills install --target all --scope user

# 特定のアシスタントのみを対象にインストール
orchestune skills install --target codex --scope project
```

プロジェクトスコープのスキル（`.agents/skills/`、`.claude/skills/`、`.grok/skills/`）は、チーム全体で共有するためにGitへコミットできます。ローカルのトランザクション状態やロックファイルは `.orchestune-installer/` 配下で管理され、`.gitignore` に含めて除外します。

#### 開発ワークフロースキル（`workflow-template`）の自動導入とマージ提案

`orchestune skills install --target all --scope project` は、対象プロジェクトの規律ドキュメント（`AGENTS.md` / `CLAUDE.md` / `.agents/AGENTS.md`）および既存カスタムスキル（`.agents/skills/*` / `.claude/skills/*` / `.grok/skills/*`）を検査し、状況に応じて次の通り動作します：

- **開発スキル・規律ドキュメントが未存在の場合**: 標準スキルに加えて `workflow-template` を自動で同時導入します（プレースホルダー `<CI_ENTRYPOINT>` 等はプロジェクト固有コマンドへ置換してください）。
- **既存の開発スキル・規律ドキュメントが存在し `orchestune agent complete` が未記載の場合**: 既存ファイルを上書きせず、不足している `orchestune agent claim` / `orchestune agent complete` 手順のマージ提案（および `orchestune-readiness` スキルでの差分作成案内）を表示します。
- **明示的なフラグ制御**:
  ```bash
  # 既存スキルがある場合でも標準スキルと workflow-template を両方配置する
  orchestune skills install --target all --scope project --with-workflow-skill

  # 開発スキル未存在時でも workflow-template の自動導入をスキップする
  orchestune skills install --target all --scope project --no-workflow-skill
  ```

規律ファイルはプロジェクト固有であるため、`--with-workflow-skill` / `--no-workflow-skill` をグローバル（`--scope user`）へ指定することはできません。

### スキルの管理と診断

```bash
# インストール済みスキルの状態確認
orchestune skills status --target all --scope project

# Orchestuneパッケージ更新後のスキル同期
orchestune skills update --target all --scope project

# スキルのアンインストール
orchestune skills uninstall --target all --scope project

# システム環境と設定の自己診断
orchestune skills doctor --target all --scope project --offline
```

> [!TIP]
> **旧セットアップからの移行**: 以前のバージョンや手動シンボリックリンクで配置していた場合は、`orchestune skills install --target all --scope user --migrate-legacy` を実行することで、manifest 管理された新形式へ安全に移行できます。

### 自然言語からの統一操作窓口（`orchestune` スキル / `orchestune agent route`）

スキルを導入すると、`orchestune` スキルが自然言語の依頼を既存のスキル・CLI へ案内する統一操作窓口として機能します。エージェントはまず読み取り専用の `orchestune agent route --json` で対象リポジトリ・Issue の状態・確認要否を決定的に判定し、副作用なしに適切なルートへ委譲します。

- **依頼例**:
  - 状態確認（読み取り専用）: `#123 の状況を教えて`（`--intent status` — claim・編集・PR は実行しません）
  - 設計詰め: `#123 の設計を詰めて` / `#123 を設計のみで進めて`（`--intent refine` または `--design-only` — 実装・claim へ進みません）
  - 実装・再開: `#123 を実装して` / `impl #123` / `止まっていた #123 を再開して`（親 EPIC は直接 claim せず子タスクを選択、他ワーカー実行中や `ready + handed_off` は二重着手せず報告）
  - 分解・並列開発: `この大きな機能を並列で実装したい` / `分解して Issue 作成までして`（`--intent plan` — 承認前に起票・ディスパッチしません）
  - GitHub なしのローカル試用: `まず GitHub なしで試したい`（`--intent trial` — `orchestune trial start` を案内）
- **明示確認が入る境界**:
  - 分解計画からの Issue 起票・並列ディスパッチ実行前
  - 停止中タスクの復旧プラン適用前（まずプレビューを表示）
  - 候補が複数ある場合、指示が矛盾している場合、リモートやリポジトリの解決が曖昧な場合
  - 導入先リポジトリのワークフロー定義が未整備・プレースホルダー未記入・マージ推奨の場合（既存ファイルを無断で上書きしません）


### 作業用セッションディレクトリの作成 (`orchestune agent scratch create`)

サブエージェントやスキルが一時的な計画・分解・レビュー成果物を作成する際は、`orchestune agent scratch` コマンドを使用します:

```bash
# .orchestune/tmp/<artifact>-<issue-or-task>-<timestamp>-<uuid>/ を作成してパスを出力
orchestune agent scratch create plan 1191
```

このコマンドは対象プロジェクトの `.gitignore` に `.orchestune/tmp/` が指定されていることを確認し、一時ファイルの誤コミットを未然に防ぎます。

---

## 3. Claude Code Cloud Routine のセットアップ手順

> [!NOTE]
> `--dispatch-target` を明示指定しない場合、GitHub Actions実行環境（`GITHUB_ACTIONS=true`）では本セクションの `cloud-routine` が自動的に選択されます。GitHub Actions上でディスパッチャーを動かす場合は、以下の手順で事前に環境変数（Actions Secrets）を設定しておいてください。

> [!IMPORTANT]
> ディスパッチャーはルーチンをfireする前に、task branch（stacked/parent baseの内容を含む）を`origin`へpushし、到達性を検証するようになりました。これはクラウドセッションがリポジトリのdefault branchではなく正しいbaseから作業を開始できるようにするためです。そのため、ディスパッチャープロセスが使用するgit資格情報（ワークフロー内のcheckoutトークン等）には、リポジトリへの**push権限**（`contents: write`）が必要です。多くのCIワークフロー（本リポジトリ自身の`ci.yml`を含む）が既定で使う`permissions: contents: read`だけでは不足します。権限不足でpushが失敗した場合、対象タスクは`status:blocked`のままとなり、Issueへのコメントとしてgitのエラー内容が添付されます。

`--dispatch-target cloud-routine` は **Claude Code Cloud Routine** 用の実行先です。

1. **ルーチンの新規作成**:
   [claude.ai/code/routines](https://claude.ai/code/routines) を開き、「New routine」からルーチンを新規作成します。プロンプト本文は簡単な説明で構いません（実際の作業指示はディスパッチャーが起動のたびに都度送信します）。
2. **リポジトリの追加**:
   「Repositories」に、ディスパッチ対象のGitHubリポジトリを追加します（ルーチンは実行のたびにデフォルトブランチからこのリポジトリをcloneします）。
3. **APIトリガーの追加**:
   「Select a trigger」→「Add another trigger」から **API** トリガーを追加し、ルーチンを保存します。
4. **情報の取得**:
   保存後、同じ画面に表示されるURL（`https://api.anthropic.com/v1/claude_code/routines/<routine_id>/fire`）から `routine_id` を控え、「Generate token」でAPIトークンを発行します。
5. **環境変数の設定**:
   控えた `routine_id` とトークンを環境変数として設定します。GitHub ActionsなどのCI環境で実行する場合は、リポジトリの Actions Secrets に登録してください：
   ```bash
   export ORCHESTUNE_ROUTINE_ID="<routine_id>"
   export ORCHESTUNE_ROUTINE_TOKEN="<token>"
   ```

> [!NOTE]
> ディスパッチャーが生成するブランチ名は通常 `task/issue-<Issue番号>-<subtask_id>` という形式ですが、この `cloud-routine` ターゲットではルーチン側のデフォルトのブランチpush制限（`claude/` プレフィックスのみpush許可）に合わせ、`claude/issue-<Issue番号>-<subtask_id>` へ自動フォールバックします。そのため、別途ブランチ制限を解除する必要はありません。

---

## 4. Codex Cloud のセットアップ手順

`--dispatch-target codex-cloud` は、Codex CLI を通じて設定済みの Codex Cloud environment にサブタスクを投入します。

1. [Codex Cloud](https://chatgpt.com/codex) で対象リポジトリを接続し、environment を作成します。
2. ローカルの `codex` CLI を同じ ChatGPT アカウントで認証します。
3. environment ID を環境変数または CLI オプションで渡します。

   ```bash
   export ORCHESTUNE_CODEX_CLOUD_ENV="<environment_id>"
   orchestune dispatch --apply --dispatch-target codex-cloud
   # または
   orchestune dispatch --apply --dispatch-target codex-cloud --codex-cloud-env "<environment_id>"
   ```

起動前にタスク用ブランチを `origin` へ push し、`codex cloud exec --env <environment_id> --branch <branch>` を非対話で実行します。投入後は実タスク ID / URL を追跡し、Cloud 上の実タスク状態（failed / cancelled 等の早期検知）および対象ブランチの PR / outcome record を用いて完了を判定します。environment ID が未設定の場合は、警告の上で安全なダミー起動へフォールバックします。

---

## 5. ローカルの`claude` / `agy` / `codex` / `grok` CLIへのディスパッチ設定

> [!NOTE]
> `--dispatch-target` を明示指定しない場合、GitHub Actions以外（ローカル/対話実行）では `auto` が自動選択され、PATH上にインストールされている `claude`/`agy`/`codex`/`grok` のいずれか（`claude`優先、次点`agy`、`codex`、`grok`）へ自動的にディスパッチされます。いずれもインストールされていない場合は警告を出した上でダミー起動（no-op）にフォールバックします。特定のCLIに固定したい場合は、本セクションの `claude-cli`/`agy-cli`/`codex-cli`/`grok-cli` を明示指定してください。

### 前提: `claude` CLI（Claude Code）のインストール

本セクションのプリセットは、ローカルに `claude` コマンド（Claude Code CLI）がインストール済みでPATH上にあることを前提とします。未インストールの場合は、以下のいずれかの方法でインストールしてください（詳細は[公式ドキュメント](https://docs.claude.com/)を参照）：

```bash
# npm経由でグローバルインストール
npm install -g @anthropic-ai/claude-code
```

インストール後、`claude --version` でCLIが認識されることを確認してください。

`--local-cmd` テンプレートを手書きせずに、ローカルの`claude`・`agy`(Antigravity)・`codex`(Codex CLI)・`grok`(Grok Build) いずれかのCLIセッションへサブタスクをディスパッチするには、組み込みのプリセットを使用します：

```bash
orchestune dispatch --apply --dispatch-target claude-cli
# または
orchestune dispatch --apply --dispatch-target agy-cli
# または
orchestune dispatch --apply --dispatch-target codex-cli
# または
orchestune dispatch --apply --dispatch-target grok-cli
# インストール済みのCLIを自動検出させたい場合は --dispatch-target を省略するか auto を指定
orchestune dispatch --apply --dispatch-target auto
```

これは各サブタスクの専用worktree内で `claude -p "..." --permission-mode bypassPermissions` / `agy -p "..." --add-dir . --dangerously-skip-permissions` / `codex exec "..." --dangerously-bypass-approvals-and-sandbox` / `grok -p "..." --always-approve --no-plan --no-auto-update --output-format streaming-json`（非対話・print/execモード）を実行します。いずれのプリセットも、許可プロンプトのバイパスフラグを毎回付与することで無人実行がブロックされないようにしています。

PATH 上の `claude` と `codex` が片方だけの場合、上書きのない `auto` は子タスクと第2層レビューでその担当を使い、変更理由を表示します。両方ある場合と両方ない場合は従来のクロスベンダー既定です。明示の provider とターゲット別設定はそれぞれ優先され、上書きのない `local` は未解決のままです。子レビューと第2層の必須ゲートは変わりません。ローカル CLI の検出は GitHub レビューワークフローの存在を保証しません。`config init` は reviewer-bot が未設定の場合だけ単一ベンダーを候補の既定値にし、既存値は保持します。

レビュー用CLIが両方ある場合と両方ない場合は、解決済みの実行ターゲットからクロスベンダーレビューの担当を決定します。`claude-cli`と`cloud-routine`はCodex、`codex-cli`・`codex-cloud`・`agy-cli`・`grok-cli`はClaudeへレビューを依頼します。この選択は`--dispatch-target auto`が具体的なターゲットへ解決された後に行われます。設定ファイル（`orchestune.toml`）の `reviewer-bot = "claude"` または `reviewer-bot = "codex"` で、全ターゲットのレビュアーを固定できます。ターゲットごとに変えたい場合は `reviewer-bot = "auto"` のまま `[reviewer_by_target]` に `grok-cli = "codex"` のように書きます。書いたターゲットだけが既定から変わり、書かなかったターゲットは既定のままです。`local` もここで指定できます。キーは実行ターゲット名（`auto` 以外）、値は `"claude"` か `"codex"` です。カスタム `local-cmd` では `{reviewer_bot}` プレースホルダーを利用でき、それ以外の任意コマンドにはレビュー指示を自動追記しません。

#### レビューバックエンド（`review-backend`）

`orchestune.toml`（または `pyproject.toml` の `[tool.orchestune]`）の `review-backend` で、子 PR レビューの実行方式を設定できます。

- `"github-app"`: `scripts/wait_for_review.py` を用いて GitHub App（`@claude review` / `@codex review`）でレビューします。
- `"local-cli"`: GitHub App を使わず、`orchestune review local` でローカル CLI レビューを実行します。
- `"subagent"`: `orchestune review record-subagent` で独立したサブエージェントによるレビューを記録します。
- `"auto"`: まず `"github-app"` を試行し、`wait_for_review.py` が Exit 20（タイムアウト）または Exit 21（トラッカー停滞）で終了した場合に、累積ラウンド数とレビュアーを引き継いで `"local-cli"`（`orchestune review local`）へフォールバックします。Exit 2・11・12・30 でのフォールバックは禁止されています。

> [!IMPORTANT]
> **信頼モデルとセキュリティ上の危険性について**
> 
> これらのローカルCLIターゲットは、承認やサンドボックスをバイパスする完全権限で起動されます。暗黙的な完全権限実行を防ぐため、`--apply` で起動するときは明示的に `--allow-unsafe-agent-execution` CLIオプションを指定してオプトインする必要があります（安全のため設定ファイルでの指定は禁止されています）。プレビューはフラグなしでも成功し、エージェントは起動しません。フラグ未指定のプレビューは、apply にはこのフラグが必要だと警告します。プレビューの成功は後続の apply を許可しません。`--apply` でオプトインがない場合は、起動前に設定エラーとなり実行が拒否されます（Fail-Closed）。
> 
> また、サブタスクごとの `git worktree` はソースコードの差分を分離するための境界であり、OSレベルのセキュリティ境界（サンドボックス）ではありません。完全権限で起動されたCLIプロセスは、実行ユーザーがアクセス可能な範囲のホームディレクトリ、認証情報、他のプロジェクトフォルダ、ネットワーク等に自由にアクセスできます。信頼できないリポジトリやIssueを処理する場合、または本番・共有環境で実行する場合は、コンテナや仮想マシン（VM）などのOSレベルの隔離層を併用することを強く推奨します。

### `grok-cli`（Grok Build）を使う場合

- **認証**: Orchestuneは資格情報を扱いません。事前に `grok login`（ヘッドレス環境では `--device-auth` を併用）を実行するか、ディスパッチャを動かす環境に `XAI_API_KEY` を設定してください。
- **権限**: `--always-approve` は承認をバイパスするため、他のローカルCLIと同様に `--apply` では `--allow-unsafe-agent-execution` が必須です。プレビューはフラグなしで起動計画を確認でき、プロセスは起動しません。`~/.grok/config.toml` やプロジェクトの `.grok/config.toml` にある deny ルールと `PreToolUse` フックは引き続き有効で、Orchestuneは上書きしません。承認待ちで止まったタスクは、既存の `task_timeout_seconds` によるゾンビGCで回収されます。
- **plan review**: `--always-approve` でも plan review はスキップされないため、プリセットは無人実行で停止しないよう `--no-plan` を付けます。
- **プロファイル**: `[execution_profiles.<name>.grok-cli]` で `model` と `reasoning_effort` を指定でき、それぞれ `--model` / `--effort` として渡されます。`--effort` の受理値は公開されていないため、Orchestuneは値を検証しません。不正な値ではGrokがエラー終了し、既存の early-death 経路で扱われます。`grok-cli` のテーブルがなければGrokの既定モデルで動きますが、`--profile X` を明示した場合に `X` に `grok-cli` のエントリがなければ、これまでどおり検証エラーになります。
- **ログと usage**: 出力はNDJSON（`--output-format streaming-json`）として `logs/<branch-slug>.log` に追記されます。JSONスキーマが公開されていないため、汎用の usage パーサだけが適用されます。`usage.input_tokens` / `output_tokens` が見つからなければ usage は取得できず、`max_tokens_per_task` を設定していても判定は `unknown`（`allowed` ではない）になります。モデル名や料金を推測で埋めることはありません。
- **対象外**: セッション上限検知（#1270）は `claude-cli` 専用のため、Grokの上限到達は通常の early-death / reclaim として扱われます。

別途、許可設定ファイルを準備するステップは不要です。`orchestune doctor --fix`は必要に応じた空リポジトリ初期化と必須のGitHubラベルの起票を行います。

### CLIを持たないエージェントへの橋渡し（Muse bridge、実験的）

エージェントの中にはCLIの入口を持たないものがあります。たとえばClaude CodeのようなCLIではなく、Museはアプリやチャットのランタイム経由で動作し、プロンプトを受けて作業が終わると終了するようなローカルバイナリを提供しません。`scripts/muse_bridge.py` のブリッジ用スーパーバイザは、`local` ターゲットのカスタム `local-cmd` を使って、そうしたエージェントをディスパッチにつなぎます。

```toml
# orchestune.toml
dispatch-target = "local"
local-cmd = "python3 scripts/muse_bridge.py --issue {issue_number} --branch {branch_name} --worktree {worktree_path} --context {context_json}"
task-timeout-seconds = 0
```

動作の流れ:

1. ディスパッチャがタスクをclaimしてworktreeを作成し、ローカルCLIとまったく同じようにスーパーバイザをデタッチドプロセスとして起動します。
2. スーパーバイザは `request-<issue>.json`（Issue、ブランチ、worktree、コンテキストのパス、自PID）をinboxディレクトリ（既定は `~/.orchestune-muse/inbox`、`--inbox-dir` または環境変数 `ORCHESTUNE_MUSE_INBOX_DIR` で変更可）へ原子的に書き、待機中は `heartbeat-<issue>.txt` を更新し続けます。
3. 外部エージェントがinboxを監視し、指定されたworktreeで作業して、プルリクエストを作成し、そのworktreeから `orchestune agent complete` を実行します。その後に初めて、マーカー `done-<issue>.json` に `{"status": "done"}`（続けられない場合は `{"status": "blocked", "reason": "..."}`）を書きます。
4. スーパーバイザは `done` で終了コード0、`blocked` で1、タイムアウト（`--timeout-seconds`、既定 `0` = 無期限に待つ）で2を返します。

成立の鍵は2つの契約です。第一に、タスク完了はスーパーバイザの終了ではなく `orchestune agent complete`（Outcome Recordと `status:done` ラベル）で捕捉されます。マーカーはスーパーバイザへの終了合図にすぎません。第二に、エージェントの作業中、スーパーバイザは生き続けます。`early-death-window-seconds` 以内にコミットなしで終了したローカルプロセスは起動失敗として再キューされるため、「ファイルを書いて即終了する」橋渡しは成立しません。同じ理由で `task-timeout-seconds = 0`（またはエージェントの想定作業時間より長い値）を設定してください。ディスパッチャとエージェントはinboxディレクトリを共有する必要があるため、実運用では両方を同じホストで動かします。ローカルCLIディスパッチと同じ構図で、自分のVMがワーカーになる形です。

---

## 6. GitHub Actions上での定期実行とcross-runner直列化

[統合パイプライン (architecture/integration.md)](architecture/integration.md#3-排他制御と設計前提)に記載の通り、ローカルのファイルロックは複数のCIランナー/マシンをまたいだ同時実行を守りません。このため、`orchestune dispatch` を定期実行する場合は、次の単一実行者契約を運用で満たしてください。

### 6.1 単一実行者契約（サポート範囲）

標準サポート構成は「対象リポジトリにつき同時に1つの制御実行者」です。対象の親Issueがどれであっても、同じリポジトリを扱う全dispatch入口を同一の直列化スコープへ入れます。親単位の並行制御とリポジトリ横断（アカウント共通）のquota保護は対象外です。

| 資源／処理 | 必須の運用条件 | 既存機構の保証範囲 |
| --- | --- | --- |
| 候補取得、依存・footprint判定、起動予約、ラベル／本文更新、起動・recovery・GC | 同一リポジトリの制御処理を直列化 | run-stateロックは同一ローカル資源のみ。別path・別clone・別マシンを保護しない |
| not-needed review、Integrator、Semantic Reviewの起動／復旧、親ブランチ更新、子／親Issue完了 | dispatch開始から後処理終了まで直列化を維持 | 各ローカルロック／ref競合検出は局所的な防御 |
| run-state、intent journal、review状態、worktree、実行中PID | 1つの運用所有者が継続して管理し、移管時に状態を引き継ぐ | 同時実行を止めるだけではローカル状態の消失・他マシンのPIDを復元できない |

- 「単一実行者」は**制御・統合プレーン（`dispatch` / `gc` / Integrator）**の契約です。複数マシンからの同時 `dispatch` は引き続き非サポートです。一方、**実行ワーカー**は複数マシン・別 clone からの **Pull 参加（`orchestune agent claim --next`）** を公式サポートしており、Git ref の CAS リース（`refs/orchestune/leases/issue-<N>`）と 3 層分散 Footprint 照合（ローカル `active_worktrees`・リモートリース・オープン PR / `status:in-progress` フォールバック）で保護されます。通常の `claim`／`complete` も各所有権・状態ロック契約に従って併用できます。
- 定期実行する `orchestune gc --apply`は、dispatchと同じ直列化スコープ（Actionsでは同じgroup）へ入れます。`orchestune recover --apply` などの一回限りの操作は、制御実行者の停止を確認してから行います。
- 契約外の構成（独立した状態からの同時実行）では、起動予約の上書きや同一タスクの重複選出が起こり得ます。
- **ロック責務境界（3 層構成）**:

  | ロック層 | 保護対象・スコープ | 使用条件と役割 |
  | --- | --- | --- |
  | **Git ref リモート排他ロック**（`refs/orchestune/dispatch-locks/parent-issue-{N}`） | 複数ホスト（Cloud Run Jobs / GitHub Actions / ローカル PC）間および単発 `dispatch --apply` / `--loop` 間 | `origin` あり環境での多重起動防止の正本（`dispatch-remote-lock = "auto"` または `"required"`）。Git ref CAS で取得・TTL 延長・終了時解放を行います（dry-run 時は取得しません）。 |
  | **`.dispatch-loop.lock`**（`run_state_path` から導出され、linked worktree からも primary checkout の同一ファイルへ解決） | 同一ローカル clone 内での `orchestune dispatch --apply --loop` の二重起動 | `origin` あり環境ではリモートロックへ統合されます。`dispatch-remote-lock = "off"` または `"auto"` かつ `origin` なしのオフライン／ローカル専用環境のみ**フォールバックとして使用**します（二重 `--loop` を終了コード `2` で拒否しますが、別 clone・別マシン・CI ランナーとの同時実行は防げません）。 |
  | **`run_state.lock`** | 同一ホスト上の `run_state.json` 同時書込 | 同一ホスト上の `dispatch` / `claim` / `complete` / `gc` による `run_state.json` 同時書込を防ぐローカル mutex であり、リモートロックでは代替できないため維持されます。`--loop` のサイクル間待機中は保持しないため、`orchestune agent claim` / `orchestune agent complete` / `orchestune status` を阻害しません。 |

### 6.2 所有者の単位と移管

- 所有者の単位は run-state の解決先です。同じcloneのlinked worktreeやサブディレクトリからの起動は、`claim/workspace.py:resolve_claim_workspace` によりprimary checkoutの `run_state.json`／`run_state.lock` へ解決されるため、同じ所有者として扱われます。dispatchに `--run-state` 引数はなく、配置は設定の `run_state_path`（相対パスはprimary checkout基準）で決まります。
- 別clone、`run_state_path` に別の絶対パスを指定した構成、別マシンは独立した所有者です。共有ファイルシステム上のロックは保証しません。
- ローカル運用では、1つの常駐所有者／スケジューラーからCLI全体（後処理を含む）を直列に起動します。サイクルロックがあることを理由に、複数CLIの同時起動をサポート構成にはしません。
- 移管手順: (1) 新規tickを止める → (2) 旧制御プロセスと後処理の停止を確認 → (3) 実行中タスク・予約・worktreeを確認して状態を引き継ぐ → (4) 新しい所有者を開始。停止を確認できない場合は、新しい所有者を自動で開始しません。
- ActionsとローカルCLI／Cloud Routine／外部cronの併用、forkなど別リポジトリのworkflowから同じ対象を更新する構成は、Actionsのgroupでは守れません（非保護）。

### 6.3 GitHub Actionsでの構成要件

標準のconcurrencyは次のとおりです（mapping形で、文字列の短縮形にはしません）。

```yaml
concurrency:
  group: orchestune-control-${{ github.repository }}
  cancel-in-progress: false
```

- groupに親Issue番号・`github.workflow`・branch/ref・run ID・runner名を入れません。`schedule` と `workflow_dispatch` は同じgroupにします。複数のworkflowが同じ対象を制御する場合も同じgroupにします。jobごとの独立groupや親ごとのgroupは標準構成にしません。文字列短縮形（`concurrency: <group>`）は `cancel-in-progress` を明示できないため使いません。
- workflowのトップレベルで、診断からdispatch・後処理の終了までを1つのrunに収めます。バックグラウンド化、子workflowへの非同期の引き渡し、matrixによる複製はしません。
- 待機中のrunは新しいrunに置き換えられ得ます（GitHubの既定のqueue挙動で、FIFOや全tickの実行は保証されません）。実行中のrunは `cancel-in-progress: false` により中断されませんが、手動cancel・timeout・runner消失は防げません。異常終了後は既存のrecovery手順で状態を確認してください。
- 待機runの置換を無害にするため、1つのrunが対象の全親を同じstepの中で順に処理します（親ごとにrunを分けると、親Aの待機runが親Bのrunに置き換えられて親Aが処理されない飢餓が起こります）。対象親は、`workflow_dispatch` の任意input `parent_issue` が指定されればその親だけ、それ以外（scheduleを含む）はリポジトリ変数 `ORCHESTUNE_PARENT_ISSUES`（空白区切りの正整数）の全親です。手動指定だけの親は、置き換えられると再実行されません。継続運用する親は変数へ登録し、完了したら外してください。
- 制御jobには `timeout-minutes` を明示します。1 runで全親を処理し、各親でIntegratorのCIも走るため、「親の数 × Integratorのtimeout」に余裕を持たせてください。timeoutは後処理の途中で止まり得るので、超過時はrecovery手順で確認します。
- Actions上の制御実行は外部target（`cloud-routine`／`codex-cloud`）だけにします。ローカルプロセスtarget（`local`／`claude-cli`／`agy-cli`／`codex-cli`／`grok-cli`／`auto`）は、ジョブ終了時にプロセスとworktreeが失われるため使いません。外部targetは資格情報が解決できないと警告だけでローカル起動へフォールバックするため、secretsから制御stepの `env:` へ渡します（`cloud-routine`: `ORCHESTUNE_ROUTINE_ID`／`ORCHESTUNE_ROUTINE_TOKEN`、`codex-cloud`: `ORCHESTUNE_CODEX_CLOUD_ENV`。IDとCodex環境は設定の `routine_id`／`codex_cloud_env` でもよいですが、tokenはenvだけです）。
- `inputs`／`vars` はstepの `env:` で受け取り、`run:` 本文へ `${{ }}` で直接展開しません（script injection対策）。

**runner上で失われるローカル状態**: 次の状態はキャッシュやartifactで永続化しません（`actions/cache` はキーが不変で後勝ちの書込ができず、所有権の継続を証明できないためです）。影響を許容できない場合は、永続するself-hosted runnerまたはローカルの単一所有者運用にしてください。

| ローカル状態（既定パス） | 失われたときの影響 |
| --- | --- |
| `run_state.json`（`run_state_path`）の `task_reclaim_counts` | 回収回数（`count`／`pending`）、早期終了の再投入回数（`early_death_retry_*`）、AIレビュー待機タイムアウトの再投入回数（`review_timeout_retry_*`）、claude-cliのセッション上限による再投入回数（`usage_limit_retry_*`）がrunごとに0へ戻り、`--max-task-reclaims` と早期終了・review timeout・セッション上限の再投入上限がrunをまたいで効かない。targetごとのセッション上限cooldown（`usage_limit_cooldowns`）も失われ、上限が解除される前にclaude-cliを再起動し得る。backoffの次回起動時刻と未確定の予約も失われる（上限超過で `status:blocked-human-review` になったタスクはラベルが残るので再投入されない。recompute・base-branch-redの回数はIssue側に残る） |
| 同 `active_worktrees`／`completed_worktrees`／`launch_history` | 毎回GitHubのラベル・PR・ブランチ・親Issue本文から再構成する。起動枠の予約履歴は親Issue本文側にも保存される |
| 同 `pending_lock_release_notices` | 未送信の外部ロック解除通知の再送が失われる |
| 同 `completion_journal`／`completion_reservations`／`completion_replay_receipts`／`recovery_receipts` | 進行中のcompleteの再開用journalと、GCが照合する予約・replay・復旧のreceiptが失われる。正規のOutcome RecordはIssueコメントに残るが、journalやreceiptからの冪等な再開・再発行は保証されないため、異常終了後は `orchestune recover` と[状態復旧](architecture/state-recovery.md)の手順で確認する（個別の復元可否は確認できていない） |
| `run_state.status-intents.json`（`run_state_path` と同じ場所） | 実行途中のstatus repairのintent journalが失われ、PLANNED／APPLIEDのintentを次サイクルで照合できない。ラベルの実状態はGitHubが真実なので再観測で再計画されるが、途中状態の突合せ記録は確認できていない |
| `not_needed_review_state.json`（`not_needed_review_state_path`） | 検証依頼済みのnot-needed reviewのpending一覧が失われ、`not-needed-review:passed`／`failed` ラベルのポーリングによるクローズが行われなくなる。依頼済みレビューの追跡が切れるため、該当Issueは人手で確認する |
| `run_state.promotion-reports.json`（`run_state_path` と同じ場所） | status repair の昇格のうち、検証済みで `events.jsonl` にまだ載っていない未報告分が失われ、後の cycle が検証した昇格が報告されなくなる。ラベルには影響しない。破損したファイルは空として読まず、報告を保留してファイルを残す |
| `events.jsonl`（`events_log_path`） | dispatch cycle の履歴。報告済みの昇格（`promotion_events` の `intent_id`）の確定記録でもある。これらの行を残さずに切り詰め・ローテーション・移行をすると、未報告の昇格が二重に報告されうる。JSON として不正な行があると、直すまで未報告の昇格を全て保留する |
| `logs/`（`log_dir`）・`.orchestune/reports/dispatch`（`report_dir`） | ログ・報告の履歴だけが失われる |
| `worktrees/`（`worktree_root`）と `worktrees/.holds/` | ローカルtargetのworktreeとhold記録が失われる（外部targetに限定する理由） |

#### 6.3.1 導入用workflow例

[`examples/dispatch-single-executor.yml`](../examples/dispatch-single-executor.yml) は上記の要件を満たすworkflow例です（schedule＋手動入口、トップレベルの共通group、単一の同期job、親供給と同一stepでの親の直列処理、自己診断ゲート）。

- 推奨コピー先は `.github/workflows/orchestune-dispatch.yml` です。`.github/workflows/` 直下であれば別名でも、ゲートが `GITHUB_WORKFLOW_REF` から自身のパスを導出するので動きます。dispatchの前に `orchestune doctor --execution-mode actions --workflow <自身のパス>` を1回実行し、診断のerrorや資格情報の空値（名前だけを出し値は出さない）があればdispatchを1件も開始せずjobを止めます。
- 有効化の前に置き換える箇所は `ORCHESTUNE_VERSION`、cron、`timeout-minutes`、secret名、dispatchのtargetです（`codex-cloud` を使う場合は、target・資格情報のenv名・ゲートの確認を替え、別途Codex CLIをrunnerへ導入して認証します）。
- 対象の親はリポジトリ変数 `ORCHESTUNE_PARENT_ISSUES`（空白区切りの正整数）へ登録し、完了した親は外します。手動の `parent_issue` input だけで指定した親は、待機runが置き換えられると再実行されません。不正値・重複はdispatchを開始せずrunが失敗し、空なら成功終了します。1つの親が失敗しても残りを処理し、最後に非0で終了します。
- Actions外の実行（ローカルCLI・Cloud Routine・外部cron）はこの設定では止められません。併用しないか、所有者を移管してください（6.2参照）。
- 本リポジトリ自身ではこの例を有効化していません。

#### 6.3.2 リモート排他ロックの運用手順（Cloud Run Jobs / GitHub Actions）

Cloud Run Jobs・GitHub Actions や複数ホスト環境で `orchestune dispatch --apply`（単発・`--loop` 双方）を運用する場合は、`orchestune.toml` で Git ref CAS リモート排他ロック（`refs/orchestune/dispatch-locks/parent-issue-{N}`）を明示設定します。

```toml
dispatch-remote-lock = "required"   # 既定値: "auto"
dispatch-lock-ttl-seconds = 900     # 下限: 60（秒）
```

- **推奨構成**: Cloud Run Jobs や GitHub Actions では `dispatch-remote-lock = "required"` を指定し、`origin` 欠落やリモート障害時にローカルロックへフォールバックしないようにします。`dispatch-lock-ttl-seconds = 900`（下限 60 秒）を基準とし、実行中は残り TTL が `ttl_seconds / 2` を下回るとフェーズ境界・サイクル開始時・長時間フェーズ中のバックグラウンド heartbeat で自動延長されます。
- **OOM / 強制終了時の自動回収**: コンテナ OOM や強制終了により解放処理が走らず終了した場合でも、TTL（`expires_at`）経過後に次サイクルが Git ref CAS 奪取で自動回収します。
- **Fail-Closed 停止**: 競合（`CONFLICT`）、通信失敗・権限不足（`DENIED` / `FAILED`）、破損ペイロード（`CORRUPT`）、延長時の他者奪取検知（`OWNER_MISMATCH` / `ALREADY_ABSENT`）が発生した場合、ローカルロック（`.dispatch-loop.lock`）へ黙ってフォールバックせず**終了コード `2` で Fail-Closed 停止**します。
- **`holder_id` 解決順**: 診断用にロックペイロードへ記録される保持者識別子（機密情報は含まない）は、以下の優先順で解決されます。
  1. `CLOUD_RUN_EXECUTION`
  2. `GITHUB_RUN_ID` + `GITHUB_RUN_ATTEMPT`（`gha-<GITHUB_RUN_ID>-<GITHUB_RUN_ATTEMPT>`、`GITHUB_RUN_ATTEMPT` 未設定時は `gha-<GITHUB_RUN_ID>`）
  3. `<hostname>-<PID>`

### 6.4 既存導入先の移行

旧来の親単位group（`orchestune-integrate-…-${{ inputs.parent_issue }}`）は本契約では不合格です。group名の接頭辞も変わるため、移行中に旧workflowと新workflowが同じgroupに入ることはありません。次の順に切り替えてください。

1. 旧workflowを無効化（`gh workflow disable` 等）し、新規tickを止める。
2. 旧workflowの実行中・待機中のrunがないことを確認する。実行中のものは完了を待つ（cancelしない）。
3. 旧workflowファイルを `.github/workflows/` から削除する。有効／無効はオフライン診断で判定できないため、非標準groupで直接dispatchを含むファイルが残っていると、新workflowの自己診断が `dispatch.repository.other_entrypoints` のerrorで止まる。
4. 新workflowを追加し、`orchestune doctor` がerrorなしであることを確認してから有効化する。

### 6.5 `orchestune doctor` による診断

```bash
orchestune doctor
orchestune doctor --online
orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml
orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml --json
orchestune doctor --execution-mode local
orchestune doctor --execution-mode local --online
```

`--execution-mode` は省略できます。省略時は `GITHUB_ACTIONS` が完全一致で `true` のときだけ actions になり、未設定・`false`・`TRUE` などは local になります。明示した `local` または `actions` は環境変数より優先します。actions では `--workflow PATH` が必須です。local に `--workflow` を渡すと終了コード 2 です。`--workflow` からモードは推測せず、環境変数から workflow のパスも補いません。

`--workflow` は複数回指定できます。診断は既定ではオフラインで、GitHub APIの呼出し・状態変更を行いません。`--online` を付けた場合のみ、GitHub 認証の確認（`dispatch.readiness.auth`）を行います。

- 終了コード: `0` = 静的設定にerrorなし、`1` = 設定errorあり、`2` = 引数不正。warning／not_checkedだけなら `0` です。
- **設定診断は運用所有権の保証ではありません。** 終了コード0でも、別マシン・別clone・Actions外の入口との競合がないことは確認されていません。
- statusは `ok`／`warning`／`error`／`not_checked`（静的には判定できず、運用での確認が必要）です。

| code | 内容（error／warning／not_checkedになる条件の要約） |
| --- | --- |
| `dispatch.config.readable` | `orchestune.toml`／`pyproject.toml` の読込・検証に失敗するとerror（targetや資格情報も決められない） |
| `dispatch.workflow.readable` | 指定ファイルの欠落・読取不能・YAML不正・重複keyはerror |
| `dispatch.actions.group` | トップレベルgroupが標準式 `orchestune-control-${{ github.repository }}` と一致すればok。文字列短縮形・欠落・空・親／workflow／ref／run等による分割・workflow間の不一致はerror |
| `dispatch.actions.cancel` | 明示的な `cancel-in-progress: false` だけok。欠落・true・文字列・動的式はerror |
| `dispatch.actions.parallelism` | 直接dispatchを実行するjobのmatrix、job-level concurrency、複数制御job、バックグラウンド起動はerror |
| `dispatch.actions.entrypoint` | 同期dispatch入口を特定できればok。検出できなければnot_checked |
| `dispatch.actions.target` | 外部target（`cloud-routine`／`codex-cloud`）はok、ローカルプロセスtargetはerror、静的に決定できなければnot_checked |
| `dispatch.actions.credentials` | 外部targetに必要な資格情報が制御stepから見える `env:` で受け渡されていればok、欠落はerror |
| `dispatch.readiness.discipline` | `AGENTS.md`、`CLAUDE.md`、`.agents/AGENTS.md` のいずれかがファイルならok。無ければwarning |
| `dispatch.readiness.ci_definition` | `.github/workflows/` 直下に `*.yml` / `*.yaml` がある、CI コマンド候補が検出される、または明示された `ci-command` の先頭実行ファイルが存在すればok。無ければwarning |
| `dispatch.readiness.ci_command` | 設定された `ci-command`（または未設定時のフォールバック先 `platform_ci_script_relative()`）の実行ファイルが存在すればok。無ければwarning |
| `dispatch.readiness.executor` | 実行先（local、CLI、cloud設定）の実行ファイルまたは必須設定が確認できればok。不足時はwarning |
| `dispatch.readiness.reviewer` | 子タスクのレビュー担当（設定または自動解決）のCLIが確認できればok。未解決またはCLI不足時はwarning |
| `dispatch.readiness.ignore` | `.gitignore` に `orchestune.toml` と `.orchestune/` の除外設定があればok。不足時はwarning（注: 現行の `_check_ignore()` は `.orchestune/` 外に配置された個別ランタイムパスまでは自動検査しないため、ルート直下配置を維持する場合は手動で `.gitignore` へ追記すること） |
| `dispatch.readiness.auth` | `--online` 指定時のみ診断。GitHub 認証が確認できればok。未認証・失敗時はwarning |
| `dispatch.local.serialization` | localモードでは常にnot_checked（単一所有者とCLI全体の直列実行を運用で確認） |
| `dispatch.repository.other_entrypoints` | 指定外workflowの直接dispatch。標準groupならwarning、欠落・非標準groupはerror（旧workflowの残置を含む）。localモードでは直接dispatchを含むworkflowがあればwarning |
| `dispatch.repository.other_control_entrypoints` | 適用モードの `orchestune gc --apply`／`orchestune recover --apply` を検出。標準groupならok、それ以外はwarning |
| `dispatch.external_ownership` | 別マシン・別clone・Actions外入口は常にnot_checked |
| `dispatch.state.continuity` | 永続状態・worktree／PIDの引継ぎは常にnot_checked（6.3の表を確認） |

### 診断コードから手順を引く

導入先リポジトリで次を確認します。warning だけのとき doctor の終了コードは 0 です。行の status を読んでください。出力に資格情報の値は含めません。

| 確認したい項目 | コマンド・出力 | 対応 |
| --- | --- | --- |
| 設定読込と導入準備 | `orchestune doctor --execution-mode local` の `dispatch.config.readable` と `dispatch.readiness.*` | その行の evidence と remediation に従い、設定ファイル、CI、実行先、レビュー担当を確認する |
| GitHub 認証 | `orchestune doctor --execution-mode local --online` の `dispatch.readiness.auth` | `gh` の有無、認証、認証ユーザーを確認する。不足時はこの節の前にあるインストールと GitHub 認証へ進む |
| 対象リポジトリ | `git remote -v` と `gh repo view --json nameWithOwner` | remote と解決された `owner/repo` が導入先か確認する。異なる場合は clone か remote を直す。書き込み権限は導入先で別に確認する |
| Actions の静的構成 | `orchestune doctor --execution-mode actions --workflow .github/workflows/orchestune-dispatch.yml` の `dispatch.workflow.readable`、`dispatch.actions.*`、`dispatch.repository.*` | workflow のパス、単一実行、直接の `orchestune dispatch --apply`、外部 target、`env:` を §6.3 と [workflow 例](../examples/dispatch-single-executor.yml) と照合する |

Actions の target は、引数、設定、Actions 既定値の順で決まります。credentials が不足すると、evidence に `missing:` と名前が出ます。その名前を、workflow、job、step の順で見える `env:` と照合します。`cloud-routine` は `ORCHESTUNE_ROUTINE_TOKEN` が必要です。`routine_id` が未設定なら `ORCHESTUNE_ROUTINE_ID` も必要です。`codex-cloud` は `codex_cloud_env` が未設定なら `ORCHESTUNE_CODEX_CLOUD_ENV` が必要です。式を解決したあとの secret の値、実際の権限、他の実行者との競合は、この静的診断では分かりません。`dispatch.actions.target` と `dispatch.actions.credentials` の remediation は、この §6.3「GitHub Actionsでの構成要件」を指します。

直接dispatch入口として検出するのは、`orchestune dispatch`、`orchestune-dispatch`、`python -m orchestune.dispatch.dispatcher` です（`--apply` を指定した入口が制御実行者に数えられます）。コマンド名の変数展開、分割できない行、`uses:` のactionやreusable workflowの内部、呼び出し先のscriptは検出できないため、`not_checked` になります。その場合は実行入口と後処理までの保護区間を手動で確認してください。

なお、本リポジトリ自身は現時点でOrchestuneのdispatchをGitHub Actionsのスケジュール実行では回しておらず（Cloud RoutineまたはローカルCLIへのディスパッチが前提）、上記は導入先リポジトリ向けの設定です。本リポジトリで実際にcron定期実行を有効化する際は、上記のconcurrency設定を含むworkflowファイルを別途`.github/workflows/`へ追加してください。

not-needed の新規完了・旧 journal から補填した世代は `not-needed-review:pending` と固定 Outcome により台帳消失後も依存を保留します。所有権復元やレビュー再起動は行いません。移行前に区別を残さず台帳を失った旧履歴は棚卸しが必要です。[移行・復旧手順](status-labels.md)を参照してください。

---

### 6.6 ローカル継続運転（`--loop`）と GitHub Actions 定期実行の使い分け

| 観点 | ローカル継続運転（`orchestune dispatch --apply -p <N> --loop`） | GitHub Actions 定期実行（§6.3） |
| --- | --- | --- |
| 向いている用途 | 個人開発・離席中の集中実行、ローカル CLI（`claude-cli` / `codex-cli` / `agy-cli` / `grok-cli`）利用 | チーム共有の常時運用、Cloud ターゲット（`cloud-routine` / `codex-cloud`）利用 |
| 直列化・排他範囲 | 同一ローカル clone 内の二重 `--loop` を `.dispatch-loop.lock` で防止（サイクル内は `run_state.lock`） | `concurrency.group`（`orchestune-control-${{ github.repository }}`）で Actions 内の run を直列化 |
| 同時併用 | **不可**（Actions 定期実行と同時稼働させない） | **不可**（ローカル `--loop` と同時稼働させない） |
| 移管時の確認（§6.2） | Actions workflow を停止し実行中 run 完了を確認してから `--loop` 開始 | `--loop` を `Ctrl+C` で安全停止し完了確認してから Actions を有効化 |

### 6.7 実行時状態ファイルの `.orchestune/runtime/` 集約と手動移行手順

リポジトリルート直下の散らかりを防ぎ `.gitignore` を最小化するため、新規導入リポジトリでは実行時状態ファイルを `.orchestune/runtime/` 配下へ集約する構成を推奨します（`orchestune.toml.example` の推奨値、および既存の `orchestune.toml`・ルート直下 `run_state.json` が無い新規環境で `orchestune config init` を実行した際の初期テンプレートに自動設定されます）。

```toml
run-state-path = ".orchestune/runtime/run_state.json"
events-log-path = ".orchestune/runtime/events.jsonl"
not-needed-review-state-path = ".orchestune/runtime/not_needed_review_state.json"
log-dir = ".orchestune/runtime/logs"
worktree-root = ".orchestune/runtime/worktrees"
report-dir = ".orchestune/reports/dispatch"
```

- `run-state-path` から派生する `.lock`・`.status-intents.json`・`.promotion-reports.json`・`.dispatch-loop.lock` も自動的に `.orchestune/runtime/` 配下へ配置されます。
- **最小 `.gitignore` 構成**: 6 パスすべてを `.orchestune/` 配下に収めた場合は、`.gitignore` に以下の 2 行を記載するだけで全実行時ファイルが Git 追跡対象から除外されます。

```gitignore
orchestune.toml
.orchestune/
```

- **全コマンド共通のパス解決と Split-Brain 防止**: `orchestune dispatch`・`maintenance` に加え、`resolve_claim_workspace()` を使用する `orchestune agent claim`・`complete`・`gc`・`recover` も、`明示 CLI 引数（--state 等）` → `orchestune.toml` / `pyproject.toml`（`[tool.orchestune]`） → `従来既定値（run_state.json / worktrees）` の優先順位で実効パスを解決します。これにより、`.orchestune/runtime/` を設定したリポジトリでも `dispatch` と単独コマンド間の Split-Brain が発生しません（なお、`orchestune status` は既定で `run_state.json` を参照するため、`.orchestune/runtime/` 配置時は `--run-state-path .orchestune/runtime/run_state.json` を指定してください）。
- **`orchestune doctor` による `.gitignore` 検査**: `dispatch.readiness.ignore`（`_check_ignore()`）は、設定が有効な場合に `orchestune.toml` と `.orchestune/` に加えて解決済みの実効ランタイムパス 6 件（`run-state-path`・`events-log-path`・`not-needed-review-state-path`・`log-dir`・`worktree-root`・`report-dir`）の `.gitignore` 除外を検査します。`.orchestune/` 配下以外に配置されたパスに除外漏れがある場合は `warning` となり、不足パターンまたは `.orchestune/runtime/` 配下への移行案内が `remediation` に表示されます。

#### 既存ルート直下配置からの手動移行手順

既存のルート直下配置（`run_state.json`・`events.jsonl`・`logs/`・`worktrees/` 等）に対する後方互換は維持されます。Orchestune は既存ファイルを無断で移動する暗黙マイグレーションを行いません（既存の `orchestune.toml` またはルート直下 `run_state.json` がある環境で `orchestune config init` / `edit` を実行した場合も既存パスを維持し、手動移行手順を案内します）。`.orchestune/runtime/` へ移行する場合は、以下の 4 ステップを手動で実施してください。

1. **制御実行者を停止しアクティブな claim を空にする**: 稼働中の `orchestune dispatch --loop` や定期実行（GitHub Actions 等）を停止し、すべての進行中タスクを完了・GC（`orchestune gc --apply`）または解放して `active_worktrees` が空であることを確認する（一時停止中でも `active_worktrees` に残った claim の `worktree_path` は移動に追従しないため、空にしてから移動する）。
2. **実行時ファイルを移動する**: `.orchestune/runtime/` を作成し、ルート直下の `run_state.json`（派生ファイル `.lock` / `.status-intents.json` / `.promotion-reports.json` を含む）・`events.jsonl`・`not_needed_review_state.json`・`logs/`・`worktrees/` を `.orchestune/runtime/` 配下へ移動する（残存する linked worktree を移動した場合は、移動**後**に primary checkout から新しいパスを指定して `git worktree repair .orchestune/runtime/worktrees/<name>` を実行し、Git のメタデータを更新する）。
3. **`orchestune.toml` を更新する**: 上記の 6 パスを `orchestune.toml`（または `pyproject.toml` の `[tool.orchestune]`）へ記載し、`.gitignore` に `orchestune.toml` と `.orchestune/` が含まれることを確認する。
4. **`orchestune doctor` で設定と除外を確認する**: `orchestune doctor --execution-mode local` を実行し、`dispatch.config.readable` と `dispatch.readiness.ignore` が `ok` であることを確認する。

## ローカル初回体験のセットアップ

新規の使い捨てディレクトリで、サンプルの計画を承認し、検証済みの差分を見て、保持するか採用するかを決めます。サンプルは既存プロジェクトの規律を継承しません。GitHub の認証、`gh`、remote、ラベル、dispatch 用の設定は使いません。

### 必須環境

- Orchestune、Git、`python` として実行できる対応 Python
- PATH 上の認証済み Codex CLI (`codex`) または Claude Code (`claude`)。`codex --version` または `claude --version` が成功すること
- モデル通信はオンラインです。モデル通信のオフライン実行には対応していません
- 試用元はブランチ上の clean な checkout です。開始前に `git status --porcelain` と `git remote -v` の出力が空で、初期 CI が通ることを確認します

レビューは同一製品の別セッション・別 worktree で行います。コマンドの詳細は[ローカル自律試行と起動コンテキスト §1](usage/trial-and-context.md#1-ローカル自律試行-orchestune-trial)にあります。

### サンプルを作る

最初のコミットに `calc.py` の `add(a, b)`、`test_calc.py` の標準ライブラリ `unittest` による加算テスト、検証コマンドを書いた `AGENTS.md`、`.gitignore` を入れます。`.gitignore` には `__pycache__/`、`*.pyc`、`/.serena/` を含めます。Serena が有効なエージェントは `.serena/` を作り、未追跡のままだと試用が `worktree_dirty` で止まります。trial の `.orchestune/` は、試用開始時に Git の `info/exclude` へ `/.orchestune/` として追加されます。サンプルのコミットには含めません。

POSIX shell:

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
printf '%s\n' 'calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。' > ../trial-request.txt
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
[System.IO.File]::WriteAllText((Join-Path (Split-Path (Get-Location) -Parent) "trial-request.txt"), "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。`n")
```

依頼ファイルはリポジトリの外に置きます。変更予定は `calc.py` と `test_calc.py` です。`user.name` と `user.email` は、このリポジトリだけに設定します。

### 計画を承認する

サンプルのルートで実行します。Codex CLI の場合:

```bash
orchestune trial start --repo . --request "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。" --agent codex --ci-command "python -m unittest test_calc.py"
```

Claude Code の場合は `--agent claude` にします。依頼文は `--request TEXT` で直接渡すか、`--request-file FILE` でファイルから読むか、両方を省略した場合は対話プロンプトで1行入力します。2つのオプションは同時指定できません。ファイルは UTF-8 strict、空でなく、最大1MiBとし、作業ディレクトリをクリーンに保つためリポジトリ外（例: `../trial-request.txt`）に置きます。空白のみ、UTF-8でない、制限超過の入力は、エージェント起動前に拒否されます。TTY がない状態で両方を省略すると、標準入力を読まずに終了コード2で失敗します。

標準入力と標準出力の両方が TTY のとき、計画の表示のあと `この計画で開始しますか? (yes/no) [no]:` と聞かれます。表示された `trial_id`、`goal`、`write_paths`、`ci_argv`、`plan_digest` を確認し、同意した時点で `yes` を入力します。計画が更新された場合は、最新の表示を確認してからその版を承認します。

TTY がない場合は、同じ start の標準出力をリポジトリ外へリダイレクトします。

```bash
orchestune trial start --repo . --request "calc.py に subtract(a: int, b: int) -> int を追加して a - b を返し、test_calc.py に減算のテストを追加する。" --agent codex --ci-command "python -m unittest test_calc.py" > ../trial-start.txt
```

`effective_phase: planned` と `reason: approval_required` を確認し、表示された実 ID と digest で再開します。

```bash
orchestune trial resume "$trial_id" --repo . --approve-plan "$digest"
```

`resume`、`status`、`result` の試行 ID は省略できます。省略すると `--repo` のアクティブな試行を使います。スクリプトで特定の試行を固定する場合や、終了した試行を再表示する場合（判断の記録でアクティブなポインタは消えます）は、明示の ID を残してください。

### 結果を見て判断する

```bash
orchestune trial status "$trial_id" --repo .
orchestune trial result "$trial_id" --repo .
```

`effective_phase: ready`、`approved_plan_digest`、同じ `head_sha` の CI と別セッションレビューの pass、`result` の `diff:` を確認します。現在の候補であるとき、テキストの phase 行は `effective_phase: ready (ローカルの採用候補)` です。`orchestune trial result "$trial_id" --repo . --json` の `ready_is_current` と、表示された base と head を使う `git diff "$base_sha" "$head_sha"` でも照合できます。`status` と `result` の終了コード 0 は表示できたことを表します。`start` と `resume` の終了コード 0 は、承認待ちの `planned` か、現在の `ready` です。採用するかどうかは、終了コードではなく phase と証跡で判断します。ここの例は固定の試行を対象にするため明示の ID を残しています。アクティブな試行が1つだけのときは、`status` と `result` は ID を省略して `--repo` のアクティブな試行を使えます。

止まったときは、表示された reason に従います。開始前から dirty だったものと、計画や CI が作った未追跡ファイルを分けます。想定外の生成物は、内容を確認してから対処します。

保持する場合:

```bash
orchestune trial result "$trial_id" --repo . --decision keep
```

試行がアクティブな間は `--decision` でも ID を省略できます。採用する場合は、試用元が clean で、開始時のブランチと base SHA にあることを確認します。実 ID の `trial/<ID>` を fast-forward で取り込み、そのあと採用を記録します。

```bash
git merge --ff-only "trial/$trial_id"
orchestune trial result "$trial_id" --repo . --decision adopted
```

`effective_phase: closed` と、選んだ decision を確認します。採用の記録は、元のブランチが trial の head を含んでいることを確認します。判断を記録するとアクティブなポインタは消えるため、終了した試行の再表示は明示の ID で行います（`orchestune trial result "$trial_id" --repo .`）。

