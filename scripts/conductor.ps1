<#
.SYNOPSIS
  Windows PowerShell Conductor CLI for the Gemini + Codex collaboration workflow.

.DESCRIPTION
  Zero-Python local wrapper that manages both `remote-ssh` (Linux worker via SSH/SCP)
  and `local-windows` (local Codex Desktop via codex_bridge.ps1) modes with safe SSH
  flags, CRLF->LF conversion, and zero-polling listener arming.

.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 discover -Mode remote-ssh -HostAlias dev_gpu
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 deploy   -Mode remote-ssh -HostAlias dev_gpu -BusDir ~/work/demo/.codex_bus
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 stage    -Mode remote-ssh -HostAlias dev_gpu -BusDir ~/work/demo/.codex_bus -MsgId step0 -LocalBrief .\step0_brief.md
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 arm      -Mode remote-ssh -HostAlias dev_gpu -BusDir ~/work/demo/.codex_bus -MsgId step0 -Port 18923 -TimeoutSec 2400
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\conductor.ps1 send     -Mode remote-ssh -HostAlias dev_gpu -BusDir ~/work/demo/.codex_bus -ThreadId <uuid> -MsgId step0
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("check", "discover", "deploy", "stage", "arm", "send", "status", "selftest", "help")]
    [string]$Action = "help",

    [ValidateSet("remote-ssh", "local-windows")]
    [string]$Mode = "remote-ssh",

    [string]$HostAlias = "",
    [string]$BusDir = "",
    [string]$ThreadId = "",
    [string]$MsgId = "",
    [string]$LocalBrief = "",
    [string]$Port = "18923",
    [int]$TimeoutSec = 2400,
    [int]$Limit = 15,
    [string]$CodexBin = "",
    [switch]$Clean,
    [switch]$NoResume,
    [switch]$AsJson,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $Utf8NoBom
$OutputEncoding = $Utf8NoBom

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RemoteBridgeLocal = Join-Path $ScriptDir "remote_bridge.py"
$WinBridgeLocal = Join-Path $ScriptDir "codex_bridge.ps1"

if ($Help -or $Action -eq "help") {
    @"
Usage: conductor.ps1 <action> -Mode remote-ssh|local-windows [options]

Actions:
  check      Verify python3/codex availability and optional -ThreadId on target host
  discover   List recent Codex threads on target host ([-Limit 15] [-AsJson])
  deploy     Create bus dirs, upload remote_bridge.py (LF), and run selftest
  stage      Upload/copy -LocalBrief to <BusDir>/tasks/<MsgId>_brief.md (LF on remote)
  arm        Block with zero polling waiting for <MsgId> reply (run as background task)
  send       Queue staged <BusDir>/tasks/<MsgId>_brief.md (or -LocalBrief) into -ThreadId
  status     Show bus directory contents, active listeners, and codex version
  selftest   Run bridge selftest on target host

Common Options:
  -Mode remote-ssh|local-windows   (default: remote-ssh)
  -HostAlias <ssh_host>            Required in remote-ssh mode
  -BusDir <path>                   Default: ~/.codex_bus (remote) or .\.codex_bus (local)
  -ThreadId <uuid>                 Target Codex thread ID
  -MsgId <id>                      Round identifier (e.g., step0, step1, impl_v1)
  -LocalBrief <path>               Local Markdown brief file for stage/send
  -Port <int|auto|0>               Loopback callback port (default: 18923)
  -TimeoutSec <int>                Wait timeout in seconds (default: 2400)
  -Clean                           Clear stale reply files for -MsgId before arming
"@ | Write-Output
    exit 0
}

if (-not $BusDir) {
    $BusDir = if ($Mode -eq "remote-ssh") { "~/.codex_bus" } else { Join-Path (Get-Location).Path ".codex_bus" }
}

function Assert-RemoteHost {
    if (-not $HostAlias) {
        throw "Provide -HostAlias in remote-ssh mode."
    }
}

function Assert-SafeMsgId {
    param([string]$Id)
    if (-not $Id -or $Id -match '[/\\]|\.\.') {
        throw "Invalid or missing -MsgId: '$Id'"
    }
}

function Expand-RemoteTilde {
    param([string]$RemotePath)
    if ($RemotePath -eq "~") { return '$HOME' }
    if ($RemotePath.StartsWith("~/")) { return '$HOME/' + $RemotePath.Substring(2) }
    return $RemotePath
}

function Escape-BashSingle {
    param([string]$Text)
    return "'" + ($Text -replace "'", "'`"`'`"`'") + "'"
}

function Invoke-RemoteBash {
    param(
        [string]$ScriptText,
        [switch]$KeepAlive
    )
    Assert-RemoteHost
    $sshArgs = @("-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10")
    if ($KeepAlive) {
        $sshArgs += @("-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=6")
    }
    $sshArgs += @($HostAlias, "tr -d '\r\n' | base64 -d | bash -s")
    $normalized = ($ScriptText -replace "`r`n", "`n" -replace "`r", "") + "`n"
    $b64 = [Convert]::ToBase64String($Utf8NoBom.GetBytes($normalized))
    $b64 | & ssh @sshArgs
    exit $LASTEXITCODE
}

