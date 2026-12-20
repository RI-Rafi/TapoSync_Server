[CmdletBinding()]
param()
$ErrorActionPreference='Stop'
$location=Join-Path $env:LOCALAPPDATA 'Programs\TapoSync'
$exe=Join-Path $location 'TapoSync.exe'
$shortcut=Join-Path ([Environment]::GetFolderPath('Desktop')) 'TapoSync.lnk'
$scriptRoot=[IO.Path]::GetFullPath($PSScriptRoot)
foreach ($file in 'TapoSync.exe','bin\ffmpeg.exe','bin\rclone.exe','ui\dist\index.html','_internal\taposync\certs\tapo-cloud-roots.pem') {
    if (!(Test-Path -LiteralPath (Join-Path $scriptRoot $file) -PathType Leaf)) { throw "Incomplete release. Missing $file." }
}
$link=(New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
if ($link.TargetPath -and $link.TargetPath -ne $exe) {
    throw "The desktop shortcut points to another application. Check $shortcut before installing."
}
$apps=@(Get-Process -Name TapoSync -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe })
$task = Get-ScheduledTask -TaskName 'TapoSync Recorder' -TaskPath '\' -ErrorAction SilentlyContinue
$restartTask = $task -and $task.State -eq 'Running' -and @($task.Actions).Count -eq 1 -and $task.Actions[0].Execute -eq $exe
function Start-TapoSyncAfterInstall {
    if ($restartTask) {
        Start-ScheduledTask -InputObject $task
        for ($i=0; $i -lt 40; $i++) {
            Start-Sleep -Milliseconds 500
            if (Get-Process -Name TapoSync -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe }) { break }
        }
        Start-Sleep -Seconds 1
    }
    if (Test-Path -LiteralPath $shortcut) {
        Start-Process -FilePath $shortcut
    }
}
# Prepare the complete replacement before stopping the current application.
if ($scriptRoot -ne $location) {
    $parent=Split-Path -Parent $location
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    # Keep one rollback copy under the per-user program directory. Only
    # paths supplied by the release are replaced. Never move the data folder.
    $backup=Join-Path $parent 'TapoSync-Rollback'
    foreach ($target in @($location,$backup)) {
        if ([IO.Path]::GetFullPath($target) -ne $target) { throw 'Unexpected installation path.' }
        if (Test-Path -LiteralPath $target) {
            $dir=Get-Item -LiteralPath $target
            if (($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                (Get-ChildItem -LiteralPath $target -Recurse -Force -Attributes ReparsePoint | Select-Object -First 1)) {
                throw 'Unexpected link in installation folder.'
            }
        }
    }
    if ((Test-Path -LiteralPath $backup) -and !(Test-Path -LiteralPath (Join-Path $backup '.taposync-rollback'))) {
        throw 'The rollback folder is already used by another program.'
    }
    $payload=@('TapoSync.exe','_internal','ui','bin','Install.ps1','Recover.py','StartOnBoot.ps1','README.md','TOPO-LICENSE.txt','Inter-LICENSE.txt','Manrope-LICENSE.txt')
    $updating=Test-Path -LiteralPath $exe -PathType Leaf
    if ($updating) {
        New-Item -ItemType Directory -Path $backup -Force | Out-Null
        Set-Content -LiteralPath (Join-Path $backup '.taposync-rollback') -Value 'TapoSync'
        foreach ($name in $payload) {
            $source=Join-Path $location $name
            if (Test-Path -LiteralPath $source) { Copy-Item -LiteralPath $source -Destination $backup -Recurse -Force }
        }
    }
    foreach ($app in $apps) {
        if ($app.HasExited) { continue }
        $event=$null
        if ([Threading.EventWaitHandle]::TryOpenExisting("Global\TapoSyncUpdate-$($app.Id)",[ref]$event)) {
            try { [void]$event.Set() } finally { $event.Dispose() }
        } else {
            # The first upgrade from a legacy build has no graceful event.
            Write-Warning 'Upgrading a legacy recorder. The active segment may need recovery.'
            if ($restartTask) { Stop-ScheduledTask -InputObject $task }
            elseif (!$app.HasExited) { Stop-Process -InputObject $app -Force }
        }
        if (!$app.WaitForExit(60000)) { throw 'Recorder is still closing. Existing installation retained.' }
    }
    try {
        New-Item -ItemType Directory -Path $location -Force | Out-Null
        foreach ($name in $payload) {
            Copy-Item -LiteralPath (Join-Path $scriptRoot $name) -Destination $location -Recurse -Force
        }
    } catch {
        if ($updating) {
            foreach ($name in $payload) {
                $source=Join-Path $backup $name
                if (Test-Path -LiteralPath $source) { Copy-Item -LiteralPath $source -Destination $location -Recurse -Force }
            }
            if ($apps.Count) { Start-TapoSyncAfterInstall }
        }
        throw
    }
}
$link.TargetPath=$exe
$link.WorkingDirectory=$location
$link.Save()
Start-TapoSyncAfterInstall
Write-Output "Installed to $location and launched $shortcut"
