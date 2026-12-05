# DAG構築・スケジューリング・競合制御

本ドキュメントでは、OrchestuneにおけるPrecedence DAGとConflict Graphの二重グラフ構造、IDF類似度計算によるコンフリクト回避、クリティカルパスに基づくスケジューリングアルゴリズム、Execution Profilesによるモデル抽象化、および共有コントラクトゲートとASTシンボル検証の詳細仕様について説明します。全体像およびコア設計思想については [アーキテクチャと設計思想](../architecture.md) を参照してください。

---

## 1. 二重グラフモデル（Precedence DAG と Conflict Graph）

Orchestuneは、各サブタスク間の関係を2つの独立したモデルとして静的に分析します。`depends_on`は「先行タスクが完了しなければ開始できない」因果関係として**Precedence DAG**へ、`footprint`・`symbols`・shared-contractの重複は「同時実行できない」対称な排他関係として**Conflict Graph**へ格納されます。

```mermaid
graph TD
    A[Decomposition Plan] --> B[Static Code Analysis]
    B --> C[Compute Similarity Metrics]
    C --> D[Identify File/Symbol Overlaps]
    A --> E[Construct Precedence DAG from depends_on]
    D --> F[Construct Symmetric Conflict Graph]
    E --> G[Cycle & Topological Check]
    F --> H[Conflict-aware Scheduling]
    G --> H
```

> **参考**: このセクションの類似度ベースのタスク分割は、Co-Coder論文（Xu Yang, Lunyiu Nie, Ethan Chandra, Stanislav Gannutin, Fangru Lin, Swarat Chaudhuri. "When Parallelism Pays Off: Cohesion-Aware Task Partitioning for Multi-Agent Coding." arXiv:2606.00953, 2026.）を出典としています。
>
> 同論文では、静的解析によってリポジトリのインターフェースからシンボル共有グラフを構築し、Infomapによるコミュニティ検出で「ファイル → エージェント」の割り当てを最適化しています（目的関数はクリティカルパス＋通信コスト）。
>
> Orchestuneはこの手法を運用ツール向けに適応させ、目的関数を「凝集度/コスト最適化」から「競合回避」へ、グラフの入力元をリポジトリ既存ファイルから分解計画の宣言済み`footprint`/`symbols`へと変更したうえで、IDF重み付きOtsuka-Ochiai類似度を採用しています。詳細は `orchestune/dag/similarity.py` のdocstringを参照してください。

---

## 2. 競合分析と類似度計算

* **メタデータの重複分析**:
  複数のタスクが同じファイルやクラスを同時に変更しようとすると、コンフリクト（競合）が発生します。Orchestuneは類似度メトリクスを用いて重複を計算し、priorityやIDに左右されない対称な`ConflictEdge`として、score・理由・対象resourceとともに保持します。競合を恣意的な有向依存へ変換することはありません。
* **安全な並列実行**:
  DispatcherはPrecedence DAGから依存解決済みの`Ready`集合を求め、priority score順の決定論的な貪欲法で、active taskおよび同じサイクルですでに選んだtaskのどちらともConflict Graph上で隣接しない集合を選びます。したがって因果依存のない競合taskは一方の完了後に再び選択可能となり、固定された疑似的実行順は付与されません。

cycle検出とトポロジカルソートが参照するのはPrecedence DAGだけです。Conflict Graphは無向なのでcycleという概念を持たず、明示依存と競合が同じpairに共存しても競合情報は削除されません。`orchestune-dag --json`は`precedence_edges`と`conflict_edges`を別々に出力し、後方互換の`edges`キーはprecedence edgeだけを表します。

---

## 3. スケジューリングアルゴリズム: クリティカルパスとリソース制約

Ready集合の中からどれを起動するかは、単純なwall-clock短縮ではなく「AIクオータ1単位あたりの、完成したマージ可能な成果物」を最大化する問題として扱います（#660）。Dispatcherは候補ごとに次のスコアを求め、降順（同点はIssue番号昇順）に貪欲選択します。

```text
score = base priority
      + aging
      + critical path bonus
      + 後続解放 bonus
      + partial progress bonus
      − 推定トークン penalty
      − 手戻りリスク penalty
```

