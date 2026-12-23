# Independent process so the normal installer can stop and restart the recorder.
param([Parameter(Mandatory)][ValidatePattern('^[a-f0-9]{40}$')][string]$Target)
$ErrorActionPreference='Stop'
$info=Get-Content -LiteralPath (Join-Path $PSScriptRoot 'update.json') -Raw -Encoding UTF8 | ConvertFrom-Json
$repo='https://github.com/RI-Rafi/TapoSync_Server.git'
$git=$info.git
if (!$info.root -or !(Test-Path -LiteralPath (Join-Path $info.root '.git') -PathType Container)) { throw 'Missing source checkout' }
Set-Location -LiteralPath $info.root
function Invoke-UpdateGit {
    $output = & $git @args
    if ($LASTEXITCODE -ne 0) { throw 'Git update failed' }
    return $output
}
if ((Invoke-UpdateGit remote get-url origin) -cne $repo -or (Invoke-UpdateGit branch --show-current) -cne 'main') { throw 'Wrong checkout' }
if (Invoke-UpdateGit status --porcelain --untracked-files=no) { throw 'Save local changes first' }
if ((Invoke-UpdateGit rev-parse HEAD) -notin @($info.commit,$Target)) { throw 'Checkout changed' }
Invoke-UpdateGit fetch --no-tags $repo refs/heads/main
if ((Invoke-UpdateGit rev-parse FETCH_HEAD) -cne $Target) { throw 'Check for updates again' }
Invoke-UpdateGit merge-base --is-ancestor $info.commit $Target
Invoke-UpdateGit merge --ff-only $Target
if ((Invoke-UpdateGit rev-parse HEAD) -cne $Target) { throw 'Unexpected revision' }
& (Join-Path $info.root 'tools\package.ps1') -Install
