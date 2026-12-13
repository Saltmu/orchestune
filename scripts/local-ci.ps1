param([string]$Mode = "")

$ErrorActionPreference = "Stop"

# Move to the project root directory
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

# Unset Git internal environment variables that may leak from git hooks
$GitEnvVars = @(
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
    "GIT_GRAFT_FILE",
    "GIT_SUPER_PREFIX"
)
foreach ($var in $GitEnvVars) {
    if (Test-Path "Env:$var") {
        Remove-Item "Env:$var"
    }
}

$RequestedMode = if ($Mode) { $Mode } elseif ($env:ORCHESTUNE_LOCAL_CI_MODE) { $env:ORCHESTUNE_LOCAL_CI_MODE } else { "full" }
if ($RequestedMode -notin @("full", "fast", "pre-push")) {
    Write-Host "ERROR: Invalid CI mode '$RequestedMode'. Expected 'full', 'fast', or 'pre-push'." -ForegroundColor Red
    exit 2
}
$EffectiveMode = $RequestedMode

function Start-CiPhase {
    param([string]$Name)
    $script:CiPhaseName = $Name
    $script:CiExplicitExit = $null
    $script:CiPhaseWatch = [System.Diagnostics.Stopwatch]::StartNew()
}

function Stop-CiPhase {
    param([int]$Code)
    if (-not $script:CiPhaseName) {
        return
    }
    $elapsed = 0
    if ($null -ne $script:CiPhaseWatch) {
        $script:CiPhaseWatch.Stop()
        $elapsed = [int][Math]::Floor($script:CiPhaseWatch.Elapsed.TotalSeconds)
    }
    $name = $script:CiPhaseName
    $script:CiPhaseName = $null
    $script:CiPhaseWatch = $null
    if ($env:ORCHESTUNE_LOCAL_CI_TIMING -ne "1") {
        return
    }
    try {
        [Console]::Error.WriteLine("[local-ci-timing] phase=$name elapsed_seconds=$elapsed exit_code=$Code")
    } catch {
    }
}

function Assert-NodeToolchain {
    if (-not (Get-Command node -ErrorAction SilentlyContinue) -or -not (Get-Command npm -ErrorAction SilentlyContinue)) {
        Write-Host "ERROR: Node.js and npm are required for local CI (the Quint dependency-liveness check)." -ForegroundColor Red
        Write-Host 'Install the Node.js major version listed under "engines" in package.json; see CONTRIBUTING.md (Node.js and Quint).' -ForegroundColor Red
        $script:CiExplicitExit = 2
        exit 2
    }
}

Write-Host "========================================="
Write-Host "Running Orchestune Local CI Check (PowerShell, mode=$RequestedMode)..."
Write-Host "========================================="

$script:CiPhaseName = $null
$script:CiPhaseWatch = $null
$script:CiExplicitExit = $null
$SelectionSessionDir = $null
$SelectionJsonFile = $null
$SelectionBasisFile = $null
try {
Start-CiPhase "preflight"
# Invalidate prior evidence before any prerequisite checks or setup (preserved in pre-push mode)
if ($RequestedMode -ne "pre-push") {
    if ($env:ORCHESTUNE_CI_EVIDENCE_PATH) {
        $EvidenceFile = $env:ORCHESTUNE_CI_EVIDENCE_PATH
    } else {
        $EvidenceFile = Join-Path $ProjectRoot ".orchestune\ci\ci_evidence.json"
    }
    if (Test-Path $EvidenceFile) {
        Remove-Item -Force $EvidenceFile -ErrorAction SilentlyContinue
        if (Test-Path $EvidenceFile) {
            Write-Host "ERROR: Failed to remove prior CI evidence at $EvidenceFile." -ForegroundColor Red
            $script:CiExplicitExit = 1
            exit 1
        }
    }
    $EvidenceParent = Split-Path -Parent $EvidenceFile
    if ($EvidenceParent -and (Test-Path $EvidenceParent)) {
        Get-ChildItem -Path $EvidenceParent -Filter "ci_evidence.json.tmp.*" -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
    }
}

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Host "ERROR: uv is required for local CI. Install it from https://docs.astral.sh/uv/." -ForegroundColor Red
    $script:CiExplicitExit = 2
    exit 2
}

if ($RequestedMode -eq "full") {
    Assert-NodeToolchain
}

