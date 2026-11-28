# One run of the inbox agent in shadow mode, on Claude Code (your Claude
# subscription - no API key, no per-email cost). Started by the WhatsApp agent
# (hourly, when new mail lands, and when you answer one of its questions); it
# can also be run by hand:
#     powershell -ExecutionPolicy Bypass -File scripts\inbox_agent_run.ps1
#
# Only one run at a time. A request that comes in while one is running leaves
# a note, and the run goes round once more when it finishes.
#
# The agent may only run scripts/inbox_cli.py, read the playbook, and write
# its plan to logs/. Everything else it might try is refused.

$root = Split-Path $PSScriptRoot -Parent
Set-Location $root
New-Item -ItemType Directory -Force "$root\logs" | Out-Null
$lock = "$root\logs\inbox_agent.lock"
$again = "$root\logs\inbox_agent.again"
$log = "$root\logs\inbox_agent.log"
$paused = "$root\logs\inbox_agent.paused"

# Out of subscription usage: no runs until the pause note is an hour old.
if ((Test-Path $paused) -and ((Get-Date) - (Get-Item $paused).LastWriteTime).TotalMinutes -lt 60) { exit 0 }

if ((Test-Path $lock) -and ((Get-Date) - (Get-Item $lock).LastWriteTime).TotalMinutes -lt 30) {
    New-Item -ItemType File -Force $again | Out-Null
    exit 0
}

# Bill the subscription: an API key in the environment would switch Claude
# Code to the API.
Remove-Item Env:ANTHROPIC_API_KEY -ErrorAction SilentlyContinue
$prompt = Get-Content "$root\scripts\inbox_agent_prompt.md" -Raw

try {
    do {
        New-Item -ItemType File -Force $lock | Out-Null
        Remove-Item $again -ErrorAction SilentlyContinue
        "===== $(Get-Date -Format 'yyyy-MM-dd HH:mm') =====" | Out-File $log -Append -Encoding utf8
        $out = claude -p $prompt --model sonnet --output-format json `
            --allowedTools "Bash(venv/Scripts/python.exe scripts/inbox_cli.py:*)" "Read(docs/**)" "Read(logs/**)" "Write(logs/**)" "Edit(logs/**)" 2>&1 | Out-String
        $out | Out-File $log -Append -Encoding utf8
        try {
            $r = $out | ConvertFrom-Json
            "result: $($r.subtype), turns $($r.num_turns), $([math]::Round($r.duration_ms/1000))s, would-be API cost `$$([math]::Round($r.total_cost_usd, 3))" |
                Out-File $log -Append -Encoding utf8
            if ("$($r.result)" -match "out of .*usage|usage limit|limit reached") {
                # Stop asking for runs for an hour; don't go round again.
                "paused: $($r.result)" | Out-File $log -Append -Encoding utf8
                New-Item -ItemType File -Force $paused | Out-Null
                Remove-Item $again -ErrorAction SilentlyContinue
                break
            }
        } catch { }
    } while (Test-Path $again)
} finally {
    Remove-Item $lock -ErrorAction SilentlyContinue
}
