"""ディスパッチャーの実行状態（active/completed worktree）のモデル定義と永続化。"""

from __future__ import annotations

import copy
import dataclasses
import math
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal, Protocol, Self, TypedDict, TypeVar, cast

from orchestune.footprint_paths import canonicalize_footprint
from orchestune.infra import json_state
from orchestune.infra.process_utils import assert_run_state_lock_held
from orchestune.ledger.active_codec import (
    decode_active_worktree,
    encode_active_worktree,
)
from orchestune.ledger.active_lifecycle import (
    ActiveWorktreeLifecycle as ActiveWorktreeLifecycle,
)
from orchestune.ledger.active_lifecycle import (
    lifecycle as lifecycle,
)
from orchestune.ledger.active_records import ActiveWorktree as ActiveWorktree
from orchestune.ledger.completion_records import (
    CompletionJournalRecord,
    CompletionJournalValue,
    CompletionReplayReceipt,
    CompletionReplayReceiptValue,
    CompletionReservation,
    CompletionReservationValue,
    InvalidLedgerRecord,
    decode_completion_journal,
    decode_completion_replay_receipt,
    decode_completion_reservation,
    encode_completion_value,
)
from orchestune.ledger.recovery_receipts import (
    GcReleaseReceipt,
    RecoveryActiveSnapshot,
    RecoveryReceiptBase,
    RecoveryReceiptValue,
    ReleaseReceipt,
    decode_recovery_receipt,
    encode_recovery_receipt,
    invalid_recovery_receipt_identity,
)
from orchestune.models import Usage
from orchestune.ownership_contracts import ClaimStage, OwnerKind, ReservationKind

RawJson = dict[str, Any]
_Decoded = TypeVar("_Decoded")
_CompletionValue = (
    InvalidLedgerRecord
    | CompletionJournalRecord
    | CompletionReservation
    | CompletionReplayReceipt
)


class _OpenPullRequest(Protocol):
    @property
    def closes_issue_numbers(self) -> Sequence[int]: ...

    @property
    def head_ref(self) -> str: ...


_COMPLETION_LEDGER_CODECS = {
    "completion_journal": (
        decode_completion_journal,
        CompletionJournalRecord,
        "completion_journal",
        "journal_key",
    ),
    "completion_reservations": (
        decode_completion_reservation,
        CompletionReservation,
        "completion_reservations",
        "reservation_key",
    ),
    "completion_replay_receipts": (
        decode_completion_replay_receipt,
        CompletionReplayReceipt,
        "completion_replay_receipts",
        "receipt_key",
    ),
}


class _CompletionLedgerMap(dict[str, object]):
    """Keep completion map values typed across standard dict mutation APIs.

    Copy-like dict operations return ordinary dictionaries; assigning those back
    to a RunState ledger wraps and validates them again.
    """

    def __init__(
        self,
        values: object = (),
        *,
        decoder: Callable[[RawJson], object] | None = None,
        expected_type: type[object] | None = None,
        record_type: str = "",
        key_attribute: str = "",
    ) -> None:
        self._decoder = decoder
        self._expected_type = expected_type
        self._record_type = record_type
        self._key_attribute = key_attribute
        super().__init__()
        self.update(values)

    def __setitem__(self, key: str, value: object) -> None:
        raw: RawJson | None = None
        if isinstance(value, dict):
            raw = cast(RawJson, value)
        elif (
            not isinstance(value, InvalidLedgerRecord)
            and self._expected_type is not None
            and not isinstance(value, self._expected_type)
        ):
            try:
                raw = encode_completion_value(cast(_CompletionValue, value))
            except TypeError as error:
                raise TypeError(
                    f"{self.record_type} values must be typed completion records or JSON objects"
                ) from error
        if raw is not None:
            if self._decoder is None:
                raise TypeError("completion ledger map requires a decoder for raw JSON")
            value = self._decoder(raw)
        if not isinstance(value, InvalidLedgerRecord):
            if getattr(value, self._key_attribute) != key:
                if raw is None:
                    # Only a correctly typed record can reach this branch.
                    raw = encode_completion_value(cast(_CompletionValue, value))
                value = InvalidLedgerRecord(
                    self._record_type,
                    f"map key {key!r} does not match record identity",
                    raw,
                )
        super().__setitem__(key, value)

    @property
    def record_type(self) -> str:
        return self._record_type

    def update(self, *args: object, **kwargs: object) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[cast(str, key)] = value

    def setdefault(self, key: str, default: object = None) -> object:
        if key not in self:
            self[key] = default
        return self[key]

    def __ior__(self, other: object) -> Self:  # type: ignore[override, misc]
        self.update(other)
        return self

    def __deepcopy__(self, memo: dict[int, Any]) -> _CompletionLedgerMap:
        copied = _CompletionLedgerMap(
            (),
            decoder=self._decoder,
            expected_type=self._expected_type,
            record_type=self._record_type,
            key_attribute=self._key_attribute,
        )
        memo[id(self)] = copied
        for key, value in self.items():
            dict.__setitem__(copied, key, copy.deepcopy(value, memo))
        return copied


class _RecoveryLedgerMap(dict[str, RecoveryReceiptValue]):
    """Keep recovery receipt values typed across normal mapping mutations."""

    def __init__(self, values: object = ()) -> None:
        super().__init__()
        self.update(values)

    def __setitem__(self, key: str, value: object) -> None:
        if isinstance(value, dict):
            value = decode_recovery_receipt(value)
        elif not isinstance(value, InvalidLedgerRecord | RecoveryReceiptBase):
            raise TypeError(
                "recovery_receipts values must be typed receipts or JSON objects"
            )
        super().__setitem__(key, cast(RecoveryReceiptValue, value))

    def update(self, *args: object, **kwargs: object) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[cast(str, key)] = value

    def setdefault(self, key: str, default: object = None) -> RecoveryReceiptValue:
        if key not in self:
            self[key] = default
        return self[key]

    def __ior__(self, other: object) -> Self:  # type: ignore[override, misc]
        self.update(other)
        return self


@dataclass
class CompletedWorktree:
    """#239: KPI B1/B2/D1（並列度・所要時間・稼働時間）算出に必要な完了履歴。
    ActiveWorktreeは完了時にrun_stateから削除されるため、開始・完了時刻を
    ここに退避しないと事後集計できない。"""

    issue_number: int
    subtask_id: str
    branch: str
    started_at: float | None
    completed_at: float
    recompute_count: int = 0
    forced_serial: bool = False
    commit_sha: str | None = None
    base_branch: str = "origin/main"
    usage: Usage | None = None
    profile: str | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    selection_reason: str | None = None