$CiStartTime = [DateTime]::UtcNow.ToString("yyyy-MM-ddTHH:mm:ssZ")
$CiStartHead = (git rev-parse HEAD 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $CiStartHead) {
    Write-Host "ERROR: Failed to resolve initial HEAD before starting CI." -ForegroundColor Red
    $script:CiExplicitExit = 1
    exit 1
}
$CiStartHead = $CiStartHead.Trim()
$CiStartTree = (git rev-parse 'HEAD^{tree}' 2>$null)
if ($LASTEXITCODE -ne 0 -or -not $CiStartTree) {
    Write-Host "ERROR: Failed to resolve initial tree SHA before starting CI." -ForegroundColor Red
    $script:CiExplicitExit = 1
    exit 1
}
$CiStartTree = $CiStartTree.Trim()
$CiStartBase = $env:ORCHESTUNE_BASE_SHA
if (-not $CiStartBase) {
    $BaseResolveArgs = @()
    if ($env:ORCHESTUNE_BASE_REF) { $BaseResolveArgs += @("--base-ref", $env:ORCHESTUNE_BASE_REF) }
    if ($env:ORCHESTUNE_STATE_PATH) { $BaseResolveArgs += @("--state-path", $env:ORCHESTUNE_STATE_PATH) }
    if ($env:ORCHESTUNE_ISSUE_NUMBER) { $BaseResolveArgs += @("--issue", $env:ORCHESTUNE_ISSUE_NUMBER) }
    $resolvedBase = (uv run --no-sync python -m orchestune.complete.ci_evidence resolve-base @BaseResolveArgs 2>$null)
    if ($LASTEXITCODE -ne 0 -or -not $resolvedBase) {
        Write-Host "ERROR: Failed to resolve initial base SHA before starting CI." -ForegroundColor Red
        $script:CiExplicitExit = 1
        exit 1
    }
    $CiStartBase = $resolvedBase.Trim()
}
if ($RequestedMode -ne "pre-push") {
    uv run --no-sync python -m orchestune.complete.ci_evidence invalidate 2>$null
}
Stop-CiPhase 0

Start-CiPhase "python_dependencies"
# Ensure virtual environment and dependencies are installed
& uv run python -c "import pytest, ruff, mypy, yaml, xdist, pytest_cov" 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Virtual environment or dependencies not found; running uv sync..." -ForegroundColor Cyan
    uv sync
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ERROR: uv sync failed." -ForegroundColor Red
        $script:CiExplicitExit = $LASTEXITCODE
        exit $LASTEXITCODE
    }
}
Stop-CiPhase 0

Start-CiPhase "ruff_format"
Write-Host "[1/7] Checking code format (ruff format)..."
uv run ruff format --check
if ($LASTEXITCODE -ne 0) {
    $script:CiExplicitExit = $LASTEXITCODE
    exit $LASTEXITCODE
}
Stop-CiPhase 0

Start-CiPhase "ruff_lint"
Write-Host "[2/7] Running lint (ruff check)..."
uv run ruff check
if ($LASTEXITCODE -ne 0) {
    $script:CiExplicitExit = $LASTEXITCODE
    exit $LASTEXITCODE
}
Stop-CiPhase 0

Start-CiPhase "mypy"
Write-Host "[3/7] Checking types (mypy)..."
if (-not $env:MYPY_CACHE_DIR -and ($env:ORCHESTUNE_SHARED_MYPY_CACHE -ne "0")) {
    $GitCommonDir = (git rev-parse --git-common-dir 2>$null)
    if ($LASTEXITCODE -eq 0 -and $GitCommonDir) {
        $GitCommonDir = $GitCommonDir.Trim()
        if ($GitCommonDir -and (Test-Path $GitCommonDir)) {
            $env:MYPY_CACHE_DIR = Join-Path (Resolve-Path $GitCommonDir).Path "mypy_cache"
        }
    }
}
uv run mypy orchestune tests
if ($LASTEXITCODE -ne 0) {
    $script:CiExplicitExit = $LASTEXITCODE
    exit $LASTEXITCODE
}
Stop-CiPhase 0

