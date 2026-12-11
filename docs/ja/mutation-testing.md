# ミューテーションテスト

中核モジュール限定・nightly・report-only のミューテーションテスト（#2371）の運用手順。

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

nightly 実行の成果物は2つある。

- ジョブサマリ: `mutmut-cicd-stats.json` の集計（killed / survived / total 等）
- `mutation-report` artifact: `mutation-results.txt`（生き残り一覧）と stats JSON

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