* **critical path bonus / 後続解放 bonus**: Precedence DAGから求めた**bottom level**（自身の推定所要時間＋後続チェーンの最長経路）と、到達可能な後続数を、候補集合内で正規化した`[0, 1]`の値です（`orchestune/dispatch/critical_path.py`）。壊れたメタデータのために正確な到達可能性計算を持ち込むより、安全かつ観測可能に縮退する方針をとります。
  * **計算量と厳密性**: bottom levelと直接後続数は辺を一度ずつ辿るだけのため`O(V + E)`で求まり、非循環である限り常に厳密です（探索上限の対象外）。
  * **大規模グラフでの縮退**: 到達可能な後続数は推移閉包であり最悪`O(V * E)`になるため、ノード数が`MAX_TRANSITIVE_CLOSURE_NODES`（512）を超えたら打ち切り、直接の後続数へ決定論的に縮退します。
  * **循環時の縮退**: `depends_on`が手編集で循環していても例外を投げませんが、逆トポロジカル順序が存在せず1回の走査ではrankが過小評価になります。そのため循環時はbottom levelを0へ中立化し、到達可能後続数を直接の後続数へ縮退させたうえで、critical-path bonusと後続解放bonusの両方を無効化して不正確な値による並べ替えを止めます。
  * **縮退の観測性**: `PrecedenceRanks.exact_bottom_level`と`exact_downstream`により、循環時の縮退と、bottom levelは厳密なまま直接後続数を使う大規模非循環グラフの縮退を区別できます。
* **推定コスト**: 所要時間・トークン量・手戻りリスクは、KPI集計用に保持している完了履歴（`RunState.completed_worktrees`）の中央値から推定します（`orchestune/dispatch/cost_model.py`）。
  * **縮退順**: そのタスク自身の履歴 → 全体（fleet）の履歴 → 決定論的な既定値、の順に縮退します。
  * **トークン不明時の扱い**: トークンだけは不明なら`None`のまま残します——0と推定すると「無料のタスク」として扱われ、逆に既定値を捏造すると根拠の無い数値で上限判定が動いてしまうためです。
  * **手戻りリスク**: 「既に`n`回試行されたのにまだキューに居る」ことを`n / (n + 1)`へ写した値で、単調増加ですが1には達しません。
* **priorityとの関係**: critical path・後続解放のbonusと、トークン・手戻りのpenaltyの4項の重みの総和（`QUALITY_SPAN`）は、隣接するpriority段階の最小の差（`MIN_PRIORITY_GAP` = `1.0`）より小さく設定されています。これにより、待ち時間が等しい候補同士でcritical path上の位置が`priority:*`ラベルを上書きすることはなく、同priorityタスク同士の決め手としてのみ働きます。
  * **機械的検証**: この不変条件は`tests/test_dispatch_scheduling.py`で機械的に検証されます。
  * **例外**: `partial progress` bonus（`1.0`）はこの制限の対象外です——中断したタスクの再開を優先するという#660以前からの意図的な挙動を維持しています。

> [!NOTE]
> **なぜ4項の総和（`QUALITY_SPAN`）を制限するのか（PR#665レビュー指摘）**: 制限すべきは片方の候補が得られるbonusの合計ではなく、2候補**間**で開き得る差です。低priority側がbonusを満額得ると同時に高priority側がpenaltyを満額被り得るため、bonus側だけを`1.0`未満に抑えても候補間では`bonus + penalty`だけ差がつき、priorityを逆転できてしまいます。

### リソース制約

**台帳整合の前提**: active台帳のエントリには、現行の所有権・identity・ライフサイクルの各フィールドが必須です。現在の見積りへ縮退できるのは任意のトークン見積りだけであり、必須フィールドの欠落または不正値はactive workを空として扱わず、台帳全体を拒否します。

| ゲート | 役割 | 既定値 | 免除・縮退条件 | 見送り理由 |
| :--- | :--- | :--- | :--- | :--- |
| `max-concurrent` | 同時実行数の主軸上限（`quota_available`で強制） | 設定値に従う | なし | `quota-exhausted` |
| `max-launches-per-window` | `window-seconds`（既定7200）あたりの起動数上限 | 未設定（上限なし） | `0`は起動禁止、正数はウィンドウあたり上限 | `quota-exhausted` |
| `--max-tokens-per-window` | ウィンドウ残予算を超える推定トークン消費の抑止（上限自体は`quota_available`のハードゲートで強制） | 未設定（上限なし） | 実行中予約が無いときのみバッチ先頭1件を免除；推定トークン`None`は判定対象外へ安全側縮退 | `token-budget` |
| Conflict Graph | 同時実行できない組み合わせを同一バッチから排除 | 常時有効 | なし（因果依存と独立して適用） | `conflict` |