@dataclass
class TaskReclaimRecord:
    """#512: タスク（Issue）ごとのゾンビ／タイムアウト回収回数の台帳エントリ。

    `ActiveWorktree`ではなくRunState側の台帳に置く理由: 回収時に対象の
    `ActiveWorktree`は`run_state`から削除されるため、エントリと寿命を共有すると
    「回収 → 再投入 → 再起動」を跨いで回数を保持できず、上限判定が常に0から
    やり直しになってしまう。

    `last_reclaimed_at`は診断用（`run_state.json`を人が読むとき、そのタスクが
    最後にいつ回収されたかを示す）。上限判定には使わず、刈り込みにも使わない
    （PR#520レビュー5巡目対応: 経過時間による刈り込みは未完了タスクの回数を
    落とし得るため廃止した。`_retained_task_reclaim_counts`参照）。
    """

    count: int = 0
    last_reclaimed_at: float = 0.0
    # #512/PR#520レビュー9巡目対応(Codex P2): この回数が「まだGitHubへ反映できて
    # いない回収」の予約分であることを示す。反映（ラベル遷移・コメント）に失敗した
    # 回収を次サイクルで再試行する際、同じ回数を再利用して枠を二重に消費しない
    # ようにするために使う。反映が確定した時点で`False`へ戻す。
    pending: bool = False
    # #675: 起動直後・コミットなしで終了したローカル実行の再投入回数と、指数
    # バックオフにより次に起動してよい時刻。通常のゾンビ/timeout回収回数とは
    # 別枠にし、短時間の通信障害で既存の回収予算を消費しない。
    early_death_retry_count: int = 0
    early_death_retry_at: float = 0.0
    # queuedラベル反映前に永続化した予約分。GitHub反映が失敗した場合、次サイクル
    # では同じ回数を再利用し、自動再投入枠を二重消費しない。
    early_death_retry_pending: bool = False
    # #795: AIレビュー待機タイムアウト（Exit 20）による再投入回数と、指数
    # バックオフにより次に起動してよい時刻。通常のゾンビ回収やearly-deathとは別枠。
    review_timeout_retry_count: int = 0
    review_timeout_retry_at: float = 0.0
    review_timeout_retry_pending: bool = False
    # #1270: claude-cliのセッション上限（usage limit）終了による再投入。通常の回収・
    # early-death・review-timeoutの枠とは混ぜない専用枠。`_run`は予約を作った実行
    # （claim / launch attempt）の識別子で、同じ実行の再処理では予約を再利用し、
    # 別の実行が上限で失敗したときは新しい失敗として数え直すために使う。
    usage_limit_retry_count: int = 0
    usage_limit_retry_at: float = 0.0
    usage_limit_retry_pending: bool = False
    usage_limit_retry_run: str | None = None


@dataclass
class RunState:
    active_worktrees: dict[str, ActiveWorktree] = field(default_factory=dict)
    launch_history: list[float] = field(default_factory=list)
    completed_worktrees: list[CompletedWorktree] = field(default_factory=list)
    last_reconciled_at: float | None = None
    # #512: Issue番号 -> 回収回数。`max_task_reclaims`超過の判定に使う。
    task_reclaim_counts: dict[int, TaskReclaimRecord] = field(default_factory=dict)
    # #512/PR#520レビュー16巡目対応(Codex P2): 台帳のクローズ確認を1サイクルあたり
    # 一定件数に絞る際の走査位置。サイクルをまたいで進めることで、どの記録も
    # いずれ確認される（壁時計に基づくローテーションでは、一定周期で起動される
    # ディスパッチャーが同じ位置ばかり見てしまう組み合わせがあるため）。
    task_reclaim_lookup_cursor: int = 0
    # #787/PR#789レビュー対応(Codex P2): 外部ロック解除をIssueへ伝えられなかった
    # タスクのIssue番号。ラベルは先に外れており、次サイクルではそのタスクは
    # `to_unlock`に現れないため、ここに残さないとIssue上の通知が「ロック中」の
    # まま取り残される。投稿できた時点で消える。
    pending_lock_release_notices: list[int] = field(default_factory=list)
    # #1541/#1542: completion and recovery ledgers are typed values; JSON
    # conversion stays at the run_state codec boundary.
    completion_journal: dict[str, CompletionJournalValue] = field(default_factory=dict)
    completion_reservations: dict[str, CompletionReservationValue] = field(
        default_factory=dict
    )
    completion_replay_receipts: dict[str, CompletionReplayReceiptValue] = field(
        default_factory=dict
    )
    recovery_receipts: dict[str, RecoveryReceiptValue] = field(default_factory=dict)
    # #1270: dispatch target名 -> セッション上限の解除まで起動しない時刻（UTC epoch）。
    # accountの識別が無いため、同じ台帳を使うtargetを1つの制限scopeとして扱う。
    usage_limit_cooldowns: dict[str, float] = field(default_factory=dict)

    def __setattr__(self, name: str, value: object) -> None:
        if name == "recovery_receipts" and not isinstance(value, _RecoveryLedgerMap):
            if not isinstance(value, dict):
                raise ValueError("recovery_receipts must be an object")
            value = _RecoveryLedgerMap(value)
        if name in _COMPLETION_LEDGER_CODECS and (
            not isinstance(value, _CompletionLedgerMap)
            or value.record_type != _COMPLETION_LEDGER_CODECS[name][2]
        ):
            decoder, expected_type, record_type, key_attribute = (
                _COMPLETION_LEDGER_CODECS[name]
            )
            if not isinstance(value, dict):
                raise ValueError(f"{name} must be an object")
            value = _CompletionLedgerMap(
                value,
                decoder=decoder,
                expected_type=expected_type,
                record_type=record_type,
                key_attribute=key_attribute,
            )
        super().__setattr__(name, value)


def _parse_non_negative_int(value: object, default: int = 0) -> int:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return default


def _parse_finite_float(value: object, default: float = 0.0) -> float:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return default


def _parse_optional_finite_float(value: object) -> float | None:
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return float(value)
    return None


