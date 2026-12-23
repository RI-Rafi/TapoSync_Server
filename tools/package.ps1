# Build using the locked dependencies. -Install adds a per-user desktop shortcut.
[CmdletBinding()]
param([switch]$Install)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
Push-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
try {
    # Build and test while the installed recorder continues to capture.
    # Install.ps1 handles the short stop, replacement and automatic restart.
    if (!(Get-Command npm.cmd -ErrorAction SilentlyContinue)) { throw 'Install Node.js 22 with npm and reopen PowerShell.' }
    $python = Join-Path $PWD '.venv\Scripts\python.exe'
    if (!(Test-Path -LiteralPath $python)) {
        if (Get-Command py.exe -ErrorAction SilentlyContinue) {
            py.exe -3.12 -m venv .venv
        } else {
            python.exe -m venv .venv
        }
        if ($LASTEXITCODE) { throw 'Install 64-bit Python 3.12 with the Python launcher.' }
    }
    & $python -c "import sys; assert sys.version_info[:2] == (3,12) and sys.maxsize > 2**32"
    if ($LASTEXITCODE) { throw 'Use a virtual environment with 64-bit Python 3.12.' }
    & $python -m pip install --disable-pip-version-check -r requirements.lock
    if ($LASTEXITCODE) { throw 'Python dependency installation failed.' }
    New-Item -ItemType Directory -Force -Path bin | Out-Null
    if (!(Test-Path -LiteralPath 'bin/rclone.zip')) {
        Invoke-WebRequest -UseBasicParsing 'https://downloads.rclone.org/v1.76.1/rclone-v1.76.1-windows-amd64.zip' -OutFile 'bin/rclone.download'
        if ((Get-FileHash 'bin/rclone.download').Hash -ne 'DD427474E0CDB8BF1461C742340C893F153EC7BEDE92E5C1C80659248EC1DFA8') { throw 'Unexpected rclone checksum' }
        Rename-Item -LiteralPath 'bin/rclone.download' -NewName 'rclone.zip'
    }
    if ((Get-FileHash 'bin/rclone.zip').Hash -ne 'DD427474E0CDB8BF1461C742340C893F153EC7BEDE92E5C1C80659248EC1DFA8') { throw 'Unexpected rclone checksum. Check bin/rclone.zip.' }
    Expand-Archive -LiteralPath 'bin/rclone.zip' -DestinationPath bin -Force
    Copy-Item 'bin/rclone-v1.76.1-windows-amd64/rclone.exe' bin/rclone.exe -Force
    Copy-Item '.venv/Lib/site-packages/imageio_ffmpeg/binaries/ffmpeg*.exe' bin/ffmpeg.exe -Force
    & $python tools/prepare_remote.py
    if ($LASTEXITCODE) { throw 'Could not verify the Remote Tapo client.' }
    & $python -c "from run import icon_image;icon_image().save('ui/icon.ico')"
    if ($LASTEXITCODE) { throw 'Python setup failed' }
    Push-Location ui
    try {
        npm.cmd ci --no-fund --no-audit
        if ($LASTEXITCODE) { throw 'Frontend dependency installation failed.' }
        npm.cmd run build
        if ($LASTEXITCODE) { throw 'Frontend build failed' }
    } finally {
        Pop-Location
    }
    & $python -m pytest -q
    if ($LASTEXITCODE) { throw 'Checks failed' }
    & $python -m PyInstaller --noconfirm --onedir --windowed --name TapoSync --icon ui/icon.ico --hidden-import pystray._win32 --hidden-import uvicorn.logging --hidden-import uvicorn.loops.asyncio --hidden-import uvicorn.protocols.http.h11_impl --hidden-import uvicorn.lifespan.on --collect-submodules av --add-data "taposync/certs/tapo-cloud-roots.pem;taposync/certs" --exclude-module pytest --exclude-module tkinter run.py
    if ($LASTEXITCODE) { throw 'Packaging failed' }
    $release=Join-Path $PWD 'dist\TapoSync'
    $gitCommand = Get-Command git.exe -ErrorAction SilentlyContinue
    if ($gitCommand -and (Test-Path -LiteralPath '.git' -PathType Container)) {
        $revision = & $gitCommand.Source rev-parse HEAD
        if ($LASTEXITCODE -eq 0 -and $revision -match '^[a-f0-9]{40}$') {
            $info = @{commit=$revision}
            if ($Install) {
                # Only a local install needs the checkout path. Never put it in the ZIP.
                $info.root = $PWD.Path
                $info.git = $gitCommand.Source
                Copy-Item -LiteralPath 'tools\Update.ps1' -Destination $release
            }
            $info | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $release 'update.json') -Encoding UTF8
        }
    }
    New-Item -Path "$release\bin","$release\ui" -ItemType Directory -Force | Out-Null
    Copy-Item -LiteralPath 'bin/ffmpeg.exe','bin/rclone.exe' -Destination "$release\bin"
    Copy-Item -Recurse -LiteralPath 'ui/dist' -Destination "$release\ui"
    Copy-Item -Path 'tools\StartOnBoot.ps1','tools\Install.ps1','tools\Recover.py','README.md' -Destination $release
    Copy-Item 'ui/node_modules/@fontsource-variable/inter/LICENSE' "$release\Inter-LICENSE.txt"
    Copy-Item 'ui/node_modules/@fontsource-variable/manrope/LICENSE' "$release\Manrope-LICENSE.txt"
    Copy-Item 'taposync/TOPO-LICENSE.txt' $release
    if ($Install) {
        & (Join-Path $release 'Install.ps1')
    } else {
        & $python -c "from shutil import make_archive;make_archive('TapoSync-Windows-x64','zip','dist','TapoSync')"
        if ($LASTEXITCODE) { throw 'Portable package creation failed.' }
        Get-FileHash -LiteralPath 'TapoSync-Windows-x64.zip'
    }
} finally {
    Pop-Location
}