**トークン予約と先頭1件免除のルール**:
* **バッチ先頭1件の免除**: `--max-tokens-per-window`設定時、単体で残予算を超える見積りのタスクしか無いとキューが永久に進まなくなる（終端の無い経路になる）ため、実行中予約が無いバッチの先頭1件だけはこの判定から除外します。
* **実行中タスクの予約差し引き**: `remaining_token_budget`が数えるのは**完了した**worktreeの実測消費だけ（#438からの既存仕様）のため、まだ完了していない実行中タスクの推定消費を予約分として差し引きます。
* **予約量の固定**: 予約量は起動時点で`ActiveWorktree`へ保存するため、その後の完了履歴でfleet中央値が変わっても実行中タスクの予約が遡って縮みません。
* **未計測時の安全側縮退**: トークン情報が取得できない候補（推定が`None`）は予算判定の対象外として扱い、ウィンドウ上限で止めた候補は一般的な`quota-exhausted`ではなく`token-budget`として報告します。

> [!NOTE]
> **実行中予約がある間の免除不発行（PR#665レビュー指摘）**: 予約がある間は先頭1件の免除枠を発行しません。サイクルごとに免除を出すと、同じウィンドウ内の再実行で見込み消費が上限を超え得るためです。既に何かが動いているなら、その完了自体が前進を保証するので免除は不要です。

### 飢餓回避
aging項は「候補集合内の最小待ち時間との差が、起動ウィンドウ何個分か」であり非有界です。他の全成分が取り得る幅は有限（`BOUNDED_SCORE_SPAN`）なので、resourceが供給され続ける限り、継続的にeligibleなタスクはいつか必ず他のどの候補よりも高いスコアになります。これが「critical path優先だけでは低rankタスクが飢餓状態になり得る」という問題への終端保証です。

### 観測性
選出されたかどうかに関わらず、全候補の判断根拠と実起動結果を透過的に記録します。

* **記録先と記録項目**: 全候補のスコア内訳・bottom level・解放数・推定コスト・rank精度フラグ・見送り理由（`conflict` / `quota-exhausted` / `token-budget` / `launch-failed`、およびスコアリング以前に外れた`yaml-error` / `external-lock` / `blocked-recompute` / `already-active`）がcycle report、`--json`出力、`events.jsonl`へ記録されます。
* **スコアリング前除外の保持**: スコアリング対象外となった候補（YAML不正・外部ロック・再計算ブロック・既に実行中）も、理由付きの未選出判定として残し、raw rankと推定コストにはダミーの0ではなく実値を記録します。特にYAML不正のタスクはapply時に実際に処理される（`status:blocked-*`へ落とされる）ため、レポートから消したり診断値を0で埋めたりすると有用な根拠が失われます。
* **選出と実起動の分離**: 選出（scheduling）と実起動（launch）は別物です。起動枠の予約が取れなかった／`create_worktree_and_launch`が失敗したタスクは、`reconcile_decisions_with_launches`によって`launch-failed`へ落とされるため、レポートが`CycleReport.selected`と食い違うことはありません。

---

## 4. Execution Profiles: 抽象プロファイルとモデル選定

サブタスクの実行特性（「高精度な推論が必要」「定型的な高速コード生成」「標準的なバランス」）と、実行環境・利用可能なLLMモデル（Claude Opus/Sonnet/Haiku、GPT-5.6 Sol/Terra/Lunaなど）を疎結合に保つため、Orchestuneは**Execution Profiles**による抽象化機構を採用しています（#663 / #668 / #669 / #670）。

