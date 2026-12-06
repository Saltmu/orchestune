"""Precedence DAG由来のスケジューリングrank（bottom level／後続解放数）の計算。

#660: 従来のディスパッチ選出はbase priority・待ち時間・partial progressしか見て
いなかったため、「短時間で多くの後続を解放する共有契約タスク」よりも、下流への
影響が小さいタスクが先に選ばれることがあった。ここではPrecedence DAG
（identity境界で解決済みの`SubTask.depends_on`）から、価値関数が使う次の3つの
rankを決定論的に求める。

- **bottom level**: そのタスク自身の推定所要時間に、後続チェーンのうち最長のものを
  足した値。古典的なlist schedulingのbottom level（＝critical-path rank）であり、
  「このタスクを遅らせると全体完了がどれだけ遅れるか」の下限を表す。
- **unlocked**: 直接の後続数（このタスクが完了した瞬間にready集合へ入り得る数）。
- **downstream**: 到達可能な後続数（このタスクが塞いでいる下流全体の広さ）。

計算量と探索上限:

- bottom levelとunlockedは辺を一度ずつ辿るだけなのでO(V + E)。非循環である限り、
  ノード数に関わらず常に厳密に計算する（探索上限の対象外）。
- downstreamは推移閉包なので最悪O(V * E)。候補集合が大きい場合に暴走しないよう、
  ノード数が`MAX_TRANSITIVE_CLOSURE_NODES`を超えたら推移閉包を打ち切り、直接の
  後続数へ決定論的に縮退する（`PrecedenceRanks.exact_downstream`で観測可能）。

`depends_on`に循環がある場合（Issue本文の手編集などで起こり得る）、逆トポロジカル
順序が存在しないため1回の走査ではrankを正しく積み上げられず、bottom levelも
downstreamも過小評価になる。この場合はbottom levelを0へ中立化して不正確な
critical-path bonusによる並べ替えを止め、downstreamは直接の後続数へ縮退させる。
`exact_bottom_level`と`exact_downstream`を個別に公開し、大規模な非循環グラフと
循環グラフを区別して、安全かつ観測可能に縮退する（PR#665レビュー指摘）。

Conflict Graphはここでは扱わない。#659で分離したとおり、競合は対称な排他制約で
あって因果順序ではなく、rankの計算根拠にしてはならないため。
"""

from __future__ import annotations

import heapq
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from orchestune.dag.models import SubTask
from orchestune.labels import StatusLabel
from orchestune.task_metadata import TaskMetadata

# 推定所要時間が渡されなかったノードの既定値。1.0にすることで、履歴が無い
# （＝全ノードが既定値になる）状況ではbottom levelがそのまま「残りチェーン長」
# という解釈しやすい値になる。
DEFAULT_UNIT_DURATION = 1.0

# 推移閉包を厳密に計算する上限ノード数（超過時はO(V+E)のヒューリスティックへ縮退）。
MAX_TRANSITIVE_CLOSURE_NODES = 512

# 「もう起動対象ではない」ことをラベルから判定するための集合。完了済みの後続を
# rankへ含めると、既に解放済みのチェーンの分だけbottom levelが過大評価される。
_FINISHED_STATUS_LABELS = frozenset({StatusLabel.DONE, StatusLabel.NOT_NEEDED})


def pending_tasks(tasks: Iterable[TaskMetadata]) -> list[TaskMetadata]:
    """rank計算の対象となる「まだ残っている」タスクだけを入力順に返す。"""
    return [
        task
        for task in tasks
        if task.subtask_id
        and task.issue_state == "OPEN"
        and not _FINISHED_STATUS_LABELS.intersection(task.status_labels)
    ]


