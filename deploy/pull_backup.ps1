# Copies the newest nightly backup from the server to this computer (issues.md #130).
# The archive holds passwords, Telegram logins and client files: keep the folder private, never inside the project.
#   powershell -File pull_backup.ps1 -Server user@host
param(
    [Parameter(Mandatory = $true)][string]$Server,
    [string]$Folder = (Join-Path $HOME 'avtorskaya-backups'),
    [string]$Remote = '/var/backups/avtorskaya-bots',
    [int]$KeepDays = 30,
    [int]$KeepAtLeast = 3,
    [string]$Ssh = 'ssh',
    [string]$Scp = 'scp'
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force $Folder | Out-Null
$log = Join-Path $Folder 'log.txt'
$options = '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=20'
try {
    # one line: "<sha256>  <path>"
    $line = & $Ssh @options $Server "ls -t $Remote/bots-*.tar.gz | head -1 | xargs sha256sum"
    if ($LASTEXITCODE -ne 0 -or -not $line) { throw 'the server did not answer or has no backups' }
    $hash, $path = ([string]$line).Trim() -split '\s+', 2
    $name = ($path -split '/')[-1]
    if ($name -notmatch '^bots-\d{8}-\d{6}\.tar\.gz$') { throw 'unexpected file name' }
    $target = Join-Path $Folder $name
    if (-not (Test-Path $target)) {
        $temp = Join-Path $Folder 'download.part'
        # a relative local name: scp would take "C:" for a host
        Push-Location $Folder
        try { & $Scp -q @options "${Server}:$Remote/$name" 'download.part' } finally { Pop-Location }
        if ($LASTEXITCODE -ne 0) { throw 'the copy failed' }
        if ((Get-FileHash $temp -Algorithm SHA256).Hash -ne $hash) { throw 'the copy is damaged' }
        Move-Item $temp $target
    }
    Get-ChildItem $Folder -Filter 'bots-*.tar.gz' | Sort-Object Name -Descending | Select-Object -Skip $KeepAtLeast |
        Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-$KeepDays) } | Remove-Item
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm') ok $name" | Add-Content $log
}
catch {
    "$(Get-Date -Format 'yyyy-MM-dd HH:mm') FAILED $($_.Exception.Message)" | Add-Content $log
    exit 1
}
