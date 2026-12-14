[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$venvPython = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path -LiteralPath $venvPython)) {
    throw "Missing virtualenv Python at '$venvPython'."
}

function Invoke-Gate {
    param(
        [Parameter(Mandatory = $true)][string]$Title,
        [Parameter(Mandatory = $true)][scriptblock]$Action
    )
    Write-Host "`n=== [$Title] ===" -ForegroundColor Cyan
    & $Action
    Write-Host "PASS: $Title" -ForegroundColor Green
}

Push-Location $repoRoot
try {
    $env:PYTHONPATH = "$repoRoot;$repoRoot\backend"

    Invoke-Gate -Title "Gate 1/6: Orchestrator Scaffold, Scope Guard & Mandatory Codex --strict-config" -Action {
        & $venvPython -m pytest tests/orchestrator/test_codex_scaffold.py -q
        if ($LASTEXITCODE -ne 0) { throw "Orchestrator scaffold tests failed (exit $LASTEXITCODE)." }

        $codex = $null
        $pkg = Get-AppxPackage OpenAI.Codex -ErrorAction SilentlyContinue |
            Sort-Object Version -Descending |
            Select-Object -First 1
        if ($null -ne $pkg) {
            $candidate = Join-Path $pkg.InstallLocation "app\resources\codex.exe"
            if (Test-Path -LiteralPath $candidate) { $codex = $candidate }
        }
        if ($null -eq $codex) {
            $cmd = Get-Command codex -ErrorAction SilentlyContinue
            if ($null -ne $cmd) { $codex = $cmd.Source }
        }
        if ($null -eq $codex) {
            throw "OpenAI Codex CLI binary not found."
        }

        $ver = & $codex --version
        if ($LASTEXITCODE -ne 0) { throw "codex --version failed (exit $LASTEXITCODE)." }
        Write-Host "Detected Codex CLI: $ver"

        $doctorOut = & $codex doctor --summary --no-color --ascii
        if ($LASTEXITCODE -ne 0) { throw "codex doctor failed (exit $LASTEXITCODE)." }
        $doctorText = ($doctorOut -join "`n")
        if ($doctorText -notmatch "\[ok\]\s+config\s+loaded") {
            throw "Codex doctor did not confirm '[ok] config loaded'."
        }

        $tmpOut = Join-Path ([System.IO.Path]::GetTempPath()) ("codex-strict-" + [Guid]::NewGuid().ToString("N") + ".txt")
        try {
            "Reply with the exact single word OK." | & $codex exec --strict-config --trust --ephemeral -C $repoRoot -s read-only -c 'approval_policy="never"' -m gpt-6.1-sol -c 'model_reasoning_effort="low"' -o $tmpOut -
            if ($LASTEXITCODE -ne 0) { throw "codex exec --strict-config failed (exit $LASTEXITCODE)." }
        }
        finally {
            Remove-Item -LiteralPath $tmpOut -Force -ErrorAction SilentlyContinue
        }
    }

    Invoke-Gate -Title "Gate 2/6: Robot Python 3.6.9 AST Gate, Profile Schema & Robot Unit Tests" -Action {
        & $venvPython -m pytest robot_side/tests -q
        if ($LASTEXITCODE -ne 0) { throw "robot_side pytest suite failed (exit $LASTEXITCODE)." }
    }

    Invoke-Gate -Title "Gate 3/6: FastAPI Backend Security, Safety, Profile, Bag & Eval Suite" -Action {
        & $venvPython -m pytest -c backend/pyproject.toml backend/tests -q
        if ($LASTEXITCODE -ne 0) { throw "backend pytest suite failed (exit $LASTEXITCODE)." }
    }

    Invoke-Gate -Title "Gate 4/6: Cross-Stack Frozen Contract Parity Suite" -Action {
        & $venvPython -m pytest tests/integration/test_end_to_end_contracts.py -q
        if ($LASTEXITCODE -ne 0) { throw "cross-stack integration contract tests failed (exit $LASTEXITCODE)." }
    }

    Invoke-Gate -Title "Gate 5/6: Frontend TypeScript Compiler AST Zero-any Audit & tsc --noEmit" -Action {
        $astScript = @'
const fs = require("fs");
const path = require("path");
const ts = require(path.resolve("frontend/node_modules/typescript"));

function collectFiles(dir, acc = []) {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) collectFiles(full, acc);
    else if (/\.(ts|tsx)$/.test(entry.name)) acc.push(full);
  }
  return acc;
}

const hits = [];
for (const file of collectFiles(path.resolve("frontend/src"))) {
  const text = fs.readFileSync(file, "utf8");
  const kind = file.endsWith(".tsx") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
  const sf = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, kind);
  function visit(node) {
    if (node.kind === ts.SyntaxKind.AnyKeyword) {
      const pos = sf.getLineAndCharacterOfPosition(node.getStart(sf));
      hits.push(`${file}:${pos.line + 1}:${pos.character + 1}`);
    }
    ts.forEachChild(node, visit);
  }
  visit(sf);
}

if (hits.length > 0) {
  console.error("Forbidden TypeScript 'any' AST node(s) detected:\n" + hits.join("\n"));
  process.exit(1);
}
'@
        node -e $astScript
        if ($LASTEXITCODE -ne 0) { throw "TypeScript AST zero-any audit failed (exit $LASTEXITCODE)." }

        pnpm --dir "$repoRoot\frontend" exec tsc --noEmit
        if ($LASTEXITCODE -ne 0) { throw "Frontend tsc --noEmit failed (exit $LASTEXITCODE)." }
    }

    Invoke-Gate -Title "Gate 6/6: Frontend Vitest Suite & Vite Production Build" -Action {
        pnpm --dir "$repoRoot\frontend" test -- --run
        if ($LASTEXITCODE -ne 0) { throw "Frontend Vitest suite failed (exit $LASTEXITCODE)." }

        pnpm --dir "$repoRoot\frontend" run build
        if ($LASTEXITCODE -ne 0) { throw "Frontend Vite production build failed (exit $LASTEXITCODE)." }
    }

    Write-Host "`nALL TIER 1 + TIER 2 VERIFICATION GATES PASSED." -ForegroundColor Green
    exit 0
}
finally {
    Pop-Location
}