@dataclass(frozen=True)
class PrecedenceRanks:
    """Precedence DAGから求めたrank群。未知のsubtask_idは0として扱う。"""

    bottom_level: Mapping[str, float]
    unlocked: Mapping[str, int]
    downstream: Mapping[str, int]
    # bottom levelはO(V+E)なので、非循環ならノード数に関係なく厳密。downstream
    # だけは探索上限超過でも`False`になり、直接後続数へ縮退する。循環時は両方が
    # 不正確になるため、bottom levelを0へ中立化して両フラグを`False`にする。
    exact_bottom_level: bool = True
    exact_downstream: bool = True
    tainted_nodes: frozenset[str] = frozenset()

    def bottom_level_of(self, subtask_id: str) -> float:
        return self.bottom_level.get(subtask_id, 0.0)

    def unlocked_count(self, subtask_id: str) -> int:
        return self.unlocked.get(subtask_id, 0)

    def downstream_count(self, subtask_id: str) -> int:
        return self.downstream.get(subtask_id, 0)

    def is_bottom_level_exact(self, subtask_id: str) -> bool:
        """対象ノード自身の bottom_level / downstream が閉路の影響を受けていないか。"""
        return subtask_id not in self.tainted_nodes


def _successor_map_from_subtasks(
    subtasks: tuple[SubTask, ...],
) -> tuple[list[str], dict[str, list[str]]]:
    """派生済み依存を後続方向の隣接リストへ反転する。

    既知ノードだけを採用し、未知の依存先と自己参照は捨てる。
    """
    node_ids = sorted({subtask.id for subtask in subtasks if subtask.id})
    known = set(node_ids)
    successors: dict[str, set[str]] = {node_id: set() for node_id in node_ids}
    for subtask in subtasks:
        if not subtask.id:
            continue
        for dependency in subtask.depends_on:
            if dependency in known and dependency != subtask.id:
                successors[dependency].add(subtask.id)
    return node_ids, {node: sorted(targets) for node, targets in successors.items()}


