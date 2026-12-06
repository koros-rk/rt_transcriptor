<#
rt-transcriptor installer for Windows 10 / 11 (x64). Windows PowerShell 5.1 or PowerShell 7.
No administrator rights needed: it only checks system prerequisites and says what is missing.

  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1                  envs (locked versions)
  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Prefetch        + pinned models (~4 GB)
  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Llm             + local LLM: llama.cpp + Qwen3.5 9B GGUF (~6 GB)
  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Service         + background service at logon (port 8765)
  powershell -ExecutionPolicy Bypass -File scripts\install-windows.ps1 -Skill -Mcp      + Claude Code skill link and MCP registration
  -Gpu auto|cuda|cpu   override the detected profile (cuda = NVIDIA; anything else runs the speech
                  models on CPU, the local LLM still uses the GPU through Vulkan)
Re-running is safe. Status: Windows is not validated on real hardware yet (plan P6); the
service runs with RT_EXPERIMENTAL_PLATFORM=1.
#>
[CmdletBinding()]
param(
    [switch]$Prefetch,
    [switch]$Llm,
    [switch]$Service,
    [switch]$Skill,
    [switch]$Mcp,
    [ValidateSet('auto', 'cuda', 'cpu')][string]$Gpu = 'auto'
)

Set-StrictMode -Version 2.0
# 'Stop' for cmdlets only. Native tools (uv, python, curl) are never piped/redirected through
# PowerShell streams (PowerShell 5.1 turns their stderr into terminating errors) and their exit
# codes are checked explicitly with Assert-Exit.
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'   # Invoke-WebRequest progress bars make downloads very slow on 5.1

$Root = Split-Path -Parent $PSScriptRoot
# the -Gpu parameter keeps its ValidateSet attribute: work on a plain copy
$GpuProfile = $Gpu
if ($Llm) { $Prefetch = $true }