$QuintRequired = $true
$QuintSummaryRequired = $true
$SelectedTests = @()
if ($RequestedMode -eq "fast" -or $RequestedMode -eq "pre-push") {
    Start-CiPhase "select_tests"
    $SessionTask = if ($env:ORCHESTUNE_ISSUE_NUMBER) { $env:ORCHESTUNE_ISSUE_NUMBER } else { "local" }
    $SelectionSessionDir = (& (Join-Path $PSScriptRoot "create-session-dir.ps1") "local-ci-select" "$SessionTask")
    if ($LASTEXITCODE -ne 0 -or -not $SelectionSessionDir) {
        $script:CiExplicitExit = 1
        exit 1
    }
    $SelectionSessionDir = (Resolve-Path $SelectionSessionDir).Path
    $SelectionJsonFile = Join-Path $SelectionSessionDir "selection.json"
    $SelectionBasisFile = Join-Path $SelectionSessionDir "selection_basis.json"
    $SelectionOutput = (uv run python scripts/select_impacted_tests.py --base-sha $CiStartBase --json)
    if ($LASTEXITCODE -ne 0) {
        $script:CiExplicitExit = $LASTEXITCODE
        exit $LASTEXITCODE
    }
    [System.IO.File]::WriteAllText($SelectionJsonFile, ($SelectionOutput -join "`n"), [System.Text.UTF8Encoding]::new($false))
    $SelectionData = $SelectionOutput | Out-String | ConvertFrom-Json
    $BasisObject = [ordered]@{
        base_sha = $SelectionData.base_sha
        changed_files_digest = $SelectionData.changed_files_digest
        fallback_to_full = [bool]$SelectionData.fallback_to_full
        selected_test_count = @($SelectionData.selected_tests).Count
        contract_suite_count = @($SelectionData.contract_tests).Count
    }
    $BasisJson = $BasisObject | ConvertTo-Json -Compress
    [System.IO.File]::WriteAllText($SelectionBasisFile, $BasisJson, [System.Text.UTF8Encoding]::new($false))
    $SelectedTests = @($SelectionData.all_tests)
    $HasQuintTest = (@($SelectedTests | Where-Object { [System.IO.Path]::GetFileName($_) -like "test_quint*" }).Count -gt 0)
    $HasReplayTest = (@($SelectedTests | Where-Object { [System.IO.Path]::GetFileName($_) -eq "test_quint_dependency_replay.py" }).Count -gt 0)
    $QuintRequired = ([bool]$SelectionData.quint_required) -or $HasQuintTest
    $QuintSummaryRequired = $HasReplayTest
    if ([bool]$SelectionData.fallback_to_full) {
        $ReasonText = (@($SelectionData.fallback_reasons) -join "; ")
        if ($RequestedMode -eq "pre-push") {
            Write-Host "Pre-push mode skipping promotion to full mode: $ReasonText"
        } else {
            Write-Host "Fast mode promoting to full mode: $ReasonText"
            $EffectiveMode = "full"
            $QuintRequired = $true
            $QuintSummaryRequired = $true
            Assert-NodeToolchain
        }
    }
    if ($EffectiveMode -eq "pre-push" -and $QuintRequired) {
        if (-not (Get-Command node -ErrorAction SilentlyContinue) -or -not (Get-Command npm -ErrorAction SilentlyContinue)) {
            Write-Host "Pre-push mode: Node.js/npm not found; skipping Quint tests (enforced by remote CI)."
            $QuintRequired = $false
            $QuintSummaryRequired = $false
            $SelectedTests = @($SelectedTests | Where-Object { [System.IO.Path]::GetFileName($_) -notlike "test_quint*" })
        }
    }
    Stop-CiPhase 0
}

$QuintExecuted = $false
$QuintReplayDir = $null
if ($EffectiveMode -eq "full" -or $QuintRequired) {
    Assert-NodeToolchain
    Start-CiPhase "quint_toolchain"
    Write-Host "[4/7] Installing and verifying the pinned Quint toolchain (Node.js)..."
    & (Join-Path $PSScriptRoot "quint-check.ps1")
    if ($LASTEXITCODE -ne 0) {
        $script:CiExplicitExit = $LASTEXITCODE
        exit $LASTEXITCODE
    }
    $QuintExecuted = $true
    Stop-CiPhase 0
} else {
    Write-Host "[4/7] Skipping Quint toolchain check (fast mode; no Quint-triggering changes)."
}

Start-CiPhase "pytest"
if ($QuintExecuted) {
    # One session directory per run: the bounded exploration writes its traces and
    # summary here and the replay reads them back (see tests/quint_replay.py).
    $QuintReplayDir = (& (Join-Path $PSScriptRoot "create-session-dir.ps1") "quint-replay" "1276")
    if ($LASTEXITCODE -ne 0 -or -not $QuintReplayDir) {
        $script:CiExplicitExit = 1
        exit 1
    }
    $env:ORCHESTUNE_QUINT_REPLAY_DIR = "$QuintReplayDir"
}

