# Installs Bussma-CodeSigning.cer so Windows trusts TimeTracker builds signed
# by Bussma. Employees double-click Install-Certificate.cmd, which runs this
# file; nothing else is needed.
#
# Target stores (both matter):
#   Root              - proves the certificate chain, so the signature is "Valid"
#   TrustedPublisher  - tells Windows the publisher is known (no "Unknown publisher")
#
# Administrator rights install the certificate for the whole computer. Without
# them it is installed for the current user only, which works the same way for
# that user. Nothing is downloaded and no application is installed.

[CmdletBinding()]
param([switch]$Elevated)

$ErrorActionPreference = 'Stop'
$cer = Join-Path $PSScriptRoot 'Bussma-CodeSigning.cer'
if (-not (Test-Path -LiteralPath $cer)) {
    Write-Host '[ERROR] Bussma-CodeSigning.cer is missing. Keep it next to this script.' -ForegroundColor Red
    exit 1
}

$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$isAdmin = (New-Object Security.Principal.WindowsPrincipal $identity).IsInRole(
    [Security.Principal.WindowsBuiltInRole]::Administrator)

if (-not $isAdmin -and -not $Elevated) {
    Write-Host 'Windows will ask for permission to install the certificate for the whole computer.'
    Write-Host 'Click Yes. If you cannot, it is installed for your user account instead.'
    $arguments = '-NoProfile -ExecutionPolicy Bypass -File "' + $PSCommandPath + '" -Elevated'
    try {
        $process = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe') -ArgumentList $arguments -Verb RunAs -Wait -PassThru
        if ($process.ExitCode -eq 0) {
            Write-Host ''
            Write-Host '[OK] The Bussma certificate is installed for this computer.' -ForegroundColor Green
            exit 0
        }
    } catch {
        Write-Host 'Permission was not granted - installing for the current user instead.'
    }
}

$location = 'LocalMachine'
if (-not $isAdmin) { $location = 'CurrentUser' }

try {
    foreach ($store in @('Root', 'TrustedPublisher')) {
        Import-Certificate -FilePath $cer -CertStoreLocation "Cert:\$location\$store" | Out-Null
    }
} catch {
    if ($location -eq 'CurrentUser') {
        Write-Host 'Windows asked whether you trust this certificate and the answer was No.' -ForegroundColor Red
        Write-Host 'Run this again and click Yes when the security warning appears.' -ForegroundColor Red
    } else {
        Write-Host ("[ERROR] " + $_.Exception.Message) -ForegroundColor Red
    }
    exit 1
}

$scope = 'this computer'
if ($location -eq 'CurrentUser') { $scope = 'your user account' }
Write-Host ''
Write-Host "[OK] The Bussma certificate is installed for $scope." -ForegroundColor Green
Write-Host 'You can now install TimeTracker_Setup.exe normally.'
exit 0
