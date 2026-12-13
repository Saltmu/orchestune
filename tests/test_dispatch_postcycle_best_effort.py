"""#2456/#2185: サイクルレポート投稿のベストエフォート継続テスト。

`tests/test_dispatch_postcycle.py` が detect-bloat の上限（1000 SLOC）に
達しているため、追加分はこのモジュールに分離する。
"""

from unittest.mock import MagicMock

from orchestune.dispatch.cycle.events import RecomputedDeviation
from orchestune.dispatch.cycle.run import CycleReport
from orchestune.dispatch.postcycle import _post_event_log_comment
from orchestune.dispatch.result import PhaseResult, PhaseStatus
from tests.dispatch_test_factories import make_dispatcher_config


def test_posts_comment_when_list_comments_raises(tmp_path):
    """list_comments失敗時も投稿フェーズは継続し、サイクルは失敗しない。"""
    config = make_dispatcher_config(tmp_path, apply=True, forge=MagicMock())
    config.forge.list_comments.side_effect = RuntimeError("boom")
    report = CycleReport(
        selected=[],
        quota_slots_available=1,
        lock_changes={"to_lock": [], "to_unlock": []},
        deviation_events=[
            RecomputedDeviation(issue_number=1, deviated_files=("a.py",), conflicts=())
        ],
        completion_events=[],
        promotion_events=[],
        applied=True,
    )

    result = _post_event_log_comment(config, report)

    assert isinstance(result, PhaseResult)
    assert result.status == PhaseStatus.SUCCESS
    assert result.report == {"posted": True, "issue_number": 100}
    config.forge.list_comments.assert_called_once_with(100)
    config.forge.add_comment.assert_called_once()
    assert config.forge.add_comment.call_args.args[0] == 100
