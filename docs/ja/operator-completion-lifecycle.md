# オペレーター完了および GC ライフサイクル

ディスパッチャーが起動した worktree（`owner_kind=dispatch`）および対話的に claim した worktree（`owner_kind=interactive`）では、タスクの結果を確定する際に `orchestune agent complete` を実行します。これにより固定フォーマットの Outcome が投稿され、結果ラベルが確認され、永続的な handoff / replay 証跡が保存されたうえで worktree が保持されます。完了処理の一部として worktree を削除してはいけません。ディスパッチャーが起動した worktree は dispatch サイクルが処理します。対話的タスクの PR がマージされた後は、プライマリチェックアウトからローカルの GC コマンドを実行してください。

```bash
orchestune gc
orchestune gc --apply
```

適用前に必ずプレビューを確認してください。スタンドアロンの `gc` は対話的 claim を物理回収し、ディスパッチャーは同じガード付きコレクターを通じて dispatch worktree を回収します。いずれも active エントリや in-progress ラベルが存在しない場合でも、ラベル確認済みのジャーナル／レシート世代と保留中のポリシーを検出します。GC は Issue のラベルやコメントの更新、承認済みサブジェクトのクローズ、独立した `not-needed` レビューの起動を行います。ディスパッチャーを使用していない場合は `gc` を再実行してください（クラウドレビューにはルーチン認証情報が必要です）。起動結果が不明な場合は、保存済みの試行 ID でプロバイダーと照合できない限り保留のままとなり、無条件に再起動することはありません。未解決の起動は設定されたレビュータイムアウト後に人間レビューへエスカレーションされ、ポリシーおよび依存関係は保留のまま残ります。独立した承認では、汎用的な結果ラベルではなく正確な操作マーカーを使用します。

保留中のポリシーコンテキストとリプレイレシートは、active エントリや claim の回収前に保存されます。`done` では一致する Outcome と、マージ済み PR・head・base・owner の証跡が必要です。ダーティな `blocked` / `not-needed` worktree は保持され、未承認の `not-needed` では GC 完了レシートや依存関係の完了は生成されません。worktree を持たない予約（worktree-free reservation）は削除対象に入りません。解決先が同じ状態パスでは、上限付きのリモート操作と保存をまたいで再入可能な台帳ロック（ledger lock）を共有し、物理 GC は claim ロックも保持します。異なる状態パスは別個の排他ドメインとなります。レガシーの `handed_off_to_gc` は移行が検証されるまで保持され、元の完了 ID と一致する claim マーカーを使って公開状態を復旧します。

保持された worktree は claim マーカーを保持し、GC は active エントリを削除するのと同じ書き込み内で `gc-release` 復旧レシートを保存します（停止済みかつ handed-off 状態のローカル `blocked` 世代に対する `orchestune recover --apply` によるオペレーター `release` レシートも、同じ引き継ぎ検証に従います）。同じ Issue の次回 claim では、レシートを完了ジャーナルおよびリプレイ証跡と照合し、解放された実行が停止済みであることを確認し、かつ保持されているすべての変更が自身の footprint 内に収まっていることを確認できた場合にのみ、同じ worktree・ブランチ・HEAD・インデックス・未コミットファイルを再利用します。この再利用処理では保持された作業をリセット・クリーン・stash・コミットせず、起動失敗時のロールバックでも再利用した worktree やブランチは削除しません。レシートは引き継ぎ状態を `prepared`、`active_saved`、`completed` として記録するため、中断された claim も同じ旧世代・新世代で再開できます。その証跡がない場合、claim は `claim_id_mismatch` で停止し、手動確認のために旧 claim・ブランチ・パス・不足している証跡を出力します（マーカーを手書きで書き換えないでください）。GC で解放された世代を含め、解放済み世代が起動ジャーナルやラベルから復元されることはありません。

## リポジトリ移動後の孤立 claim の解放

チェックアウトの移動や実行状態の別 VM へのコピーを行うと、`repository identity differs` の状態で claim が保持されたままになることがあります。クローズ済みまたはマージ済みの Issue については、`orchestune gc` でプレビューし、`orchestune gc --apply` で解放を適用してください。

オープンな Issue については、次のコマンドで明示的な台帳解放をプレビューします。claim を解放する準備ができたら `--apply` を追加してください。

```bash
orchestune recover --issue <N> --reason "moved to another VM" --allow-repo-mismatch
```

いずれの経路でも、リポジトリ ID が異なる場合は記録された worktree が不在であることが要求されます。既存の worktree は保持され、実行中プロセス・不確定または外部の実行・未完了の完了処理を持つ claim は保留されます。解放に成功するとレシートが記録され、ブランチとマーカーはそのまま残ります。

