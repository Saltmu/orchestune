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

## 既存 Issue を親 EPIC に束ねる

初回プロビジョニングの計画に、オープンな既存 Issue を子タスクとして取り込めます。採用する子タスクには `issue_source: adopted` と正の整数の `issue_number` を指定します。同じ計画に新規タスクも追加できます。新規タスクの `issue_source` は既定値の `derived` です。

```bash
session_dir=$(orchestune agent scratch create decomposition backlog-bundle)
plan="$session_dir/decomposition-plan.md"
orchestune provision --init-from-issues 101,102 --plan "$plan"
# "$plan" のタイトル、Footprint メタデータ、依存関係を編集する。
uv run orchestune-dag --plan "$plan"
orchestune provision --plan "$plan"
# 変更内容を確認し、<token> を Confirm token の値に置き換える。
orchestune provision --apply --plan "$plan" --confirm-preview '<token>'
```

ドラフト生成は GitHub から Issue を読み取り、未使用のパスにローカルファイルを作成します。Issue 番号とタイトルは自動で入り、`footprint`、`symbols`、`depends_on` は空欄から補います。既存の通常 Issue を親にする場合は、ドラフト生成、プレビュー、適用に `--parent-issue 100` を追加してください。

ライブプレビューには、対象 Issue、追記予定の Footprint YAML と採用マーカー、追加するラベルが表示されます。適用を妨げる問題が解消され、`provision-adopt-preview-v1:sha256:<hash>` 形式のトークンが表示されたら、変更内容を確認して適用します。子タスクがすべて `derived` の計画では、従来どおりトークンなしでプレビューと適用を行います。適用時には子 Issue のタイトル、元の本文、コメント、既存ラベルを保持し、Footprint YAML と `<!-- orchestune:adopted-subtask-v1 {...} -->` マーカーを末尾に追記します。計画に沿ってラベル、親子リンク、依存リンクも追加します。

存在しない Issue、クローズ済みの Issue、重複指定、子として指定された EPIC、別の親に属する Issue は採用できません。有効な claim やリモートリース、競合する状態ラベル、`status:in-progress`、`status:done`、`status:not-needed`、`status:blocked-human-review` も拒否の対象です。Footprint やマーカーの競合、未解決の外部 `blocked_by`、更新後の親または子 Issue 本文が 65,536 文字を超える場合も適用を中止します。計画や GitHub 側の状態が変わってトークンが一致しない場合は、再度プレビューしてから適用してください。

計画を復元するには、新しい作業用ディレクトリを用意し、実際の親 Issue 番号と復元先を指定して `orchestune provision --restore-plan 100 --apply --plan "$plan"` を実行します。復元時に採用した子 Issue のマーカーと Footprint を検証し、`issue_source: adopted` の項目を計画に戻します。

| コマンド | 使う場面 |
| :--- | :--- |
| `orchestune provision` | 初回計画のために Issue を新規作成する、既存の通常 Issue を採用する、または両者を同じ計画に含める。 |
| `orchestune remediate` | プロビジョニング済みの親 EPIC にレビュー残件や統合バグの修正を追加する。 |
| `orchestune replan` | プロビジョニング済みで作業が始まっていない世代を置き換える。 |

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