Write-Host "[5/7] Running tests (mode=$EffectiveMode)..."
# Note: On Windows, pyproject.toml defaults to -n 2. Historically, -n auto caused ConPTY pipe leak crashes (#273).
# We allow configuring workers via ORCHESTUNE_TEST_WORKERS or PYTEST_ADDOPTS, defaulting to -n 2.
$PytestWorkerArgs = @()
if ($env:ORCHESTUNE_TEST_WORKERS) {
    $PytestWorkerArgs += @("-n", $env:ORCHESTUNE_TEST_WORKERS)
} elseif ($env:PYTEST_ADDOPTS -and ($env:PYTEST_ADDOPTS -match '(^|\s)(-n(\s*(\d+|auto|logical)|=|\s|$)|--numprocesses(\s*|=|\b|$))')) {
    # Respect concurrency already configured in PYTEST_ADDOPTS
} else {
    $PytestWorkerArgs += @("-n", "2")
}
$CiContextVars = @(
    "ORCHESTUNE_EXPECTED_HEAD", "ORCHESTUNE_EXPECTED_TREE",
    "ORCHESTUNE_BASE_SHA", "ORCHESTUNE_BASE_REF", "ORCHESTUNE_STATE_PATH",
    "ORCHESTUNE_ISSUE_NUMBER", "ORCHESTUNE_CI_EVIDENCE_PATH",
    "ORCHESTUNE_LOCAL_CI_MODE"
)
$SavedCiContext = @{}
foreach ($var in $CiContextVars) {
    $value = [Environment]::GetEnvironmentVariable($var, "Process")
    if ($null -ne $value) { $SavedCiContext[$var] = $value }
    Remove-Item "Env:$var" -ErrorAction SilentlyContinue
}
$HadEncodingWarningSetting = Test-Path "Env:PYTHONWARNDEFAULTENCODING"
$SavedEncodingWarningSetting = $env:PYTHONWARNDEFAULTENCODING
$CoverageEnforced = $false
try {
    $env:PYTHONWARNDEFAULTENCODING = "1"
    if ($EffectiveMode -eq "full") {
        uv run pytest @PytestWorkerArgs -m "not fault_matrix" --ignore=tests/e2e --ignore=tests/test_quint_dependency_replay.py --ignore=tests/test_quint_dispatch_loop_replay.py --ignore=tests/test_quint_integrator_attempt_replay.py --ignore=tests/test_quint_workflow_liveness_replay.py --ignore=tests/test_quint_dispatch_gc_replay.py --ignore=tests/test_dependency_liveness_stateful.py --ignore=tests/test_status_reconciliation_stateful.py --ignore=tests/test_status_events_stateful.py --ignore=tests/test_status_machine_stateful.py --cov=orchestune --cov-branch --cov-fail-under=90 --cov-report=term-missing:skip-covered
        $PytestExitCode = $LASTEXITCODE
        if ($PytestExitCode -eq 0) {
            uv run pytest @PytestWorkerArgs -m "not fault_matrix" --no-cov tests/test_quint_dependency_replay.py tests/test_quint_dispatch_loop_replay.py tests/test_quint_integrator_attempt_replay.py tests/test_quint_workflow_liveness_replay.py tests/test_quint_dispatch_gc_replay.py tests/test_dependency_liveness_stateful.py tests/test_status_reconciliation_stateful.py tests/test_status_events_stateful.py tests/test_status_machine_stateful.py tests/e2e
            $PytestExitCode = $LASTEXITCODE
        }
        $CoverageEnforced = $true
    } else {
        uv run pytest @PytestWorkerArgs -m "not fault_matrix" --no-cov @SelectedTests
        $PytestExitCode = $LASTEXITCODE
    }
} finally {
    if ($HadEncodingWarningSetting) {
        $env:PYTHONWARNDEFAULTENCODING = $SavedEncodingWarningSetting
    } else {
        Remove-Item Env:PYTHONWARNDEFAULTENCODING -ErrorAction SilentlyContinue
    }
    foreach ($var in $SavedCiContext.Keys) {
        Set-Item "Env:$var" $SavedCiContext[$var]
    }
}
if ($PytestExitCode -ne 0) {
    $script:CiExplicitExit = $PytestExitCode
    exit $PytestExitCode
}

if ($QuintExecuted -and $QuintSummaryRequired) {
    $QuintSummary = Join-Path $QuintReplayDir "test_bounded_exploration_replays_on_production/exploration-summary.json"
    if (-not (Test-Path $QuintSummary) -or (Get-Item $QuintSummary).Length -eq 0) {
        Write-Host "ERROR: the Quint exploration did not run (no $QuintSummary)." -ForegroundColor Red
        $script:CiExplicitExit = 1
        exit 1
    }
    Write-Host "Quint exploration (seed, bounds, tool versions, replayed counts):"
    Get-Content -Raw $QuintSummary
}
Stop-CiPhase 0