## 完了済み blocked ローカルタスクの再起動

`blocked` の Outcome がすでに handed off されている対話的ローカルタスクについては、まず人間がブロッカーを解消し、オープンな Issue を in-progress 状態に設定する必要があります。プライマリチェックアウトから `orchestune recover --issue <N>` で自動診断と再起動をプレビューし、続けて `--apply` を付けて適用してください。

再起動を適用すると、旧 Outcome・ジャーナル・リプレイレシートが保持され、ブランチ・worktree・footprint を維持したまま新しい世代が割り当てられるため、別途 claim し直すことなく報告された worktree 内で作業を継続できます。中断された公開処理を再度世代交代させずに調停するには、同じリクエストで再試行してください（古い `--completion-id` は引き続き不変の結果をリプレイします）。

`blocked` の Outcome が handed off されている停止済みのローカル `dispatch` claim についても、`orchestune recover --issue <N> --apply` で自動的に `interactive` として引き継ぐことができます（解放して再キューする場合は `--to queued --apply` を指定して `orchestune agent claim <N> --apply` を実行します）。保留中の公開処理、稼働中のワーカー、外部／クラウドの claim、footprint 外の変更がある場合は拒否されます。CI／レビューゲートは引き続き適用されるため、`done` にする前に現在のクリーンな HEAD に対する CI 成功が必要です。

中断から再開する場合は、続行前に明示的なセッション・claim/Issue・Git 状態・PR・証跡を再読み込みしてください。中断前に表示されたステージだけでは現在の準備完了状態は保証されず、世代や worktree が変化している場合は調停が必要です。

## 保持中の footprint 予約の変更

Issue 本文を編集しても、すでに取得済みの予約は縮小・拡大されません。すでに claim 済みのタスクでは、Step 2.6 に進んで宣言内容と保持中の予約を調停してください。他タスクの予約を解放したり、保持中のスコープ外へ書き込んだりしてはいけません。ファイル予約を超えて追加ファイルが必要になった場合は、編集を停止したうえで次のように対応してください。

- **対話的 claim**: 必要なファイルを Issue の `footprint` に追記し、`orchestune agent claim <issue_number> --apply --amend-footprint` を実行します（プレビューのみの場合は `--apply` を省略）。これにより、保持中の予約が Issue の footprint と worktree 内で変更済みのファイルを含む範囲へ拡張されるか、競合するタスクを報告して変更を行わずに終了します。競合時は重複する変更を元に戻すか該当タスクの完了を待ってください。別の対話的予約との重複は新規 claim 時と同様に警告のみとなります。スコープの縮小や他タスクが保持しているファイルの取得には使用しないでください。
- **ローカルディスパッチャー起動タスク**: 予約外のファイルを変更する前に、`orchestune agent claim <issue_number> --apply --amend-footprint --add-path <path>...` を実行してください（Issue の footprint を直接編集しないでください。amend が自動更新します）。別の dispatch 予約との競合で拒否された場合、またはローカル claim を利用できないクラウド環境で実行している場合は、代わりに `orchestune agent complete --apply --issue <issue_number> --result blocked --reason footprint-expansion-required` を実行してください。

## Dispatcher 管理の外部実行と Dispatcher 外実行のライフサイクル境界

- **Dispatcher 管理の外部実行（`execution_origin="dispatch_external"`）**: #1154 の安全境界を維持し、provider の停止確認（`stopped`）またはオペレーターの停止確認レシートが揃うまで `active_worktrees` 台帳と並行枠を保持します。`status:done` に到達している場合は完了保持通知のみを行い、ラベルを上書きしません。
- **Dispatcher 外実行（`owner_kind="interactive"` / `execution_origin="external_unmanaged"`）**: Dispatcher が外部停止監視の責務を持たないため、`status:done` かつ PR または `<!-- orchestune:outcome -->` の証跡が確認できれば外部停止確認を待たずに台帳から解放し、統合対象へ引き渡します。`owner_kind="interactive"` または未コミット変更（dirty）のある worktree は物理 worktree・ブランチ・claim マーカーを保持したまま台帳解放と `release` レシートのみを記録します。
- **`orchestune status` 表示**: `外部セッション` は Dispatcher 管理の外部実行のみに表示され、対話セッションや自己修復による PR 復元エントリは `対話セッション`（PR 検出時は `対話セッション (PR#<N>)`）や `外部作業 (PR#<N>)` として区別表示されます。
