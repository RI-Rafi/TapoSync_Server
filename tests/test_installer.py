"""Exercise the real Windows PowerShell installer on disposable releases."""

import os
import subprocess
from pathlib import Path


def test_installer_rotation(tmp_path):
    root = Path(__file__).resolve().parents[1]
    installer = root / "tools" / "Install.ps1"
    # Loads the same installer functions, replacing the Windows launch and
    # shutdown calls. Never target the actual shortcut or installed app.
    script = tmp_path / "exercise.ps1"
    script.write_text(
        r"""
param([string]$installer)
$trial=$PSScriptRoot
. $installer
$parent=Join-Path $trial 'Programs'
$location=Join-Path $parent 'TapoSync'
$backup=Join-Path $parent 'TapoSync-Rollback'
$exe=Join-Path $location 'TapoSync.exe'
$shortcut=Join-Path $trial 'TapoSync.lnk'
function Get-InstalledRecorder {}
function Stop-InstalledRecorder {}
function Get-ScheduledTask {}
function Start-TapoSyncAfterInstall {
    if ($fail) {
        if (!(Test-Path -LiteralPath "$location\ui\dist\assets\index-aaaaaaaa.js")) {throw "premature cleanup"}
        throw "simulated launch failure"
    }
}
function Put-TestFile($root,$name,$value) {
    $file=Join-Path $root $name
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($file))
    [IO.File]::WriteAllText($file,$value)
}
function New-TestPackage($id) {
    $script:scriptRoot=Join-Path $trial $id
    foreach ($name in $required) { Put-TestFile $scriptRoot $name $id }
    Put-TestFile $scriptRoot "ui\dist\assets\index-$id.js" $id
    Put-TestFile $scriptRoot "_internal\$id.dll" $id
}
$fail=$false
New-TestPackage 'aaaaaaaa'
Install-TapoSyncRelease
Put-TestFile $location 'ui\dist\assets\index-custom123.js' 'local addition'
Put-TestFile $location 'bin\credentials.json' 'example'
Put-TestFile $location 'settings.ini' 'settings'
Put-TestFile $location 'Recordings\keep.mp4.enc' 'recording'
Put-TestFile $location '_internal\user.db' 'untracked database'
Put-TestFile $trial 'TapoSync\catalog.sqlite' 'private profile'
Put-TestFile $location '_internal\aaaaaaaa.dll' 'locally modified'
New-TestPackage 'bbbbbbbb'
$fail=$true
try { Install-TapoSyncRelease; throw 'expected a failed startup' }
catch { if ($_.Exception.Message -ne 'simulated launch failure') {throw} }
if ((Get-Content $exe) -ne 'aaaaaaaa' -or (Test-Path $backup) -or (Test-Path "$location\_internal\bbbbbbbb.dll")) {throw 'recovery failed'}
$fail=$false
Install-TapoSyncRelease
if (!(Test-Path "$backup\ui\dist\assets\index-aaaaaaaa.js")) {throw 'missing A backup'}
Put-TestFile $backup 'bin\private.key' 'private'
New-TestPackage 'cccccccc'
Install-TapoSyncRelease
Install-TapoSyncRelease

# Upgrade a legacy overlay without a manifest. Its current index references
# just one of the old Vite bundles. Preserve user files in both directories.
$parent=Join-Path $trial 'Legacy'
$location=Join-Path $parent 'TapoSync'
$backup=Join-Path $parent 'TapoSync-Rollback'
$exe=Join-Path $location 'TapoSync.exe'
$shortcut=Join-Path $trial 'Legacy.lnk'
foreach ($name in $required) { Put-TestFile $location $name 'legacy' }
Put-TestFile $location 'ui\dist\index.html' '/assets/index-recent123.js'
Put-TestFile $location 'ui\dist\assets\index-recent123.js' 'current'
Put-TestFile $location 'ui\dist\assets\index-oldold123.js' 'stale'
Put-TestFile $location 'bin\camera.json' 'saved'
Put-TestFile $backup '.taposync-rollback' 'TapoSync'
Put-TestFile $backup 'TapoSync.exe' 'oldest'
Put-TestFile $backup 'ui\dist\assets\index-oldest123.js' 'oldest'
Put-TestFile $backup 'credentials.dat' 'kept'
Install-TapoSyncRelease
""",
        encoding="ascii",
    )
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "RemoteSigned",
            "-File",
            str(script),
            str(installer),
        ],
        env={k: v for k, v in os.environ.items() if k.upper() != "PSMODULEPATH"},
        check=True,
        timeout=60,
    )
    programs = tmp_path / "Programs"
    active = programs / "TapoSync"
    backup = programs / "TapoSync-Rollback"
    assert set(programs.iterdir()) == {active, backup}
    for directory, version in [(active, "cccccccc"), (backup, "bbbbbbbb")]:
        assert (directory / "TapoSync.exe").read_text() == version
        assert (directory / "_internal" / (version + ".dll")).is_file()
        assert (directory / "ui/dist/assets" / f"index-{version}.js").is_file()
        assert not (directory / "ui/dist/assets/index-aaaaaaaa.js").exists()
    assert not (active / "_internal/bbbbbbbb.dll").exists()
    assert not (backup / "ui/dist/assets/index-cccccccc.js").exists()
    assert (active / "_internal/aaaaaaaa.dll").read_text() == "locally modified"
    assert (
        active / "ui/dist/assets/index-custom123.js"
    ).read_text() == "local addition"
    assert (active / "bin/credentials.json").read_text() == "example"
    assert (active / "settings.ini").read_text() == "settings"
    assert (active / "Recordings/keep.mp4.enc").read_text() == "recording"
    assert (active / "_internal/user.db").read_text() == "untracked database"
    assert (tmp_path / "TapoSync/catalog.sqlite").read_text() == "private profile"
    assert (backup / "bin/private.key").read_text() == "private"

    legacy = tmp_path / "Legacy"
    files = legacy / "TapoSync"
    last = legacy / "TapoSync-Rollback"
    assert (files / "bin/camera.json").read_text() == "saved"
    assert (last / "credentials.dat").read_text() == "kept"
    assert (last / "TapoSync.exe").read_text() == "legacy"
    assert {p.name for p in (last / "ui/dist/assets").iterdir()} == {
        "index-recent123.js"
    }
    assert {p.name for p in (files / "ui/dist/assets").iterdir()} == {
        "index-cccccccc.js"
    }
