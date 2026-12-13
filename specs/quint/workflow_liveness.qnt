// One fair turn per eligible stage. A chain has a single eligible child.
module workflow_liveness {
  var scenario: str
  var phase: str
  var child: int
  var turns: int

  action start(s: str): bool = all {
    scenario' = s, phase' = "claim", child' = 0, turns' = 0
  }
  action single = start("single")
  action chain = start("chain")
  action delay = start("delay")
  action conflict = start("conflict")
  action stale = start("stale")
  action absent = start("absent")
  action failed = start("failed")
  action restart = start("restart")
  action init = any {single, chain, delay, conflict, stale, absent, failed, restart}
  val terminal = Set("ready", "blocked", "ciRejected").contains(phase)
  val more = scenario == "chain" and child == 0
  val invalid = Set("stale", "absent").contains(scenario)
  val nextPhase =
    if (phase == "claim") if (scenario == "delay") "wait" else "ci"
    else if (phase == "wait") "ci"
    else if (phase == "ci") if (scenario == "failed") "ciRejected" else "handoff"
    else if (phase == "handoff") if (scenario == "restart") "reload" else "merge"
    else if (phase == "reload") "merge"
    else if (phase == "merge") if (invalid) "blocked" else if (more) "claim"
        else if (scenario == "conflict") "resolve" else "final"
    else if (phase == "resolve") "final"
    else if (phase == "final") if (scenario == "restart") "repeat" else "ready"
    else if (phase == "repeat") "ready"
    else phase
  action step = all {
    scenario' = scenario, phase' = nextPhase,
    child' = if (phase == "merge" and more) 1 else child,
    turns' = if (terminal) turns else turns + 1
  }
  val bound = if (scenario == "chain") 9 else if (scenario == "restart") 7
    else if (Set("delay","conflict").contains(scenario)) 6 else 5
  val progress = turns <= bound and (turns < bound or terminal)
  val safe = phase != "ready" or (not(invalid) and scenario != "failed")
  val contract = progress and safe
}
