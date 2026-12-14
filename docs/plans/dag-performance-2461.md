# DAG Optimization Performance Evaluation (#2461)

## Method

| Item | Value |
| --- | --- |
| Baseline-only source | `a28e8af2c7546fe93ea4e1d86750a23fc4985b0c` (temporary parent integration containing #2463) |
| Integrated source | `8ca3c52d88b80cfb1d0b1491f5524945779ed9ea` (#2464–#2468 integrated) |
| Benchmark script SHA-256 at both sources | `37b7a49a4ab42fedc730efa09d8d1fe001b8b80cdf0b16da5ab4642cbfdf2b19` |
| OS | Linux x86_64, kernel `6.18.33.2-microsoft-standard-WSL2`, glibc 2.43 |
| CPU | 13th Gen Intel(R) Core(TM) i7-13620H, 16 logical CPUs |
| Python | 3.13.15 |
| Python hash seed | `PYTHONHASHSEED=0` |
| Workload | #2463 benchmark cases and operations, sizes 64 and 256, repeat 5 |
| Timing and memory | Median of five `perf_counter_ns` runs after warmup; `tracemalloc` peak measured in a separate run |

The baseline and integrated runs used the same interpreter, installed dependencies, host, and byte-identical #2463 benchmark script. The baseline source tree was exported from the baseline SHA; the integrated source was the claimed parent head. Input construction and imports are outside timed regions. The benchmark has no wall-clock CI assertion.

## Results

Speed ratio is baseline median divided by integrated median; values above 1 mean the integrated version was faster. Memory delta is integrated peak minus baseline peak, so positive values mean additional peak memory. Matching result counts provide output-count equivalence for the benchmark operation.

## Size 64

| Case | Operation | Baseline median ns | Integrated median ns | Speed ratio (before / after) | Peak memory delta bytes (after − before) | Result count (before / after) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| sparse | build_dag | 899524 | 699747 | 1.29× | -6400 | 0 / 0 |
| sparse | conflict_search | 544256 | 189494 | 2.87× | -456 | 0 / 0 |
| sparse | similarity | 308241 | 172450 | 1.79× | +13853 | 0 / 0 |
| sparse | contract_warnings | 239910 | 229275 | 1.05× | -17314 | 0 / 0 |
| sparse | footprint_recompute | 5474665 | 4215537 | 1.30× | -22696 | 0 / 0 |
| dense | build_dag | 29962781 | 6712603 | 4.46× | +263080 | 2016 / 2016 |
| dense | conflict_search | 220500637 | 195956 | 1125.26× | -720 | 2016 / 2016 |
| dense | similarity | 27102793 | 4872059 | 5.56× | +22396 | 2016 / 2016 |
| dense | contract_warnings | 270814 | 266842 | 1.01× | -17314 | 0 / 0 |
| dense | footprint_recompute | 228534485 | 55819221 | 4.09× | +257816 | 0 / 0 |
| chain | build_dag | 1062914 | 707630 | 1.50× | -111616 | 63 / 63 |
| chain | conflict_search | 539202 | 189363 | 2.85× | -456 | 0 / 0 |
| chain | similarity | 315221 | 164337 | 1.92× | +13853 | 0 / 0 |
| chain | contract_warnings | 401249 | 229405 | 1.75× | -116642 | 0 / 0 |
| chain | footprint_recompute | 6449411 | 4733904 | 1.36× | -139640 | 0 / 0 |
| diamond | build_dag | 883771 | 722099 | 1.22× | -11328 | 64 / 64 |
| diamond | conflict_search | 573832 | 183833 | 3.12× | -456 | 0 / 0 |
| diamond | similarity | 311271 | 174696 | 1.78× | +13853 | 0 / 0 |
| diamond | contract_warnings | 250169 | 220265 | 1.14× | -17314 | 0 / 0 |
| diamond | footprint_recompute | 5725792 | 4414742 | 1.30× | -21240 | 0 / 0 |
| worktree | build_dag | 1492534 | 1323217 | 1.13× | -6208 | 0 / 0 |
| worktree | conflict_search | 545310 | 212792 | 2.56× | -456 | 0 / 0 |
| worktree | similarity | 549936 | 297624 | 1.85× | +13834 | 0 / 0 |
| worktree | contract_warnings | 434697 | 446499 | 0.97× | -17314 | 0 / 0 |
| worktree | footprint_recompute | 10157300 | 8144172 | 1.25× | -28184 | 0 / 0 |

## Size 256

| Case | Operation | Baseline median ns | Integrated median ns | Speed ratio (before / after) | Peak memory delta bytes (after − before) | Result count (before / after) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| sparse | build_dag | 3353460 | 2698182 | 1.24× | +9920 | 0 / 0 |
| sparse | conflict_search | 8783474 | 2985663 | 2.94× | -456 | 0 / 0 |
| sparse | similarity | 1218273 | 670779 | 1.82× | +60717 | 0 / 0 |
| sparse | contract_warnings | 953066 | 996444 | 0.96× | -66306 | 0 / 0 |
| sparse | footprint_recompute | 22684790 | 17724461 | 1.28× | -40408 | 0 / 0 |
| dense | build_dag | 489312684 | 122469968 | 4.00× | +1390160 | 32640 / 32640 |
| dense | conflict_search | not completed (300 s command cap) | 3455852 | unavailable | unavailable | unavailable / 32640 |
| dense | similarity | 442925979 | 85746774 | 5.17× | +129124 | 32640 / 32640 |
| dense | contract_warnings | 1339306 | 1321857 | 1.01× | -66306 | 0 / 0 |
| dense | footprint_recompute | 3792428969 | 1033800205 | 3.67× | +1125136 | 0 / 0 |
| chain | build_dag | 6365694 | 2920187 | 2.18× | -1630168 | 255 / 255 |
| chain | conflict_search | 8642112 | 2860572 | 3.02× | -456 | 0 / 0 |
| chain | similarity | 1211625 | 683062 | 1.77× | +60717 | 0 / 0 |
| chain | contract_warnings | 3584330 | 978912 | 3.66× | -1658626 | 0 / 0 |
| chain | footprint_recompute | 34463551 | 18559234 | 1.86× | -1706152 | 0 / 0 |
| diamond | build_dag | 3494726 | 2884211 | 1.21× | -6422 | 256 / 256 |
| diamond | conflict_search | 8766868 | 3051052 | 2.87× | -456 | 0 / 0 |
| diamond | similarity | 1183672 | 768159 | 1.54× | +60717 | 0 / 0 |
| diamond | contract_warnings | 996562 | 970329 | 1.03× | -66306 | 0 / 0 |
| diamond | footprint_recompute | 23130434 | 18071298 | 1.28× | -72214 | 0 / 0 |
| worktree | build_dag | 5861823 | 4920647 | 1.19× | -13336 | 0 / 0 |
| worktree | conflict_search | 8897043 | 2937786 | 3.03× | -456 | 0 / 0 |
| worktree | similarity | 2169326 | 1135408 | 1.91× | +60698 | 0 / 0 |
| worktree | contract_warnings | 1688666 | 1741637 | 0.97× | -66306 | 0 / 0 |
| worktree | footprint_recompute | 39033192 | 30924690 | 1.26× | -73120 | 0 / 0 |

## #2468 checker path, size 64

| Case | Public recompute median ns | Checker median ns | Speed ratio (public / checker) | Peak memory delta bytes (checker − public) | Result count (public / checker) | `_build_conflicts` calls per run |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| sparse | 4215537 | 2489791 | 1.69× | +3736 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| dense | 55819221 | 35241100 | 1.58× | -6240 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| chain | 4733904 | 2501397 | 1.89× | +3904 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| diamond | 4414742 | 2494416 | 1.77× | +3904 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| worktree | 8144172 | 4307043 | 1.89× | +3680 | 0 / 0 | 5 (=1 baseline + 4 changed) |

## #2468 checker path, size 256

| Case | Public recompute median ns | Checker median ns | Speed ratio (public / checker) | Peak memory delta bytes (checker − public) | Result count (public / checker) | `_build_conflicts` calls per run |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| sparse | 17724461 | 9008385 | 1.97× | +15176 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| dense | 1033800205 | 640449767 | 1.61× | +2144 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| chain | 18559234 | 9218373 | 2.01× | +15176 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| diamond | 18071298 | 9234194 | 1.96× | +15176 | 0 / 0 | 5 (=1 baseline + 4 changed) |
| worktree | 30924690 | 17397548 | 1.78× | +15312 | 0 / 0 | 5 (=1 baseline + 4 changed) |

### Dedicated #2468 footprint checker path

The separate checker measurements use four changed subtasks per run and the integrated `FootprintConflictChecker`. `_build_conflicts` ran 5 times per checker run: once to build the baseline plus once for each of the four changed subtasks. The public recompute path calls it 8 times for those four changes (baseline plus changed graph for each public call). For both sizes and all five cases, result counts were equal (zero new conflicts); checker medians were 1.58–2.01× faster than the public path, with peak memory deltas from −6,240 to +15,312 bytes. A no-op check builds no additional graph; that invariant is covered by the #2468 tests.

### Incomplete measurement

The baseline dense `conflict_search` at size 256 did not finish within the 300-second command cap. It has no fabricated median, memory delta, or speed ratio. The integrated run completed that operation in 3,455,852 ns with 32,640 results. This single missing baseline measurement is the outstanding comparison limitation; all other matching benchmark result counts are equal.

## Decisions and remaining tradeoffs

- **Adopt the integrated optimizations.** All measured before/after result counts match; one baseline result count is unavailable with its timed-out size-256 dense search. The measured operations improve across both sizes and most cases. Dense `conflict_search` at size 64 fell from 220,500,637 ns to 195,956 ns (1,125.26×). At size 256 the optimized query completed, while the baseline exceeded the 300-second cap.
- **Conflict index (#2464):** strongest gain is dense conflict lookup; lookup memory delta was under 1 KB in the measured cases. Dense graph construction also improved 4.00–4.46× but uses more peak memory (+263,080 bytes at size 64; +1,390,160 bytes at size 256).
- **Reachability (#2465):** chain contract-warning processing improved 1.75× at size 64 and 3.66× at size 256, with lower measured peak memory.
- **Topology (#2466):** chain DAG construction improved 1.50× and 2.18×, with lower peak memory. Dense DAG construction improved about 4× with a peak-memory increase.
- **Vectors (#2467):** similarity improved 1.54–5.56×. Peak memory increased by about 14 KB at size 64 and 61–129 KB at size 256, depending on case.
- **Footprint checker (#2468):** four checks reuse the same baseline graph and reduce construction calls from 8 to 5. It improved the measured median 1.58–2.01×; checker peak memory was similar, at most 15,312 bytes above the public path in these cases.

These measurements are one-host observations, not performance guarantees. The size-256 baseline dense conflict-search result remains unmeasured. The test suite separately asserts mixed dependency, same-file, and shared-contract edges, footprint conflict equivalence, repeated-input stability, and deterministic repeated candidate selection; see `tests/test_dag_equivalence.py`.

## Reproduction

Export the baseline source and invoke the same script in both source snapshots while keeping the integrated checkout's uv environment active:

```bash
mkdir -p .benchmark-baseline
git archive a28e8af2c7546fe93ea4e1d86750a23fc4985b0c | tar -xf - -C .benchmark-baseline
PYTHONHASHSEED=0 PYTHONPATH=.benchmark-baseline uv run --no-sync python -u .benchmark-baseline/scripts/benchmark_dag.py --size 64 --repeat 5
PYTHONHASHSEED=0 PYTHONPATH=. uv run --no-sync python -u scripts/benchmark_dag.py --size 64 --repeat 5
PYTHONHASHSEED=0 PYTHONPATH=.benchmark-baseline uv run --no-sync python -u .benchmark-baseline/scripts/benchmark_dag.py --size 256 --repeat 5
PYTHONHASHSEED=0 PYTHONPATH=. uv run --no-sync python -u scripts/benchmark_dag.py --size 256 --repeat 5
```

The baseline source is commit `a28e8af2c7546fe93ea4e1d86750a23fc4985b0c`; the integrated source is commit `8ca3c52d88b80cfb1d0b1491f5524945779ed9ea`. The dense size-256 baseline search exceeded the 300-second cap on the recorded host. The dedicated checker comparison uses the same `make_cases` workload and five-repeat timing/memory procedure, checking four changed tasks and counting `_build_conflicts` calls.