```mermaid
graph LR
    subgraph Plan ["タスク定義 (Issue Footprint)"]
        EP["execution_profile: deep-reasoning<br/>（抽象プロファイル名）"]
    end

    subgraph Config ["リポジトリ設定 (orchestune.toml)"]
        CFG["[execution_profiles.deep-reasoning]<br/>claude-cli: model = 'opus', reasoning_effort = 'high'<br/>codex-cli: model = 'gpt-5.6-sol', reasoning_effort = 'high'<br/>cloud-routine: model = 'claude-opus-5'"]
    end

    subgraph Resolver ["L2: resolve_execution_profile (決定論的解決)"]
        RES["ExecutionSelection<br/>(profile, model, reasoning_effort, reason)"]
    end

    subgraph Target ["L2: DispatchTarget (起動)"]
        T1["claude-cli / agy-cli: --model ..."]
        T2["codex-cli: --model ... -c model_reasoning_effort=..."]
        T3["cloud-routine / codex-cloud: API payload"]
        T4["grok-cli: --model ... --effort ..."]
    end

    EP --> Resolver
    CFG --> Resolver
    Resolver --> RES
    RES --> Target
```

* **設計思想（関心の分離とポータビリティ）**:
  `decomposition_plan.md` や GitHub IssueのFootprint YAMLには、特定ベンダーのモデル文字列（例: `claude-opus-5`）やCLIオプションを直接記述せず、`execution_profile: "deep-reasoning"` や `execution_profile: "fast-code"` といった抽象プロファイル名を指定します。これにより、開発者がローカル環境で `claude-cli` を使う場合でも、CI上で `cloud-routine` や `codex-cloud` へディスパッチする場合でも、Issueの再起票や計画ファイルの書き換えを行うことなく、リポジトリ設定に応じた最適なモデルへ決定論的にマッピングされます。
* **ターゲット能力マッピング（Target Capability Mapping）**:
  `orchestune/dispatch/execution_profiles.py` の `resolve_execution_profile` は純粋関数として決定論的に動作し、リポジトリの `[tool.orchestune.execution_profiles]`（または `[execution_profiles]`）定義に従って、対象ターゲットの能力に応じた具体的なモデル・推論強度を解決します。
  * `claude-cli`: `--model <model>` と `--effort <effort>` をコマンドに付与します。
  * `agy-cli`: `--model <model>` をコマンドに付与。推論強度（`reasoning_effort`）が指定された場合は、警告ログを出力した上で非対応の設定を安全にスキップします。
  * `codex-cli`: `--model <model>` および `-c model_reasoning_effort=<effort>` を付与。
  * `grok-cli`: `--model <model>` と `--effort <effort>` をコマンドに付与（effort の値は検証せずそのまま渡します）。
  * `cloud-routine`: APIリクエストペイロードの `model` フィールドに設定。
  * `codex-cloud`: Codex Cloudセッションのパラメータに設定。
  非対応のターゲット固有フラグが指定された場合でも、ディスパッチサイクルを中断させることなく安全に縮退（警告ログの出力＋スキップ）します。
* **#660 スケジューラとの明確な責務境界**:
  * **#660 スケジューリングエンジン**: **「いつ（WHEN）」「どの（WHICH）」** タスクを起動するかを決定します。Precedence DAGのクリティカルパス（bottom level）、後続タスク解放数、過去履歴に基づくトークン消費見積もり、手戻りリスク、同時実行数上限、および時間窓トークン予算（Token Budget）の制約下で候補を選出します。
  * **Execution Profiles**: 選出されたタスクを **「どのように（HOW）」** 実行するかを決定します。選ばれたタスクの抽象プロファイルに基づき、設定されたディスパッチターゲットに適合する具体的なLLMモデルと推論強度（`reasoning_effort`）を決定論的にマッピングして渡します。
  * スケジューラはモデル固有の文字列や推論パラメータに関知せず、Execution Profilesはタスクの優先順位付けやクオータ消費判定に関知しません。
* **フォールバックと縮退保証**:
  * `execution_profile` が未指定または `null` の場合、`default_execution_profile`（既定は `balanced`）へ解決されます。
  * 設定ファイルに存在しない未知のプロファイル名が指定された場合、警告ログを出力した上で安全に `default_execution_profile` へフォールバックします。
  * リポジトリにプロファイル設定が存在しない場合、モデル・推論強度 `None` の `default_execution_profile`（ターゲット側の既定モデルに委譲）として解決されます。
  * 選定されたプロファイル・モデル・推論強度・選定理由は `ActiveWorktree` および `CompletedWorktree`（`run_state.json`）に永続化され、CycleReport、GitHub Step Summary、イベントログ（`events.jsonl`）、親Issueコメントに記録されます。

---

## 5. 通常のfootprint重複と「共有コントラクトゲート」の違い

