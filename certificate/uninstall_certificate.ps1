# Removes the Bussma code-signing certificate from this computer or user.
# Employees never need this; it exists so an install can be undone cleanly.
[CmdletBinding()]
param([switch]$Elevated)

$ErrorActionPreference = 'Stop'
$cer = Join-Path $PSScriptRoot 'Bussma-CodeSigning.cer'
if (-not (Test-Path -LiteralPath $cer)) {
    Write-Host '[ERROR] Bussma-CodeSigning.cer is missing.' -ForegroundColor Red
    exit 1
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal $identity).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin -and -not $Elevated) {
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '" -Elevated'
    try {
        $process = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $arguments -Verb RunAs -Wait -PassThru
    } catch {
        Write-Host 'Permission was not granted - removing it for the current user only.'
    }
}

$thumbprint = (New-Object System.Security.Cryptography.X509Certificates.X509Certificate2 $cer).Thumbprint
$locations = @('CurrentUser')
if ($isAdmin) { $locations = @('LocalMachine', 'CurrentUser') }
$removed = 0
foreach ($location in $locations) {
    foreach ($store in @('Root', 'TrustedPublisher')) {
        Get-ChildItem "Cert:\$location\$store" -ErrorAction SilentlyContinue |
            Where-Object { $_.Thumbprint -eq $thumbprint } |
            ForEach-Object { Remove-Item -LiteralPath $_.PSPath; $removed++ }
    }
}

if ($removed -eq 0) {
    Write-Host 'The Bussma certificate was not installed on this machine.'
} else {
    Write-Host "[OK] The Bussma certificate was removed ($removed store entry/entries)." -ForegroundColor Green
}
exit 0
