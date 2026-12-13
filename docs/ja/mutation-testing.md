# ミューテーションテスト

中核モジュール限定・nightly・report-only のミューテーションテスト（#2371）および unique-kill 分析（#2395）の運用手順。

## 方針

- 対象は「滑ると痛く、ロジック密度が高い」中核モジュールに限定する。パッケージ全体には広げない。
- 実行は nightly の GitHub Actions（`.github/workflows/nightly-mutation.yml`）のみ。PR ゲートにもローカル CI にも入れない。テストスイートが重く、ゲート化すると開発速度を殺すためである。
- 生き残ったミュータント（survivor）があってもジョブは失敗しない。kill 率の閾値強制もしない。数字は推移を見るためのものである。
- 設定の正本は `pyproject.toml` の `[tool.mutmut]`。対象モジュールと対応テストファイルはそこで宣言する。

## 対象モジュール

| モジュール | 理由 |
| :--- | :--- |
| `orchestune/dispatch/gc/closed_target.py` | 2026-12-01 のパイロット対象（テスト範囲内 kill 率 89%）。ベースライン比較用 |
| `orchestune/integrator/review_gate.py` | fail-closed ゲート本体。静かに fail-open になる滑りが最も危険 |
| `orchestune/dispatch/status_dependency_policy.py` | 依存の昇格ポリシー。blocked/queued の判定を担う |

対象の拡大は、nightly の実行コストと後述の仕分け負荷を実測してから判断する。

## ローカル実行

```bash
uv sync --frozen
uv run mutmut run            # 増分実行（結果は mutants/ にキャッシュされる）
uv run mutmut results        # 生き残りミュータントの一覧
uv run mutmut show <id>      # 個別ミュータントの diff
uv run mutmut export-cicd-stats   # mutants/mutmut-cicd-stats.json に集計を出力
```

`mutants/` は作業ディレクトリであり、コミットしない（`.gitignore` 済み）。

## レポートの見方

nightly 実行の成果物は次のとおりである。

- ジョブサマリ: `mutmut-cicd-stats.json` の集計（killed / survived / total 等）と unique-kill サマリ表
- `mutation-report` artifact: `mutation-results.txt`（生き残り一覧）と stats JSON
- `unique-kill-report` artifact: `unique-kill.json` と `unique-kill.md`（テスト別の検出集合・クラスタ・未確定理由）

## unique-kill 分析（#2395）

`mutmut run` が生成した `mutants/` キャッシュを再利用し、同一 kill クラスタと `total=0` を report-only で可視化する。必ず**現在の作業ツリーと同じリビジョンで作成した `mutants/` キャッシュ**を使うこと（別リビジョンのキャッシュでは行番号やノード ID がずれる）。

```bash
uv sync --frozen
uv run mutmut run
uv run python scripts/unique_kill.py --output-dir mutants/unique-kill
uv run python scripts/unique_kill.py --module status_dependency_policy --output-dir mutants/unique-kill
```

### 状態と指標の読み方

| 状態 | 意味 | 判定の出力 |
| :--- | :--- | :--- |
| `complete` | 対象 killed ミュータント全件の計測が完了 | `total=0` 一覧、同一 kill クラスタ、`unique` 上位・ゼロ件数を出力 |
| `partial` | 時間予算超過・タイムアウト・再現失敗・エラー等で未確定が残った | 未計測をゼロ扱いしないため、ゼロ一覧・クラスタ・ランキングは出さず未確定理由と対象 ID を記録 |
| `error` | キャッシュ欠損・形式不一致・ベースライン失敗等 | 判定は出さず `error_reason` を記録（完了済みの他モジュールは掲載） |
| `no_data` | 対象 killed ミュータントが 0 件 | 判定は出さない |

- **total kill**: 当該モジュールの covering test `t` が検出した mutant ID 集合 `K(t)` の要素数。
- **unique kill**: `K(t)` のうち他のどのテストも検出しなかった mutant 数。上位表は正の件数の降順（同数は node ID 昇順）で上位 5 件を表示し、ゼロ件数は `total=0` を含む。
- **同一 kill クラスタ**: 空でない `K(t)` が完全一致する 2 件以上のテスト群（件数だけの一致や空集合同士は除外）。

### 削除・統合判断に関する注意

- **`unique=0` は削除指示ではない**。fail-closed 系の多重防御として意図的に重なっているテストが多い。
- **`total=0` も対象モジュールの変異に限った観測である**。散文アサーションや別モジュールの振る舞いを検証している場合がある。
- **統合テストを単一モジュールの結果で削除判断しない**。
- **parametrized ケースの統合は仕様の可読性や多重防御の意図を確認し、別途判断する**。

## 生き残りミュータントの仕分け

仕分けの無いレポートはノイズ化して腐るため、以下を必須の運用とする。

- **頻度**: 月1回を目安に、直近の nightly レポートを仕分ける。対象モジュールを拡大した直後も実施する。
- **担当**: メンテナ（または委任されたエージェント）が仕分け案を作り、最終判断はメンテナが行う。
- **分類**: 各 survivor を次のいずれかに分類する。
  1. **本物の穴**: アサーション不足・条件チェック漏れ。テスト強化の issue を起票する（対象モジュール、ミュータントの diff、追加すべき検証を明記）。
  2. **同値ミュータント**: 振る舞いが変わらない変異。理由を記録し、再発する場合は `do_not_mutate` / `do_not_mutate_patterns` での除外を検討する。
  3. **死にコード**: 到達不能・不要なコード。削除の issue を起票する。
- **記録**: 仕分け結果は起票した issue への参照として残す。kill 率の推移はベースライン表に追記する。

## ベースライン

2026-12-11 にローカル（Python 3.13）で計測。`mutate_only_covered_lines = true` のため、kill 率は「対応テストがカバーする行」の範囲内での値である。

| モジュール | ミュータント数 | killed | survived | kill 率 |
| :--- | ---: | ---: | ---: | ---: |
| `closed_target.py` | 623 | 483 | 140 | 77.5% |
| `review_gate.py` | 261 | 150 | 111 | 57.5% |
| `status_dependency_policy.py` | 16 | 16 | 0 | 100% |
| 合計 | 900 | 649 | 251 | 72.1% |

パイロット時の 89% はその場限りの設定での計測であり、mutmut のバージョンや
テスト選択が異なるため直接比較はできない。今後の推移はこのベースラインを
基準に見る。`review_gate.py` の kill 率の低さは、初回仕分けの主対象である。

## 関連

- #2359 要件⇔テスト意味的近さ監査（直交する角度: あちらは要件とテストの意味的な近さ、こちらはアサーションの強さ）
