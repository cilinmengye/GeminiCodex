<#
.SYNOPSIS
  Zero-polling event-driven Conductor <-> Codex bridge for Windows.

.DESCRIPTION
  Commands:
    send-to-codex     Queue a brief into a local Codex Desktop thread via `codex queue`.
    wait-reply        Block with zero polling (Loopback TCP HTTP + FileSystemWatcher)
                      until Codex delivers a matching reply, print payload, and exit 0.
    reply             Push a structured JSON reply from Worker back to Conductor
                      (HTTP POST first, atomic inbox drop fallback).
    discover-threads  List recent local Codex threads from ~/.codex.
    status            Show bus directory state and local codex.exe path.
    selftest          Verify loopback HTTP, msg_id mismatch guard, and atomic inbox drop.
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("send-to-codex", "wait-reply", "reply", "discover-threads", "status", "selftest", "help")]
    [string]$Action = "help",

    [string]$ThreadId = "",
    [string]$MsgId = "",
    [string]$Message = "",
    [string]$MessageFile = "",
    [ValidateSet("done", "blocked", "partial", "error")]
    [string]$Status = "done",
    [string]$Summary = "",
    [string]$ReportFile = "",
    [string]$Port = "18923",
    [int]$TimeoutSec = 2400,
    [string]$BusDir = "",
    [string]$CodexExe = "",
    [string]$CodexHome = "",
    [int]$Limit = 15,
    [switch]$Clean,
    [switch]$NoResume,
    [switch]$AsJson,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
[Console]::OutputEncoding = $Utf8NoBom
$OutputEncoding = $Utf8NoBom

if ($Help -or $Action -eq "help") {
    @"
Usage: codex_bridge.ps1 <action> [options]

Actions:
  send-to-codex     -ThreadId <uuid> -MsgId <id> (-Message <text> | -MessageFile <path>) [-BusDir <dir>] [-NoResume]
  wait-reply        -MsgId <id> [-Port 18923|0] [-TimeoutSec 2400] [-BusDir <dir>] [-Clean]
  reply             -MsgId <id> [-Port 18923|auto|0] [-Status done|blocked|partial|error] [-Summary <text>] [-ReportFile <path>] [-BusDir <dir>]
  discover-threads  [-CodexHome ~/.codex] [-Limit 15] [-AsJson]
  status            [-BusDir <dir>]
  selftest          Run isolated loopback HTTP + mismatch guard + atomic inbox self-test
"@ | Write-Output
    exit 0
}

if (-not $BusDir) {
    $BusDir = Join-Path (Get-Location).Path ".codex_bus"
}
if (-not $CodexHome) {
    $CodexHome = Join-Path $env:USERPROFILE ".codex"
}

function Assert-SafeMsgId {
    param([string]$Id)
    if (-not $Id -or $Id -match '[/\\]|\.\.') {
        throw "Invalid or missing -MsgId: '$Id'"
    }
}

function Ensure-BusDirs {
    param([string]$Root)
    foreach ($sub in @("", "tasks", "outbox", "inbox", "listeners")) {
        $p = if ($sub) { Join-Path $Root $sub } else { $Root }
        if (-not (Test-Path $p)) {
            New-Item -ItemType Directory -Path $p -Force | Out-Null
        }
    }
}

function Resolve-CodexExe {
    param([string]$Explicit)
    if ($Explicit) {
        if (Test-Path $Explicit) { return $Explicit }
        throw "Specified -CodexExe not found: $Explicit"
    }
    $proc = Get-Process -Name "codex" -ErrorAction SilentlyContinue | Where-Object { $_.Path } | Select-Object -First 1
    if ($proc -and (Test-Path $proc.Path)) {
        return $proc.Path
    }
    $pkg = Get-AppxPackage -Name "OpenAI.Codex" -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($pkg) {
        $candidate = Join-Path $pkg.InstallLocation "app\resources\codex.exe"
        if (Test-Path $candidate) {
            return $candidate
        }
    }
    $cmd = Get-Command codex -ErrorAction SilentlyContinue
    if ($cmd) {
        return $cmd.Source
    }
    throw "Unable to locate codex.exe. Pass -CodexExe or ensure Codex Desktop/CLI is installed."
}