重複分析（`dag/similarity.py`）は、サブタスクが**宣言済み**の`footprint`/`symbols`の文字列が一致する（または加重コサイン類似度が閾値を超える）場合にsimilarity由来の競合辺を追加します。これは既に存在するファイルを複数タスクが編集する通常のケースには有効ですが、グリーンフィールドな分解計画では別の失敗モードが起こり得ます。

例えば、フォーマットレジストリやCLI配線モジュールのような**まだ存在しない共有拡張ポイント**に対して、複数のサブタスクがそれぞれ異なる想定パスで暗黙的に触れてしまうケースです。この場合、どのサブタスクの`footprint`にも一致する文字列が現れないため、既存の重複検出では検出しようがありません。

これに対処するため、`orchestune`スキルのStage 1では、分解時に共有拡張ポイント（レジストリ・CLI配線・依存関係マニフェスト・パッケージ公開APIなど）を明示的に特定し、それらを所有する`shared-contract`/`integration-scaffold`サブタスクを作成したうえで、関与する全サブタスクに共通の`shared_contract: <id>`タグを付与することを求めます。これは文字列一致に頼らない、最も信頼できるシグナルです。

さらに`orchestune/dag/contracts.py`の`find_unowned_shared_contract_hotspots`が、以下の2段階でこれを補強します。

1. **`shared_contract`タグが同じサブタスク群**
2. **タグの有無を問わない全サブタスク**のうち、`footprint`が同一カテゴリ**かつ同一ディレクトリ**に該当するサブタスク群（`packages/auth/__init__.py`と`packages/payments/__init__.py`のような無関係な別パッケージまで誤って同一ホットスポット扱いしないためのスコープ限定です）

各排他辺・競合ルールの比較は次のとおりです。

| 種別 | 判定条件 | `reason` | `dag_ignore_patterns` の影響 | 警告（`Warnings:`）の有無 |
| :--- | :--- | :--- | :--- | :--- |
| `similarity` | 宣言済み`footprint`/`symbols`が重複し、IDF加重コサイン類似度が閾値超過（`dag/similarity.py`） | `similarity` | 対象パスを類似度計算から除外 | なし（共有契約警告も抑制しない） |
| `shared-contract` | 同一`shared_contract`タグを持つwriter pair（段階1） | `shared-contract` | 影響なし（明示契約のwriter判定・排他は解除しない） | Precedence DAG上で互いに到達不能な場合あり（同契約Cの`shared_contract:C`排他辺で排他済みなら除外） |
| `shared-document` | ルート`docs/`配下の`.md`正規化パスの完全一致（`dag/documents.py`） | `shared-document` | 自動の文書辺のみ除外対象 | なし（文書共有だけを理由とする所有者不明警告は追加しない；共有契約警告も抑制しない） |
| `hotspot`（段階2） | タグ有無を問わず、`footprint`が同一共有カテゴリかつ同一ディレクトリのwriter pair | `shared-contract-hotspot` | 排他辺の生成対象から除外（警告生成には適用されないため、除外パスでも警告は残り得る） | Precedence DAG上で互いに到達不能な場合あり（段階1で警告済みのペアは二重報告を抑止） |

**排他制約と警告のルール**:
いずれの段階でもwriter pairはConflict Graphの排他制約になり、さらに**Precedence DAG上で互いに到達可能でない（一方が他方の祖先になっていない）pairが存在する場合**に、`orchestune-dag`の出力へ`Warnings:`として非ブロッキング警告を表示します。
* **排他済みペアの警告除外**: 同じ明示契約Cのwriter pairで`reason="shared-contract"`かつ`resources`に`shared_contract:C`を含む排他辺を確認できるものは、排他済みとして警告から除外します（similarity・shared-document・hotspot辺や別契約の辺では抑制しません）。一部のpairだけが未解決の場合は、未解決pairだけを列挙します。
* **警告の意味と排他・先行の分離**: 警告文は並列実行を断定せず、「DAG上の先行関係が未指定で、共有契約の所有者・順序要否の確認が必要」という意味です。排他と先行関係は別の事実であり、排他辺から`depends_on`は推定しません。
* **Conflict Graph省略時の保守的動作**: `find_unowned_shared_contract_hotspots`へConflict Graphを渡さない直接呼び出しは、排他確認を省略して従来の保守的な判定を維持します。
* **到達可能性による判定**: 判定基準は「連結成分が同じか」ではなく「互いに到達可能か」です。`shared -> csv`、`shared -> yaml`のように共通の祖先タスクへ`depends_on`しているだけの2タスクは、互いには到達不能であり実際には並列実行され得るため、同じ祖先を宣言していても警告対象のままになります。

