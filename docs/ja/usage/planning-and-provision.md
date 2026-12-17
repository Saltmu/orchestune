# 計画・起票・DAG検証

[English](../../en/usage/planning-and-provision.md) | [日本語](planning-and-provision.md)

タスク分解計画スキーマ、`orchestune provision`、`orchestune-dag`、`orchestune replan`、`orchestune remediate` の詳細リファレンスです。[使用方法とコマンドリファレンス](../usage.md)へ戻る。

---

## 1. タスク分解計画（Decomposition Plan）の仕様

メインとなる大きな開発タスク（「大きな石」）を並列実行可能なサブタスクに分解する際は、`.orchestune/tmp/decomposition-my-task-20260922T120000Z-550e8400/decomposition-plan.md` のような一意で Git 管理外のパスを作成します。セッションディレクトリは `<artifact>-<issue-or-task>-<UTC timestamp>-<random>` 形式とし、random には UUID 等を使い、生成したパスを `--plan` で明示してください。CLI の従来の `decomposition_plan.md` デフォルトは後方互換のため維持しますが、エージェントはリポジトリ直下や OS グローバルの `/tmp` に固定名の下書きを作成してはいけません。
このファイルは、上部にYAMLフロントマター形式でメタデータを記述し、下部（ボディ）に補足説明を記載する構成をとります。

### フォーマット例

```markdown
---
title: "大きな石（開発対象全体）の一行要約"
parent_issue_number: null  # orchestune provision が親Issue作成後に書き戻す（起票済Issue起点の場合はその番号）
parent_issue_source: derived  # 起票済Issue採用時は "adopted"、新規EPIC作成時は "derived"
subtasks:
  - id: setup-database
    description: "データベーススキーマとコネクションプールの初期化"
    priority: high
    footprint:
      - src/db/connection.py
    symbols:
      - db.get_connection
    depends_on: []
    overview: "アプリ全体が利用するDB接続基盤を用意する。"
    acceptance_criteria:
      - "コネクションプールの初期化テストが通ること"
    proposed_changes:
      - "src/db/connection.py に get_connection を追加"
    verification_plan:
      - "uv run pytest tests/test_connection.py"
    shared_contract: db-connection
    writes_shared_contract: true
    issue_number: null  # orchestune provision がこのサブタスクのIssue作成後に書き戻す

  - id: user-auth
    description: "ユーザー認証エンドポイントの実装"
    footprint:
      - src/auth/routes.py
    symbols:
      - auth.login_user
    depends_on: [setup-database]
    shared_contract: db-connection
    issue_number: null
---
# タスク分解計画の説明
この計画は、構築に必要な手順をまとめたものです...
```

### フロントマターのスキーマ定義

トップレベルには以下のフィールドがあります：

- **`title`** (文字列, 必須): 「大きな石」全体を表す一行要約。`orchestune provision`（後述）が親Issue（`[EPIC] <title>`）の起票に使用します。
- **`parent_issue_number`** (整数または`null`, 任意, 既定値 `null`): 親Issueの番号。起票済みIssueを起点とする場合はその番号を指定します。手動で設定しない場合、`orchestune provision`が親Issue作成（または既存Issueの再利用）後にこのファイルへ書き戻します。部分失敗からの再実行時に、この値が設定済みであれば親Issueは重複作成されません。
- **`parent_issue_source`** (文字列, 任意, 既定値 `derived`): 親Issueの由来。`adopted`（既存Issueを採用）または `derived`（計画の `title` から自動生成・解決）のいずれか。`adopted` の場合、タイトル一致検証をスキップして親Issue番号と親マーカーで検証・再利用します（フロントマターの指定だけで採用されるのは、すでにOrchestune EPIC形式のIssueに限られます。通常の既存Issueを初回採用する際は `--parent-issue <番号>` の指定が必要です）。
- **`subtasks`** (サブタスクのリスト, 必須): 各サブタスクは以下のフィールドを持ちます。

各サブタスクは以下のフィールドを持ちます：

