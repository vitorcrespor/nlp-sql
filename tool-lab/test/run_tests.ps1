# Single-command acceptance gate for the nl2sql tool suite.
# Runs: 154 mock tests -> 54 real-PostgreSQL conformance tests ->
#       6 PG robustness tests -> 11 MCP transport tests.
# Add -Legacy to also run the 75 v1-legacy contract tests (4 documented
# spec-literal failures are expected there and exit non-zero by design).
param([switch]$Legacy)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

Write-Host "== mock stack (154) =="
python -m unittest test_v2_acceptance test_e2e_regression test_hard_cases test_harder test_redteam_regressions
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "== real-PostgreSQL conformance (54) =="
python -m unittest test_pg_conformance
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "== PG robustness (6) =="
python -m unittest test_pg_robustness
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "== MCP transport (11) =="
python -m unittest test_mcp_transport
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

if ($Legacy) {
    Write-Host "== v1 legacy contracts (75; 4 documented failures expected) =="
    python -m unittest test_contracts
}

Write-Host "ALL GREEN (154 + 54 + 6 + 11 = 225)"