function Invoke-RemoteBashQuiet {
    param([string]$ScriptText)
    Assert-RemoteHost
    $sshArgs = @("-o", "BatchMode=yes", "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=10", $HostAlias, "tr -d '\r\n' | base64 -d | bash -s")
    $normalized = ($ScriptText -replace "`r`n", "`n" -replace "`r", "") + "`n"
    $b64 = [Convert]::ToBase64String($Utf8NoBom.GetBytes($normalized))
    $b64 | & ssh @sshArgs
    if ($LASTEXITCODE -ne 0) {
        throw "Remote bash command failed with exit code $LASTEXITCODE"
    }
}

function Copy-FileToRemoteLF {
    param(
        [string]$LocalPath,
        [string]$RemotePath
    )
    Assert-RemoteHost
    if (-not (Test-Path $LocalPath)) {
        throw "Local file not found: $LocalPath"
    }
    $scpTarget = "${HostAlias}:${RemotePath}"
    & scp -o BatchMode=yes -o ClearAllForwardings=yes -o ConnectTimeout=10 -- $LocalPath $scpTarget
    if ($LASTEXITCODE -ne 0) {
        throw "scp failed with exit code $LASTEXITCODE"
    }
    $rPath = Expand-RemoteTilde $RemotePath
    Invoke-RemoteBashQuiet "sed -i 's/\r$//' `"$rPath`""
}

if ($Mode -eq "local-windows") {
    switch ($Action) {
        "check" {
            & $WinBridgeLocal status -BusDir $BusDir -CodexExe $CodexBin
            if ($ThreadId) {
                $hits = Get-ChildItem (Join-Path $env:USERPROFILE ".codex\sessions") -Recurse -Filter "*$ThreadId*" -ErrorAction SilentlyContinue
                Write-Output ("THREAD_FOUND=" + ($hits.Count -gt 0))
            }
            exit $LASTEXITCODE
        }
        "discover" {
            $p = @{ Limit = $Limit }
            if ($AsJson) { $p["AsJson"] = $true }
            & $WinBridgeLocal discover-threads @p
            exit $LASTEXITCODE
        }
        "deploy" {
            & $WinBridgeLocal status -BusDir $BusDir -CodexExe $CodexBin | Out-Null
            & $WinBridgeLocal selftest
            exit $LASTEXITCODE
        }
        "stage" {
            Assert-SafeMsgId -Id $MsgId
            if (-not $LocalBrief -or -not (Test-Path $LocalBrief)) {
                throw "Provide valid -LocalBrief for stage."
            }
            $tasksDir = Join-Path $BusDir "tasks"
            New-Item -ItemType Directory -Path $tasksDir -Force | Out-Null
            $dest = Join-Path $tasksDir ("${MsgId}_brief.md")
            Copy-Item -Path $LocalBrief -Destination $dest -Force
            Write-Output "STAGED=$dest"
            exit 0
        }
        "arm" {
            Assert-SafeMsgId -Id $MsgId
            $p = @{ MsgId = $MsgId; Port = $Port; TimeoutSec = $TimeoutSec; BusDir = $BusDir }
            if ($Clean) { $p["Clean"] = $true }
            & $WinBridgeLocal wait-reply @p
            exit $LASTEXITCODE
        }
        "send" {
            Assert-SafeMsgId -Id $MsgId
            if (-not $ThreadId) { throw "Provide -ThreadId for send." }
            $briefPath = Join-Path (Join-Path $BusDir "tasks") ("${MsgId}_brief.md")
            if ($LocalBrief) {
                New-Item -ItemType Directory -Path (Join-Path $BusDir "tasks") -Force | Out-Null
                Copy-Item -Path $LocalBrief -Destination $briefPath -Force
            }
            if (-not (Test-Path $briefPath)) {
                throw "Staged brief not found: $briefPath (pass -LocalBrief or run stage first)."
            }
            $p = @{ ThreadId = $ThreadId; MsgId = $MsgId; MessageFile = $briefPath; BusDir = $BusDir; CodexExe = $CodexBin }
            if ($NoResume) { $p["NoResume"] = $true }
            & $WinBridgeLocal send-to-codex @p
            exit $LASTEXITCODE
        }
        "status" {
            & $WinBridgeLocal status -BusDir $BusDir -CodexExe $CodexBin
            exit $LASTEXITCODE
        }
        "selftest" {
            & $WinBridgeLocal selftest
            exit $LASTEXITCODE
        }
    }
}

# --- remote-ssh mode ---
$rBus = Expand-RemoteTilde $BusDir
$rBridge = "$rBus/remote_bridge.py"

switch ($Action) {
    "check" {
        $threadCheck = if ($ThreadId) {
            "echo '=== THREAD ==='; find ~/.codex/sessions ~/.codex -maxdepth 5 -name '*$ThreadId*' 2>/dev/null | head -n 5 || true"
        } else { "" }
        $script = @"
set -e
echo "HOST=`$(hostname)"
echo "PYTHON3=`$(which python3 || true)"
python3 --version || true
bash -lc 'echo "CODEX_BIN=`$(which codex || true)"; codex --version 2>&1 || true'
echo "BRIDGE_EXISTS=`$(test -f "$rBridge" && echo yes || echo no)"
$threadCheck
"@
        Invoke-RemoteBash -ScriptText $script
    }
    "discover" {
        $jsonFlag = if ($AsJson) { "--json" } else { "" }
        $asJsonPy = if ($AsJson) { "True" } else { "False" }
        $script = @"
set -e
if [ -f "$rBridge" ]; then
  python3 "$rBridge" discover-threads --limit $Limit $jsonFlag
else
  python3 - <<'PY'
import json, pathlib
idx = pathlib.Path.home() / ".codex" / "session_index.jsonl"
recs = []
if idx.is_file():
    for line in idx.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
            if r.get("id"):
                recs.append({"id": r["id"], "updated_at": r.get("updated_at", ""), "thread_name": r.get("thread_name", "")})
        except Exception:
            pass
recs.sort(key=lambda x: x["updated_at"], reverse=True)
seen, out = set(), []
for r in recs:
    if r["id"] not in seen:
        seen.add(r["id"])
        out.append(r)
out = out[:$Limit]
if ${asJsonPy}:
    print(json.dumps(out, ensure_ascii=False, indent=2))
else:
    for r in out:
        t = r["thread_name"].replace("\n", " ")[:90]
        print(f"{r['id']}  |  {r['updated_at']}  |  {t}")
PY
fi
"@
        Invoke-RemoteBash -ScriptText $script
    }
    "deploy" {
        Invoke-RemoteBashQuiet "mkdir -p `"$rBus/tasks`" `"$rBus/inbox`" `"$rBus/outbox`" `"$rBus/listeners`""
        Copy-FileToRemoteLF -LocalPath $RemoteBridgeLocal -RemotePath "$BusDir/remote_bridge.py"
        Invoke-RemoteBash -ScriptText @"
set -e
chmod +x "$rBridge"
python3 "$rBridge" selftest
"@
    }
    "stage" {
        Assert-SafeMsgId -Id $MsgId
        if (-not $LocalBrief) { throw "Provide -LocalBrief for stage." }
        Invoke-RemoteBashQuiet "mkdir -p `"$rBus/tasks`""
        Copy-FileToRemoteLF -LocalPath $LocalBrief -RemotePath "$BusDir/tasks/${MsgId}_brief.md"
        Write-Output "STAGED=${HostAlias}:${BusDir}/tasks/${MsgId}_brief.md"
        exit 0
    }
    "arm" {
        Assert-SafeMsgId -Id $MsgId
        Assert-RemoteHost
        $cleanFlag = if ($Clean) { "--clean" } else { "" }
        $remoteCmd = "python3 `"$rBridge`" wait-reply --msg-id $(Escape-BashSingle $MsgId) --port $(Escape-BashSingle $Port) --timeout $TimeoutSec --bus-dir `"$rBus`" $cleanFlag"
        & ssh -o BatchMode=yes -o ClearAllForwardings=yes -o ConnectTimeout=10 -o ServerAliveInterval=30 -o ServerAliveCountMax=6 $HostAlias $remoteCmd
        exit $LASTEXITCODE
    }
    "send" {
        Assert-SafeMsgId -Id $MsgId
        if (-not $ThreadId) { throw "Provide -ThreadId for send." }
        if ($LocalBrief) {
            Invoke-RemoteBashQuiet "mkdir -p `"$rBus/tasks`""
            Copy-FileToRemoteLF -LocalPath $LocalBrief -RemotePath "$BusDir/tasks/${MsgId}_brief.md"
        }
        $resumeFlag = if ($NoResume) { "--no-resume" } else { "--resume" }
        $codexFlag = if ($CodexBin) { "--codex-bin $(Escape-BashSingle $CodexBin)" } else { "" }
        $script = @"
set -e
bash -lc 'python3 "$rBridge" send-to-codex --thread $(Escape-BashSingle $ThreadId) --msg-id $(Escape-BashSingle $MsgId) --message-file "$rBus/tasks/${MsgId}_brief.md" --bus-dir "$rBus" $resumeFlag $codexFlag'
"@
        Invoke-RemoteBash -ScriptText $script
    }
    "status" {
        $codexFlag = if ($CodexBin) { "--codex-bin $(Escape-BashSingle $CodexBin)" } else { "" }
        Invoke-RemoteBash -ScriptText "bash -lc 'python3 `"$rBridge`" status --bus-dir `"$rBus`" $codexFlag'"
    }
    "selftest" {
        Invoke-RemoteBash -ScriptText "python3 `"$rBridge`" selftest"
    }
}