* **`id`** (文字列, 必須): サブタスクを一意に特定するための識別子。ブランチ名やIssueのタイトル等に使用されます。文字列である必要があり、YAMLの数値・真偽値・日付・null・リスト（例: `id: 123`、`id:`、`id: []`）を指定した場合はエラーになります。数字だけのIDを使いたい場合は `id: "123"` のように引用符で囲んでください。
* **`description`** (文字列, 任意, 既定値 `""`): タスクが行う内容の短い説明。リスク検知の入力に使われます。
* **`footprint`** (ファイルパスのリスト, 任意, 既定値 `[]`): このサブタスクが変更・作成・削除する予定のファイルパス（リポジトリルートからの相対パス）。
* **`symbols`** (文字列のリスト, 任意, 既定値 `[]`): このサブタスクが作成または変更する関数名やクラス名。
* **`depends_on`** (サブタスクIDのリスト, 任意, 既定値 `[]`): このサブタスクが開始される前に完了していなければならない先行サブタスクの `id` リスト。依存がない場合は空配列 `[]` を指定します（省略した場合も依存なしとして扱われます）。
* **`priority`** (文字列, 任意, 既定値 `medium`): サブタスクの優先度。`high` / `medium` / `low` のいずれか。これ以外の値を指定した場合はエラーにはならず `medium` として扱われます。ディスパッチ時の選出スコアに影響します。
* **`overview`** (文字列, 任意, 既定値 `""`): 起票されるIssue本文の「概要」に転記される、`description` より詳細な説明。
* **`acceptance_criteria`** (文字列のリスト, 任意, 既定値 `[]`): 起票されるIssue本文の「受け入れ基準」に転記されるチェック項目。
* **`proposed_changes`** (文字列のリスト, 任意, 既定値 `[]`): 起票されるIssue本文の「変更内容」に転記される変更方針。
* **`verification_plan`** (文字列のリスト, 任意, 既定値 `[]`): 起票されるIssue本文の「修正・検証計画」に転記される検証手順。
* **`risk`** (真偽値, 任意, 既定値 `false`): `true` を指定すると、自動判定の結果によらずリスクありとして明示的にフラグを立てます（リスク理由に `explicit` が追加されます）。`false` を指定してもパスやキーワードによる自動判定は無効化されません。
* **`shared_contract`** (文字列, 任意, 既定値なし): レジストリやCLI配線のような共有拡張点を識別するタグ。`orchestune-dag` が比較するのは、その共有ファイルへ実際に**書き込む**と判定されたサブタスク同士のみで、契約に `depends_on` するだけの消費者（読み取り・importのみ）は対象外です。書き込み者pairはConflict Graphの排他制約となります。さらにPrecedence DAG上で順序付けられていない（どちらもどちらへも到達不能な）pairのうち、同じ契約の`shared-contract`排他辺で保護済みのpairを除いたものは、「先行関係が未指定で、所有者・順序要否の確認が必要」という警告として表示されます（排他と先行順序は別の事実で、排他辺は`depends_on`を生成しません）。
* **`writes_shared_contract`** (真偽値, 任意, 既定値 `false`): このサブタスクが `shared_contract` のファイルへ書き込むことを明示します。書き込み者かどうかは、まず `footprint` のパスが以下の命名カテゴリに一致するかで自動判定されます。
    * `registry`: `registry` / `registration` / `registrar` を含むファイル名（例: `src/format_registry.py`）
    * `cli-wiring`: `cli.*` / `__main__.*` / `main.*`
    * `public-api`: `__init__.py` / `index.ts` / `index.js` / `index.tsx` / `index.jsx`
    * `dependency-manifest`: `pyproject.toml` / `package.json` / `poetry.lock` / `uv.lock` / `package-lock.json` / `yarn.lock` / `pnpm-lock.yaml` / `Cargo.toml` / `go.mod`
    * 共有文書: リポジトリルート`docs/`配下の`.md`ファイルを`footprint`へ宣言している場合も書き込み者と判定されます（読むだけで`footprint`へ含めない消費者は書き込み者になりません）。この判定は`dag_ignore_patterns`では解除されません。

    上記に一致しない独自のファイル名（例: `src/db/connection.py`、`src/custom_hook.py`）へ書き込む場合は自動判定が働かないため、**`writes_shared_contract: true` の明示が必要です**。指定を怠ると、同じ `shared_contract` タグを付けていても双方が消費者と見なされ、警告は一切出ません。
* **`execution_profile`** (文字列または`null`, 任意, 既定値 `null`): サブタスクを実行するエージェントの抽象実行プロファイル名（例: `fast-code`、`complex-code`、`deep-reasoning`）。英小文字・数字・ハイフン・アンダースコアで構成され、32文字以内である必要があります。
* **`issue_number`** (整数または`null`, 任意, 既定値 `null`): このサブタスクのIssue番号。**手動で設定しないでください** — `orchestune provision`がこのサブタスクのIssue作成（または既存Issueの再利用）後にこのファイルへ書き戻します。設定済みの場合、`orchestune provision`はそのサブタスクのIssueを再作成せず再利用します。