Start-CiPhase "bloat"
Write-Host "[6/7] Detecting new or worsened code and skill bloat..."
uv run python scripts/detect_bloat.py --baseline .orchestune/bloat-baseline.json
if ($LASTEXITCODE -ne 0) {
    $script:CiExplicitExit = $LASTEXITCODE
    exit $LASTEXITCODE
}
Stop-CiPhase 0

Start-CiPhase "gitleaks"
Write-Host "[7/7] Scanning for secrets and local paths (gitleaks)..."
$GitleaksInstallDir = if ($env:GITLEAKS_INSTALL_DIR) { $env:GITLEAKS_INSTALL_DIR } else { Join-Path $HOME ".local\bin" }
$env:PATH = "$GitleaksInstallDir;$env:PATH"

if (-not (Get-Command gitleaks -ErrorAction SilentlyContinue)) {
    Write-Host "gitleaks not found; attempting automatic installation..."
    try {
        & (Join-Path $PSScriptRoot "install-gitleaks.ps1")
    } catch {
        Write-Warning "Automatic gitleaks installation failed: $_"
    }
}

if (Get-Command gitleaks -ErrorAction SilentlyContinue) {
    gitleaks detect --source . --redact -v
    if ($LASTEXITCODE -ne 0) {
        $script:CiExplicitExit = $LASTEXITCODE
        exit $LASTEXITCODE
    }
} else {
    Write-Host "ERROR: gitleaks is not installed locally and automatic installation failed." -ForegroundColor Red
    Write-Host "Install it before pushing: https://github.com/gitleaks/gitleaks#installing" -ForegroundColor Red
    $script:CiExplicitExit = 1
    exit 1
}
Stop-CiPhase 0

Write-Host "========================================="
Write-Host "✨ Local CI passed successfully (mode=$EffectiveMode)!"
Write-Host "========================================="

if ($EffectiveMode -eq "pre-push") {
    Write-Host "Skipping ci_evidence.json write (mode=pre-push; remote CI enforces full gate)."
    exit 0
}

Start-CiPhase "evidence_record"
$RecordArgs = @("--started-at", $CiStartTime)
if ($CiStartHead) {
    $RecordArgs += @("--expected-head", $CiStartHead)
}
if ($CiStartTree) {
    $RecordArgs += @("--expected-tree", $CiStartTree)
}
if ($CiStartBase -and -not $env:ORCHESTUNE_BASE_SHA) {
    $RecordArgs += @("--base-sha", $CiStartBase)
}
if ($env:ORCHESTUNE_BASE_SHA) {
    $RecordArgs += @("--base-sha", $env:ORCHESTUNE_BASE_SHA)
}
if ($env:ORCHESTUNE_BASE_REF) {
    $RecordArgs += @("--base-ref", $env:ORCHESTUNE_BASE_REF)
}
if ($env:ORCHESTUNE_STATE_PATH) {
    $RecordArgs += @("--state-path", $env:ORCHESTUNE_STATE_PATH)
}
if ($env:ORCHESTUNE_ISSUE_NUMBER) {
    $RecordArgs += @("--issue", $env:ORCHESTUNE_ISSUE_NUMBER)
}
$RecordArgs += @("--ci-mode", $EffectiveMode)
if ($CoverageEnforced) {
    $RecordArgs += "--coverage-enforced"
} else {
    $RecordArgs += "--no-coverage-enforced"
}
if ($QuintExecuted) {
    $RecordArgs += "--quint-executed"
} else {
    $RecordArgs += "--no-quint-executed"
}
if ($EffectiveMode -eq "fast" -and $SelectionBasisFile -and (Test-Path $SelectionBasisFile)) {
    $RecordArgs += @("--selection-basis-json", "@$SelectionBasisFile")
}
uv run python -m orchestune.complete.ci_evidence record @RecordArgs
if ($LASTEXITCODE -ne 0) {
    $script:CiExplicitExit = $LASTEXITCODE
    exit $LASTEXITCODE
}
Stop-CiPhase 0
} finally {
    if ($SelectionSessionDir -and (Test-Path $SelectionSessionDir)) {
        Remove-Item -Recurse -Force $SelectionSessionDir -ErrorAction SilentlyContinue
    }
    if ($script:CiPhaseName) {
        $code = 1
        if ($null -ne $script:CiExplicitExit) {
            $code = [int]$script:CiExplicitExit
        }
        try {
            Stop-CiPhase $code
        } catch {
        }
    }
}