function Quote-WinArg {
    param([string]$Arg)
    if ($null -eq $Arg -or $Arg.Length -eq 0) {
        return '""'
    }
    if ($Arg -notmatch '[\s"\r\n\t]') {
        return $Arg
    }
    $sb = New-Object System.Text.StringBuilder
    [void]$sb.Append('"')
    $backslashes = 0
    for ($i = 0; $i -lt $Arg.Length; $i++) {
        $ch = $Arg[$i]
        if ($ch -eq '\') {
            $backslashes++
        }
        elseif ($ch -eq '"') {
            [void]$sb.Append('\', $backslashes * 2 + 1)
            [void]$sb.Append('"')
            $backslashes = 0
        }
        else {
            if ($backslashes -gt 0) {
                [void]$sb.Append('\', $backslashes)
                $backslashes = 0
            }
            [void]$sb.Append($ch)
        }
    }
    if ($backslashes -gt 0) {
        [void]$sb.Append('\', $backslashes * 2)
    }
    [void]$sb.Append('"')
    return $sb.ToString()
}

function Ensure-WaiterType {
    if ("CodexEventWaiterV2" -as [type]) { return }
    $csharp = @"
using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;

public static class CodexEventWaiterV2
{
    private static bool MatchesMsgId(string body, string expected, out string got)
    {
        got = null;
        Match m = Regex.Match(body ?? "", "\"msg_id\"\\s*:\\s*\"([^\"]+)\"");
        if (m.Success)
        {
            got = m.Groups[1].Value;
            return string.Equals(got, expected, StringComparison.Ordinal);
        }
        return true;
    }

    public static string WaitForReply(int port, string inboxDir, string listenersDir, string msgId, int timeoutSec, bool clean, out int boundPort)
    {
        string targetFileName = "reply_" + msgId + ".done.json";
        string targetPath = Path.Combine(inboxDir, targetFileName);
        string savedPath = Path.Combine(inboxDir, "reply_" + msgId + ".json");
        string portFile = Path.Combine(listenersDir, "port_" + msgId + ".txt");
        UTF8Encoding utf8 = new UTF8Encoding(false);

        if (clean)
        {
            try { if (File.Exists(targetPath)) File.Delete(targetPath); } catch { }
            try { if (File.Exists(savedPath)) File.Delete(savedPath); } catch { }
        }

        if (File.Exists(targetPath))
        {
            boundPort = port;
            string existing = File.ReadAllText(targetPath, utf8);
            try { File.WriteAllText(savedPath, existing, utf8); } catch { }
            return existing;
        }

        ManualResetEventSlim done = new ManualResetEventSlim(false);
        string receivedPayload = null;
        object syncLock = new object();

        Action<string> complete = (string payload) =>
        {
            lock (syncLock)
            {
                if (receivedPayload == null)
                {
                    receivedPayload = payload;
                    try { File.WriteAllText(savedPath, payload, utf8); } catch { }
                    done.Set();
                }
            }
        };

        FileSystemWatcher watcher = new FileSystemWatcher(inboxDir);
        watcher.Filter = targetFileName;
        watcher.NotifyFilter = NotifyFilters.FileName | NotifyFilters.LastWrite | NotifyFilters.CreationTime;
        FileSystemEventHandler onFileEvent = (object s, FileSystemEventArgs e) =>
        {
            try
            {
                if (File.Exists(targetPath))
                {
                    for (int attempt = 0; attempt < 5; attempt++)
                    {
                        try
                        {
                            string text = File.ReadAllText(targetPath, utf8);
                            complete(text);
                            return;
                        }
                        catch (IOException)
                        {
                            Thread.Sleep(50);
                        }
                    }
                }
            }
            catch { }
        };
        RenamedEventHandler onRenamed = (object s, RenamedEventArgs e) =>
        {
            onFileEvent(s, new FileSystemEventArgs(WatcherChangeTypes.Created, inboxDir, e.Name));
        };
        watcher.Created += onFileEvent;
        watcher.Changed += onFileEvent;
        watcher.Renamed += onRenamed;
        watcher.EnableRaisingEvents = true;

        TcpListener listener = new TcpListener(IPAddress.Loopback, port);
        listener.Start();
        boundPort = ((IPEndPoint)listener.LocalEndpoint).Port;
        File.WriteAllText(portFile, boundPort.ToString(), utf8);

        Console.WriteLine("READY port=" + boundPort + " msg_id=" + msgId + " inbox=" + inboxDir);
        Console.Out.Flush();

        if (File.Exists(targetPath))
        {
            complete(File.ReadAllText(targetPath, utf8));
        }

        Task acceptTask = Task.Run(() =>
        {
            while (!done.IsSet)
            {
                TcpClient client = null;
                try { client = listener.AcceptTcpClient(); }
                catch (SocketException) { break; }
                catch (ObjectDisposedException) { break; }

                try
                {
                    using (client)
                    using (NetworkStream ns = client.GetStream())
                    {
                        ns.ReadTimeout = 15000;
                        MemoryStream headerBuf = new MemoryStream();
                        byte[] single = new byte[1];
                        int matched = 0;
                        byte[] sep = new byte[] { 13, 10, 13, 10 };
                        while (headerBuf.Length < 65536)
                        {
                            int n = ns.Read(single, 0, 1);
                            if (n <= 0) break;
                            headerBuf.WriteByte(single[0]);
                            if (single[0] == sep[matched])
                            {
                                matched++;
                                if (matched == 4) break;
                            }
                            else
                            {
                                matched = (single[0] == sep[0]) ? 1 : 0;
                            }
                        }

                        string headers = Encoding.ASCII.GetString(headerBuf.ToArray());
                        int contentLength = 0;
                        string reqLine = "";
                        string[] lines = headers.Split(new string[] { "\r\n" }, StringSplitOptions.RemoveEmptyEntries);
                        if (lines.Length > 0) reqLine = lines[0];
                        foreach (string line in lines)
                        {
                            if (line.StartsWith("Content-Length:", StringComparison.OrdinalIgnoreCase))
                            {
                                int.TryParse(line.Substring("Content-Length:".Length).Trim(), out contentLength);
                            }
                        }

                        byte[] bodyBytes = new byte[contentLength];
                        int readTotal = 0;
                        while (readTotal < contentLength)
                        {
                            int r = ns.Read(bodyBytes, readTotal, contentLength - readTotal);
                            if (r <= 0) break;
                            readTotal += r;
                        }
                        string body = Encoding.UTF8.GetString(bodyBytes, 0, readTotal);

                        if (reqLine.StartsWith("GET /health", StringComparison.OrdinalIgnoreCase))
                        {
                            byte[] okHealth = Encoding.ASCII.GetBytes("HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK");
                            ns.Write(okHealth, 0, okHealth.Length);
                            continue;
                        }

                        string gotId;
                        if (!MatchesMsgId(body, msgId, out gotId))
                        {
                            string conflictJson = "{\"ok\":false,\"error\":\"msg_id_mismatch\"}";
                            byte[] cb = Encoding.UTF8.GetBytes(conflictJson);
                            byte[] ch = Encoding.ASCII.GetBytes(
                                "HTTP/1.1 409 Conflict\r\nContent-Type: application/json\r\nContent-Length: " + cb.Length + "\r\nConnection: close\r\n\r\n"
                            );
                            ns.Write(ch, 0, ch.Length);
                            ns.Write(cb, 0, cb.Length);
                            ns.Flush();
                            Console.Error.WriteLine("WARN: ignored HTTP reply for msg_id=" + gotId + " (waiting for " + msgId + ")");
                            continue;
                        }

                        byte[] resp = Encoding.ASCII.GetBytes("HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\nConnection: close\r\n\r\n{\"ok\":true}");
                        ns.Write(resp, 0, resp.Length);
                        ns.Flush();

                        complete(body);
                    }
                }
                catch { }
            }
        });

        bool signaled = done.Wait(TimeSpan.FromSeconds(timeoutSec));
        try { watcher.EnableRaisingEvents = false; watcher.Dispose(); } catch { }
        try { listener.Stop(); } catch { }
        try { if (File.Exists(portFile)) File.Delete(portFile); } catch { }

        if (!signaled)
        {
            throw new TimeoutException("Timed out waiting for Codex reply for msg_id=" + msgId);
        }
        return receivedPayload;
    }
}
"@
    Add-Type -TypeDefinition $csharp -Language CSharp
}

function Send-ReplyInternal {
    param(
        [string]$Root,
        [string]$Id,
        [string]$PortArg,
        [string]$ReplyStatus,
        [string]$ReplySummary,
        [string]$ReplyReportFile
    )
    Assert-SafeMsgId -Id $Id
    Ensure-BusDirs -Root $Root
    $inbox = Join-Path $Root "inbox"
    $listeners = Join-Path $Root "listeners"

    $reportContent = ""
    if ($ReplyReportFile -and (Test-Path $ReplyReportFile)) {
        $reportContent = [System.IO.File]::ReadAllText($ReplyReportFile, $Utf8NoBom)
    }

    $obj = [ordered]@{
        msg_id      = $Id
        timestamp   = (Get-Date).ToString("o")
        status      = $ReplyStatus
        summary     = $ReplySummary
        report_file = $ReplyReportFile
        report_body = $reportContent
    }
    $json = $obj | ConvertTo-Json -Depth 6

    [int]$resolvedPort = 0
    if ($PortArg.ToLowerInvariant() -eq "auto") {
        $pf = Join-Path $listeners ("port_" + $Id + ".txt")
        if (Test-Path $pf) {
            [int]::TryParse(([System.IO.File]::ReadAllText($pf, $Utf8NoBom).Trim()), [ref]$resolvedPort) | Out-Null
        }
    }
    else {
        [int]::TryParse($PortArg, [ref]$resolvedPort) | Out-Null
    }

    $deliveredVia = ""
    if ($resolvedPort -gt 0) {
        try {
            $bytes = $Utf8NoBom.GetBytes($json)
            $req = [System.Net.HttpWebRequest]::Create("http://127.0.0.1:$resolvedPort/reply")
            $req.Method = "POST"
            $req.ContentType = "application/json; charset=utf-8"
            $req.ContentLength = $bytes.Length
            $req.Timeout = 5000
            $req.Proxy = $null
            $stream = $req.GetRequestStream()
            $stream.Write($bytes, 0, $bytes.Length)
            $stream.Close()
            $resp = $req.GetResponse()
            $code = [int]$resp.StatusCode
            $resp.Close()
            if ($code -eq 200) {
                $deliveredVia = "http://127.0.0.1:$resolvedPort/reply"
            }
        }
        catch {
            Write-Warning "HTTP callback to 127.0.0.1:$resolvedPort failed ($($_.Exception.Message)); falling back to atomic inbox drop."
        }
    }

    if (-not $deliveredVia) {
        $tmpPath = Join-Path $inbox ("reply_" + $Id + ".tmp." + [guid]::NewGuid().ToString("N"))
        $finalPath = Join-Path $inbox ("reply_" + $Id + ".done.json")
        [System.IO.File]::WriteAllText($tmpPath, $json, $Utf8NoBom)
        if (Test-Path $finalPath) {
            Remove-Item -Path $finalPath -Force
        }
        Move-Item -Path $tmpPath -Destination $finalPath -Force
        $deliveredVia = $finalPath
    }

    Write-Output "DELIVERED via=$deliveredVia msg_id=$Id status=$ReplyStatus"
}

if ($Action -eq "send-to-codex") {
    if (-not $ThreadId) { throw "Provide -ThreadId for send-to-codex." }
    Ensure-BusDirs -Root $BusDir
    $outbox = Join-Path $BusDir "outbox"
    if ($MessageFile) {
        if (-not (Test-Path $MessageFile)) { throw "MessageFile not found: $MessageFile" }
        $Message = [System.IO.File]::ReadAllText($MessageFile, $Utf8NoBom)
    }
    if (-not $Message) { throw "Provide -Message or -MessageFile for send-to-codex." }
    if (-not $MsgId) { $MsgId = (Get-Date -Format "yyyyMMdd_HHmmss") }
    Assert-SafeMsgId -Id $MsgId

    $outLog = Join-Path $outbox ("sent_" + $MsgId + ".md")
    [System.IO.File]::WriteAllText($outLog, $Message, $Utf8NoBom)

    $exe = Resolve-CodexExe -Explicit $CodexExe
    Write-Output "CODEX_EXE=$exe"
    Write-Output "OUTBOX_LOG=$outLog"

    $argsList = @("queue", "--thread", $ThreadId)
    if (-not $NoResume) { $argsList += "--resume" }
    $argsList += @("--message", $Message)

    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = $exe
    $psi.Arguments = ($argsList | ForEach-Object { Quote-WinArg $_ }) -join " "
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = $Utf8NoBom
    $psi.StandardErrorEncoding = $Utf8NoBom

    $p = New-Object System.Diagnostics.Process
    $p.StartInfo = $psi
    [void]$p.Start()
    $stdout = $p.StandardOutput.ReadToEnd()
    $stderr = $p.StandardError.ReadToEnd()
    $p.WaitForExit()
    if ($stdout) { Write-Output $stdout.TrimEnd() }
    if ($stderr) { Write-Output $stderr.TrimEnd() }
    Write-Output "QUEUE_EXIT_CODE=$($p.ExitCode)"
    exit $p.ExitCode
}

if ($Action -eq "wait-reply") {
    Assert-SafeMsgId -Id $MsgId
    Ensure-BusDirs -Root $BusDir
    Ensure-WaiterType
    [int]$listenPort = 0
    if (-not [int]::TryParse($Port, [ref]$listenPort)) {
        throw "Invalid -Port for wait-reply: $Port"
    }
    [int]$boundPort = 0
    $inbox = Join-Path $BusDir "inbox"
    $listeners = Join-Path $BusDir "listeners"
    $payload = [CodexEventWaiterV2]::WaitForReply($listenPort, $inbox, $listeners, $MsgId, $TimeoutSec, $Clean.IsPresent, [ref]$boundPort)
    Write-Output "=== CODEX_REPLY_BEGIN msg_id=$MsgId ==="
    Write-Output $payload
    Write-Output "=== CODEX_REPLY_END msg_id=$MsgId ==="
    exit 0
}

if ($Action -eq "reply") {
    Send-ReplyInternal -Root $BusDir -Id $MsgId -PortArg $Port -ReplyStatus $Status -ReplySummary $Summary -ReplyReportFile $ReportFile
    exit 0
}

if ($Action -eq "discover-threads") {
    $indexPath = Join-Path $CodexHome "session_index.jsonl"
    $records = @()
    if (Test-Path $indexPath) {
        foreach ($line in Get-Content -Path $indexPath -Encoding UTF8) {
            if (-not $line.Trim()) { continue }
            try {
                $obj = $line | ConvertFrom-Json
                if ($obj.id) {
                    $records += [PSCustomObject]@{
                        id          = [string]$obj.id
                        updated_at  = [string]$obj.updated_at
                        thread_name = [string]$obj.thread_name
                        source      = "session_index.jsonl"
                    }
                }
            } catch {}
        }
    }
    $unique = @()
    $seen = @{}
    foreach ($r in ($records | Sort-Object updated_at -Descending)) {
        if (-not $seen.ContainsKey($r.id)) {
            $seen[$r.id] = $true
            $unique += $r
            if ($unique.Count -ge $Limit) { break }
        }
    }
    if ($AsJson) {
        $unique | ConvertTo-Json -Depth 4
    }
    else {
        if ($unique.Count -eq 0) {
            Write-Output "No Codex threads found under $CodexHome"
        }
        foreach ($r in $unique) {
            $t = ($r.thread_name -replace "`r?`n", " ")
            if ($t.Length -gt 90) { $t = $t.Substring(0, 90) }
            Write-Output "$($r.id)  |  $($r.updated_at)  |  $t"
        }
    }
    exit 0
}

if ($Action -eq "status") {
    Ensure-BusDirs -Root $BusDir
    $exe = ""
    try { $exe = Resolve-CodexExe -Explicit $CodexExe } catch { $exe = "unavailable: $($_.Exception.Message)" }
    $listeners = @{}
    Get-ChildItem (Join-Path $BusDir "listeners") -Filter "port_*.txt" -ErrorAction SilentlyContinue | ForEach-Object {
        $k = $_.BaseName -replace '^port_', ''
        $listeners[$k] = ([System.IO.File]::ReadAllText($_.FullName, $Utf8NoBom)).Trim()
    }
    $info = [ordered]@{
        bus_dir          = $BusDir
        codex_exe        = $exe
        tasks            = @(Get-ChildItem (Join-Path $BusDir "tasks") -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
        outbox           = @(Get-ChildItem (Join-Path $BusDir "outbox") -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
        inbox            = @(Get-ChildItem (Join-Path $BusDir "inbox") -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Name)
        active_listeners = $listeners
    }
    $info | ConvertTo-Json -Depth 4
    exit 0
}

if ($Action -eq "selftest") {
    Ensure-WaiterType
    $tmp = Join-Path ([System.IO.Path]::GetTempPath()) ("codex_bridge_st_" + [guid]::NewGuid().ToString("N"))
    try {
        Ensure-BusDirs -Root $tmp
        $inbox = Join-Path $tmp "inbox"
        $listeners = Join-Path $tmp "listeners"

        # 1) HTTP callback + mismatch guard + auto port discovery
        $job1 = Start-Job -ScriptBlock {
            param($ScriptPath, $Bus)
            & $ScriptPath wait-reply -MsgId "st_http" -Port "0" -TimeoutSec 15 -BusDir $Bus -Clean
        } -ArgumentList $PSCommandPath, $tmp

        $pf1 = Join-Path $listeners "port_st_http.txt"
        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        while (-not (Test-Path $pf1) -and $sw.Elapsed.TotalSeconds -lt 10) { Start-Sleep -Milliseconds 50 }
        if (-not (Test-Path $pf1)) { throw "SELFTEST FAIL: listener did not publish ephemeral port" }
        $boundPort = ([System.IO.File]::ReadAllText($pf1, $Utf8NoBom)).Trim()

        # Mismatched msg_id must receive HTTP 409 and fall back to inbox
        Send-ReplyInternal -Root $tmp -Id "st_other" -PortArg $boundPort -ReplyStatus "done" -ReplySummary "other-round" -ReplyReportFile "" | Out-Null
        if (-not (Test-Path (Join-Path $inbox "reply_st_other.done.json"))) {
            throw "SELFTEST FAIL: mismatched msg_id did not fall back to inbox"
        }

        # Matching msg_id via auto port
        Send-ReplyInternal -Root $tmp -Id "st_http" -PortArg "auto" -ReplyStatus "done" -ReplySummary "http-ok" -ReplyReportFile "" | Out-Null
        $out1 = Receive-Job -Job $job1 -Wait -AutoRemoveJob
        if (($out1 -join "`n") -notmatch "CODEX_REPLY_BEGIN msg_id=st_http") {
            throw "SELFTEST FAIL: HTTP wait-reply did not return payload: $($out1 -join '`n')"
        }

        # 2) Atomic inbox drop via FileSystemWatcher
        $job2 = Start-Job -ScriptBlock {
            param($ScriptPath, $Bus)
            & $ScriptPath wait-reply -MsgId "st_fs" -Port "0" -TimeoutSec 15 -BusDir $Bus -Clean
        } -ArgumentList $PSCommandPath, $tmp

        $pf2 = Join-Path $listeners "port_st_fs.txt"
        $sw.Restart()
        while (-not (Test-Path $pf2) -and $sw.Elapsed.TotalSeconds -lt 10) { Start-Sleep -Milliseconds 50 }
        Send-ReplyInternal -Root $tmp -Id "st_fs" -PortArg "0" -ReplyStatus "done" -ReplySummary "fs-ok" -ReplyReportFile "" | Out-Null
        $out2 = Receive-Job -Job $job2 -Wait -AutoRemoveJob
        if (($out2 -join "`n") -notmatch "CODEX_REPLY_BEGIN msg_id=st_fs") {
            throw "SELFTEST FAIL: atomic inbox wait-reply did not return payload: $($out2 -join '`n')"
        }

        Write-Output "SELFTEST_OK http=pass mismatch_guard=pass atomic_inbox=pass"
        exit 0
    }
    finally {
        if (Test-Path $tmp) { Remove-Item -Path $tmp -Recurse -Force -ErrorAction SilentlyContinue }
    }
}