> [!NOTE]
> **段階(2)がタグの有無を問わず全サブタスクを見る理由（#175再々レビュー指摘）**: `shared_contract`タグ付きのサブタスクだけを対象にすると、片方のサブタスクだけタグ付けを忘れた（宣言漏れ）場合に、両者ともどちらの段階でも比較対象に含まれず、まさに検出したい並列書き込みを見逃してしまうためです。なお、段階(1)で既に警告済みのペアは、段階(2)で二重に報告されないよう記録・抑止します。

ただし、ディレクトリスコープの限定により、段階(2)のヒューリスティックでは、レジストリのように想定パスのディレクトリごと異なるケースまでは捕捉できません。そうしたケースを確実に検出したい場合は、段階(1)の`shared_contract`タグを明示的に付与することが推奨されます。

**書き込み者と消費者の区別**:
`shared_contract`タグは「同一の契約に関与している」ことしか意味せず、「その共有ファイルに書き込む」ことまでは意味しません。所有タスクに`depends_on`するだけで、自身の`footprint`は共有ファイルに触れない（読み取り・importのみの）消費者サブタスクも、同じタグを持つことがあります。

そのため`find_unowned_shared_contract_hotspots`は、タグが同じサブタスクのうち実際に「書き込み者」と判定されるサブタスク同士のみを比較対象とします（判定基準は、`footprint`がいずれかの共有拡張ポイントカテゴリに一致するか、共有文書（下記）を宣言しているか、または明示的な`writes_shared_contract: true`フラグを持つかです）。文書を読むだけで`footprint`に含めない消費者はwriterになりません。消費者同士、および書き込み者と消費者の組み合わせは、共有ファイルへの同時書き込みが発生しないため警告されません。

**共有文書の完全一致排他（#724）**:
IDFにより多数のタスクが触る文書は相対的な重みが小さくなり、同じ文書を宣言していても類似度閾値未満で競合辺が出ないことがあります。そのため`orchestune/dag/documents.py`は、リポジトリルート`docs/`配下の`.md`ファイルを正規化パスの**完全一致**で排他します。

* **対象範囲と一致規則**: `docs/README.md`と任意の深さの下位`.md`文書を含み、パス・拡張子は大文字小文字を区別します。同じディレクトリの別文書や日英の別文書は文書検出だけでは排他になりません。
* **辺の属性と併存**: `reason="shared-document"`、`resources`は共有した文書パスとなります。類似度閾値や`shared-contract`辺とは独立に併存し、`depends_on`で順序済みのpairにも残ります。
* **明示契約・`dag_ignore_patterns`との関係**: 同時実行させたくない契約は同じ`shared_contract`を宣言してwriterとして明示し、先行順序まで必要なら`depends_on`を指定してください。`dag_ignore_patterns`は自動の文書辺にのみ作用し、明示契約のwriter判定・排他は解除しません。
* **警告との境界**: 文書共有だけを理由とする「所有者不明」警告は追加されず、API契約や生成物など文書以外の先行要件は計画作成者が`depends_on`で表現します。

---

## 6. 分解計画とコードベースの突合（陳腐化検知）

前の2項がいずれも**サブタスク同士**の衝突を扱うのに対し、ここで扱うのは**分解計画と現在のリポジトリ**の突合です。軸が異なります。

リファクタ（ファイル分割・関数の移動・リネーム）を経た分解計画は、既に存在しないコードスナップショットを指していることがあります。`orchestune/dag/symbol_verification.py`はIssue生成時に、宣言された`symbols`が`footprint`に挙げられたソースコードファイル群の中に見つかるかを検証します（`provisioning.py`が`find_missing_symbols`を呼びます）。Python（`.py`）は標準の`ast`モジュールで、TypeScript/JavaScript（`.ts`, `.tsx`, `.js`等）、Rust（`.rs`）、Go（`.go`）はTree-sitterによるインプロセスの静的構文解析で検証します。

