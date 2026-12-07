# Reports whether Smart App Control would block the TimeTracker installer on
# this machine, and what to do about it.
#
# Smart App Control (SAC) is the feature behind "Smart App Control blocked an
# app that may be unsafe". It is stricter than SmartScreen: there is no "Run
# anyway" button and no per-app exception. Microsoft's rule is blunt -- an app
# runs only if its reputation is known, or if it is signed by a certificate
# issued by a CA in the Microsoft Trusted Root Program. A self-signed
# certificate does not count, however it is deployed.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File scripts\smart_app_control.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\smart_app_control.ps1 -Path dist\TimeTracker_Setup.exe
#
# The report is assembled as an array and written once with Write-Output.
# Write-Host emits blank lines inconsistently depending on the host, and a
# support report that renders as one run-on paragraph is worse than useless.

[CmdletBinding()]
param(
    [string]$Path = ""
)

$ErrorActionPreference = 'Stop'
$lines = New-Object System.Collections.Generic.List[string]

function Add-Head([string]$Text) {
    $lines.Add("")
    $lines.Add($Text)
    $lines.Add("-" * $Text.Length)
}

$lines.Add("Smart App Control report")
$lines.Add("========================")

# --- 1. Is SAC present, and in which mode? ------------------------------
# The registry value is the only reliable source: the Windows Security UI hides
# the section entirely on machines where the feature is not offered.
$sacValue = $null
try {
    $key = 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy'
    $sacValue = (Get-ItemProperty -Path $key -Name VerifiedAndReputablePolicyState -ErrorAction Stop).VerifiedAndReputablePolicyState
} catch {
    $sacValue = $null
}

Add-Head "1. Smart App Control state"
switch ($sacValue) {
    0 {
        $lines.Add("   OFF - SAC is not enforcing. Unsigned installers will run.")
        $lines.Add("   Windows cannot turn it back on without a reset, so this stays off.")
    }
    1 {
        $lines.Add("   ON - enforcement mode.")
        $lines.Add("   An unsigned installer is BLOCKED, with no 'Run anyway' button.")
    }
    2 {
        $lines.Add("   EVALUATION - still deciding whether this device is a good fit.")
        $lines.Add("   It can flip to ON at any time, so treat it as ON.")
    }
    default {
        $lines.Add("   Not present, or not readable (value: $sacValue).")
        $lines.Add("   Enterprise-managed and developer-mode devices do not get SAC.")
    }
}

# --- 2. Would it block a specific installer? ---------------------------
if ($Path -ne "") {
    Add-Head "2. Signature of $Path"
    if (-not (Test-Path -LiteralPath $Path)) {
        $lines.Add("   [ERROR] File not found.")
    } else {
        $sig = Get-AuthenticodeSignature -LiteralPath $Path
        $lines.Add("   Status  : $($sig.Status)")
        if ($sig.SignerCertificate) {
            $lines.Add("   Subject : $($sig.SignerCertificate.Subject)")
            try {
                $chain = New-Object System.Security.Cryptography.X509Certificates.X509Chain
                $chainOk = $chain.Build($sig.SignerCertificate)
                if ($chainOk) {
                    $lines.Add("   Chain   : trusted on this machine")
                } else {
                    $lines.Add("   Chain   : NOT trusted on this machine")
                }
            } catch {
                $lines.Add("   Chain   : could not be evaluated")
            }
        } else {
            $lines.Add("   Subject : (none)")
        }
        if ($sig.Status -ne 'Valid') {
            $lines.Add("")
            $lines.Add("   Anything other than 'Valid' is untrusted as far as SAC is concerned.")
        }
    }
}

# --- 3. What to do -----------------------------------------------------
Add-Head "3. What to do"
if ($sacValue -eq 1 -or $sacValue -eq 2) {
    $lines.Add("   Two options, and only two:")
    $lines.Add("")
    $lines.Add("   a) Sign the installer with a CA-issued certificate.")
    $lines.Add("      The CA must be in the Microsoft Trusted Root Program. A")
    $lines.Add("      self-signed certificate is NOT enough, even with its root")
    $lines.Add("      deployed to every machine. See docs\SIGNING.md.")
    $lines.Add("")
    $lines.Add("   b) Turn Smart App Control off on the affected machines:")
    $lines.Add("      Windows Security > App & browser control > Smart App Control > Off")
    $lines.Add("      There is no per-app exception, so this is per machine.")
    $lines.Add("      On managed devices it is usually already off.")
} else {
    $lines.Add("   Nothing to do: SAC is not enforcing on this machine.")
}

$lines.Add("")
$lines.Add("Note: existing installs are unaffected either way. The built-in updater")
$lines.Add("downloads the installer itself and verifies its SHA-256 hash before")
$lines.Add("running it, so SAC only matters for a fresh install.")
$lines.Add("")

Write-Output ($lines -join "`n")
