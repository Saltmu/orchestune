# Orchestuneへのコントリビュート

[English](CONTRIBUTING.md) | [日本語](CONTRIBUTING.ja.md)

このドキュメントでは、Orchestune自体の開発環境のセットアップ方法を説明します。別のプロジェクトでOrchestuneを*利用*したいだけの場合は、[README](README.ja.md)を参照してください。

## セットアップ

Python 3.12以上、uv、Node.js（[Node.js と Quint](#nodejs-と-quint) を参照）、GitHub CLI（`gh auth status`）がインストールされていることを確認し、依存関係をインストールします。

```bash
uv sync
```

続けて、以下を実行してGit pre-commitフックをローカルにインストールしてください。これにより `.gitignore` 対象ファイルの誤コミットが自動的にブロックされます（また、過去にインストールされた古い `pre-push` フックがあれば自動的に削除されます）。

* **POSIX (Linux / macOS)**:
  ```bash
  ./scripts/setup-git-hooks.sh
  ```
* **Windows (PowerShell)**:
  ```powershell
  .\scripts\setup-git-hooks.ps1
  ```

`setup-git-hooks`は、[gitleaks](https://github.com/gitleaks/gitleaks#installing)がまだ`PATH`上に無ければ`~/.local/bin`へ自動インストールします（`scripts/install-gitleaks.sh` / `.ps1`を参照）。`local-ci.sh` / `.ps1`側でも同様の自動リトライを行うため、新規環境で`gitleaks`が未インストールであることがローカルCI実行の妨げにはなりません。自動インストールに失敗した場合（ネットワーク未接続、未対応のOS/アーキテクチャ等）は、上記リンクから手動でインストールしてください。

### リモート Linux VM（Ubuntu 24.04 / AI エージェント実行環境）

Ubuntu 24.04 等のリモート Linux VM（Antigravity VM 等）では初期状態の Node.js が v22 であり、本リポジトリが要求する Node.js 24（[`package.json`](package.json) `engines.node`）やキャッシュ類が未整備の場合があります。以下の冪等スクリプトで Python 依存関係・SHA-256 検証付き Node.js 24・ロック済み Quint・Git フック・`gitleaks` をまとめてセットアップできます：

```bash
./scripts/setup-vm-env.sh
```

- **事前診断のみ（変更なし）**: `./scripts/setup-vm-env.sh --check-only`
- **新規シェルでの `PATH` 反映**: 非 root 環境で Node.js 24 / `gitleaks` を `~/.local/bin` へ導入した場合は、ログインシェルで `export PATH="$HOME/.local/bin:$PATH"` を反映してください。
- **`nvm` 導入済み環境での代替手順**:
  ```bash
  nvm install 24 && nvm use 24 && uv sync && ./scripts/quint-check.sh && ./scripts/setup-git-hooks.sh
  ```

#### `ci-evidence-source` 推奨方針と 600s タイムアウト対策

初回キャッシュ空の状態で `./scripts/local-ci.sh`（`full` モード）を実行すると約 10 分かかり、VM のコマンドタイムアウト（600s）に抵触しやすくなります。実行環境に応じて以下を選択してください：

| 実行環境 | 推奨 `ci-evidence-source` | ローカル CI 実行コマンド | 備考 |
| :--- | :--- | :--- | :--- |
| **リモート VM（GitHub Actions 有効・推奨）** | `"local-fast-and-remote"` | `./scripts/local-ci.sh --mode fast` | ローカル `orchestune.toml`（git-ignored）に `ci-evidence-source = "local-fast-and-remote"` と `required-ci-checks = ["ci (ubuntu-latest)", "ci (windows-latest)"]` を設定。ローカル検証を 2 分以内に抑えつつ、GitHub Actions `full` 通過を `orchestune agent complete` で Fail-Closed 検証。 |
| **オフライン / Actions 無効 VM（既定）** | `"local"`（既定） | `./scripts/local-ci.sh --mode full` | 事前に `./scripts/setup-vm-env.sh` で `uv sync`・`quint-check.sh` をウォームアップし、`ORCHESTUNE_TEST_WORKERS=2`・共有 `MYPY_CACHE_DIR`（既定有効）で実行。初回は 600s を超えうるためコマンドタイムアウトに余裕を持たせる。 |

2 CPU VM 向け環境変数プロファイルの詳細は [`docs/ja/usage/claim-and-complete.md`（ローカル CI モードと 2 CPU VM 推奨プロファイル）](docs/ja/usage/claim-and-complete.md#ローカル-ci-モードfast--fullと-2-cpu-vm-推奨プロファイル) を参照してください。

## Node.js と Quint

Node.js は **local CI の必須依存**です。依存解決の Quint チェック（モデルのサンプリング探索と、生成したトレースの本番ハーネスでの再生。[verification-contracts.md](docs/ja/verification-contracts.md#quint-model) を参照）を実行するためです。Node.js がないと `./scripts/local-ci.sh` / `.\scripts\local-ci.ps1` は Exit 2 で止まり、この手順を表示します。チェックを skip することはありません。

[`package.json`](package.json) の `engines` に書かれた **Node.js の major 版**（現在は LTS の 24）を、npm とともに導入してください。

* **Linux**: パッケージマネージャーまたは公式ビルドを使い、リリースの `SHASUMS256.txt`（https://nodejs.org/dist/）に載っている SHA-256 を確認します。たとえばアーカイブを `~/.local` に展開し、`node`・`npm`・`npx` を `PATH` の通ったディレクトリへリンクします。リモート Linux VM では `./scripts/setup-vm-env.sh` を使って SHA-256 検証付き導入と Quint 事前構築を一括実行できます。
* **macOS**: `brew install node@24`、または https://nodejs.org/ のインストーラー。
* **Windows**: `winget install OpenJS.NodeJS.LTS`、または https://nodejs.org/ のインストーラー。導入後に PowerShell を開き直してください。
* **WSL**: WSL の中に導入します。`/mnt/c/...` 経由で見える Windows の Node.js は Linux の Node.js ではなく、当てにしないでください。
* **Claude Code on the web**: 操作は不要です。[`.claude/hooks/session-start.sh`](.claude/hooks/session-start.sh) が、Node.js がない、または major 版が違うときに、固定した版を公式配布物から導入し（SHA-256 はその `SHASUMS256.txt` と照合）、続けて下のチェックを実行します。hook は nodejs.org と npm registry に到達できる必要があります。Web 環境のネットワーク設定が両方を許可しているかは、ここでは確認していません。許可されていない場合、hook は非0の終了コードで目に見える形で失敗し、ホストを許可するまで local CI は上のメッセージで止まります。

そのあと、ロックしたツールを導入して確認します。

```bash
./scripts/quint-check.sh        # Windows: .\scripts\quint-check.ps1
```

`npm ci` を実行し（Quint は `package.json` と `package-lock.json` で exact に固定してあり、グローバルの Quint は使いません）、導入された版が固定した版であることを確認します。間接依存の `adm-zip` は `package.json` の `overrides` で固定しています。Quint 自身の `^0.5.16` では修正版の 0.6.x に上がらないためです（Dependabot アラート）。Quint が修正版を要求するようになったら override を外してください。`local-ci` が自動で実行します。Exit 2 は Node.js がない、または major 版が違うこと、Exit 1 は導入または版の確認に失敗したことを表します。

## コード解析ツール（Serena MCP）

実装着手前の影響範囲調査に、[Serena](https://github.com/oraios/serena) をMCPサーバとして利用します（[#822](https://github.com/Saltmu/orchestune/issues/822)）。Pythonの言語サーバ（LSP）を介した型認識のシンボル・参照検索を提供するため、`depends_on` のように複数の型に同名で存在するフィールドを、テキスト検索と違って型ごとに区別して追跡できます。

接続設定はリポジトリ管理下で、バージョンは `serena-agent==1.7.0` に固定されています。JSON形式のMCP設定を読むクライアントは [`.mcp.json`](.mcp.json) を、Codexは [`.codex/config.toml`](.codex/config.toml) を読みます。両方の起動コマンドは同一に保ってください。**任意の導入**であり、未導入でも他の開発作業は行えます。

### 前提条件

[uv](https://docs.astral.sh/uv/getting-started/installation/) が必要です（`.mcp.json` と `.codex/config.toml` は `uvx` でSerenaを起動します）。

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

導入後、リポジトリ（またはその配下の worktree）でエージェントのセッションを開始し直すと、プロジェクトスコープのMCPサーバとして読み込まれます。MCPサーバはセッション開始時にのみロードされるため、設定を変更した場合はセッションの再起動が必要です。Codexでは `codex mcp list`（TUIでは `/mcp`）で検出を確認してください。`.mcp.json` だけでは Codex は設定されません。

### worktree と索引の対応

`--project-from-cwd` を指定しているため、Serenaはカレントディレクトリから上位へ辿り、`.serena/project.yml` または `.git`（**worktreeのポインタファイルを含む**）を持つ最近傍のディレクトリをプロジェクトルートとして解決します。`worktree/<BRANCH_SLUG>/` で起動したセッションはその worktree 自身をルートとするため、worktree 間で索引が混ざりません。

シンボルキャッシュは `<プロジェクトルート>/.serena/cache/<言語>/` に置かれ、`ファイルの相対パス → (内容のハッシュ, シンボル)` の形で保持されます。ハッシュが一致しないエントリは破棄され言語サーバへ再問い合わせされるため、branch を切り替えても古いcommitのシンボルが返ることはありません。手動での再索引は不要です。結果が明らかにおかしい場合のみ、その worktree の `.serena/cache/` を削除してください。

`.serena/`（索引・キャッシュ・memories）は `.gitignore` 済みです。コミットしないでください。

### フォールバックと無効化

MCPサーバが起動しない、または言語サーバが応答しない場合は、`rg`（ripgrep）や `grep` による既存のテキスト検索へフォールバックし、その旨をセッション固有の implementation plan に明記して作業を継続してください。テキスト検索は同名シンボルを型で区別できないため、確認範囲を広めに取ります。ツールの不調でタスクを停止させないでください。

エージェントの一時成果物は Git 管理外の `.orchestune/tmp/` 配下に置きます。セッションごとに `<artifact>-<issue-or-task>-<UTC timestamp>-<random>`（UTC は `YYYYMMDDTHHMMSSZ`、random は UUID 等）というディレクトリを作り、計画、PR本文、レビュー返信を格納してください。リポジトリ直下や OS グローバルの `/tmp` に固定名で作成してはいけません。

恒久的に無効化する場合は、エージェントのクライアント側でMCPサーバを無効化してください（Claude Codeでは `claude mcp` の設定、または `/mcp` からの切断）。

影響範囲の列挙・仕分け・実装後の照合の手順は [`skills/local-ci-developer/references/impact-scope.md`](skills/local-ci-developer/references/impact-scope.md) を参照してください。

## テストの実行

`pytest`を使用して、ユニットテストを実行します。
```bash
uv run pytest
```

テストは開発者のグローバルなgit設定を読みません。autouseのfixtureが
`GIT_CONFIG_GLOBAL`をテスト専用のファイル（コミット署名は無効）に向けます。
インストールされたgitのシステム設定は、そのまま適用されます。
さらに、OS間でモードのステージング挙動を揃えるため、fixtureはcommandスコープで
`core.filemode = false`を強制します。テスト用リポジトリで実行権をステージする場合は、
`os.chmod()`だけに頼らず、`git update-index --chmod=+x` / `--chmod=-x`または
`git add --chmod=+x` / `--chmod=-x`を使ってください。
テストで子プロセスの環境変数を組み立てるときは、`GIT_*`をまとめて消すと
この隔離まで消えるので、`get_clean_git_env()`を基にしてください。

設定読込み・インストーラーのpayload/移行で実symlinkを使う6件は、Windowsで
作成権限不足（`WinError 1314`）が発生した場合だけ理由付きでskipします。
OS名だけでskipせず、それ以外のファイルシステムエラーは失敗として扱います。
安全性・移行処理の検証には、symlink作成権限のあるWindows端末
（管理者として起動した端末、または承認済みの開発者モード設定。
[Microsoftの説明](https://blogs.windows.com/windowsdeveloper/2016/12/02/symlinks-windows-10/)を参照）で
`uv run pytest tests/test_config_document.py tests/test_installer_migration.py tests/test_installer_payload.py -n 0 -rs`
を実行し、この6件が権限不足を理由にskipされていないことを確認してください。
権限のない端末では`-rs`で理由を表示できます。共通ヘルパーの権限不足・別エラーの
判定テストは両環境で実行します。製品の安全性チェックは変更せず、テストが
Windowsの権限やセキュリティ設定を変更することもありません。

### テストスイートマーカー

収集されるすべてのテストは、以下のいずれか 1 つのスイートに属します:

- `unit`: 実インフラ境界を持たず、フェイク／モックで完結する分離されたモジュール・クラス・関数のテスト。
- `integration`: git、サブプロセス、ファイルロックなどの実境界をまたぐテスト。
- `e2e`: 公開 CLI や主要ワークフローをエントリポイントから成果物まで通しで検証するテスト。

マーカーが明示されていないテストは既定で `unit` と分類されます。スイートマーカーの重複付与は拒否されますが、`uses_real_file_lock` や `uses_real_parent_branch` などの実行特性マーカーは直交して併用できます。

厳密なマーカー検証付きでスイートを実行する場合:
```bash
uv run pytest --strict-markers -m unit
uv run pytest --strict-markers -m integration
uv run pytest --strict-markers -m e2e
```

ローカル開発の高速 TDD サイクルでは、実 git バイナリや外部サブプロセスを起動しない純粋ユニットテストを数十秒で実行できます:
```bash
uv run pytest -m "not integration" -q
```
実 Git リポジトリやサブプロセス、プロセス制御を検証するテストを実行する場合:
```bash
uv run pytest -m "integration" -q
```
コミットまたはプッシュの前には、必ず `./scripts/local-ci.sh`（Windows は `.\scripts\local-ci.ps1`）でフル検証を行ってください。

ローカルの開発ループを軽くするため、デフォルトの`pytest`実行にはカバレッジ計装を含めていません。カバレッジを確認する場合は、以下のように明示的にオプションを指定してください（`local-ci.sh`もこのオプション付きで実行します）。
```bash
uv run pytest --cov=orchestune --cov-branch --cov-report=term-missing
```

変更の途中では、触ったファイルだけを先に確認します。local CI の隔離テストなら次です。

```bash
uv run ruff format --check tests/test_local_ci_env_isolation.py
uv run ruff check tests/test_local_ci_env_isolation.py
uv run pytest -n 0 tests/test_local_ci_env_isolation.py
```

コミットまたはプッシュの前は、POSIX なら `./scripts/local-ci.sh`、Windows なら `.\scripts\local-ci.ps1` を実行します。`ORCHESTUNE_LOCAL_CI_TIMING=1` を付けると、工程ごとに標準エラーへ 1 行出ます。`elapsed_seconds` は 0 以上の整数で、1 秒未満は `0` になることがあります。通常実行ではこの変数を置かず、値が `1` のときだけ計測行を出します。

```bash
ORCHESTUNE_LOCAL_CI_TIMING=1 ./scripts/local-ci.sh
```

```powershell
$env:ORCHESTUNE_LOCAL_CI_TIMING = "1"
.\scripts\local-ci.ps1
```

### 内部シンボルのモック化

`unittest.mock.patch(...)` / `patch.object(...)` の対象が `orchestune.` または `scripts.` 配下のシンボルである場合（`subprocess` や `time.time`、`os.kill` のようなプロセス・OS境界、あるいは `FakeForge` のようなテストダブルは対象外）、`autospec=True` を指定してください（[#829](https://github.com/Saltmu/orchestune/issues/829)）。指定しない場合でも、対象シンボルの**改名・削除**は `patch(...)` の既定動作（`AttributeError`）で検知できますが、**シグネチャの変更**（引数の追加・削除・並び替え）は検知できません。モックは呼び出し方に関わらず何でも受け付けてしまうため、実体側の引数が変わってもテストは無反応で通過します。

```python
# 改名は検知できるが、引数の変更は検知できない:
with patch("orchestune.dispatch.worktree._branch_exists") as mock_exists:
    ...

# 実シグネチャから生成されたモックのため、引数の変更も検知できる:
with patch("orchestune.dispatch.worktree._branch_exists", autospec=True) as mock_exists:
    ...
```

以下の場合は `autospec=True` は適用対象外であり、付けない:
- 対象が既存の除外基準に該当するプロセス・OS・ライブラリ境界（`subprocess`、`os.kill`/`environ`/`getpid`、`time.time`/`sleep`/`monotonic`、`shutil`、`urllib`、`fcntl`、`msvcrt`、`pathlib.Path.cwd`/`home`）またはテストダブル（`FakeForge`、`fake_forge_proxy.*`、`MagicMock` ベースのフィクスチャ）である場合 — これらは設計上の境界・フェイクであり、検証すべき内部契約ではない。
- `new=`/`new_callable=` で呼び出し側が自前の差し替えオブジェクトを渡している場合（autospecが参照する「実シグネチャ」が存在しない）。
- 対象が非callable属性（例: `__file__`）である場合 — autospecはcallable向け。
- 対象がbuiltinやプラットフォーム条件付き属性（例: `open`、Windows限定の`ctypes`ハンドル）でモジュール上に常時存在するとは限らず `create=True` が必要な場合 — autospecは属性の実在を前提に内省するため適用できない。

## ローカルCIスクリプト

### 既定文字コードの警告

Linux と Windows の local CI は、pytest の実行中だけ
`PYTHONWARNDEFAULTENCODING=1` を設定します。Python の `EncodingWarning` は pytest の警告
サマリーに集約され、初期導入ではテストを失敗させません。サマリーには警告箇所が表示されます。
リポジトリ由来の警告は整理対象として扱い、依存ライブラリ由来の警告はパッケージ名と箇所を分けて
記録してください。どちらも一括 ignore で隠さないでください。

UTF-8 のファイルには `open`、`Path.read_text`、`Path.write_text` で
`encoding="utf-8"` を指定してください。OS ロケールの文字コードを意図的に使う場合は、その選択を
明示し、対応対象のロケールでテストします。リポジトリ内の既存警告を調査・解消した後、自リポジトリの
`EncodingWarning` をエラーへ昇格し、依存ライブラリの警告は別途評価する方針です。

コミットまたはプッシュする前に、ローカルCIスクリプトを実行してフォーマット、型チェック、およびテストを確認します。
* **POSIX (Linux / macOS)**:
  ```bash
  ./scripts/local-ci.sh
  ```
* **Windows (PowerShell)**:
  ```powershell
  .\scripts\local-ci.ps1
  ```
  Windows環境では既定で 2 ワーカーによる並列テスト（`-n 2`）が実行されます。環境変数 `ORCHESTUNE_TEST_WORKERS`（例: `$env:ORCHESTUNE_TEST_WORKERS = "4"` や `"0"`）または `PYTEST_ADDOPTS` を設定することで並列度を調整できます。GitHub Actions の Windows ジョブは 4 ワーカーで実行し、遅いテスト上位 30 件の所要時間を出力します。ローカルの既定値は 2 ワーカーのままです。実行時間を短縮するため、Windows ジョブではカバレッジ計測を行わず（`--no-cov`。90% のカバレッジゲートは Linux ジョブで検証します）、`TEMP`/`TMP` を高速な D: ドライブ上の `runner.temp` に向けます。ローカルで `local-ci.ps1` を実行した場合は従来どおりカバレッジを計測します。

  local CI の隔離テスト周辺を変えたときは、`uv run ruff format --check tests/test_local_ci_env_isolation.py`、`uv run ruff check tests/test_local_ci_env_isolation.py`、`uv run pytest -n 0 tests/test_local_ci_env_isolation.py` でそのファイルを確認します。上のスクリプトは全ゲートを実行する入口です。工程ごとの時間を出すには `ORCHESTUNE_LOCAL_CI_TIMING=1` を付けます。`elapsed_seconds` は 0 以上の整数で、1 秒未満は `0` になることがあります。通常実行では変数を置きません。

  ```bash
  ORCHESTUNE_LOCAL_CI_TIMING=1 ./scripts/local-ci.sh
  ```

  ```powershell
  $env:ORCHESTUNE_LOCAL_CI_TIMING = "1"
  .\scripts\local-ci.ps1
  ```

このスクリプトは以下のチェックを実行します。
1. **Ruff フォーマット & Lint チェック**: `ruff format` と `ruff check`
2. **Mypy 型チェック**: 型注釈の検証
3. **Quint ツール**: `scripts/quint-check.sh` / `.ps1` が `npm ci` を実行し、固定した Quint を確認します（[Node.js と Quint](#nodejs-と-quint) を参照）
4. **Pytest カバレッジチェック**: テストが通過し、カバレッジが90%以上であることを保証します。モデルの有界探索と、そのトレースの本番ハーネスでの再生も含み、seed・境界・ツールの版・件数をスクリプトが表示します
5. **シークレット・ローカルパススキャン**（`gitleaks`）: シークレットや `file:///home/<user>/...` のような絶対ローカルパスの漏洩を含むコミット・プッシュをブロックします。設定は[`.gitleaks.toml`](.gitleaks.toml)を参照してください。`local-ci.sh` / `.ps1`はgitleaksが未インストールの場合、自動インストールを試みます（`scripts/install-gitleaks.sh` / `.ps1`）。それでもインストールできない場合はスキップせずエラーで停止するため、push前に必ずこのチェックが実行されます。リモートCIでも念のため再検証されます。
