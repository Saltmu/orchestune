# 使用方法とコマンドリファレンス

[English](../en/usage.md) | [日本語](usage.md)

> **ドキュメント案内（3 層構成）**: [Quickstart](quickstart.md)（5 分で試す） | [Operator Guide](operator-guide.md)（日常運用・逆引きトラブルシュート） | **Reference**（[セットアップガイド](setup.md) / **使用方法とコマンドリファレンス（現在地）**）

## コマンド群別ガイド

各コマンドのオプション詳細・スキーマ・運用手順はコマンド群別に整理しています。

| ガイド | 対象コマンド・トピック |
| :--- | :--- |
| [計画・起票・DAG検証](usage/planning-and-provision.md) | タスク分解計画スキーマ、`orchestune provision`、`orchestune-dag`、`orchestune replan`、`orchestune remediate` |
| [ディスパッチ・統合・監視](usage/dispatch-and-integration.md) | `orchestune-dispatch`、統合とレビューゲート、起動制御の既定値、`orchestune status` |
| [タスク着手・ワークフローチェック・完了・GC](usage/claim-and-complete.md) | `orchestune agent claim`、`orchestune agent complete`、`orchestune agent workflow next`、`orchestune agent workflow check`、`orchestune gc` |
| [復旧とランタイムメンテナンス](usage/recovery-and-maintenance.md) | `orchestune recover`、`orchestune maintenance`（`compact` / `prune`） |
| [ローカル自律試行と起動コンテキスト](usage/trial-and-context.md) | `orchestune trial`、`orchestune agent context`、`orchestune config`、`orchestune agent scratch` |

## コマンドの早見表（プレビューと適用）

コマンドによって、何もつけずに実行したときの動作と、プレビューと適用を切り替えるオプションが異なります。実行前にこの表で確認してください。

| コマンド | 何もつけない場合 | 切り替えるオプション |
| :--- | :--- | :--- |
| `orchestune agent claim` | プレビュー | `--apply` で適用 |
| `orchestune agent complete` | プレビュー | `--apply` で適用 |
| `orchestune gc` | プレビュー | `--apply` で適用 |
| `orchestune provision` | プレビュー | `--apply` で適用 |
| `orchestune dispatch` | プレビュー | `--apply` で適用 |
| `orchestune skills install` | 適用 | `--dry-run` でプレビュー |
| `orchestune skills update` | 適用 | `--dry-run` でプレビュー |
| `orchestune skills uninstall` | 適用 | `--dry-run` でプレビュー |
| `orchestune replan` | プレビュー | `--apply` で適用（`--confirm-preview <token>` も必要） |
| `orchestune remediate` | プレビュー | `--apply` で適用（`--confirm-preview <token>` も必要） |
| `orchestune recover` | プレビュー | `--apply` で適用 |
| `orchestune maintenance compact` | プレビュー | `--apply` で適用 |
| `orchestune maintenance prune` | プレビュー | `--apply` で適用 |
| `orchestune review retry` | プレビュー | `--apply` で適用 |
| `orchestune review override` | プレビュー | `--apply` で適用 |

- 「プレビュー」は、Git・GitHub・台帳を変更せずに結果を表示するモードです。dispatch のプレビューは、ローカルの結果と報告用のディレクトリ・lockも作ります（[ディスパッチ・統合・監視 §1](usage/dispatch-and-integration.md#1-ディスパッチャーの実行orchestune-dispatch)）。
- `orchestune-dispatch` コマンドは `orchestune dispatch` と同じオプションです。
- `--dry-run` を使うのは `skills` だけです。プレビューが既定のコマンドは `--apply` で変更を適用します。
- この表に載っていないコマンドには、プレビューと適用を切り替えるオプションはありません。

既存の Actions ワークフローやスクリプトで適用する呼び出しには `--apply` を追加してください。プレビューでは旧 `--no-apply` を削除してください。TOML の旧 `apply` キーは削除でき、適用は CLI の `--apply` で決まります。

## 日常の開発フロー

1つのIssueを進める流れです。各コマンドの詳細は [タスク着手・ワークフローチェック・完了・GC](usage/claim-and-complete.md)（`claim`、`complete`、`gc`）を参照してください。

```bash
orchestune agent claim <N>   # 着手前の検証だけ行う（省略可）
orchestune agent claim --apply <N>              # 着手して worktree を作る
# worktree で実装、ローカルCI、PR作成、レビュー対応を行う
orchestune agent complete --apply --issue <N> --pr <PR> --result done --reviewer <claude|codex|skip> --review-reply <session-dir>/review-reply.md
gh pr merge <PR> --merge --delete-branch   # primary checkout からマージする
orchestune gc          # 解放される予約を確認する
orchestune gc --apply                     # 予約を解放する
```