一方、`footprint`のパス自体が実在するかは、`orchestune-dag`をリポジトリルート付きで実行したときに`find_missing_footprint_paths`がファイルシステム上で別途確認します。構文解析による検証ではなく、Issue生成時でもない点に注意してください。

### Tree-sitter による多言語構文解析の選定理由
多言語対応にあたり、LSP（Language Server Protocol）常駐や外部プロセス起動ではなく、インプロセスの**Tree-sitter**を選定しています。
- **決定論と高速性**: 単一ファイルに対する決定論的なC-FFI構文解析であり、サブミリ秒で動作します。ステートレスなCI環境や短命なCLI実行で言語サーバーの起動・プロジェクト全体のインデックス構築オーバーヘッドを招きません。
- **ポータビリティ**: `tree-sitter`および対象言語（TypeScript, JavaScript, Rust, Go）のパーサーはWindows, Linux, macOS向けにビルド済みwheelが提供されており、Cコンパイラ等の外部ツールを要求しません。
- **アーキテクチャ層境界（L2 ドメイン層）**: `symbol_verification.py`はドメイン層（L2）に位置します。インプロセスの純粋なライブラリ呼び出しとして完結するため、L1（インフラ層）の外部サブプロセス呼び出しやアダプタを経由せずに安全に構文解析を実行できます。

シンボルの収集は、**目的の異なる2つの走査**を組み合わせます。

1. **定義名の全体集合（`defined_names` / `_collect_all_names`）**:
   クラス名・型名、`Type.method`（`Class.method`）形式の限定名、およびトップレベル識別子を含めます。Rustの`impl`ブロック内メソッドやGoのレシーバ付きメソッド（`ReceiverType.Method`）も型修飾付きで収集するため、計画に書かれたメソッドや構造体メンバを照合できます。
2. **トップレベル・モジュールスコープ限定の候補集合（`top_level_names` / `_collect_top_level_names`）**:
   モジュール修飾記法（`db.get_connection`など）を末尾セグメントだけで緩く照合する際に使います。関数・メソッド内部のローカル変数はこの集合から除外されます。ローカル変数を拾ってしまうと、実在しない裸のシンボル名が無関係なローカル変数と一致して誤判定（偽陰性）を招くためです。

2番目の限定収集の挙動は、Pythonのスコープ規則に従います。`if`/`try`/`with`/ループ/`match`の内側は囲むブロックと同じスコープへ束縛されるため平坦化して取り込みますが（モジュール直下の条件付き関数定義や条件付き代入が典型例です）、新しいスコープを作る関数・クラス定義の内部へは再帰しません。なお、クラス直下の条件付きメソッド定義はこちらでは拾われず、クラス本体を個別に平坦化する1番目の全体走査が拾います。

**検証がスキップされる条件**:
以下のいずれかの場合、検証はスキップされ、空の結果（`()`）を返して注記も付きません。判定材料が欠けた状態で「存在しない」と断定すると、false positiveになってしまうためです。

* `footprint`に実在する対応ソースコードファイルが1つも無い場合
* `footprint`中のいずれかの検査対象ファイルがパース不能（構文エラーやエンコーディングエラー等）だった場合
* `footprint`中に未対応言語のソースファイルが含まれ、シンボル定義の網羅性を保証できない場合（Markdownや設定ファイル等の非コードファイルは無視されます）

ただし、**リファクタでファイルが分割・改名された直後は、まさに`footprint`のパスが実在しない状態**になり得ます。つまり、この検証が最も効いてほしい場面ほど、静かに保留されやすいということです。

通常の`import`束縛は収集しません。例外として、モジュール直下に単独の静的な`__all__`定義が1つだけ存在する場合に限り、`ImportFrom`の束縛名と`__all__`の積集合をAST上の宣言候補として加えます。

<details>
<summary>__all__ 再エクスポート例外の厳密な AST 条件と制約</summary>

* **適用条件**: モジュール直下に単独の`__all__ = [...]`または値付き`__all__: T = (...)`が一つだけあり、値が文字列リテラルだけのlist/tupleで、ほかのモジュールスコープ文が`__all__`を参照・束縛・削除していない場合に限ります。
* **対象となるimport**: 相対importや`if`/`try`配下のモジュールスコープimportも対象ですが、別名があれば別名を使います。
* **対象外**: `__all__`に書いただけの名前、star import、通常の`import pkg`、future importは追加しません。動的・条件付き・更新を伴う`__all__`は解釈せず、import候補だけを保留します（ローカル定義の収集は続けます）。
* **スコープと非実行**: 関数・クラス内部は別スコープとして扱い、import元を開いたり実行したりもしません。
* **非保証**: この結果はAST上の宣言候補であり、実行時にimportが成功することや属性が存在することを保証しません。また、再エクスポートしたクラス名からそのメソッド名は推定しません。