def _parse_optional_string(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _parse_task_reclaim_counts(raw: object) -> dict[int, TaskReclaimRecord]:
    """#512: `run_state.json`の`task_reclaim_counts`を検証しつつ復元する。

    後方互換: キー自体が無い（本フィールド導入前に書かれた`run_state.json`）
    場合は空の台帳＝「まだ一度も回収していない」として扱う。

    壊れた値の扱いも同じ考え方で倒す——壊れた値で上限判定を誤らせ、まだ再投入
    できるはずのタスクを即座に人間確認待ちへ落とす方が害が大きいため:

    - Issue番号として読めないキー・`count`が整数でない/負数/boolのエントリは、
      エントリごと捨てる（＝回数0）。
    - `last_reclaimed_at`だけが壊れている（欠落・非数値・非有限）場合は回数を
      活かし、時刻のみ`0.0`へ倒す（診断用の値であり、上限判定には影響しない）。
    - `pending`は`true`のときのみ真として扱う（欠落＝本フィールド導入前の
      `run_state.json`は「予約中ではない」＝次の回収で回数を1つ進める）。
    """
    if not isinstance(raw, dict):
        return {}
    records: dict[int, TaskReclaimRecord] = {}
    for key, value in raw.items():
        try:
            issue_number = int(key)
        except (TypeError, ValueError):
            continue
        if not isinstance(value, dict):
            continue
        count = value.get("count")
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            continue
        records[issue_number] = TaskReclaimRecord(
            count=count,
            last_reclaimed_at=_parse_finite_float(value.get("last_reclaimed_at")),
            pending=value.get("pending") is True,
            early_death_retry_count=_parse_non_negative_int(
                value.get("early_death_retry_count")
            ),
            early_death_retry_at=_parse_finite_float(value.get("early_death_retry_at")),
            early_death_retry_pending=value.get("early_death_retry_pending") is True,
            review_timeout_retry_count=_parse_non_negative_int(
                value.get("review_timeout_retry_count")
            ),
            review_timeout_retry_at=_parse_finite_float(
                value.get("review_timeout_retry_at")
            ),
            review_timeout_retry_pending=(
                value.get("review_timeout_retry_pending") is True
            ),
            usage_limit_retry_count=_parse_non_negative_int(
                value.get("usage_limit_retry_count")
            ),
            usage_limit_retry_at=_parse_finite_float(value.get("usage_limit_retry_at")),
            usage_limit_retry_pending=value.get("usage_limit_retry_pending") is True,
            usage_limit_retry_run=_parse_optional_string(
                value.get("usage_limit_retry_run")
            ),
        )
    return records


class _TaskReclaimCore(TypedDict):
    count: int
    last_reclaimed_at: float
    pending: bool
    early_death_retry_count: int
    early_death_retry_at: float
    early_death_retry_pending: bool
    review_timeout_retry_count: int
    review_timeout_retry_at: float
    review_timeout_retry_pending: bool


class TaskReclaimJson(_TaskReclaimCore, total=False):
    usage_limit_retry_count: int
    usage_limit_retry_at: float
    usage_limit_retry_pending: bool
    usage_limit_retry_run: str | None


class _ActiveRequired(TypedDict):
    issue_number: int
    branch: str
    worktree_path: str
    pid: int | None
    started_at: object
    declared_footprint: list[str]
    owner_kind: str
    claim_id: str
    claim_stage: str
    base_ref: str
    base_sha: str | None
    reservation_kind: str
    repository_id: str
    claimed_at: object
    owner_token_digest: str


class ActiveWorktreeRecord(_ActiveRequired, total=False):
    recompute_count: object
    forced_serial: object
    external_id: object
    external_url: object
    base_branch: object
    estimated_tokens: object
    token_estimate_recorded: object
    profile: object
    model: object
    reasoning_effort: object
    selection_reason: object
    launch_attempt_id: object
    launch_phase: object
    launch_target: object
    launch_log_path: object
    launch_log_offset: object
    adopted_pr_number: object
    adopted_pr_head_sha: object
    completion_policy_config: object
    completion_id: object
    completion_result: object
    completion_stage: object
    completion_payload: object
    completion_comment_id: object
    completion_comment_url: object
    completion_handoff_ready: object


class _CompletionFields(TypedDict):
    completion_policy_config: object
    completion_id: str | None
    completion_result: str | None
    completion_stage: str | None
    completion_payload: RawJson | None
    completion_comment_id: str | None
    completion_comment_url: str | None
    completion_handoff_ready: bool


class _LaunchAttribution(TypedDict):
    launch_target: str | None
    launch_log_path: str | None
    launch_log_offset: object


class _ActiveLaunchFields(TypedDict):
    profile: object
    model: object
    reasoning_effort: object
    selection_reason: object
    launch_attempt_id: object
    launch_phase: object


class _RunStateJson(TypedDict):
    active_worktrees: dict[str, RawJson]
    launch_history: list[float]
    completed_worktrees: list[RawJson]
    last_reconciled_at: float | None
    task_reclaim_counts: dict[str, TaskReclaimJson]
    task_reclaim_lookup_cursor: int
    pending_lock_release_notices: list[int]


class _OptionalRunStateMaps(TypedDict, total=False):
    completion_journal: dict[str, RawJson]
    completion_reservations: dict[str, RawJson]
    completion_replay_receipts: dict[str, RawJson]
    recovery_receipts: dict[str, RawJson]
    usage_limit_cooldowns: dict[str, float]


class _RunStateFile(_RunStateJson, total=False):
    completion_journal: dict[str, RawJson]
    completion_reservations: dict[str, RawJson]
    completion_replay_receipts: dict[str, RawJson]
    recovery_receipts: dict[str, RawJson]
    usage_limit_cooldowns: dict[str, float]


_USAGE_LIMIT_RECORD_FIELDS = (
    "usage_limit_retry_count",
    "usage_limit_retry_at",
    "usage_limit_retry_pending",
    "usage_limit_retry_run",
)


def _task_reclaim_record_data(record: TaskReclaimRecord) -> TaskReclaimJson:
    """#1270: 専用枠が既定値のあいだはキーを出さず、旧台帳の保存形を変えない。"""
    data = dataclasses.asdict(record)
    defaults = dataclasses.asdict(TaskReclaimRecord())
    if all(data[name] == defaults[name] for name in _USAGE_LIMIT_RECORD_FIELDS):
        for name in _USAGE_LIMIT_RECORD_FIELDS:
            del data[name]
    return cast(TaskReclaimJson, data)


def _parse_usage_limit_cooldowns(raw: object) -> dict[str, float]:
    """#1270: 壊れたエントリは捨てる（cooldownなし＝起動可。保存された待機は失わない）。"""
    if not isinstance(raw, dict):
        return {}
    cooldowns: dict[str, float] = {}
    for target, until in raw.items():
        parsed = _parse_optional_finite_float(until)
        if isinstance(target, str) and target and parsed is not None:
            cooldowns[target] = parsed
    return cooldowns


def _parse_lookup_cursor(value: object) -> int:
    """#512: `task_reclaim_lookup_cursor`を検証しつつ復元する。

    欠落（本フィールド導入前の`run_state.json`）や壊れた値は`0`へ倒す。
    走査位置は毎サイクル記録数で丸められるため、0から始めても取りこぼしはない。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


#: 解除通知の再試行キューの上限。Issueがクローズされる等で永久に投稿できない
#: 記録が残り続けても、`run_state.json`が無制限に膨らまないようにする。
#: #1270: the one target whose session limit is classified, waited out per task and
#: put on a target-wide cooldown. Other targets keep their own handling.
USAGE_LIMIT_TARGET = "claude-cli"
MAX_PENDING_LOCK_RELEASE_NOTICES = 100


def _parse_pending_lock_release_notices(value: object) -> list[int]:
    """#787: 解除通知の再試行キューを検証しつつ復元する。

    欠落（本フィールド導入前の`run_state.json`）や壊れた値は空へ倒す。失うのは
    「通知を1回書き直す機会」だけで、ディスパッチの判断には影響しない。
    """
    if not isinstance(value, list):
        return []
    numbers = [
        item
        for item in value
        if isinstance(item, int) and not isinstance(item, bool) and item > 0
    ]
    return list(dict.fromkeys(numbers))[-MAX_PENDING_LOCK_RELEASE_NOTICES:]


_REQUIRED_ACTIVE_WORKTREE_FIELDS = frozenset(
    {
        "issue_number",
        "branch",
        "worktree_path",
        "pid",
        "started_at",
        "declared_footprint",
        "owner_kind",
        "claim_id",
        "claim_stage",
        "base_ref",
        "base_sha",
        "reservation_kind",
        "repository_id",
        "claimed_at",
        "owner_token_digest",
    }
)


def _active_worktree_schema_error(key: object, detail: str) -> ValueError:
    return ValueError(f"active_worktrees[{key}] schema error: {detail}")


def recovered_claim_id(issue_number: int) -> str:
    return f"recovered-{issue_number}"


def recovered_owner_token_digest(issue_number: int, claim_id: str | None) -> str:
    identity = claim_id or recovered_claim_id(issue_number)
    return sha256(f"recovered-unverifiable:{identity}".encode()).hexdigest()


def recovery_repository_id(path: Path) -> str:
    return str(path.resolve().parent)


def _required_active_string(value: Mapping[str, object], name: str, key: object) -> str:
    item = value[name]
    if not isinstance(item, str) or not item:
        raise _active_worktree_schema_error(key, f"{name} must be a non-empty string")
    return item


def _validate_active_identity(
    key: object, value: Mapping[str, object]
) -> tuple[str, str, str, float, str | None]:
    owner_kind = _required_active_string(value, "owner_kind", key)
    claim_stage = _required_active_string(value, "claim_stage", key)
    reservation_kind = _required_active_string(value, "reservation_kind", key)
    if (
        owner_kind not in {kind.value for kind in OwnerKind}
        or claim_stage not in {stage.value for stage in ClaimStage}
        or reservation_kind not in {kind.value for kind in ReservationKind}
    ):
        raise _active_worktree_schema_error(
            key, "ownership or lifecycle value is unknown"
        )
    claimed_at = _parse_optional_finite_float(value["claimed_at"])
    if claimed_at is None:
        raise _active_worktree_schema_error(key, "claimed_at must be a finite number")
    base_sha = value["base_sha"]
    if base_sha is not None and not isinstance(base_sha, str):
        raise _active_worktree_schema_error(key, "base_sha must be a string or null")
    return owner_kind, claim_stage, reservation_kind, claimed_at, base_sha


def _parse_optional_completion_str(
    value: Mapping[str, object], name: str, key: object
) -> str | None:
    item = value.get(name)
    if item is not None and not isinstance(item, str):
        raise _active_worktree_schema_error(key, f"{name} must be a string or null")
    return item


def _parse_completion_payload(
    value: Mapping[str, object], key: object
) -> RawJson | None:
    item = value.get("completion_payload")
    if item is not None and not isinstance(item, dict):
        raise _active_worktree_schema_error(
            key, "completion_payload must be an object or null"
        )
    return cast(RawJson, item) if item is not None else None


def _parse_completion_handoff_ready(value: Mapping[str, object], key: object) -> bool:
    item = value.get("completion_handoff_ready", False)
    if not isinstance(item, bool):
        raise _active_worktree_schema_error(
            key, "completion_handoff_ready must be a boolean"
        )
    return item


def _parse_completion_journal_fields(
    value: ActiveWorktreeRecord, key: object
) -> _CompletionFields:
    return {
        "completion_policy_config": value.get("completion_policy_config"),
        "completion_id": _parse_optional_completion_str(value, "completion_id", key),
        "completion_result": _parse_optional_completion_str(
            value, "completion_result", key
        ),
        "completion_stage": _parse_optional_completion_str(
            value, "completion_stage", key
        ),
        "completion_payload": _parse_completion_payload(value, key),
        "completion_comment_id": _parse_optional_completion_str(
            value, "completion_comment_id", key
        ),
        "completion_comment_url": _parse_optional_completion_str(
            value, "completion_comment_url", key
        ),
        "completion_handoff_ready": _parse_completion_handoff_ready(value, key),
    }


def _launch_attribution_fields(
    value: ActiveWorktreeRecord, key: object
) -> _LaunchAttribution:
    """#1270: absent in records written before launch attribution existed.

    Rejected here, like every other persisted field, so a malformed value cannot
    reach the log reader as a wrong type.
    """
    offset = value.get("launch_log_offset")
    if offset is not None and (
        isinstance(offset, bool) or not isinstance(offset, int) or offset < 0
    ):
        raise _active_worktree_schema_error(
            key, "launch_log_offset must be a non-negative integer or null"
        )
    return {
        "launch_target": _parse_optional_completion_str(value, "launch_target", key),
        "launch_log_path": _parse_optional_completion_str(
            value, "launch_log_path", key
        ),
        "launch_log_offset": offset,
    }


def _build_active_worktree(
    value: ActiveWorktreeRecord,
    *,
    key: object,
    issue_number: int,
    branch: str,
    worktree_path: str,
    pid: int | None,
    started_at: object,
    declared_footprint: list[object],
    identity: tuple[str, str, str, float, str | None],
) -> ActiveWorktree:
    owner_kind, claim_stage, reservation_kind, claimed_at, base_sha = identity
    normalized = {
        "issue_number": issue_number,
        "branch": branch,
        "worktree_path": worktree_path,
        "pid": pid,
        "started_at": _parse_optional_finite_float(started_at),
        "declared_footprint": canonicalize_footprint(
            item for item in declared_footprint if isinstance(item, str)
        ),
        "recompute_count": value.get("recompute_count", 0),
        "forced_serial": value.get("forced_serial", False),
        "external_id": value.get("external_id"),
        "external_url": value.get("external_url"),
        "base_branch": value.get("base_branch", "origin/main"),
        "estimated_tokens": value.get("estimated_tokens"),
        "token_estimate_recorded": value.get(
            "token_estimate_recorded", "estimated_tokens" in value
        ),
        **_active_launch_fields(value),
        **_launch_attribution_fields(value, key),
        "owner_kind": owner_kind,
        "claim_id": _required_active_string(value, "claim_id", key),
        "claim_stage": claim_stage,
        "base_ref": _required_active_string(value, "base_ref", key),
        "base_sha": base_sha,
        "reservation_kind": reservation_kind,
        "repository_id": _required_active_string(value, "repository_id", key),
        "claimed_at": claimed_at,
        "owner_token_digest": _required_active_string(value, "owner_token_digest", key),
        "adopted_pr_number": value.get("adopted_pr_number"),
        "adopted_pr_head_sha": value.get("adopted_pr_head_sha"),
        **_parse_completion_journal_fields(value, key),
    }
    active = decode_active_worktree(normalized)
    active.claim.validate()
    return active


def _active_launch_fields(value: ActiveWorktreeRecord) -> _ActiveLaunchFields:
    return cast(
        _ActiveLaunchFields,
        {
            name: value.get(name)
            for name in (
                "profile",
                "model",
                "reasoning_effort",
                "selection_reason",
                "launch_attempt_id",
                "launch_phase",
            )
        },
    )


def _parse_active_worktree(key: object, value: object) -> ActiveWorktree:
    if not isinstance(key, str) or not key:
        raise _active_worktree_schema_error(key, "entry key must be a non-empty string")
    if not isinstance(value, dict):
        raise _active_worktree_schema_error(key, "entry must be an object")
    missing = _REQUIRED_ACTIVE_WORKTREE_FIELDS - value.keys()
    if missing:
        raise _active_worktree_schema_error(
            key, f"missing required fields: {', '.join(sorted(missing))}"
        )

    issue_number = value["issue_number"]
    if (
        isinstance(issue_number, bool)
        or not isinstance(issue_number, int)
        or issue_number <= 0
    ):
        raise _active_worktree_schema_error(
            key, "issue_number must be a positive integer"
        )
    branch = _required_active_string(value, "branch", key)
    worktree_path = value["worktree_path"]
    if not isinstance(worktree_path, str):
        raise _active_worktree_schema_error(key, "worktree_path must be a string")
    pid = value["pid"]
    if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int)):
        raise _active_worktree_schema_error(key, "pid must be an integer or null")
    started_at = value["started_at"]
    if started_at is not None and _parse_optional_finite_float(started_at) is None:
        raise _active_worktree_schema_error(
            key, "started_at must be a finite number or null"
        )
    declared_footprint = value["declared_footprint"]
    if not isinstance(declared_footprint, list) or not all(
        isinstance(path, str) for path in declared_footprint
    ):
        raise _active_worktree_schema_error(
            key, "declared_footprint must be an array of strings"
        )

    return _build_active_worktree(
        cast(ActiveWorktreeRecord, value),
        key=key,
        issue_number=issue_number,
        branch=branch,
        worktree_path=worktree_path,
        pid=pid,
        started_at=started_at,
        declared_footprint=declared_footprint,
        identity=_validate_active_identity(key, value),
    )


def parse_active_worktrees(data: Mapping[str, object]) -> dict[str, ActiveWorktree]:
    raw_active = data.get("active_worktrees", {})
    if not isinstance(raw_active, dict):
        raise ValueError("active_worktrees schema error: value must be an object")
    return {
        key: _parse_active_worktree(key, value) for key, value in raw_active.items()
    }


def _parse_completion_records(
    data: Mapping[str, object], key: str
) -> dict[str, RawJson]:
    raw_records = data.get(key, {})
    if not isinstance(raw_records, dict):
        raise ValueError(f"{key} schema error: value must be an object")
    records: dict[str, RawJson] = {}
    for record_key, value in raw_records.items():
        if not isinstance(record_key, str) or not isinstance(value, dict):
            raise ValueError(f"{key} schema error: entries must be named objects")
        version = value.get("schema_version")
        if version != 1 or isinstance(version, bool):
            raise ValueError(f"{key} schema_version is unsupported for {record_key!r}")
        policies = value.get("downstream_policy_records", {})
        if not isinstance(policies, dict):
            raise ValueError(f"{key} downstream_policy_records schema error")
        for policy_key, policy in policies.items():
            if (
                not isinstance(policy_key, str)
                or not isinstance(policy, dict)
                or policy.get("schema_version") != 1
                or isinstance(policy.get("schema_version"), bool)
            ):
                raise ValueError(
                    f"{key} downstream policy schema_version is unsupported"
                )
        records[record_key] = cast(RawJson, value)
    return records


def _parse_completion_ledger(
    data: Mapping[str, object],
    key: str,
    decoder: Callable[[RawJson], _Decoded],
) -> dict[str, _Decoded]:
    """Decode one structurally valid completion map into typed values."""
    records = _parse_completion_records(data, key)
    return {record_key: decoder(raw) for record_key, raw in records.items()}


def _parse_recovery_ledger(
    data: Mapping[str, object],
) -> dict[str, RecoveryReceiptValue]:
    records = _parse_completion_records(data, "recovery_receipts")
    return {
        record_key: decode_recovery_receipt(raw) for record_key, raw in records.items()
    }


def _parse_completed_worktrees(data: dict) -> list[CompletedWorktree]:
    return [
        CompletedWorktree(
            issue_number=value["issue_number"],
            subtask_id=value["subtask_id"],
            branch=value["branch"],
            started_at=value["started_at"],
            completed_at=value["completed_at"],
            recompute_count=value.get("recompute_count", 0),
            forced_serial=value.get("forced_serial", False),
            commit_sha=value.get("commit_sha"),
            base_branch=value.get("base_branch", "origin/main"),
            usage=Usage(**value["usage"]) if value.get("usage") else None,
            profile=value.get("profile"),
            model=value.get("model"),
            reasoning_effort=value.get("reasoning_effort"),
            selection_reason=value.get("selection_reason"),
        )
        for value in data.get("completed_worktrees", [])
    ]


def load_run_state(path: str | Path) -> RunState:
    path = Path(path)
    file_existed = path.exists()
    data = json_state.read_json_with_recovery(path, label="run_state.json")
    if data is None:
        if file_existed:
            raise ValueError("run_state.json schema error: ledger could not be read")
        return RunState(active_worktrees={}, launch_history=[])
    if not isinstance(data, dict):
        raise ValueError("run_state.json schema error: root must be an object")

    return _run_state_from_data(data)


_ReadonlyStatKey = tuple[int, int, int]  # (st_ino, st_mtime_ns, st_size)
_READONLY_CACHE_MAX_ENTRIES = 16
_READONLY_CACHE_LOCK = threading.Lock()
_READONLY_CACHE: dict[str, tuple[_ReadonlyStatKey, RunState]] = {}


def _evict_readonly_cache(path_or_key: str | Path) -> None:
    if isinstance(path_or_key, Path):
        try:
            key = str(path_or_key.resolve())
        except OSError:
            return
    else:
        key = path_or_key
    with _READONLY_CACHE_LOCK:
        _READONLY_CACHE.pop(key, None)


def _stat_readonly_target(
    path: Path,
) -> tuple[str | None, _ReadonlyStatKey | None, bool]:
    resolved_key: str | None = None
    try:
        resolved = path.resolve()
        resolved_key = str(resolved)
        st = os.stat(resolved)
        return resolved_key, (st.st_ino, st.st_mtime_ns, st.st_size), True
    except FileNotFoundError:
        if resolved_key is not None:
            _evict_readonly_cache(resolved_key)
        return resolved_key, None, False
    except OSError:
        return None, None, True


def _clone_recovery_receipt(receipt: RecoveryReceiptValue) -> RecoveryReceiptValue:
    if not isinstance(receipt, RecoveryReceiptBase):
        return copy.deepcopy(receipt)
    updates: dict[str, object] = {}
    for f in dataclasses.fields(receipt):
        val = getattr(receipt, f.name)
        if isinstance(val, RecoveryActiveSnapshot):
            updates[f.name] = RecoveryActiveSnapshot.from_json(val.to_json())
        elif isinstance(val, list | dict) or dataclasses.is_dataclass(val):
            updates[f.name] = copy.deepcopy(val)
    return cast(
        RecoveryReceiptValue, dataclasses.replace(cast(Any, receipt), **updates)
    )


def _clone_recovery_ledger(
    ledger: Mapping[str, RecoveryReceiptValue],
) -> _RecoveryLedgerMap:
    copied = _RecoveryLedgerMap()
    for key, value in ledger.items():
        dict.__setitem__(copied, key, _clone_recovery_receipt(value))
    return copied


def _clone_run_state(state: RunState) -> RunState:
    return RunState(
        active_worktrees={
            key: dataclasses.replace(value)
            for key, value in state.active_worktrees.items()
        },
        launch_history=list(state.launch_history),
        completed_worktrees=[
            copy.deepcopy(value) for value in state.completed_worktrees
        ],
        last_reconciled_at=state.last_reconciled_at,
        task_reclaim_counts={
            key: dataclasses.replace(value)
            for key, value in state.task_reclaim_counts.items()
        },
        task_reclaim_lookup_cursor=state.task_reclaim_lookup_cursor,
        pending_lock_release_notices=list(state.pending_lock_release_notices),
        completion_journal=copy.deepcopy(state.completion_journal),
        completion_reservations=copy.deepcopy(state.completion_reservations),
        completion_replay_receipts=copy.deepcopy(state.completion_replay_receipts),
        recovery_receipts=_clone_recovery_ledger(state.recovery_receipts),
        usage_limit_cooldowns=dict(state.usage_limit_cooldowns),
    )


def _get_cached_readonly_state(
    resolved_key: str, stat_key: _ReadonlyStatKey
) -> RunState | None:
    with _READONLY_CACHE_LOCK:
        entry = _READONLY_CACHE.get(resolved_key)
        if entry is not None and entry[0] == stat_key:
            return _clone_run_state(entry[1])
    return None


def _store_cached_readonly_state(
    resolved_key: str, stat_key: _ReadonlyStatKey, state: RunState
) -> None:
    with _READONLY_CACHE_LOCK:
        if (
            len(_READONLY_CACHE) >= _READONLY_CACHE_MAX_ENTRIES
            and resolved_key not in _READONLY_CACHE
        ):
            oldest_key = next(iter(_READONLY_CACHE))
            _READONLY_CACHE.pop(oldest_key, None)
        _READONLY_CACHE[resolved_key] = (stat_key, state)


def load_run_state_readonly(path: str | Path) -> RunState:
    """Read the ledger without corruption recovery or filesystem writes."""
    path = Path(path)
    resolved_key, stat_key, exists = _stat_readonly_target(path)
    if not exists:
        return RunState()
    if resolved_key is not None and stat_key is not None:
        cached = _get_cached_readonly_state(resolved_key, stat_key)
        if cached is not None:
            return cached
    try:
        data = json_state.read_json_readonly(path)
    except (OSError, ValueError) as error:
        if resolved_key is not None:
            _evict_readonly_cache(resolved_key)
        raise ValueError("run_state.json could not be read without recovery") from error
    if data is None and not path.exists():
        if resolved_key is not None:
            _evict_readonly_cache(resolved_key)
        return RunState()
    if not isinstance(data, dict):
        if resolved_key is not None:
            _evict_readonly_cache(resolved_key)
        raise ValueError("run_state.json root must be an object")
    try:
        state = _run_state_from_data(data)
    except Exception:
        if resolved_key is not None:
            _evict_readonly_cache(resolved_key)
        raise
    if resolved_key is not None and stat_key is not None:
        _store_cached_readonly_state(resolved_key, stat_key, state)
        return _clone_run_state(state)
    return state


def _run_state_from_data(data: RawJson) -> RunState:
    return RunState(
        active_worktrees=parse_active_worktrees(data),
        launch_history=list(data.get("launch_history", [])),
        completed_worktrees=_parse_completed_worktrees(data),
        last_reconciled_at=data.get("last_reconciled_at"),
        task_reclaim_counts=_parse_task_reclaim_counts(data.get("task_reclaim_counts")),
        task_reclaim_lookup_cursor=_parse_lookup_cursor(
            data.get("task_reclaim_lookup_cursor")
        ),
        pending_lock_release_notices=_parse_pending_lock_release_notices(
            data.get("pending_lock_release_notices")
        ),
        completion_journal=_parse_completion_ledger(
            data, "completion_journal", decode_completion_journal
        ),
        completion_reservations=_parse_completion_ledger(
            data, "completion_reservations", decode_completion_reservation
        ),
        completion_replay_receipts=_parse_completion_ledger(
            data, "completion_replay_receipts", decode_completion_replay_receipt
        ),
        recovery_receipts=_parse_recovery_ledger(data),
        usage_limit_cooldowns=_parse_usage_limit_cooldowns(
            data.get("usage_limit_cooldowns")
        ),
    )


def _retained_task_reclaim_counts(state: RunState) -> dict[int, TaskReclaimRecord]:
    """#512: 回収回数の台帳は`prune_run_state`では一切刈り込まない。

    PR#520レビュー4〜5巡目対応(Codex P2): 件数上限でも経過時間でも、
    「まだ終わっていないタスクのカウンタ」を消し得る刈り込みは、本Issueが
    塞ごうとしている終端の無い経路を作り直してしまう。

    - 件数上限で古い順に追い出すと、失敗を繰り返す未完了タスクが上限を超えて
      存在する場合に、次の試行の前にそのタスクのカウンタが追い出される。
    - 経過時間で落とすと、既定の起動レート（`--max-launches-per-window`）に対して
      バックログが大きい場合など、回収から次の起動までが保持期間を超えるタスクの
      カウンタが落ちる。

    いずれも次の回収が1回目からやり直しになり、`max_task_reclaims`を素通り
    できてしまう。したがって記録の削除は「タスクが終わったことが分かる経路」——
    完了・`status:not-needed`によるクローズ（`dispatch_gc`）、独立検証レビュー
    合格によるクローズ（`dispatch_postcycle`）——にのみ委ねる。

    台帳の規模: エントリはGC回収が起きたIssueにしか作られず、完了時に削除される。
    残り得るのは「GC回収されたのち、上記以外の経路で終わったIssue」（人手での
    クローズ等）だけで、1件あたり数十バイトの `{"count": int,
    "last_reclaimed_at": float}` にすぎない。将来これを刈り込む必要が出た場合も、
    経過時間や件数ではなく「GitHub上でIssueが閉じているか」を根拠にすること。
    """
    return dict(state.task_reclaim_counts)


def _collect_protected_completed(
    completed_worktrees: list[CompletedWorktree],
    open_prs: Sequence[_OpenPullRequest] | None,
) -> set[int]:
    if not open_prs:
        return set()
    open_pr_issues: set[int] = set()
    open_pr_branches: set[str] = set()
    for pr in open_prs:
        closes = getattr(pr, "closes_issue_numbers", ())
        if closes:
            open_pr_issues.update(closes)
        head_ref = getattr(pr, "head_ref", None)
        if head_ref:
            open_pr_branches.add(head_ref)

    protected_latest: dict[int | str, CompletedWorktree] = {}
    for cw in completed_worktrees:
        is_open = cw.issue_number in open_pr_issues or cw.branch in open_pr_branches
        if is_open:
            key = cw.issue_number
            existing = protected_latest.get(key)
            if existing is None or cw.completed_at >= existing.completed_at:
                protected_latest[key] = cw
    return {id(cw) for cw in protected_latest.values()}


def _prune_completed_worktrees(
    completed_worktrees: list[CompletedWorktree],
    min_completed_time: float,
    open_prs: Sequence[_OpenPullRequest] | None,
    max_completed: int,
) -> list[CompletedWorktree]:
    protected_ids = _collect_protected_completed(completed_worktrees, open_prs)
    protected_cw = [cw for cw in completed_worktrees if id(cw) in protected_ids]
    unprotected_cw = [
        cw
        for cw in completed_worktrees
        if cw.completed_at >= min_completed_time and id(cw) not in protected_ids
    ]
    if len(protected_cw) >= max_completed:
        protected_selected = sorted(
            protected_cw, key=lambda x: x.completed_at, reverse=True
        )[:max_completed]
        unprotected_selected = []
    else:
        protected_selected = protected_cw
        remaining = max_completed - len(protected_selected)
        unprotected_selected = sorted(
            unprotected_cw, key=lambda x: x.completed_at, reverse=True
        )[:remaining]

    return sorted(
        protected_selected + unprotected_selected, key=lambda x: x.completed_at
    )


def prune_run_state(
    state: RunState,
    now: float | None = None,
    launch_window_seconds: float = 86400.0,
    completed_retention_seconds: float = 30 * 86400.0,
    open_prs: Sequence[_OpenPullRequest] | None = None,
    max_completed_worktrees: int = 500,
) -> RunState:
    """#214: 長期運用による run_state.json の単調肥大化を防止するための有界刈り込み処理。"""
    import time

    current_time = time.time() if now is None else now
    min_launch_time = current_time - launch_window_seconds
    min_completed_time = current_time - completed_retention_seconds

    pruned_launch_history = [t for t in state.launch_history if t >= min_launch_time]
    pruned_completed = _prune_completed_worktrees(
        state.completed_worktrees,
        min_completed_time,
        open_prs,
        max_completed_worktrees,
    )

    return RunState(
        active_worktrees=state.active_worktrees,
        launch_history=pruned_launch_history,
        completed_worktrees=pruned_completed,
        last_reconciled_at=state.last_reconciled_at,
        task_reclaim_counts=_retained_task_reclaim_counts(state),
        task_reclaim_lookup_cursor=state.task_reclaim_lookup_cursor,
        # 未送信の解除通知は経過時間では刈らない。刈るとIssue上の通知が
        # 「ロック中」のまま取り残される（上限による打ち切りのみ行う）。
        pending_lock_release_notices=state.pending_lock_release_notices[
            -MAX_PENDING_LOCK_RELEASE_NOTICES:
        ],
        completion_journal=state.completion_journal,
        completion_reservations=state.completion_reservations,
        completion_replay_receipts=state.completion_replay_receipts,
        recovery_receipts=state.recovery_receipts,
        usage_limit_cooldowns=dict(state.usage_limit_cooldowns),
    )


def _materialize_active_worktree_for_persistence(active: ActiveWorktree) -> None:
    """Preserve pre-save materialization order through the model owner API."""
    active.materialize_claim_for_persistence()


def _active_worktree_data(active: ActiveWorktree) -> RawJson:
    return encode_active_worktree(active)


def save_run_state(
    state: RunState,
    path: str | Path,
    now: float | None = None,
    launch_window_seconds: float = 86400.0,
    completed_retention_seconds: float = 30 * 86400.0,
    open_prs: Sequence[_OpenPullRequest] | None = None,
    max_completed_worktrees: int = 500,
) -> None:
    path = Path(path)
    assert_run_state_lock_held(path.with_suffix(".lock"))
    state = prune_run_state(
        state,
        now=now,
        launch_window_seconds=launch_window_seconds,
        completed_retention_seconds=completed_retention_seconds,
        open_prs=open_prs,
        max_completed_worktrees=max_completed_worktrees,
    )
    for active in state.active_worktrees.values():
        _materialize_active_worktree_for_persistence(active)
    data: _RunStateFile = {
        "active_worktrees": {
            key: _active_worktree_data(value)
            for key, value in state.active_worktrees.items()
        },
        "launch_history": state.launch_history,
        "completed_worktrees": [
            dataclasses.asdict(value) for value in state.completed_worktrees
        ],
        "last_reconciled_at": state.last_reconciled_at,
        # JSONのオブジェクトキーは文字列のみのため、Issue番号は明示的に
        # str()で書き出す（読み戻し時に_parse_task_reclaim_countsがintへ戻す）。
        "task_reclaim_counts": {
            str(issue_number): _task_reclaim_record_data(record)
            for issue_number, record in state.task_reclaim_counts.items()
        },
        "task_reclaim_lookup_cursor": state.task_reclaim_lookup_cursor,
        "pending_lock_release_notices": state.pending_lock_release_notices[
            -MAX_PENDING_LOCK_RELEASE_NOTICES:
        ],
    }
    data.update(_populated_optional_maps(state))
    json_state.write_json_atomic(path, data)
    _evict_readonly_cache(path)


def _populated_optional_maps(state: RunState) -> _OptionalRunStateMaps:
    """Keep the established serialization of older state unchanged.

    The #1108 completion maps and the #1270 cooldowns appear only once populated;
    none of them is retention-pruned.
    """
    candidates: _OptionalRunStateMaps = {
        "completion_journal": {
            key: encode_completion_value(value)
            for key, value in state.completion_journal.items()
        },
        "completion_reservations": {
            key: encode_completion_value(value)
            for key, value in state.completion_reservations.items()
        },
        "completion_replay_receipts": {
            key: encode_completion_value(value)
            for key, value in state.completion_replay_receipts.items()
        },
        "recovery_receipts": {
            key: encode_recovery_receipt(value)
            for key, value in state.recovery_receipts.items()
        },
        "usage_limit_cooldowns": dict(state.usage_limit_cooldowns),
    }
    return cast(
        _OptionalRunStateMaps,
        {name: value for name, value in candidates.items() if value},
    )


def usage_limit_wait(
    state: RunState, issue_number: int, target_name: str | None, now: float
) -> Literal["backoff", "cooldown"] | None:
    """#1270: whether a session limit keeps this task from launching on ``target_name``.

    ``backoff`` is the task's own retry time; ``cooldown`` is the target-wide wait
    shared by every task of a ledger. Only a ``claude-cli`` run produces either, so
    a task switched to another target is not held by the old target's limit.
    """
    record = state.task_reclaim_counts.get(issue_number)
    if (
        target_name == USAGE_LIMIT_TARGET
        and record is not None
        and record.usage_limit_retry_at > now
    ):
        return "backoff"
    if (
        target_name is not None
        and state.usage_limit_cooldowns.get(target_name, 0.0) > now
    ):
        return "cooldown"
    return None


GC_RELEASE_OPERATION = "gc-release"
"""#1381: GC released a generation but retained its worktree and marker."""

_RELEASE_OPERATIONS = frozenset({"release", GC_RELEASE_OPERATION})


def gc_release_receipt_key(
    repository_id: str, issue_number: int, claim_id: str | None
) -> str:
    return f"{repository_id}::{issue_number}::{claim_id}::{GC_RELEASE_OPERATION}"


def claim_was_released(
    state: RunState, issue_number: int, claim_id: str | None
) -> bool:
    """Prevent recovery from resurrecting an explicitly or GC-released generation."""
    return any(
        (
            isinstance(receipt, ReleaseReceipt | GcReleaseReceipt)
            and receipt.operation in _RELEASE_OPERATIONS
            and receipt.issue_number == issue_number
            and receipt.claim_id == claim_id
        )
        or any(
            invalid_recovery_receipt_identity(
                receipt,
                operation=operation,
                repository_id=None,
                issue_number=issue_number,
                claim_id=claim_id,
            )
            for operation in _RELEASE_OPERATIONS
        )
        for receipt in state.recovery_receipts.values()
    )


def attempt_was_released(state: RunState, issue_number: int, attempt_id: str) -> bool:
    """A released claim's launch journal must not reconstruct another generation."""
    return any(
        (
            isinstance(receipt, ReleaseReceipt | GcReleaseReceipt)
            and receipt.operation in _RELEASE_OPERATIONS
            and receipt.issue_number == issue_number
            and receipt.active.value.launch.launch_attempt_id == attempt_id
        )
        or any(
            invalid_recovery_receipt_identity(
                receipt,
                operation=operation,
                repository_id=None,
                issue_number=issue_number,
                attempt_id=attempt_id,
            )
            for operation in _RELEASE_OPERATIONS
        )
        for receipt in state.recovery_receipts.values()
    )
