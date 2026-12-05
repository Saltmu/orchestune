---
name: バグ報告 (Bug Report)
about: 不具合が発生した際の報告用テンプレート
title: '[BUG] '
labels: bug
assignees: ''
---

## 不具合の概要
<!-- 発生した問題について、簡潔に説明してください。 -->

## 再現手順
<!-- 
バグ修正の着手前に、この症状を再現するテストまたはスクリプトを作成します（TDDワークフロー）。
再現手順や実行コマンドを詳しく記載してください。
-->
1. 
2. 
3. 

### 実行したコマンド
```bash
# 例: uv run pytest tests/test_xxxx.py
```

## 期待される挙動
<!-- 本来どう動くべきだったのかを記述してください。 -->

## 実際の挙動
<!-- 実際に発生したエラーや挙動を記述してください。エラーログがある場合は下に貼り付けてください。 -->

### エラーログ / スタックトレース
```text

```

## 環境情報
- OS: <!-- 例: Ubuntu 22.04, macOS Sonoma -->
- Python version: <!-- 例: 3.12.3 -->
- uv version: <!-- 例: 0.5.0 -->

## 補足情報
<!-- その他、原因特定に役立つ情報（関連するPRやIssueなど）があれば記述してください。 -->

---

## Footprint (ディスパッチャー読み取り用)
<!-- 
Orchestuneによる並列開発・スケジューリングを行う場合、以下のFootprint YAMLブロックを記述してください。
ディスパッチャーが依存関係を自動計算する際に読み取ります。不要な場合はこのセクションを削除するか、空にしてください。
-->

```yaml
subtask_id: <subtask_id>
footprint:
  - <path/to/modified_file>
symbols:
  - <modified_class_or_function>
depends_on: []
```