`model_tier` は廃止され、計画でサポートされるフィールドではありません。既存計画から削除し、モデルの選択をターゲット別execution profileへ移行してください（[廃止されたモデルランクからの移行](dispatch-and-integration.md#廃止されたモデルランクからの移行)を参照）。

### 計画ファイルのライフサイクルと親Issueへの永続化（方針 (b)）

`decomposition_plan.md` は、計画作成・DAG検証・ユーザー承認（Stage 1〜3）の段階ではローカル（または作業worktree）上のドラフトファイルとして扱われます。
`orchestune provision`（Stage 4）を実行すると、親Issue（EPIC）の作成・採用および全サブタスクの起票・再利用完了後に、親Issue本文の `<!-- orchestune:decomposition-plan -->` ブロックへ目次形式（`plan_format: manifest-v1`）に射影された計画が1回だけ同期・永続化されます。親計画から起票済みエントリの長文・Footprintが除外されるため、大規模な分解計画でもGitHub本文上限（65,536文字）を超過しません。事前検査により、射影後の親Issue本文が上限に収まることをForge書き込み前に検証します。旧形式（全文章を含む計画）の親Issueは、次回以降の `provision`、`replan`、`remediation` の書き込み時に自動的に manifest-v1 形式へ移行されます。

- **親Issueへの永続化と起票済みサブタスクの正本（Source of Truth）**:
  AIエージェントの使い捨てworktreeが削除されてローカルの `decomposition_plan.md` が消失しても、親Issue本文に計画（各サブタスクの定義や起票された `issue_number`、説明文）が記録として残ります。ただし、起票済みのサブタスクについては、その文章（`overview`, `proposed_changes`, `acceptance_criteria`, `verification_plan`）および `footprint`, `symbols` の正本は子Issue本文となります。
- **計画ファイルを失った状態からの安全な復元と再実行**: `--apply` を省略すると、親子 Issue を検証して復元先を表示します。
  1. `orchestune provision --restore-plan <親Issue番号> --apply`（必要に応じて `--plan <出力先>` や `--template <テンプレートパス>`）を実行すると、親計画と各子Issue本文から完全な `decomposition_plan.md` が復元されます。起票済みエントリは各子Issue本文から最新の文章とFootprintが復元され（親に残った古い文章へはフォールバックしません）、未起票エントリは親計画の値が維持されます。復元後のローカル計画は全エントリがインライン展開された形式となるため、親計画が目次形式（`plan_format: manifest-v1`）であっても `plan_format` は付与されません。
  2. 親の構造と子の本文・メタデータ（`id`, `description`, `depends_on`, 共有メタデータ等）は厳密に照合され、不整合や子Issueの欠落がある場合は fail closed として復元を拒否します。
  3. 復元処理の最終段階で親および取得済みの子Issueを再取得して並行編集を検知した場合は出力を中止し再実行を促します（分散トランザクションは行わず、完全な同時点 snapshot は保証しません）。出力先ファイルは一時ファイルを経由してアトミックに置き換えられるため、復元失敗時に既存の出力ファイルが破壊されることはありません。
  4. 既存Issueを補修タスクとして登録した等の理由で本文がテンプレート構造に適合しない場合は、子Issue本文をテンプレートの形式に手動で整えてから再実行してください。なお、`orchestune provision` 実行時には起票前バリデーション（`validate_reversible_subtask`）が走り、箇条書きの空行・末尾空白・改行混入・予約語「特になし」を事前検出して復元不可能な計画の起票を未然に防止します。
  5. 復元した状態で再度 `orchestune provision` を行う場合は、必ず `--parent-issue <親番号>` を指定し、まずは `--apply` を付けずにプレビューして既存の子Issueが正しく再利用されることを確認してください。
- **古いローカル計画で親計画を上書きしない**: 親計画に `issue_number` を持つsubtaskがあり、同じ `id` のsubtaskがローカルの計画にない場合（親計画へ直接追加されたタスクがある場合など）、`orchestune provision` は子Issueを1件も作らずに終了コード3で止まり、親Issue本文も書き換えません。`orchestune provision --restore-plan <親番号> --apply` で計画を復元してから再実行してください。`issue_number` を持たない親計画のエントリでは止まりません。
- **複数 big rock（計画）の並行運用**:
  複数の大きな石を並行して進める場合は、`orchestune provision --plan plans/rock-a.md` のように `--plan` オプションで個別パスを指定するか、別々のworktreeで作成してください。いずれの場合も `provision` 実行時に各big rockの親Issue本文へ個別に計画が永続化されるため、衝突することなく安全に分離・管理されます。
- **`orchestune-dispatch` は計画ファイルを参照しない**:
  `orchestune-dispatch` は、各サブタスクのGitHub Issue本文に埋め込まれた Footprint YAML（`subtask_id`, `depends_on`, `footprint`, `symbols`, `shared_contract`, `writes_shared_contract` 等）からPrecedence DAGとConflict Graphを自律的に復元します。そのため、ローカルの `decomposition_plan.md` が存在しなくても、ディスパッチ・並列実行・自己修復・マージ統合は正常に動作します。

> [!NOTE]
> 必須フィールドは `id` のみです。`id` が欠落している、または空文字の場合はパース時にエラーで停止します。
> それ以外のフィールドは省略可能で、上記の既定値へフォールバックします。ただし `description` または `footprint` を省略した場合、
> パーサーは警告ログを出力します（リスク検知・フットプリント競合検知の精度が低下するため、実運用では両方の指定を推奨します）。

> [!NOTE]
> `orchestune provision` によるIssue番号の書き戻し（`parent_issue_number`・各サブタスクの `issue_number`）は、上記フォーマット例のような**標準的なブロックスタイルYAML**（各サブタスクを `- key: value` の複数行で記述し、キーは非クォートの識別子）を前提としています。フロースタイル（`- {id: task-a, ...}`）の単一行マッピングにも対応していますが、複数行にまたがるフローマッピングやクォート済みキー（`"id": task-a`）などの非標準的な記法はサポート対象外です。承認済みplanは上記の標準的な記法で記述してください。

---

## 2. Issue起票（orchestune provision）

承認済みの `decomposition_plan.md` から、`title` を親Issue、各サブタスクを子Issue（Sub-issue）としてGitHub上に起票します。`.github/issue_template.md` のプレースホルダー規則に沿って本文を生成し、`depends_on` のトポロジカル順で起票、`--parent`/`--blocked-by` 相当のnative関係を設定します。起票したIssue番号は都度 `decomposition_plan.md` のフロントマター（`parent_issue_number`、各サブタスクの `issue_number`）へ書き戻され、全サブタスクの番号確定後に親Issue本文の `<!-- orchestune:decomposition-plan -->` ブロックへ目次形式（`plan_format: manifest-v1`）に射影された計画YAMLが一度に同期されます。そのため、**冪等**（既にIssueがあるサブタスクは再作成されない）かつ**部分失敗から再開可能**（N件目で失敗しても再実行時に1〜N-1件目は重複作成されない）です。

```bash
# プレビュー（GitHubへ書き込まず、生成される本文・ラベルのみ出力）
orchestune provision --plan decomposition_plan.md

# 実際に起票する
orchestune provision --apply --plan decomposition_plan.md
```

### 主要なオプション

| オプション | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `--plan <path>` | `decomposition_plan.md` | 起票元の分解計画ファイルのパス。 |
| `--template <path>` | `.github/issue_template.md` | Issue本文のテンプレートファイルのパス。 |
| `--apply` | `False` | 実際にGitHubへIssueを作成・書き戻しを行うか、プレビュー（ドライラン）のみにするかを選択。 |
| `--parent-issue <番号>` | なし | `title`から親Issueを新規作成/再利用する代わりに、既存の指定Issue番号をサブタスクの親EPICとして使う。詳細は下記「既存EPIC Issueへの紐付け」を参照。 |

### 既存EPIC Issueへの紐付け（`--parent-issue`）

親IssueがすでにOrchestune形式（タイトルが `[EPIC] ` で始まり、本文に親マーカーが埋め込まれている状態）になっている場合は、計画ファイルのフロントマターで `parent_issue_number: <番号>` と `parent_issue_source: adopted` を指定するだけで再利用されます。既存IssueがまだOrchestune形式でない場合は、初回の起票時（プレビューも含む）にCLIで `--parent-issue <番号>` を指定する必要があります。

```bash
orchestune provision --apply --plan decomposition_plan.md --parent-issue 123
```

`--parent-issue` を指定すると、対象IssueがまだOrchestune形式になっていなくても、既存の内容は保持したままその場で正規化されます（タイトルへの `[EPIC] ` プレフィックス付与、本文へのマーカー追記）。`title` フロントマターとのタイトル一致チェックは行われません。

`--parent-issue` を指定して実行すると、計画ファイルのフロントマターへ `parent_issue_source: adopted` が自動的に永続化されます。そのため、**2回目以降の `orchestune provision` では `--parent-issue` を再指定しなくても自動的に同じ親Issueが採用・再利用されます**。もし採用済みの親Issueが存在しない場合は、重複起票を防ぐために新規作成へ倒れずエラーで停止します。

> [!NOTE]
> `orchestune-dispatch` の実行時は、特定の親を対象にする場合は `-p <番号>`（または `--parent-issue <番号>`）、明示キューを使う場合は `--parents <n1,n2,...>` を指定してください。`parent/issue-<N>` 以外のブランチで双方を省略すると自動 EPIC キューモードで実行されます。

### 起票ルール

* **ラベル**: `orchestune provision` は新規作成・採用した親 EPIC Issue に `orchestune:epic` ラベルを付与し、`orchestune dispatch` の自動 EPIC キューが単一のラベル検索で OPEN な EPIC を低コスト発見できるようにします。子サブタスクには `depends_on` が空または依存先がすべて `status:done` なら `status:queued`（それ以外は `status:blocked`）、`priority` に応じて `priority:high`/`medium`/`low`、`risk: true` なら `risk:flagged` を付与します。
* **自動 EPIC キューの順序制御（`blocked_by` と `priority:*`）**: 自動 EPIC キューモードでは、OPEN な EPIC を `priority:high` > `priority:medium` > `priority:low`（未設定時は `medium`）、同順位なら Issue 番号昇順で選択します。OPEN な `blocked_by` 依存先が残っている EPIC や保留ラベル（`status:blocked-human-review`、`status:external-lock`、`status:manual-merge-required`）を持つ EPIC は解消されるまでスキップされます。
* **冪等性の判定順**: (1) そのサブタスクの `issue_number` が設定済みならそれを再利用、(2) 未設定なら親Issue配下の既存子Issueの本文に埋め込まれたFootprint YAMLの `subtask_id` と照合して一致すれば再利用、(3) どちらもなければ新規作成。
* 実行には `gh` CLIのインストール・認証が必要です（`orchestune doctor --fix` で事前確認・不足ラベル作成）。`gh` が使えない環境では下記のコネクタ駆動手順を使用してください（[orchestune-provision スキル](../../../skills/orchestune-provision/SKILL.md) も参照）。

### `gh` を使わないコネクタ駆動の起票・復旧・検証（derived 親・サブタスクのみ）

`gh` CLI の認証が利用できず、ホスト側の GitHub コネクタ経由で操作する場合は、認証情報やトークンを保存せず、またアドホックな手動起票にもフォールバックせず、以下の読み取り専用 JSON コマンド（いずれも `--apply`・`--restore-plan`・`--init-from-issues` とは併用不可）を使用します。既存親 Issue の採用（`--parent-issue <N>` / `parent_issue_source: adopted`）では、`observed_parent`・`observed_children`・`observation_complete: true` を明示した `--observation-json <obs-json>` を `--connector-preview-json` に渡してください。adopted 子タスクを含む計画は承認前に停止して `gh` CLI を使用してください。

1. **ルーティング観測（`orchestune agent route`）**: `--backend connector`（またはコネクタフォールバック付き `--backend auto`）と、`schema_version: 1` の観測 JSON を指す `--connector-observation <path>`（`.orchestune/tmp/` 配下）を指定します。未知のキーや判断・認証キー（`claim_state`、`approval`、`approved`、`route`、`decision`、`next_action`、`token`、`access_token`、`authorization`、`password`、`secret` など）は拒否されます。`completeness` が `incomplete`・`unsupported`・`failed` の場合や、`repo` / `issue_number` が対象と一致しない場合は fail-closed で停止します。`refine` での書き込み直前には最新 Issue を再取得し、外部編集がないことを再照合してください。
2. **プレビューと承認（`--connector-preview-json`）**: GitHub 書き込み前に未承認の計画 JSON を生成し、`repo`・`parent`・`approval_digest`・`operations`・`missing_capabilities`・`blocking_reasons` をユーザーへ提示します。

```bash
orchestune provision --connector-preview-json --plan <plan-path> --repo <owner/repo> \
  [--observed-repo <owner/repo>] [--template <template-path>] \
  [--capability <cap>] [--observation-incomplete]
```

   明示承認後に `--approved --expected-digest <approval_digest> --observed-repo <owner/repo>` を付けて承認済み計画 JSON を固定化します。`repo`・親 Issue の対象や由来・サブタスク内容・ラベル・依存辺・親本文の外部変更のいずれかが変わると `approval_digest_mismatch` となり再承認が必要です。承認以外のブロッキング理由（`repo_mismatch`・`observation_incomplete`・`parent_only_subtasks`・`approval_digest_mismatch`）がある場合は終了コード `1` で停止します。
3. **照合と中断後復旧（`--connector-reconcile-json`）**: ホスト側コネクタで取得した最新状態を `<obs-json>`（`observed_repo`、`observation_complete`、`observed_parent`、`observed_children`、`sub_issue_numbers`、`blocked_by_edges`、`available_capabilities`、`relationship_outcomes`、`expected_parent_snapshot`、`plan_frontmatter`）に保存して実行します。

```bash
orchestune provision --connector-reconcile-json --plan-json <plan-json> --observation-json <obs-json>
```

   - `status: "ready"`: `next_action.kind`（`create_parent`・`normalize_parent`・`add_parent_label`・`create_subtask`・`link_sub_issue`・`link_blocked_by`・`sync_parent_plan`）のみを1件実行し、`<obs-json>` を最新化して再実行します。
   - `status: "complete"`: 最終検証へ進みます。
   - `status: "stopped"`（終了コード `1`）: 直ちに停止して `stop_reasons` を報告します。中断後は最新状態を再観測して `--connector-reconcile-json` を再実行すると、作成済み Issue を重複させず冪等に再開できます。
4. **最終検証（`--connector-verify-json`）**:

```bash
orchestune provision --connector-verify-json --plan-json <plan-json> --observation-json <obs-json> \
  [--template <template-path>]
```

   - `complete`（終了コード `0`）: 親本文の保持・manifest 存在・復元検証・全 native 関係を確認済み。
   - `degraded`（終了コード `0`）: 全 Issue と manifest は確認済みだが、任意の native 関係（`sub_issue:write` / `blocked_by:write`）がコネクタ**未対応**（`unsupported_sub_issues`・`unsupported_blocked_by` で報告）。
   - `incomplete`（終了コード `1`）: 起票未完了（native 関係の書き込み失敗 `relationship_write_failed` / `failed_relationships` を含む）のため、`issues`・`failed_relationships`・`resume_point` を報告して停止します。

---

## 3. DAG検証（`orchestune dag`）

`decomposition_plan.md` から、明示的な`depends_on`だけを含むPrecedence DAGが非巡回であることを検証し、`footprint`・`symbols`・shared-contractから得た対称なConflict Graphを別に表示します。
通常、AIエージェントが自動でこのコマンドを実行して計画を修正しますが、手動で検証を行うこともできます。

```bash
# 素のCLIコマンドで検証
orchestune-dag --plan decomposition_plan.md

# またはラッパーコマンド
orchestune dag --plan decomposition_plan.md
```

### 主要なオプション

| オプション | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `--threshold <float>` | - | 類似度に基づく競合辺の閾値（`[0, 1]`の範囲）。未指定時は、設定ファイルの`dag_similarity_threshold`（後述）が設定されていればその値、無ければ`0.2`（`orchestune.dag.similarity.DEFAULT_SIMILARITY_THRESHOLD`）にフォールバックする。`[0, 1]`の範囲外の値（`nan`/`inf`を含む）はエラーとして拒否される。 |

### 設定ファイルによる指定

`orchestune-dispatch`（§4）と同様に、`orchestune-dag`も`orchestune.toml` / `pyproject.toml`の`[tool.orchestune]`テーブルを読み込む（探索順序も同じ: `orchestune.toml`を先に、次に`pyproject.toml`）。

| 設定項目 | デフォルト値 | 説明 |
| :--- | :--- | :--- |
| `dag_ignore_patterns`（または`dag-ignore-patterns`） | `[]` | 正規表現文字列のリスト。**`footprint`のパスに対してのみ**マッチし、`symbols`は常に類似度スコアの入力に残る。マッチしたパスは、組み込みの無視リスト（`pyproject.toml`、`poetry.lock`、`uv.lock`、`logging.py`、`logger.py`、`config.py`、`settings.py`）に加えて、類似度Conflict Edgeのスコア入力、ヒューリスティックなshared-contract hotspot競合、および`shared-document`競合の自動検出から除外される。ただし、別の非除外パスや共有`symbols`があればsimilarity競合は残り、明示的な`shared_contract` writer競合と独立したwriter警告もこの設定では消えない。Precedence DAGは明示的な`depends_on`だけから成るため、`DagCycleError`にも影響しない。空文字列は全パスに一致するため拒否される。 |
| `dag_hotspot_patterns`（または`dag-hotspot-patterns`） | `[]` | リポジトリ固有の共有拡張ポイント（ホットスポット）を追加する正規表現文字列のリスト（例: `'(^|/)mod\.rs$'`、`'(^|/)routes\.rb$'`）。マッチしたパスは組み込み4カテゴリ（`registry`、`cli-wiring`、`public-api`、`dependency-manifest`）に加えて `custom` カテゴリとして判定される。不正な正規表現・非リスト・空文字列は `ConfigError` で拒否される。 |
| `dag_hotspot_ignore_patterns`（または`dag-hotspot-ignore-patterns`） | `[]` | 組み込み／追加ホットスポット判定および共有文書によるwriterヒューリスティックから除外する正規表現文字列のリスト。`dag_ignore_patterns` と異なり類似度スコア計算には影響せず、ホットスポット判定のみを除外する。不正な正規表現・非リスト・空文字列は `ConfigError` で拒否される。 |
| `dag_similarity_threshold`（または`dag-similarity-threshold`） | `0.2` | `--threshold`（前述）の永続的なフォールバック値。`[0, 1]`の範囲のfloat。同じ設定ファイルから`orchestune provision`側のConflict Graph計算にも読まれるため、ここで調整した閾値がそちらで黙って無視されることはない。注意: `orchestune-dag`と`orchestune provision`はいずれも共通の`resolve_repo_root()`関数を使ってリポジトリルートを解決しており、これは上位へ`.git`を探索してリポジトリルートを特定する。そのため`--plan`がリポジトリルートより下のネストしたファイルを指す場合でも、両ツールは一貫して同じリポジトリルートの設定を参照する。 |

#### 設定ファイルの記述例 (`orchestune.toml`)

```toml
dag_ignore_patterns = ['(^|/)package\.json$', '(^|/)generated/']
dag_similarity_threshold = 0.35
```

> [!WARNING]
> `dag_ignore_patterns`の各要素はTOMLから読み込まれる正規表現であり、パスの文字列そのものではありません。上記のようにTOMLの**リテラル文字列**（シングルクォート`'...'`）を使うことを推奨します: バックスラッシュはそのまま扱われるため、`\.`を意図した通りに書けます。
> 代わりにTOMLの**基本文字列**（ダブルクォート`"..."`）を使う場合、バックスラッシュはTOML自体のエスケープ文字も兼ねるため、正規表現側のバックスラッシュ1つごとに追加のエスケープが必要になります — 正規表現の`\.`は`"\\."`と書かなければなりません。`"(^|/)package\\.json$"`（基本文字列）と`'(^|/)package\.json$'`（リテラル文字列）は、全く同じ正規表現にコンパイルされます。基本文字列の中に裸の`"\."`を書くと、単に「正規表現として間違っている」のではなく、TOMLパーサー自体が不正なエスケープシーケンスとして拒否します。

### 主なエラー・警告検出
1回の実行で、共有コントラクトの見出しと未存在の footprint / symbols の見出しが同時に出ることがあります。警告が無い種類の見出しは出ません。`warnings` がこの二種類以外も含むときは、その残りを「その他」の見出しに出します。`--json` の `warnings` は見出しに分けず、契約警告の後に実在警告を続けた配列のままです。
* **`DagCycleError`**: 依存関係（`depends_on`）に循環参照がある場合にエラーを出力します。
* **競合辺**: `footprint` / `symbols` の類似度、shared-contract writer判定、およびルート`docs/`配下の`.md`文書の正規化パス完全一致（`reason=shared-document`、`resources`は共有文書パス）から、priorityやIDに依存しない対称な排他制約を生成します。別文書（同じディレクトリの別ファイルや日英の別ファイル）は文書検出だけでは排他になりません。同時に更新させたくない契約は同じ`shared_contract`を宣言してwriterとして明示し、先行順序まで必要なら`depends_on`を指定してください。文書競合から`depends_on`は自動生成されず、類似度閾値も変わりません。テキスト出力では依存辺と競合辺を1つの`Edges`表に並べ、`Kind`列（`dependency`＝依存辺、`conflict`＝競合辺）で区別します。競合辺の`From`/`To`は順序に意味のない対称な組です。`--json`では`precedence_edges`と`conflict_edges`として分離されます（後方互換の`edges`はprecedenceだけです）。
* **Shared-contract writer警告**: writer同士がPrecedence DAGで順序付けられていない場合は、Conflict Edgeに加えて非ブロッキング警告を表示します。
* **実在検証（`footprint`/`symbols`）**: 宣言された `footprint` のパスや `symbols` のエントリが、現在のコードベース上に実在すると確認できない場合に警告します（例: `<subtask-id>: footprintに実在しないパスがあります` / `<subtask-id>: symbolsが実コードベースに見つかりません`）。これは必ずしもエラーではありません — ただし挙動は`footprint`と`symbols`で異なります: これから新規作成する`footprint`パスは常にこの警告が出ますが、新規追加予定の`symbols`エントリが警告されるのは検証が実際に実行された場合のみです。検証の実行には、footprint中に実在しparseに成功した対応ソースファイル（Python `.py`、TypeScript/JavaScript `.ts`/`.tsx`/`.js`等、Rust `.rs`、Go `.go`）が少なくとも1つあり、かつfootprint中の既存検査対象ファイルにparse失敗（構文エラー・エンコーディングエラー）が1件も無いことの両方が必要です（1件でもparse失敗ファイルがあると、そのsubtask全体で検証自体がスキップされます）。検証が実行されなかった場合、`symbols`の警告は一切出ません。警告が出ないことを「確認済み」と読み替えないでください。typo・パス誤りなのか、`footprint` の記載漏れ（衝突検知の見逃し）を疑うべきかの判断基準は [`orchestune` スキル](../../../skills/orchestune/SKILL.md) のStage 2を参照してください。
* **リスク検出**: 認証情報の露出や危険なコマンド実行の記述がある場合にフラグを設定します。

---

## 4. 未着手の分解世代を置き換える（`orchestune replan`）

`orchestune provision` は計画からIssueを**初回作成**するためのコマンドです。親Issue
の要件を維持したまま未着手の分解が陳腐化した場合は、旧Issueを履歴として残して
世代を置き換える `orchestune replan` を使用します。既定のpreviewは必ずread-onlyです。

```bash
orchestune replan --plan decomposition_plan.md --parent-issue 123
```

previewは新世代の `create` / `reuse` と旧世代の `retire` / `manual-review` /
`conflict` / `no-op` を対象Issueとともに表示し、snapshotに束縛されたtokenを出力します。
applyには、その時点のtokenを明示します。

```bash
orchestune replan --plan decomposition_plan.md --parent-issue 123 \
  --apply --confirm-preview replan-preview-v1:sha256:<token>
```

`in-progress`、`done`、closed、status競合、またはmerged成果物を持つ旧Issueは自動で
置き換えません。applyは新planを埋め込んだ親Issue本文がGitHubの本文上限
（65,536文字）を超えないことを最初の書き込みより前に検証し、超える場合はIssueの作成・
関係変更・旧世代の廃止を一切行わずexit code `3` で停止します。部分失敗後は新しい
previewとtokenが必要で、完了済みの再実行はGitHubを変更しません。exit codeは `0`（安全なpreview/成功）、`2`（設定不備）、`3`（承認不足・token
不一致）、`4`（部分適用）、`5`（active世代のno-op）、`6`（競合またはmanual-reviewを含むpreview）です。

---

## 5. 親スコープ内の補修タスクを追加する（remediate）

`remediate` はレビュー残件や統合バグを、既存EPICの要件を満たすための子Issueとして追加します。
未着手の分解世代を置き換える `replan` と異なり、完了済み・進行中の子Issueを保持します。
新しい要件は親の編集や別EPICで扱ってください。

frontmatter付きMarkdownのspecを作成します。`issue_number` を省略すると新規起票し、指定すると既存Issueを登録します。
`kind` は `review-followup` または `integration-bug` です。`parent_acceptance` は親本文のチェック項目か既存タスクの受け入れ条件と一致させ、
`origins` は同じ親の子Issue・親ブランチのPR・そのコメントを指定します。

```yaml
---
parent_issue_number: 693
subtasks:
  - id: repair-validation
    description: 統合レビューで見つかった検証漏れを修正する
    kind: review-followup
    # issue_number: 806  # 既存のフォローアップ・バグIssueを登録する場合
    footprint: [src/validation.py]
    depends_on: [existing-subtask-id]
    parent_acceptance: [親の受け入れ条件の文言]
    origins: ['#805']
    reason: 親の検証要件を完遂するため
---
```

```bash
orchestune remediate --spec remediation.md
orchestune remediate --spec remediation.md --apply --confirm-preview <表示されたtoken>
```

previewで根拠・変更するFootprint・依存関係を確認します。既存IssueのタイトルとFootprint以外の本文は保持し、補修の根拠を追記します。
#1277のフォローアップ（`depends_on` だけのFootprintや `blocked-by #N` を含む本文）も、specに完全なFootprintと解決できる依存を記載して登録できます。
起票した番号はspecに書き戻します。親計画の末尾へ追加し、openな最終PRを保留表示にし、親へ監査コメントを残します。
登録でDispatcherは起動しません。次の `orchestune dispatch -p 693 --apply` サイクルで依存・競合を評価します。

終了コード3はtokenの不一致です。書き込みは行いません。終了コード4は部分登録または並行更新です。
子Issueを取り消さず、同じspecで再previewし、`resume` と残りの段階を確認して新しいtokenでapplyしてください。
登録後に子IssueのFootprint等が変わっている場合は手動確認で止め、進行中のclaim情報や変更済みmetadataを上書きしません。
起票後の番号書き戻しに失敗した場合も、親metadataとsubtask_idで既存Issueを再発見します。
親metadata検索に対応しないForgeでは、親子関係を張る前の中断から再発見できない場合があります。重複起票を避けるため、作成済みIssueを確認してspecへ番号を記載してください。
全件登録済みは5、親・既存Issueの状態による拒否は6、スコープ確認が必要な場合は7、入力不備は2です。
closedな親や現在の親ブランチがマージ済みの場合は自動でreopenしません。

親本文は書き込み直前に再取得し、計画ブロックのfingerprintを照合します。計画以外の本文（Human Notesを含む）を保持し、書き込み後にも読み戻します。
GitHubのIssue本文APIにはcompare-and-swapがないため、最終照合と書き込みの間の競合は完全には防げません。
同じ親への登録・provision・replan・本文編集を直列に実行してください。Issue本文は既存Forgeモデルの改行正規化を経由します。

### クラウド起動の障害復旧

通常の`cloud-routine`・`codex-cloud`ワーカー起動では、起動前にタスクIssueへ
`orchestune:launch-attempt`のJSONブロックを保存します。親Issueのクオータ予約とは別の台帳です。

| 停止時のphase | 復旧方針 |
|---|---|
| 台帳なし | provider呼び出し前。新しい試行を開始する。 |
| `prepared` | providerは未呼び出し。同じ試行IDで再開する。 |
| `unknown` | 起動済みの可能性あり。対応providerで試行IDを照合し、照合不能なら人手確認へ保留する。queuedタスクとして再起動しない。 |
| `launched` | handle保存済み。PR・ローカル状態がなくても同じ試行ID・phase・開始時刻・ブランチ・handleを復元する。 |

組み込みクラウドアダプターは試行IDによる照会・冪等起動に未対応のため、通常ワーカーのRoutine POSTは通信エラー時に再送しません。
provider境界を越えた失敗ではworktreeとクオータ予約を維持します。ローカル起動とSemantic Reviewの`fire_text`の再試行契約は従来どおりです。

照合不能な試行はID・理由付きで`status:blocked-human-review`へ遷移します。
queuedへのラベル変更、ローカル状態消失、クオータ窓の経過だけでは新しい実行を許可しません。
手動復旧時はdispatcherを停止し、provider上の旧実行を確認してください。
同じ実行を追跡する場合は確認済みhandleと`launched`を台帳に復元し、
新しい実行が必要な場合は旧実行が動いていないことを確認してから台帳ブロックを退避・削除します。
推測で`unknown`を`prepared`へ戻してはいけません。回収済みクラウドタスクの意図的な再投入もこの手順に従います。

既存の単一dispatcherロックとIssue本文APIを使い、独立ランナー間のCASは提供しません。
同じタスクに複数の独立dispatcherを同時実行しないでください。
導入前の台帳がない実行は従来のPRによる復旧となり、失われた過去のhandleを推測して補完しません。

Orchestuneの各CLIコマンド（`orchestune dag`、`orchestune provision`、`orchestune dispatch`）の使い方、およびタスクの分解計画ファイル（`decomposition_plan.md`）の記述仕様について説明します。
