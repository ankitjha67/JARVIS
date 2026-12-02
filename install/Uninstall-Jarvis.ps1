<#
.SYNOPSIS
  Removes what the installer added outside this folder: the shortcuts and the sign-in entry.
  Your data (the "data" folder here) and stored keys are left alone. Delete this folder to remove the rest.
#>
$ErrorActionPreference = 'Stop'
foreach ($path in @(
        (Join-Path ([Environment]::GetFolderPath('Programs')) 'Jarvis.lnk'),
        (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Jarvis.lnk'))) {
    if (Test-Path $path) { Remove-Item $path -Confirm:$false; Write-Host "Removed $path" }
}
$run = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Run'
if (Get-ItemProperty -Path $run -Name 'Jarvis' -ErrorAction SilentlyContinue) {
    Remove-ItemProperty -Path $run -Name 'Jarvis' -Confirm:$false
    Write-Host 'Removed the sign-in entry.'
}
Write-Host 'Done. Quit Jarvis from its notification-area icon, then delete this folder to remove the program and its data.'
Write-Host 'Keys saved in Windows Credential Manager can be removed there (search for "jarvis").'
