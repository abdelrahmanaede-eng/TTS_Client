# Code signing, SmartScreen and Smart App Control

Everything about getting `TimeTracker_Setup.exe` to run without Windows getting
in the way — and about the one mistake that can strand every employee on an old
version.

---

## 1. Three different Windows features, three different rules

They get confused constantly because they all say "this app is unsafe". They are
not the same, and one certificate does not satisfy all three.

| Feature | What it does | Does a signature fix it? | Does a **self-signed** certificate fix it? |
|---|---|---|---|
| **SmartScreen** ("Windows protected your PC") | Warns on files with low download reputation. Has a hidden *More info → Run anyway*. | Partly — it silences "Unknown publisher", but "not commonly downloaded" fades only with download volume. | ❌ No |
| **Smart App Control** ("Smart App Control blocked an app that may be unsafe") | **Blocks execution outright. No "Run anyway" button. No per-app exception.** | ✅ Yes — but only a certificate from a **CA in the Microsoft Trusted Root Program**. | ❌ **No, never** |
| **UAC** ("Unknown publisher" in the elevation prompt) | Shows the signer's name in the consent dialog. | ✅ Yes | ✅ Yes, once the root is deployed |

The screenshot that prompted this document is **Smart App Control**. That matters
because Microsoft's own documentation is explicit:

> Smart App Control will still allow an app to run if it is signed with a
> certificate issued by a certificate authority (CA) within the Trusted Root
> Program.
>
> — [Smart App Control overview](https://learn.microsoft.com/en-us/windows/apps/develop/smart-app-control/overview)

> There is currently no way to bypass Smart App Control protection for individual
> apps. You can turn Smart App Control off, or contact the developer and
> encourage them to sign their app with a valid signature.
>
> — [Smart App Control FAQ](https://support.microsoft.com/en-gb/topic/what-is-smart-app-control-285ea03d-fa88-4d56-882e-6698afdb7003)

**A self-signed certificate does not satisfy Smart App Control, even if its root
is installed in `Trusted Root` on every machine.** SAC checks the *issuer*, not
whether the chain happens to build locally. This is the single most common wrong
turn, so it is stated plainly here.

---

## 2. There is no free certificate that clears Smart App Control

The only free options Microsoft offers are:

- **Microsoft Store (MSIX)** — Microsoft re-signs the package for you. Not
  applicable: this is an internal app, not a Store listing.
- **Nothing else.** [Microsoft's own comparison table](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/code-signing-options)
  lists every route, and the free rows are "self-signed" and "no signature",
  both marked as blocking installation for public users.

Why it costs money: since **June 2023** the CA/Browser Forum requires the private
key of every new OV code-signing certificate to live on an HSM or a hardware
token. That is a manufactured object that has to be shipped to you, and the CA
has to verify your company's legal existence before issuing it. Nobody does that
for free.

Free-for-open-source programs exist — [SignPath Foundation](https://signpath.org/),
Certum's OSS certificate — but they verify that the binary was built from a
**public** repository and vouch for it under their own name. A closed commercial
ERP client does not qualify.

---

## 3. The two paths that actually work

### Path A — buy a CA-issued certificate (clears Smart App Control)

| Option | Cost | Egypt? | Notes |
|---|---|---|---|
| **Azure Artifact Signing** (ex Trusted Signing) | ~$9.99/month | ❌ **No** | Cheapest by far and CI-friendly, but Microsoft restricts it to organisations in the **USA, Canada, EU and UK**. Individuals: USA and Canada only. |
| **Sectigo OV** | ~$220/year | ✅ Yes | USB token, 1–3 business days. The pragmatic choice. |
| **DigiCert OV** | ~$410/year | ✅ Yes | Cleaner validation process, higher price. |
| **EV (any CA)** | $400+/year | ✅ Yes | **Skip it.** Since 2024 EV no longer grants instant SmartScreen trust, which was its only advantage over OV. |

Whatever you buy, it arrives as a **USB token** (or cloud HSM). Import it into
the build machine's certificate store — that is what `SIGN_CERT_THUMBPRINT`
expects, and it is why no password ever appears in a build log.

> **If the company ever has a legal entity in the EU, UK, USA or Canada**, Azure
> Artifact Signing becomes available at ~$10/month and is the better option: no
> token, signs straight from CI.

### Path B — turn Smart App Control off (free)

Settings → **Privacy & security** → **Windows Security** → **App & browser
control** → **Smart App Control** → **Off**.

- There is no per-app exception, so this is per machine.
- On **enterprise-managed** devices SAC is normally already off — Microsoft turns
  it off automatically when it detects a managed or developer machine.
- Turning it off is not reversible without a Windows reset, which is a real
  security decision, not a workaround to take lightly.

### Path C — self-signed (free, protects updates, does **not** clear SAC)

Still worth doing, because it closes a different hole. See §4.

---

## 4. What the self-signed certificate *is* good for

The original finding (SEC-02) was: *the SHA-256 hash comes from the same
`raw.githubusercontent` account as the installer, so if that account is
compromised the attacker replaces both and the check passes.*

A self-signed certificate fixes exactly that, because **the private key is not on
GitHub**. The attacker can rewrite `version.json`; they cannot sign a binary with
your key.

| Scenario | Self-signed + root deployed via GPO |
|---|---|
| Built-in updater downloads and runs an update | ✅ Protected — `Status = Valid`, publisher matches |
| Employee double-clicks a freshly downloaded installer | ❌ Still blocked by SAC / SmartScreen |
| Machine outside the company | ❌ Root not trusted there |

So: use it to secure the **update channel**, and accept that **first install** on
a SAC machine needs Path A or Path B.

### Creating and deploying it

The whole path is three commands on the build machine:

```
python scripts/signing.py bootstrap     # 1. create the certificate (free, once)
python scripts/signing.py trust         # 2. this machine: needs one UAC "Yes"
python scripts/signing.py sign          # 3. TimeTracker.exe + Setup.exe + version.json
```

`bootstrap` generates a Code Signing certificate in `Cert:\CurrentUser\My`
(private key never leaves that store), exports the **public half only** to
`certificate/Bussma-CodeSigning.cer`, and writes `signing.json` so every later
build signs automatically. Re-running it reuses the same certificate.

**The `certificate/` folder is what you send to employees.** It contains only
public files: the `.cer`, `Install-Certificate.cmd` (double-click), an
uninstaller and an Arabic README. A ready-to-send copy is
`certificate/Bussma-Certificate-Install.zip`.

`Install-Certificate.cmd` asks for administrator permission once and installs
the certificate into `LocalMachine\Root` **and** `LocalMachine\TrustedPublisher`
for the whole computer. An employee without admin rights gets the same two
stores under `CurrentUser`, which works identically for that user. After that
they run `TimeTracker_Setup.exe` normally — Windows shows *Bussma EA* as the
publisher instead of "Unknown publisher".

`trust` does the same thing on the build machine. It matters there too:
`Get-AuthenticodeSignature` answers `Valid` only when the root is trusted
locally, and until then the build reports the signature as `UnknownError`
("root certificate which is not trusted") — that message means *signed but not
trusted here*, not *unsigned*. If the UAC prompt is declined, run
`certificate\Install-Certificate.cmd` by hand.

| `signing.py` command | Does |
|---|---|
| `bootstrap` | Create the self-signed certificate, export the `.cer`, write `signing.json` |
| `trust` | Install the `.cer` on this machine (UAC) |
| `sign` | Sign `TimeTracker.exe`, `TimeTracker_Setup.exe`, then `dist/version.json`; already-signed files are skipped |
| `manifest` | Rewrite `dist/version.json` with the hash of the signed installer and a signature |
| `backup-key` | Write a password-protected `.pfx` of the private key to `keys/` (git-ignored) |
| `doctor` / `resolve` / `verify` | Report state / print the chosen certificate / check one file |

**Back the key up.** The private key exists only on the build machine. If that
machine is lost, no future build can produce an update that clients with a
pinned publisher accept. `backup-key` is interactive (it asks for a password
twice) and refuses to write inside `certificate/`.

The manual equivalent, for a domain where Group Policy is preferred:

```powershell
$cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject "CN=Bussma EA, O=Bussma, C=EG" `
  -KeyUsage DigitalSignature -CertStoreLocation "Cert:\CurrentUser\My" `
  -NotAfter (Get-Date).AddYears(10) -KeyExportPolicy Exportable
Export-Certificate -Cert $cert -FilePath "Bussma-CodeSigning.cer" -Type CERT
Import-Certificate -FilePath .\Bussma-CodeSigning.cer -CertStoreLocation Cert:\LocalMachine\Root
Import-Certificate -FilePath .\Bussma-CodeSigning.cer -CertStoreLocation Cert:\LocalMachine\TrustedPublisher
```

For a domain, do the import with Group Policy instead of a script:
`Computer Configuration → Policies → Windows Settings → Security Settings →
Public Key Policies → Trusted Root Certification Authorities` (and the same under
`Trusted Publishers`).

---

## 5. The build pipeline

Nothing here needs environment variables. Run the two files you always run.

```
build_installer.bat          upload_release.py
       │                            │
       ├─ signing.py resolve ───────┤  (reads signing.json, then the store)
       ├─ signtool sign TimeTracker.exe   (/fd SHA256 /tr … /td SHA256)
       ├─ Inno Setup signs Setup.exe + uninstaller
       ├─ signing.py sign ─────────┤  ← skips what is signed; signs the rest
       ├─ signing.py manifest      │    ← version.json = hash of the SIGNED file + its own signature
       ├─ signing.py verify ────────┤  ← refuses to finish if unsafe to publish
       └─ dist/version.json               └─ upload adds download_url, re-signs the manifest
```

**Order matters.** `signtool` changes the file, so the hash must be computed
after signing. `upload_release.py` hashes `dist/TimeTracker_Setup.exe` at upload
time, which is after the build has finished signing — so the manifest always
describes the bytes that were actually published.

**The manifest is signed too.** `signtool` cannot sign a JSON file, so
`version.json` carries a detached RSA-SHA256 signature in its `signature` field
(over every other field, canonical JSON). `required_update_publisher` stays
empty by default, in which case clients ignore it and trust the hash as before.
Once it is pinned, the client requires both: an installer signed by the
publisher *and* a manifest signed by it — so an attacker who can rewrite
`version.json` can no longer choose which installer everyone runs. Pin it only
after `backup-key` has produced a safe copy of the private key.

`signing.py` falls back to `Set-AuthenticodeSignature` (built into Windows)
when the Windows SDK is absent, and finds `signtool` in versioned SDK folders
(`bin\10.0.26100.0\x64`), so a normal build needs no manual setup.

### `signing.json` (git-ignored)

```json
{
  "thumbprint": "A1B2C3D4E5F6...",
  "publisher": "Bussma EA",
  "timestamp_url": "http://timestamp.digicert.com"
}
```

`timestamp_url` is optional. Keep the timestamp: `signtool` without `/tr`
produces a signature that stops being valid the day the certificate expires, so
every installer ever shipped would suddenly fail verification.

### The guard that prevents a catastrophe

`required_update_publisher` (in `time_tracker/core/config.py`) is what the
**installed client** demands. Once it is set, every employee's updater rejects
any installer whose signature does not match.

That means: **if you pin it, every future build must be signed.** A single
unsigned release would leave everyone on the old version with no remote way back
— the updater is the only delivery channel.

Three things now prevent that:

1. `build_installer.bat` verifies the installer after compiling and **stops**
   if it is not publishable.
2. `upload_release.py` re-checks before uploading and **refuses to publish**.
3. `python scripts/signing.py doctor` shows the whole situation at a glance.

**Do not set `required_update_publisher` until signing works on the build
machine.** While it is empty, the client trusts the hash only — which is the
current behaviour and is safe to ship.

---

## 6. Checking a machine

```powershell
# Is SAC on, and would it block this installer?
powershell -ExecutionPolicy Bypass -File scripts\smart_app_control.ps1 -Path dist\TimeTracker_Setup.exe

# What is the signing state of this build machine?
python scripts/signing.py doctor

# Is this specific file publishable?
python scripts/signing.py verify dist\TimeTracker_Setup.exe
```

### Reading `Get-AuthenticodeSignature` statuses

| Status | Means |
|---|---|
| `Valid` | Intact, chains to a trusted root, timestamp inside the certificate's lifetime. |
| `NotSigned` | No signature at all. |
| `HashMismatch` | The file changed after signing — treat as tampering. |
| `NotTrusted` / `UnknownError` ("a root certificate which is not trusted") | Signed, but the root is not installed on **this** machine. Run `certificate\Install-Certificate.cmd` here. |
| `NotTimeValid` | The certificate had expired when it was signed, or there is no timestamp. |
| `UnknownError` | Usually a malformed signature. |

---

## 7. Known limits

- **Smart App Control cannot be satisfied by anything free.** If a fresh install
  on a SAC machine must work, the answer is a CA-issued certificate or turning
  SAC off. There is no third option, and no amount of configuration changes it.
- **A signature does not guarantee SmartScreen silence.** Reputation accumulates
  with downloads; a brand-new certificate on a brand-new file can still warn.
- **The installer is not the whole story.** The exe inside `dist/TimeTracker/`
  is signed too, and the uninstaller via `SignedUninstaller=yes`. If only the
  outer installer were signed, SAC could still block the inner binary.