function Say([string]$m)  { Write-Host "==> $m" -ForegroundColor Cyan }
function Warn([string]$m) { Write-Host "!! $m" -ForegroundColor Yellow }
function Fail([string]$m) { Write-Host "xx $m" -ForegroundColor Red; exit 1 }
function Assert-Exit([string]$what) { if ($LASTEXITCODE -ne 0) { Fail "$what failed (exit code $LASTEXITCODE)" } }
function Has([string]$cmd) { return [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }

# llama.cpp build for the "model" mode, pinned by tag and asset sha256 (GitHub release API, 2026-12-06)
$LlamaTag = 'b13024'
$LlamaAssets = @{
    # unary comma: a list holding ONE [name, sha256] pair (@(@(...)) would flatten to two strings)
    'vulkan' = ,@('llama-b13024-bin-win-vulkan-x64.zip', '7eca536aa65ffae82f83f9a5880ba1d72366c239e43fb3a99be3938e3adf591f')
    'cuda'   = @(@('llama-b13024-bin-win-cuda-13.5-x64.zip', '1d39d900695579c3aab940e33292c8c78647f2ac8e5bb15389ce15f447d62fa9'),
                 @('cudart-llama-bin-win-cuda-13.5-x64.zip', 'c2bf4cc202bfbaaa7a0b75f5082457c3811326947bb216059b72839d844e9cba'))
}

if ($env:RT_CACHE_DIR) { $Cache = $env:RT_CACHE_DIR } else { $Cache = Join-Path $env:USERPROFILE '.cache\rt-transcriptor' }
$Conf = Join-Path $env:APPDATA 'rt-transcriptor'
$EnvFile = Join-Path $Conf 'env'
$PipeVenv = Join-Path $Root 'pipeline\.venv\Scripts'
$ServerVenv = Join-Path $Root 'server\.venv\Scripts'
$Py = Join-Path $PipeVenv 'python.exe'
$TaskName = 'rt-transcriptor'

# ---------------------------------------------------------------- checks (no changes yet)
if (-not [Environment]::Is64BitOperatingSystem) { Fail 'a 64-bit Windows 10 / 11 is required' }
$build = [Environment]::OSVersion.Version.Build
if ($build -lt 17763) { Fail "Windows 10 version 1809 or newer is required (this is build $build)" }
foreach ($c in @('uv', 'ffmpeg', 'curl.exe')) {
    if (-not (Has $c)) {
        Fail "$c is required. Install: uv -> winget install astral-sh.uv ; ffmpeg -> winget install Gyan.FFmpeg ; then open a new terminal"
    }
}
$encoders = (& ffmpeg -hide_banner -encoders) | Out-String
if ($encoders -notmatch 'libmp3lame') { Warn 'ffmpeg has no libmp3lame: the audio.mp3 copy will be skipped (use --no-mp3)' }

$long = Get-ItemProperty -Path 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem' -Name LongPathsEnabled -ErrorAction SilentlyContinue
if (-not $long -or $long.LongPathsEnabled -ne 1) {
    Warn 'Windows long paths are off: keep the repo in a short path (e.g. C:\rt_transcriptor). An administrator can enable them:'
    Warn '   Set-ItemProperty HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem LongPathsEnabled 1'
}

if ($GpuProfile -eq 'auto') {
    $GpuProfile = ''
    $names = @(Get-CimInstance Win32_VideoController | ForEach-Object { $_.Name })
    $nvidia = ($names -match 'NVIDIA').Count -gt 0
    if ($nvidia -and (Has 'nvidia-smi')) {
        & nvidia-smi -L | Out-Null
        if ($LASTEXITCODE -eq 0) { $GpuProfile = 'cuda' }
    }
    if (-not $GpuProfile) { $GpuProfile = 'cpu' }
    Say ("GPUs: " + ($names -join ', '))
}
if ($GpuProfile -eq 'cuda') {
    Say 'profile: cuda (NVIDIA; the CUDA runtime comes with the Python env, only the NVIDIA driver is needed)'
    $LlamaKind = 'cuda'
} else {
    Say 'profile: cpu for the speech models (no NVIDIA GPU; there is no PyTorch ROCm 2.15 for Windows), the local LLM uses the GPU via Vulkan'
    $LlamaKind = 'vulkan'
}

$drive = Get-PSDrive -Name ((Get-Item $env:USERPROFILE).PSDrive.Name)
$freeGb = [math]::Floor($drive.Free / 1GB)
if (-not (Test-Path (Join-Path $Root 'pipeline\.venv')) -and $freeGb -lt 30) {
    Warn "only $freeGb GB free on drive $($drive.Name): the environment needs ~10 GB, models ~12 GB"
}

# ---------------------------------------------------------------- environments
$extra = @()
if ($GpuProfile -eq 'cuda') { $extra = @('--extra', 'cuda') }
Say ("pipeline: uv sync --locked " + ($extra -join ' '))
Push-Location (Join-Path $Root 'pipeline')
try { & uv sync --locked --no-dev @extra --managed-python -p 3.13; Assert-Exit 'uv sync (pipeline)' } finally { Pop-Location }
Say 'server: uv sync --locked'
Push-Location (Join-Path $Root 'server')
try { & uv sync --locked --managed-python -p 3.13; Assert-Exit 'uv sync (server)' } finally { Pop-Location }

# Python helpers run from a temporary .py file (no here-string piping: PowerShell 5.1 re-encodes stdin)
function Invoke-Py([string]$code, [string]$what) {
    $f = Join-Path $env:TEMP ("rt-install-" + [guid]::NewGuid().ToString('N') + '.py')
    [IO.File]::WriteAllText($f, $code)
    try { & $Py $f; Assert-Exit $what } finally { Remove-Item $f -Force -ErrorAction SilentlyContinue }
}

if ($GpuProfile -eq 'cuda') {
    Invoke-Py @'
import sys, torch
ok = torch.cuda.is_available()
print("   torch", torch.__version__, "| GPU:", torch.cuda.get_device_name(0) if ok else "NOT AVAILABLE")
sys.exit(0 if ok else 1)
'@ 'torch GPU check (NVIDIA driver up to date? or use -Gpu cpu)'
}

$tokenOk = (& $Py -c "from rt_pipeline.util import get_token; print('yes' if get_token() else 'no')") -eq 'yes'
if (-not $tokenOk) {
    Warn 'No Hugging Face token found. Accept the terms of pyannote/speaker-diarization-community-1 on'
    Warn "huggingface.co, then run: uvx hf auth login   (or put HF_TRANSCRIPTION_TOKEN=... into $EnvFile)"
}

# ---------------------------------------------------------------- models
if ($Prefetch) {
    if (-not $tokenOk) { Fail '-Prefetch needs the Hugging Face token (gated pyannote model), see above' }
    Say 'prefetching pinned models'
    $env:HF_HUB_DISABLE_PROGRESS_BARS = '1'
    $env:HF_HUB_DISABLE_SYMLINKS_WARNING = '1'
    if ($Llm) { $env:RT_INSTALL_LLM = '1' } else { $env:RT_INSTALL_LLM = '0' }
    Invoke-Py @'
import os
from huggingface_hub import snapshot_download
import whisper
from rt_pipeline.config import MODEL_REVISIONS, WHISPER_CHECKPOINTS, WHISPER_DIR
from rt_pipeline.util import get_token
for repo in ("pyannote/speaker-diarization-community-1", "ihnatov-yuri/parakeet-tdt-0.6b-v3-uk"):
    print("  ", repo, snapshot_download(repo, revision=MODEL_REVISIONS[repo], token=get_token()))
url = whisper._MODELS["turbo"]
assert url.split("/")[-2] == WHISPER_CHECKPOINTS["turbo"], "openai-whisper checkpoint URL is not the pinned one"
print("   openai-whisper turbo", whisper._download(url, str(WHISPER_DIR), in_memory=False))  # sha256-checked
if os.environ.get("RT_INSTALL_LLM") == "1":
    from rt_pipeline.llm.llamacpp import gguf_path
    print("   GGUF", gguf_path("unsloth/Qwen3.5-9B-GGUF"))
'@ 'model prefetch'
}

if ($Llm) {
    $dest = Join-Path $Cache "llama.cpp\$LlamaTag"
    $exe = Join-Path $dest 'llama-server.exe'
    if (Test-Path $exe) {
        Say "llama.cpp $LlamaTag already installed"
    } else {
        Say "llama.cpp $LlamaTag ($LlamaKind)"
        $tmp = Join-Path $env:TEMP ('rt-llama-' + [guid]::NewGuid().ToString('N'))
        $new = "$dest.new"
        New-Item -ItemType Directory -Path $tmp | Out-Null
        try {
            if (Test-Path $new) { Remove-Item $new -Recurse -Force }
            New-Item -ItemType Directory -Path $new | Out-Null
            foreach ($a in $LlamaAssets[$LlamaKind]) {
                $zip = Join-Path $tmp $a[0]
                & curl.exe -sSfL -o $zip "https://github.com/ggml-org/llama.cpp/releases/download/$LlamaTag/$($a[0])"
                Assert-Exit "download $($a[0])"
                $sha = (Get-FileHash -Algorithm SHA256 -Path $zip).Hash.ToLowerInvariant()
                if ($sha -ne $a[1]) { Fail "llama.cpp download $($a[0]): sha256 mismatch" }
                $x = Join-Path $tmp ([IO.Path]::GetFileNameWithoutExtension($a[0]))
                Expand-Archive -Path $zip -DestinationPath $x -Force
                # the files may sit at the zip root or in one folder: copy the folder holding the DLLs/EXEs
                $files = @(Get-ChildItem -Path $x -Recurse -File | Where-Object { $_.Extension -in @('.exe', '.dll') })
                if ($files.Count -eq 0) { Fail "llama.cpp archive $($a[0]) has no programs" }
                $srcDir = $files[0].DirectoryName
                Copy-Item -Path (Join-Path $srcDir '*') -Destination $new -Recurse -Force
            }
            if (-not (Test-Path (Join-Path $new 'llama-server.exe'))) { Fail 'llama-server.exe not found in the llama.cpp archive' }
            if (Test-Path $dest) { Remove-Item $dest -Recurse -Force }
            Move-Item -Path $new -Destination $dest
        } finally {
            Remove-Item $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
    & $exe --list-devices
    if ($LASTEXITCODE -ne 0) { Warn 'llama-server --list-devices failed: GPU driver (Vulkan / CUDA) missing? The LLM would run on CPU or fail' }
}

# ---------------------------------------------------------------- service settings (env file)
# KEY=VALUE lines read by the background service and the pipeline (token lookup). The
# installer owns the keys below and keeps every other line.
function Set-EnvKeys([hashtable]$values) {
    if (-not (Test-Path $Conf)) { New-Item -ItemType Directory -Path $Conf | Out-Null }
    $lines = @()
    if (Test-Path $EnvFile) { $lines = @(Get-Content -Path $EnvFile -Encoding UTF8) }
    else { $lines = @('# rt-transcriptor service settings (KEY=VALUE), e.g.', '# RT_API_KEY=...', '# RT_ALLOWED_DIRS=C:\Users\me\Recordings') }
    $keep = @($lines | Where-Object { $line = $_; -not ($values.Keys | Where-Object { $line -match ('^\s*' + [regex]::Escape($_) + '\s*=') }) })
    foreach ($k in $values.Keys) { $keep += "$k=$($values[$k])" }
    # UTF-8 without BOM (the readers accept a BOM too)
    [IO.File]::WriteAllLines($EnvFile, [string[]]$keep, (New-Object Text.UTF8Encoding($false)))
}

if ($Service) {
    $managed = @{ 'RT_EXPERIMENTAL_PLATFORM' = '1'; 'HF_HUB_DISABLE_SYMLINKS_WARNING' = '1' }
    if ($env:RT_API_KEY) { $managed['RT_API_KEY'] = $env:RT_API_KEY }
    $env:HF_HUB_OFFLINE = '1'
    & $Py -c "from huggingface_hub import snapshot_download; from rt_pipeline.config import MODEL_REVISIONS as R; [snapshot_download(r, revision=R[r]) for r in ('pyannote/speaker-diarization-community-1', 'ihnatov-yuri/parakeet-tdt-0.6b-v3-uk')]" | Out-Null
    $offline = ($LASTEXITCODE -eq 0)
    Remove-Item Env:\HF_HUB_OFFLINE
    if ($offline) {
        $managed['HF_HUB_OFFLINE'] = '1'
        Say 'pinned models are cached: the service runs with HF_HUB_OFFLINE=1'
    } else {
        Warn 'pinned models not fully cached (run with -Prefetch): the service may download them on first use'
        $managed['HF_HUB_OFFLINE'] = '0'
    }
    Set-EnvKeys $managed

    # Background service = a scheduled task at logon of this user (no admin rights, no console
    # window): pythonw.exe -m rt_server.background reads the env file and logs to
    # %LOCALAPPDATA%\rt-transcriptor\server.log.
    $pyw = Join-Path $ServerVenv 'pythonw.exe'
    if (-not (Test-Path $pyw)) { Fail "missing $pyw (server environment)" }
    $user = "$env:USERDOMAIN\$env:USERNAME"
    # stop a server started earlier (Startup shortcut, by hand, or the task): it holds port 8765
    Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
        Where-Object { $_.CommandLine -and $_.CommandLine -match 'rt_server\.background' } |
        ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null }
    $existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if ($existing) {
        # note: this stops a running job (it is marked failed; re-run it with POST /jobs/{id}/rerun)
        Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    }
    $registered = $false
    try {
        $action = New-ScheduledTaskAction -Execute $pyw -Argument '-m rt_server.background' -WorkingDirectory $env:USERPROFILE
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
        $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
            -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
        $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Principal $principal `
            -Description 'rt-transcriptor: local transcription service (HTTP + MCP on 127.0.0.1:8765)' -Force | Out-Null
        $registered = $true
    } catch {
        Warn "could not register the scheduled task ($($_.Exception.Message)); using a Startup-folder shortcut instead"
    }
    if ($registered) {
        Start-ScheduledTask -TaskName $TaskName
        Say "service: scheduled task '$TaskName' (starts at logon)"
    } else {
        $lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'rt-transcriptor.lnk'
        $sh = New-Object -ComObject WScript.Shell
        $s = $sh.CreateShortcut($lnk)
        $s.TargetPath = $pyw
        $s.Arguments = '-m rt_server.background'
        $s.WorkingDirectory = $env:USERPROFILE
        $s.WindowStyle = 7
        $s.Save()
        Start-Process -FilePath $pyw -ArgumentList '-m', 'rt_server.background' -WorkingDirectory $env:USERPROFILE -WindowStyle Hidden
        Say "service: Startup shortcut $lnk (starts at logon; no automatic restart after a crash)"
    }
    $up = $false
    for ($i = 0; $i -lt 40; $i++) {
        & curl.exe -sf -o NUL http://127.0.0.1:8765/health
        if ($LASTEXITCODE -eq 0) { $up = $true; break }
        Start-Sleep -Seconds 1
    }
    $log = Join-Path $env:LOCALAPPDATA 'rt-transcriptor\server.log'
    if ($up) { Say "service running: http://127.0.0.1:8765 (log: $log)" }
    else { Warn "the service did not answer on :8765 yet; see $log" }
}

if ($Skill) {
    $skills = Join-Path $env:USERPROFILE '.claude\skills'
    $link = Join-Path $skills 'rt-transcriptor'
    $target = Join-Path $Root 'skill\rt-transcriptor'
    if (-not (Test-Path $skills)) { New-Item -ItemType Directory -Path $skills | Out-Null }
    if (Test-Path $link) {
        $item = Get-Item $link -Force
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            [IO.Directory]::Delete($link)   # removes the junction only, never the skill files
        } else {
            Fail "$link exists and is a real folder, not a link: move it away and re-run"
        }
    }
    New-Item -ItemType Junction -Path $link -Target $target | Out-Null   # junction: no admin / developer mode needed
    Say "skill linked: $link -> $target"
}

if ($Mcp) {
    if (Has 'claude') {
        $mcpExe = Join-Path $ServerVenv 'rt-mcp.exe'
        & claude mcp remove --scope user rt-transcriptor | Out-Null
        $args2 = @('mcp', 'add', '--scope', 'user', 'rt-transcriptor')
        if ($env:RT_API_KEY) { $args2 += @('-e', "RT_API_KEY=$($env:RT_API_KEY)") }
        $args2 += @('--', $mcpExe)
        & claude @args2
        Assert-Exit 'claude mcp add'
        Say 'MCP server registered in Claude Code (stdio, talks to http://127.0.0.1:8765)'
    } else {
        Warn "claude CLI not found; add manually: claude mcp add --scope user rt-transcriptor -- `"$(Join-Path $ServerVenv 'rt-mcp.exe')`""
    }
}
Say "done. Manual start (reads $EnvFile, logs to %LOCALAPPDATA%\rt-transcriptor\server.log): $(Join-Path $ServerVenv 'python.exe') -m rt_server.background"