def _topological_order(
    node_ids: list[str], successors: Mapping[str, list[str]]
) -> tuple[list[str], bool]:
    """辞書順で正規化したトポロジカル順序と、循環を検出したかどうかを返す。

    Precedence DAGは`orchestune-dag`が起票前に循環検査済みだが、ディスパッチャー
    が読むのはIssue本文というユーザーが編集できる経路であり、循環が入り得る。
    ここで例外を投げるとサイクル全体が落ちてしまうため、閉路に残ったノードは
    辞書順で末尾へ回し、rank計算では0寄与として決定論的に縮退させる。

    PR#665レビュー指摘(Codex P2): その縮退はrankを**過小評価**するため、循環の
    有無を呼び出し側へ返す必要がある。返された順序は閉路部分では逆トポロジカル
    順序になっておらず、1回の逆順走査ではrankを正しく積み上げられない。
    """
    indegree = dict.fromkeys(node_ids, 0)
    for targets in successors.values():
        for target in targets:
            indegree[target] += 1

    ready = [node for node in node_ids if indegree[node] == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        for target in successors[node]:
            indegree[target] -= 1
            if indegree[target] == 0:
                heapq.heappush(ready, target)

    placed = set(order)
    remaining = [node for node in node_ids if node not in placed]
    return order + remaining, bool(remaining)


def _duration_of(durations: Mapping[str, float], node: str) -> float:
    duration = durations.get(node, DEFAULT_UNIT_DURATION)
    if not math.isfinite(duration) or duration <= 0:
        return DEFAULT_UNIT_DURATION
    return float(duration)


def _bottom_levels(
    order: list[str],
    successors: Mapping[str, list[str]],
    durations: Mapping[str, float],
) -> dict[str, float]:
    bottom: dict[str, float] = {}
    for node in reversed(order):
        bottom[node] = _duration_of(durations, node) + max(
            (bottom.get(target, 0.0) for target in successors[node]), default=0.0
        )
    return bottom


def _downstream_counts(
    order: list[str], successors: Mapping[str, list[str]], exact: bool
) -> dict[str, int]:
    if not exact:
        return {node: len(targets) for node, targets in successors.items()}
    reachable: dict[str, set[str]] = {}
    for node in reversed(order):
        reach = set(successors[node])
        for target in successors[node]:
            reach |= reachable.get(target, frozenset())
        reach.discard(node)
        reachable[node] = reach
    return {node: len(reach) for node, reach in reachable.items()}


def _find_cycle_nodes(
    node_ids: list[str], successors: Mapping[str, list[str]]
) -> set[str]:
    """反復 Tarjan SCC で長さ2以上の強連結成分に属する全ノードを返す。"""
    index_by_node: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    scc_stack: list[str] = []
    cycle_nodes: set[str] = set()
    next_index = 0

    for start in node_ids:
        if start in index_by_node:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        index_by_node[start] = lowlink[start] = next_index
        next_index += 1
        scc_stack.append(start)
        on_stack.add(start)
        while call_stack:
            node, edge_idx = call_stack[-1]
            targets = successors[node]
            if edge_idx < len(targets):
                call_stack[-1] = (node, edge_idx + 1)
                target = targets[edge_idx]
                if target not in index_by_node:
                    index_by_node[target] = lowlink[target] = next_index
                    next_index += 1
                    scc_stack.append(target)
                    on_stack.add(target)
                    call_stack.append((target, 0))
                elif target in on_stack:
                    lowlink[node] = min(lowlink[node], index_by_node[target])
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    lowlink[parent] = min(lowlink[parent], lowlink[node])
                if lowlink[node] == index_by_node[node]:
                    component: list[str] = []
                    while True:
                        member = scc_stack.pop()
                        on_stack.discard(member)
                        component.append(member)
                        if member == node:
                            break
                    if len(component) >= 2:
                        cycle_nodes.update(component)
    return cycle_nodes


def _collect_tainted_nodes(
    node_ids: list[str],
    successors: Mapping[str, list[str]],
    cycle_nodes: set[str],
) -> frozenset[str]:
    """閉路ノードおよび閉路へ到達可能な全上流ノードを収集する。"""
    if not cycle_nodes:
        return frozenset()
    predecessors: dict[str, list[str]] = {node: [] for node in node_ids}
    for node in node_ids:
        for target in successors[node]:
            predecessors[target].append(node)
    tainted = set(cycle_nodes)
    queue = list(cycle_nodes)
    while queue:
        current = queue.pop()
        for pred in predecessors[current]:
            if pred not in tainted:
                tainted.add(pred)
                queue.append(pred)
    return frozenset(tainted)


def compute_precedence_ranks(
    derived_inputs: tuple[SubTask, ...],
    durations: Mapping[str, float] | None = None,
) -> PrecedenceRanks:
    """Precedence DAGのbottom level・直接後続数・到達可能後続数を求める。

    `durations`はsubtask_id -> 推定所要時間（秒）。欠けているノードは
    `DEFAULT_UNIT_DURATION`として扱う。同じ入力からは常に同じ結果を返す。

    `derived_inputs`はidentity境界で解決済みの`SubTask`列であり、raw `Task`
    から依存宣言を再導出しない。
    """
    node_ids, successors = _successor_map_from_subtasks(derived_inputs)
    order, has_cycle = _topological_order(node_ids, successors)
    unlocked = {node: len(targets) for node, targets in successors.items()}
    if not has_cycle:
        exact = len(node_ids) <= MAX_TRANSITIVE_CLOSURE_NODES
        return PrecedenceRanks(
            bottom_level=_bottom_levels(order, successors, durations or {}),
            unlocked=unlocked,
            downstream=_downstream_counts(order, successors, exact),
            exact_bottom_level=True,
            exact_downstream=exact,
            tainted_nodes=frozenset(),
        )

    cycle_nodes = _find_cycle_nodes(node_ids, successors)
    tainted = _collect_tainted_nodes(node_ids, successors, cycle_nodes)
    clean_ids = [n for n in node_ids if n not in tainted]
    clean_set = set(clean_ids)
    clean_successors = {
        n: [t for t in successors[n] if t in clean_set] for n in clean_ids
    }
    clean_order, _ = _topological_order(clean_ids, clean_successors)
    clean_bottom = _bottom_levels(clean_order, clean_successors, durations or {})
    clean_exact_ds = len(clean_ids) <= MAX_TRANSITIVE_CLOSURE_NODES
    clean_downstream = _downstream_counts(clean_order, clean_successors, clean_exact_ds)
    return PrecedenceRanks(
        bottom_level={n: (0.0 if n in tainted else clean_bottom[n]) for n in node_ids},
        unlocked=unlocked,
        downstream={
            n: (len(successors[n]) if n in tainted else clean_downstream[n])
            for n in node_ids
        },
        exact_bottom_level=False,
        exact_downstream=False,
        tainted_nodes=tainted,
    )
