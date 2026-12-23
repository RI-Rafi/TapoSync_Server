[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$location = Join-Path $env:LOCALAPPDATA 'Programs\TapoSync'
$parent = Split-Path -Parent $location
$backup = Join-Path $parent 'TapoSync-Rollback'
$exe = Join-Path $location 'TapoSync.exe'
$shortcut = Join-Path ([Environment]::GetFolderPath('Desktop')) 'TapoSync.lnk'
$scriptRoot = [IO.Path]::GetFullPath($PSScriptRoot)
$manifest = '.taposync-files.json'
$marker = '.taposync-rollback'
$required = @('TapoSync.exe','bin\ffmpeg.exe','bin\rclone.exe','ui\dist\index.html','_internal\taposync\certs\tapo-cloud-roots.pem')
$flat = @('TapoSync.exe','Install.ps1','Recover.py','StartOnBoot.ps1','README.md','TOPO-LICENSE.txt','Inter-LICENSE.txt','Manrope-LICENSE.txt','bin\ffmpeg.exe','bin\rclone.exe','ui\dist\index.html','ui\dist\icon.svg')
$asset = '^ui\\dist\\assets\\(?:index-[\w-]{8,}\.(?:js|css)|(?:inter|manrope)-[\w-]+\.woff2)$'

# Neither a manifest nor a wildcard is ever used to enumerate deletion targets.
$flat += @('Update.ps1','update.json')
# Only actual files in known program subtrees can enter an inventory.
function Test-ProgramFile([string]$Name) {
    if ($flat -contains $Name -or $Name -match $asset) { return $true }
    if (!$Name.StartsWith('_internal\',[StringComparison]::OrdinalIgnoreCase)) { return $false }
    return ($Name -match '\.(dll|pyd)$' -or
        $Name -match '^_internal\\[^\\]+\.dist-info\\(.+\\)?(METADATA|INSTALLER|RECORD|REQUESTED|WHEEL|DELVEWHEEL|entry_points\.txt|COPYING|(\w+_)?LICENSE(\.\w+)?|sbom\.json|cryptography-rust\.cyclonedx\.json)$' -or
        $Name -in @('_internal\base_library.zip','_internal\certifi\cacert.pem','_internal\certifi\py.typed',
            '_internal\taposync\certs\tapo-cloud-roots.pem','_internal\setuptools\_vendor\jaraco\text\Lorem ipsum.txt'))
}

function Assert-PlainPath([string]$Path) {
    if ([IO.Path]::GetFullPath($Path) -ne $Path) { throw "Unexpected path $Path" }
    for ($p=$Path; $p; $p=[IO.Path]::GetDirectoryName($p)) {
        if ([IO.Directory]::Exists($p) -or [IO.File]::Exists($p)) {
            if ([IO.File]::GetAttributes($p) -band [IO.FileAttributes]::ReparsePoint) {
                throw "Refusing linked installer path $p"
            }
        }
    }
}

function Get-ProgramFiles([string]$Root,[string]$Directory) {
    foreach ($item in Get-ChildItem -LiteralPath $Directory -Force) {
        $name = $item.FullName.Substring($Root.Length+1)
        if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw "Unexpected link in $Directory" }
        if ($item.PSIsContainer) {
            if ($name -in @('_internal','ui','ui\dist','ui\dist\assets','bin') -or $name.StartsWith('_internal\')) {
                Get-ProgramFiles $Root $item.FullName
            }
        } elseif (Test-ProgramFile $name) { $item }
    }
}

function Get-Inventory([string]$Root) {
    $files = @{}
    if (Test-Path -LiteralPath $Root -PathType Container) {
        foreach ($file in Get-ProgramFiles $Root $Root) {
            $files[$file.FullName.Substring($Root.Length+1)] = (Get-FileHash -LiteralPath $file.FullName -Algorithm SHA256).Hash
        }
    }
    return $files
}

function Get-ManagedFiles([string]$Root,[hashtable]$Actual,[hashtable]$Incoming) {
    $path = Join-Path $Root $manifest
    $managed = @{}
    if (Test-Path -LiteralPath $path) {
        $record = Get-Content -LiteralPath $path -Raw | ConvertFrom-Json
        if ($record.format -ne 'TapoSync-files-1' -or !$record.files.'TapoSync.exe') { throw "Invalid inventory in $Root" }
        foreach ($name in $Actual.Keys) {
            $hash = $record.files.PSObject.Properties[$name].Value
            if ($hash -eq $Actual[$name]) { $managed[$name]=$hash }
            elseif ($Incoming.ContainsKey($name) -and $Incoming[$name] -ne $Actual[$name]) {
                throw "Locally changed or untracked program file would be overwritten: $name"
            }
        }
    } elseif ($Actual.ContainsKey('TapoSync.exe')) {
        # Older installers did not record hashes. Recognize only this release's
        # paths, the previous known payload and generated Vite bundles.
        foreach ($name in $Actual.Keys) {
            if ($Incoming.ContainsKey($name) -or $flat -contains $name -or $name -match $asset) {
                $managed[$name]=$Actual[$name]
            }
        }
    } elseif ($Actual.Count) { throw "Unrecognized program files in $Root" }
    return $managed
}

function Write-Inventory([string]$Root,[hashtable]$Files) {
    $path = Join-Path $Root $manifest
    $temp = Join-Path $Root ([IO.Path]::GetRandomFileName())
    @{format='TapoSync-files-1';files=$Files} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $temp -Encoding UTF8
    Move-Item -LiteralPath $temp -Destination $path -Force
}

function Copy-ReleaseFiles([string]$Source,[string]$Target,[hashtable]$Files) {
    [void][IO.Directory]::CreateDirectory($Target)
    foreach ($name in $Files.Keys) {
        $dest = Join-Path $Target $name
        [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($dest))
        [IO.File]::Copy((Join-Path $Source $name),$dest,$true)
        if ((Get-FileHash -LiteralPath $dest).Hash -ne $Files[$name]) { throw "File verification failed for $name" }
    }
}

function Clear-ObsoleteFiles([string]$Root,[hashtable]$Old,[hashtable]$Keep) {
    if ($Root -notin @($location,$backup,$pending)) { throw 'Unexpected cleanup target.' }
    foreach ($name in $Old.Keys) {
        if ($Keep.ContainsKey($name)) { continue }
        $path=[IO.Path]::GetFullPath((Join-Path $Root $name))
        if (!(Test-ProgramFile $name) -or !$path.StartsWith($Root+'\',[StringComparison]::OrdinalIgnoreCase)) {
            throw 'Unexpected package path.'
        }
        Assert-PlainPath $path
        if (![IO.File]::Exists($path)) { continue }
        if ((Get-FileHash -LiteralPath $path).Hash -ne $Old[$name]) {
            Write-Warning "Kept changed file $name"
            continue
        }
        Remove-Item -LiteralPath $path -Force
        $dir = [IO.Path]::GetDirectoryName($path)
        while ($dir.StartsWith($Root+'\',[StringComparison]::OrdinalIgnoreCase) -and ![IO.Directory]::GetFileSystemEntries($dir).Length) {
            [IO.Directory]::Delete($dir)
            $dir = [IO.Path]::GetDirectoryName($dir)
        }
    }
}

function Get-InstalledRecorder {
    Get-Process -Name TapoSync -ErrorAction SilentlyContinue | Where-Object { $_.Path -eq $exe }
}

function Stop-InstalledRecorder {
    foreach ($app in @(Get-InstalledRecorder)) {
        if ($app.HasExited) { continue }
        $event=$null
        if ([Threading.EventWaitHandle]::TryOpenExisting("Global\TapoSyncUpdate-$($app.Id)",[ref]$event)) {
            try { [void]$event.Set() } finally { $event.Dispose() }
        } else {
            Write-Warning 'Legacy recorder detected. The active segment may need recovery.'
            if ($restartTask) { Stop-ScheduledTask -InputObject $task }
            elseif (!$app.HasExited) { Stop-Process -InputObject $app -Force }
        }
        if (!$app.WaitForExit(60000)) { throw 'Recorder is still closing.' }
    }
}

function Wait-RecorderReady {
    $deadline = [DateTime]::UtcNow.AddSeconds(45)
    do {
        Start-Sleep -Milliseconds 500
        foreach ($app in @(Get-InstalledRecorder)) {
            if (!(Get-NetTCPConnection -State Listen -LocalAddress 127.0.0.1 -LocalPort 8765 -OwningProcess $app.Id -ErrorAction SilentlyContinue)) { continue }
            try {
                $state = Invoke-RestMethod -Uri 'http://127.0.0.1:8765/api/access' -TimeoutSec 3 -MaximumRedirection 0
                if ($state.local -eq $true -and $state.setup -is [bool] -and !$app.WaitForExit(1000)) { return }
            } catch { continue }
        }
    } while ([DateTime]::UtcNow -lt $deadline)
    throw 'The updated recorder did not start its local dashboard.'
}

function Start-TapoSyncAfterInstall {
    if ($restartTask) {
        Start-ScheduledTask -InputObject $task
        Wait-RecorderReady
    }
    Start-Process -FilePath $shortcut
    if (!$restartTask) { Wait-RecorderReady }
}

function Install-TapoSyncRelease {
    foreach ($root in @($location,$backup,$scriptRoot)) { Assert-PlainPath $root }
    $link=(New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    if ($link.TargetPath -and $link.TargetPath -ne $exe) {
        throw "The desktop shortcut points to another application. Check $shortcut before installing."
    }
    if ($scriptRoot -eq $location) { throw 'Install from the extracted release or use the existing update command.' }
    if ($scriptRoot -eq $backup -or $scriptRoot.StartsWith($backup+'\',[StringComparison]::OrdinalIgnoreCase)) {
        throw 'Copy the rollback release to a separate folder before installing it.'
    }
    $backupMarker = Join-Path $backup $marker
    if ((Test-Path -LiteralPath $backup) -and
        (!(Test-Path -LiteralPath $backupMarker -PathType Leaf) -or (Get-Content -LiteralPath $backupMarker -Raw).Trim() -ne 'TapoSync')) {
        throw 'The rollback folder is not a TapoSync backup.'
    }
    $new = Get-Inventory $scriptRoot
    foreach ($file in $required) {
        if (!$new.ContainsKey($file)) { throw "Incomplete release. Missing $file." }
    }
    $old = Get-ManagedFiles $location (Get-Inventory $location) $new
    $previous = Get-ManagedFiles $backup (Get-Inventory $backup) $old
    $updating = $old.ContainsKey('TapoSync.exe')
    $snapshot = $old.Clone()
    if ($updating -and !(Test-Path -LiteralPath (Join-Path $location $manifest))) {
        # Legacy overlay installs may contain multiple generations of Vite bundles.
        $index = Join-Path $location 'ui\dist\index.html'
        if (Test-Path -LiteralPath $index -PathType Leaf) {
            $html = Get-Content -LiteralPath $index -Raw
            foreach ($name in $old.Keys) {
                if ($name -match $asset -and $name -match '\.(js|css)$' -and !$html.Contains([IO.Path]::GetFileName($name))) {
                    $snapshot.Remove($name)
                }
            }
        }
    }
    $changed = $new.Count -ne $snapshot.Count
    foreach ($name in $new.Keys) {
        if ($new[$name] -ne $snapshot[$name]) { $changed=$true; break }
    }
    $rotate = $updating -and ($changed -or !$previous.ContainsKey('TapoSync.exe'))
    $task = Get-ScheduledTask -TaskName 'TapoSync Recorder' -TaskPath '\' -ErrorAction SilentlyContinue
    $restartTask = $task -and $task.State -eq 'Running' -and @($task.Actions).Count -eq 1 -and $task.Actions[0].Execute -eq $exe
    $running = @(Get-InstalledRecorder).Count -gt 0
    $pending=Join-Path $parent ('TapoSync-stage-'+[Guid]::NewGuid().ToString('N'))
    $retain = $false
    try {
        if ($updating) {
            # Snapshot the currently active release without overwriting the known rollback.
            New-Item -Path $pending -ItemType Directory | Out-Null
            Copy-ReleaseFiles $location $pending $old
        }
        Stop-InstalledRecorder
        try {
            Copy-ReleaseFiles $scriptRoot $location $new
            $link.TargetPath=$exe
            $link.WorkingDirectory=$location
            $link.Save()
            Start-TapoSyncAfterInstall
        } catch {
            $failure=$_
            if ($updating) {
                $retain=$true
                Stop-InstalledRecorder
                Copy-ReleaseFiles $pending $location $old
                Clear-ObsoleteFiles $location $new $old
                if ($running -or $restartTask) { Start-TapoSyncAfterInstall }
                $retain=$false
            }
            throw $failure
        }

        # The installed executable now owns a responsive dashboard. Only now
        # replace the single rollback and retire obsolete package files.
        if ($rotate) {
            $retain=$true
            [void][IO.Directory]::CreateDirectory($backup)
            Set-Content -LiteralPath $backupMarker -Value 'TapoSync'
            Copy-ReleaseFiles $pending $backup $snapshot
            Clear-ObsoleteFiles $backup $previous $snapshot
            Write-Inventory $backup $snapshot
            $retain=$false
        }
        Clear-ObsoleteFiles $location $old $new
        Write-Inventory $location $new
        Write-Output "Verified TapoSync at $location and launched $shortcut"
    } finally {
        if ($retain) { Write-Warning "Recovery files retained at $pending" }
        elseif ($updating -and [IO.Directory]::Exists($pending)) {
            Clear-ObsoleteFiles $pending $old @{}
            if (![IO.Directory]::GetFileSystemEntries($pending).Length) { [IO.Directory]::Delete($pending) }
        }
    }
}

# Allow isolated installer tests to load the functions without launching the app.
if ($MyInvocation.InvocationName -eq '.') { return }
$mutex=New-Object System.Threading.Mutex($false,'Local\TapoSyncInstaller')
try {
    try { $locked=$mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked=$true }
    if (!$locked) { throw 'Another TapoSync update is in progress.' }
    Install-TapoSyncRelease
} finally {
    if ($locked) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
}