</details>

**この検証はブロッキングではありません。** 未検出は「リファクタで陳腐化した」とも「このサブタスクがこれから新規に追加する」とも解釈できるため、断定せずIssue本文へ中立な注記として残し、判断は実装するエージェントと人間に委ねます——[2.2 決定論](../architecture.md#determinism)の「LLMは判断、共有状態の自動遷移はPython」の適用例のひとつです。

---

<a id="dependency-three-layers"></a>

## 7. 実行時依存評価の3層

Dispatcherの実行時依存評価は、次の3層を混ぜずに順番に適用します。

1. **Identity Resolution** (`dependencies.resolution`): Issue本文の`depends_on`とnative `blocked_by`を依存先Issue番号へ解決します。本文の`subtask_id`は親Issueでscopeし、missing、ambiguous、unknown-parentを`unresolved`診断として保持します。未解決依存を「依存なし」へ変換しません。raw `Task`はこの宣言境界だけで扱い、consumerへ公開するfrozen `CycleTask`にはraw依存宣言を含めません。
2. **Lifecycle Assessment** (`dependencies.assessment`): 解決済みIssueを`COMPLETED > CHANGES_REQUESTED > CI_PASSED_UNMERGED > WAITING`の優先順位で一度だけ分類します。`CI_PASSED_UNMERGED`は観測事実であってstack許可ではなく、解決済み分類と未解決依存（unresolved dependency）の診断は別に保持します。
3. **Use-case Policy** (`dependencies.policy`): launch、rebase、base recoveryなどの用途が同じAssessmentから安全なtargetを決定します。IdentityやLifecycleの意味を各consumerで再実装せず、判断不能時はfail-closedにします。

実効完了（effective completion）は`DONE`、`NOT_NEEDED`、同一サイクルで`record_completion`された確定完了、検証済み先行マージを含み、`subtask_id`の有無を条件にしません。開始時観測が`DONE`と`QUEUED`を同時に持つ競合は未完了ですが、成功確認済みの同一サイクル完了または先行マージ証拠はその競合より優先します。

<a id="dependency-stack-contract"></a>

### 7.1 1段だけのstack契約

方向は常に **A depends on B**、すなわちAが依存元、Bが依存先です。これはA→B→Cを任意深さで再帰的にstackして救済する契約ではなく、以下の4条件をすべて満たす場合に限ってAをBへstackできます。

| 判定項目 | 許可される条件（4条件すべて必須） | 拒否されるケース |
| :--- | :--- | :--- |
| Aの直接依存 | Aの未完了な直接依存が`CI_PASSED_UNMERGED`のBちょうど1件である | 未完了な直接依存が0件または2件以上、あるいはBが`CI_PASSED_UNMERGED`以外 |
| Bの依存状態 | B自身の全依存が`COMPLETED`である | Bが依存するCが未完了（A→B→Cの多段stackは不可） |
| Bのブランチ | Bのcanonical branchが既知である | Bのbranchが欠落している |
| Assessmentと診断 | A・BともにAssessmentが存在し、未解決診断がない | AまたはBのAssessment欠落、またはどちらかに未解決診断が存在する |

共通policyがtargetを返さない場合のconsumer別の扱いは [統合文書のfallback表](integration.md#dependency-target-fallback) を参照してください。

<a id="dependency-ordering"></a>

### 7.2 候補、Skip、selectedの決定論的順序

候補母集団はqueued候補と安全なstack候補を統合し、Issue番号昇順に正規化します。preselectionで除外した理由を含む`SkipRecord`も`(issue_number, reason, detail)`順に安定化します。selectorが返す最終`selected`だけはスコア順位（同点はIssue番号昇順）であり、候補のIssue番号順とは別です。同じbatchで1件をlaunchした後に候補を再選定しないため、そのlaunchで記録された状態は次のdispatch cycleの選定から観測されます。
