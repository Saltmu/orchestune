"""最終統合PR（`parent/issue-N` → `main`）の本文生成とlegacy本文の移行。

`ensure_parent_final_pr`が用意するこのPRのマージが「最終マージ」であり、常に
人間が行う。その本文には2つの役割がある:

1. **親Issueへの非closing参照**: 親Issue番号を相互参照できるようにするが、
   GitHubのclosing keywordは書かない。親Issueのクローズは、子Issue状態と
   現在の親branch tipの両方を検証する`parent_completion`だけが担う。
2. **レビュー履歴のトレーサビリティ**: 最終レビュアー（人間）が各サブタスクの
   変更内容とAIコードレビューの結果を辿れるよう、子Issue・マージ済み
   サブタスクPR・レビュー結果の一覧をテーブルで示す。

一覧の収集はすべてベストエフォートで、失敗しても最終PRの確保自体は妨げない
（一覧が欠けることより、最終PRが存在しないことのほうが重い）。
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from orchestune.forge import Forge
from orchestune.models import IssueRecord, PrRecord, normalize_newlines
from orchestune.outcome_record import (
    OutcomeRecord,
    find_child_outcome_record,
    identifies_child,
)
from orchestune.pr_link_notice import requires_link_notice, target_issue_numbers

#: 空セルのプレースホルダ。空文字のままでは列ずれと見分けが付かない。
EMPTY_CELL = "—"

_TABLE_HEADER = (
    "| 子Issue | タイトル | サブタスクPR | レビュー結果 |",
    "| --- | --- | --- | --- |",
)


def _parent_issue_reference(parent_issue_number: int) -> str:
    """GitHub自動クローズを発生させない親Issueへの相互参照。"""
    return f"Parent issue: #{parent_issue_number}"


def migrate_generated_parent_closing_reference(
    body: str, parent_issue_number: int
) -> str | None:
    """legacy最終PR先頭のOrchestune生成`Closes`行だけを置換する。

    対象は、既存rendererが決定論的に生成した本文先頭の完全一致
    `Closes #<親Issue>`に限定する。本文途中のclosing keywordや別Issue向けの
    keywordには一切触れないため、人間または外部ツールが加えた記述を一般化して
    書き換えない。置換後の本文だけを返し、対象でなければ`None`を返すことで、
    呼び出し元が冪等に更新を省略できる。
    """
    normalized = normalize_newlines(body)
    legacy_reference = f"Closes #{parent_issue_number}"
    if normalized == legacy_reference:
        return _parent_issue_reference(parent_issue_number)
    if normalized.startswith(f"{legacy_reference}\n"):
        return (
            _parent_issue_reference(parent_issue_number)
            + normalized[len(legacy_reference) :]
        )
    return None


@dataclass(frozen=True)
class ChildSummary:
    """一覧テーブル1行分の表示データ。"""

    issue_number: int
    title: str
    pr_numbers: tuple[int, ...] = ()
    review: str = ""


#: `GH-45`形式のIssue参照。`#`のエスケープでは潰せない別形式。
_GH_REFERENCE = re.compile(r"GH-(?=\d)", re.IGNORECASE)

#: `https://github.com/owner/repo/issues/45`形式のIssue参照。
_GITHUB_REFERENCE_URL = re.compile(
    r"(https?)://(?=(?:www\.)?github\.com/[^/\s]+/[^/\s]+/(?:issues|pull)/\d)",
    re.IGNORECASE,
)


def _escape_cell(text: str) -> str:
    r"""Markdownテーブルのセルへ埋めても安全な文字列にする。

    これは体裁ではなく安全性の要件: 子Issueのタイトルやレビュー結果に
    `fixes #45`のようなクローズキーワードが含まれていると、この本文を持つ
    最終統合PRのマージで**無関係な#45まで自動クローズ**されてしまう。

    PR#690レビュー対応(Codex P2): 以前は`#`だけを潰していたが、GitHubが
    受け付けるクローズ参照は`#45`・`owner/repo#45`・`GH-45`・
    `https://github.com/owner/repo/issues/45`の4形式で、`#`のエスケープは
    前2つしか止められていなかった。残る2形式もここで無害化する。
    どれも`\`によるASCII記号のエスケープで参照として解釈されなくなり、
    描画結果は元の文字列のまま変わらない。

    `\`を`|`より先に処理するのは、`a\|b`のようなタイトルでそのまま`|`を
    エスケープすると`a\\|b`（エスケープされた円記号＋生のセル区切り）となり、
    表が壊れるため。`GH-`とURLのエスケープは、後から入れた`\`が二重化されない
    よう`\`の処理より後に置く。改行の潰し込みは行の分断を防ぐためのもの。
    """
    collapsed = " ".join(text.split())
    escaped = collapsed.replace("\\", "\\\\").replace("|", "\\|").replace("#", "\\#")
    escaped = _GH_REFERENCE.sub(lambda match: match.group(0)[:-1] + r"\-", escaped)
    return _GITHUB_REFERENCE_URL.sub(lambda match: match.group(1) + r":\/\/", escaped)


def _render_row(summary: ChildSummary) -> str:
    """Issue番号・PR番号は素の`#N`で書き、GitHubの相互参照リンクを働かせる。

    どちらも整数であり、クローズキーワードを伴わないためエスケープは不要
    （かつエスケープするとリンクにならない）。"""
    prs = ", ".join(f"#{number}" for number in summary.pr_numbers) or EMPTY_CELL
    title = _escape_cell(summary.title) or EMPTY_CELL
    review = _escape_cell(summary.review) or EMPTY_CELL
    return f"| #{summary.issue_number} | {title} | {prs} | {review} |"


def render_child_summary_table(summaries: Sequence[ChildSummary]) -> str:
    """The managed child table shared by the final PR and acceptance snapshot."""
    return "\n".join(
        [
            "## 子Issue・サブタスクPR一覧",
            "",
            *_TABLE_HEADER,
            *(_render_row(summary) for summary in summaries),
        ]
    )


def render_final_pr_body(
    parent_issue_number: int,
    summaries: Sequence[ChildSummary],
    pending_children: Sequence[int] = (),
) -> str:
    """最終統合PRの本文を組み立てる（純粋関数）。

    `summaries`が空ならテーブルごと省略する。これは子Issueを1件も解決できな
    かった縮退状態であり、見出しだけの空テーブルは「サブタスクが無い」という
    誤った情報になる。

    #814: `pending_children`は最終PR作成後に追加された未完了の子Issue。空で
    なければ冒頭の説明をマージ保留の警告へ替える。一覧表に状態列は無いため、
    未完了の子Issueは警告文に列挙し、表の列は変えない。
    """
    lines = [_parent_issue_reference(parent_issue_number), ""]
    if pending_children:
        listed = "、".join(f"#{number}" for number in sorted(pending_children))
        lines += [
            f"⚠️ 未完了の子Issue {listed} があります。"
            "親ブランチへの反映までマージしないでください。",
            "",
            f"親Issue #{parent_issue_number} の最終統合PRの作成後に、子Issueが"
            "追加されました。Orchestuneは全子Issueの完了後に、この本文を通常の"
            "内容へ戻します。",
        ]
    else:
        lines += [
            f"親Issue #{parent_issue_number} 配下の全子Issueが完了したため、"
            "Orchestune Integratorが作成した最終統合PRです。",
            "",
            "このPRのマージが最終マージです。人間がレビューの上マージしてください。"
            "Orchestuneはマージを検知し、全子Issueの完了と現在の親ブランチtipの"
            "mainへの反映を確認した後に親Issueをクローズします。",
        ]
    if summaries:
        lines += ["", render_child_summary_table(summaries)]
    return "\n".join(lines) + "\n"


def _merged_subtask_prs(
    prs: Iterable[PrRecord], parent_branch: str, child_numbers: Iterable[int]
) -> dict[int, list[PrRecord]]:
    """マージ済みサブタスクPRを子Issue番号ごとに集める。

    照合規則は`pr_link_notice`(#684)に揃える: upstream repository上のheadを
    持つPRだけを対象とし(`requires_link_notice`)、PRのbaseがその子Issueの
    親ブランチと完全に一致するものだけを採る(`target_issue_numbers`)。
    forkのPRや別の親ブランチ宛てのPRを「このサブタスクのPR」という権威ある
    体裁で最終統合PR本文へ書き込ませないため。
    """
    expected_bases = {number: parent_branch for number in child_numbers}
    matched: dict[int, list[PrRecord]] = {}
    for pr in sorted(prs, key=lambda record: record.number):
        if pr.state != "MERGED" or not requires_link_notice(pr):
            continue
        for issue_number in target_issue_numbers(pr, expected_bases):
            matched.setdefault(issue_number, []).append(pr)
    return matched


class _CollectionDegraded(Exception):
    """forge読み取りに失敗し、完全な一覧を作れなくなったことを表す内部シグナル。

    PR#690レビュー対応(Codex P2): 読み取り失敗を「レコードが無い」と同じ
    `None`で表すと、`_review_text`がフォールバックや空欄の行を作ってしまい、
    その行は`ensure_parent_final_pr`の`if summaries`ガードを通過して投稿済みの
    正しい表を上書きする。失敗は別物として伝え、`list_prs`失敗時と同じ
    「一覧ごと省略」の縮退経路へ倒す。
    """


# Backward compatibility alias for tests and external callers
_identifies_child = identifies_child


def _outcome_from(
    forge: Forge, number: int, issue_number: int, pr_number: int | None
) -> OutcomeRecord | None:
    """`number`のコメント欄から、この子タスクのOutcome Recordを1件選ぶ。

    PR#690レビュー対応(Codex P2): 識別チェックは`parse_from_comments`の
    **前**に掛ける。`parse_from_comments`はコメント全体から最新の1件を選ぶ
    ため、後段で弾く形だと「最新は別タスクのレコード、その1つ前がこの子の
    正しいレコード」というコメント欄で、正しい方が検討されずに捨てられる。
    先に絞り込めば「この子を指すレコードのうち最新」を選べる。
    """
    try:
        comments: Sequence[Mapping[str, Any]] = forge.list_comments(number)
    except Exception as error:  # noqa: BLE001 - boundary: omit degraded child rows and report the unavailable data
        print(
            f"Warning: Failed to read comments on #{number} while building the "
            f"final integration PR body; omitting the child table rather than "
            f"rendering rows with degraded review results: {error}",
            file=sys.stderr,
        )
        raise _CollectionDegraded from error
    return find_child_outcome_record(comments, issue_number, pr_number)


def _child_outcome(forge: Forge, issue_number: int) -> OutcomeRecord | None:
    """Outcome Recordを子Issue自身のコメント欄から1件選ぶ。

    #998: Issueコメントのみを宣言の正本とする契約に伴い、旧来のサブタスク
    **PR**コメントの探索（PR番号の大きい方から遡る近似）は廃止した。子Issue
    1件あたり常に1回のAPI呼び出し（`forge.list_comments(issue_number)`）で
    解決するため、複数サブタスクPRがあっても読み取り回数は増えず
    `AGENTS.md`のAPIコスト制限にも変わらず沿う。

    識別フィールドがこの子タスクを指さないレコードは採用しない
    （`_outcome_from`が`_identifies_child`で絞り込む）。1件も採れなかった
    場合は`_review_text`がPRの`reviewDecision`へフォールバックする。
    """
    return _outcome_from(forge, issue_number, issue_number, None)


def _review_text(outcome: OutcomeRecord | None, prs: Sequence[PrRecord]) -> str:
    """レビュー結果セルの文字列。

    Outcome Record（bot・verdict・ラウンド数まで分かる）を優先し、無い場合は
    PRの`reviewDecision`へフォールバックする。
    """
    if outcome is None:
        decisions = {pr.review_decision for pr in prs if pr.review_decision}
        return ", ".join(sorted(decisions))
    rounds = outcome.review.rounds
    details = [
        detail
        for detail in (
            outcome.reason,
            outcome.review.bot,
            outcome.review.verdict or ("未確認" if outcome.result == "done" else None),
            f"{rounds}ラウンド" if rounds is not None else None,
        )
        if detail
    ]
    return f"{outcome.result} ({' / '.join(details)})" if details else outcome.result


def _summarize_child(
    forge: Forge, child: IssueRecord, prs: Sequence[PrRecord]
) -> ChildSummary:
    return ChildSummary(
        issue_number=child.number,
        title=child.title,
        pr_numbers=tuple(pr.number for pr in prs),
        review=_review_text(_child_outcome(forge, child.number), prs),
    )


def collect_child_summaries(
    forge: Forge, parent_issue_number: int, children: Iterable[IssueRecord]
) -> list[ChildSummary]:
    """子Issueごとの一覧行を組み立てる（forge読み取りあり・ベストエフォート）。

    `find_children_by_parent`はネイティブSub-issueと本文metadata由来の候補を
    連結した順で返すため、本文が毎サイクル並び替わらないよう子Issue番号で
    整列してから組み立てる。

    PR#690レビュー対応(Codex P2): forge読み取りに失敗した場合は、空リストを
    返して「縮退」を呼び出し元へ伝える。`prs=[]`やレビュー欄の空文字のまま行を
    作ると、実際にはサブタスクPRやレビュー結果を持つ子Issueの欄が`—`になり、
    「PRもレビューも無かった」と読める偽の行ができる。この行は再利用PRでは
    `ensure_parent_final_pr`の`if summaries`ガードを通過して投稿済みの正しい表を
    上書きし、新規PRでは誤情報をそのまま掲載する。空リストならテーブル省略・
    本文非更新という既存の縮退経路へ倒せる。マージ済みPRの取得
    (`list_prs`)とコメントの取得(`list_comments`)の双方が同じ扱いになる。
    """
    ordered = sorted(children, key=lambda child: child.number)
    parent_branch = f"parent/issue-{parent_issue_number}"
    try:
        list_merged_for_base = getattr(forge, "list_merged_prs_for_base", None)
        if callable(list_merged_for_base):
            prs: list[PrRecord] = list_merged_for_base(parent_branch)
        else:
            prs = forge.list_prs(state="merged")
    except Exception as error:  # noqa: BLE001 - boundary: omit degraded child rows and report the unavailable data
        print(
            f"Warning: Failed to list merged PRs while building the final "
            f"integration PR body for #{parent_issue_number}; omitting the child "
            f"table rather than rendering rows that wrongly show no subtask "
            f"PRs: {error}",
            file=sys.stderr,
        )
        return []
    matched = _merged_subtask_prs(
        prs,
        parent_branch,
        [child.number for child in ordered],
    )
    try:
        return [
            _summarize_child(forge, child, matched.get(child.number, []))
            for child in ordered
        ]
    except _CollectionDegraded:
        return []


__all__ = [
    "EMPTY_CELL",
    "ChildSummary",
    "collect_child_summaries",
    "migrate_generated_parent_closing_reference",
    "render_final_pr_body",
    "render_child_summary_table",
]
