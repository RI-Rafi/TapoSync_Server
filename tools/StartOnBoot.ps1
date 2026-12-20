# Optional unattended recorder. Run on the recording computer as administrator.
param([string]$LanAddress='')
$ErrorActionPreference='Stop'
$exe=Join-Path $PSScriptRoot 'TapoSync.exe'
if (!(Test-Path -LiteralPath $exe)) { throw 'Run this file beside the installed TapoSync.exe' }
$argsText='--headless --quiet'
if ($LanAddress) {
    $ip=[ipaddress]::Parse($LanAddress)
    $argsText+=" --lan $ip"
}
$name='TapoSync Recorder'
$account=[Security.Principal.WindowsIdentity]::GetCurrent().Name
$auth=Get-Credential -UserName $account -Message 'Windows account that configured TapoSync. Task Scheduler will use it before sign-in.'
if (!$auth -or $auth.UserName -ne $account) { throw 'Use the account that configured TapoSync.' }
$settings=New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([timespan]::Zero) -RestartCount 30 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
$action=New-ScheduledTaskAction -Execute $exe -Argument $argsText -WorkingDirectory $PSScriptRoot
$trigger=New-ScheduledTaskTrigger -AtStartup
Register-ScheduledTask -TaskName $name -Trigger $trigger -Action $action -Settings $settings -User $auth.UserName -Password $auth.GetNetworkCredential().Password -Description 'Start TapoSync after a reboot, including during power recovery.' -Force
$auth=$null
