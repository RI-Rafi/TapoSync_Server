$ErrorActionPreference='Stop'
$location=Join-Path $env:LOCALAPPDATA 'Programs\TapoSync'
$exe=Join-Path $location 'TapoSync.exe'
if (!(Test-Path -LiteralPath "$PSScriptRoot\TapoSync.exe")) { throw 'Extract the Windows package before installing.' }
if ($location -ne $PSScriptRoot) {
    New-Item -ItemType Directory -Path $location -Force | Out-Null
    Copy-Item -Path "$PSScriptRoot\*" -Destination $location -Recurse -Force
}
$link=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'TapoSync.lnk'))
$link.TargetPath=$exe
$link.WorkingDirectory=$location
$link.Save()
Write-Output "Installed to $location. Open the TapoSync shortcut to start the tray application."
