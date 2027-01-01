# UPII — Packaging & Installation Guide

This guide covers two ways to install UPII on **macOS**, **Linux** and **Windows 10/11**:

- **Method A — Install from source (recommended, all platforms).** A Python
  install via `pip`. Always works, smallest download, easiest to update.
- **Method B — Standalone binary (PyInstaller).** A single executable for users
  who don't want to manage Python. Larger (bundles PyTorch + the embedding stack)
  and currently **not signed with a developer certificate**, so the OS can block or
  warn about a copy downloaded with a browser.

There are no `.dmg`, `.pkg` or `.msi` installers yet: Method B is a single-file
binary per platform.

> UPII is local-first: the corpus, embeddings and metadata never leave the
> machine. Both methods install the same CLI (`upii`).

---

## Prerequisites (both methods)

| Requirement | Notes |
|---|---|
| **Python 3.10, 3.11 or 3.12** | Only needed for Method A and for *building* a Method-B binary. End users of a prebuilt binary don't need Python. |
| **~1.5 GB disk** | The embedding model + dependencies (PyTorch). |
| **Embedding model** | `all-MiniLM-L6-v2` (~90 MB) auto-downloads on first ingest/search. One-time, then fully offline. |
| **Ollama** *(optional)* | Only for local LLM reasoning (`ask`, `write`). Install from <https://ollama.com> and pull a model. Without it, retrieval still works and `ask` and `write` say that no model is available, unless Gemini is set as the provider. |

---

## Method A — Install from source (recommended)

Identical steps on macOS, Linux and Windows except for activating the virtual environment.

### macOS / Linux
```bash
git clone https://github.com/maddymaster/UPII.git
cd UPII
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt   # installs the package from pyproject.toml plus test/build tools
upii doctor                       # verify db, vectors, model, disk
```

### Windows (PowerShell)
```powershell
git clone https://github.com/maddymaster/UPII.git
cd UPII
python -m venv venv
venv\Scripts\Activate.ps1
pip install -r requirements.txt
upii doctor
```
> If activation is blocked, run once:
> `Set-ExecutionPolicy -Scope CurrentUser -ExecutionPolicy RemoteSigned`.

After install, `upii` is on PATH while the venv is active (or run
`python -m upii.cli`).

---

## Method B — Build a standalone binary

`upii.spec` is the one build definition. The release workflow and both build
scripts build from it, so a local build uses the same PyInstaller settings as CI.

### Prerequisites
```bash
# Linux only, and first: the CPU build of PyTorch, as CI does. The default Linux wheel
# bundles the CUDA libraries and makes the binary about 3 GB.
pip install torch --index-url https://download.pytorch.org/whl/cpu

pip install -r requirements.txt    # includes pyinstaller and setuptools<81
```
`setuptools<81` matters: setuptools 81 removed `pkg_resources.NullProvider`,
which PyInstaller's runtime hook needs, and the frozen binary then crashes at launch.

### Build — macOS / Linux
```bash
./scripts/build.sh
# -> dist/upii and dist/upii.sha256
```

### Build — Windows (cmd or PowerShell)
```powershell
scripts\build.bat
:: -> dist\upii.exe and dist\upii.exe.sha256
```

Both scripts set `PYTHONHASHSEED=0` and `SOURCE_DATE_EPOCH` (the last commit's
time), run `pyinstaller --clean --noconfirm upii.spec`, then run `upii doctor`
from the new binary in an empty temporary folder with empty model caches and stop
if it exits non-zero or prints `FAIL`. Last, they write the binary's SHA-256.

`python scripts/release/smoke_binary.py dist/upii` then ingests one file and searches for it with
the new binary. It downloads the embedding model, so the build scripts leave it to you; the release
workflow runs it on every system.

You can also run PyInstaller directly: `pyinstaller --clean --noconfirm upii.spec`.

> The binary is large (hundreds of MB) because it bundles PyTorch and the
> embedding runtime. The embedding model itself still downloads on first run.

---

## Running UPII (end users)

### macOS / Linux
```bash
chmod +x upii-<version>-macos-arm64      # or upii-<version>-linux-x86_64
./upii-<version>-macos-arm64 doctor
./upii-<version>-macos-arm64 ingest ~/Documents/MyNotes --recursive
./upii-<version>-macos-arm64 ask "What is my plan?"
```
Rename the file to `upii` if you prefer; the CLI is the same.

> **Gatekeeper (macOS):** the binary has only an ad-hoc signature, no Apple Developer ID,
> and is not notarized. macOS can block a copy downloaded with a browser. Check its SHA-256
> first (see *Check a download* below). If it matches, run
> `xattr -d com.apple.quarantine ./upii-<version>-macos-arm64` once.
> The macOS build is for Apple Silicon only; there is no Intel macOS binary.
> The Linux binary is built on Ubuntu 22.04 and needs glibc 2.35 or newer.

### Windows
```powershell
.\upii-<version>-windows-x86_64.exe doctor
.\upii-<version>-windows-x86_64.exe ingest C:\Users\Me\Documents --recursive
.\upii-<version>-windows-x86_64.exe ask "What is my plan?"
```
> **SmartScreen:** the `.exe` is not signed, so Windows can warn about a downloaded copy.
> Check its SHA-256 first (see *Check a download* below). If it matches, choose
> **More info → Run anyway**.

(For a Method-A install, just use `upii ...`.)

### Check a download
Each release has a `SHA256SUMS` file. In the folder with the downloads:
```bash
sha256sum -c SHA256SUMS --ignore-missing          # Linux
shasum -a 256 -c SHA256SUMS --ignore-missing      # macOS
```
```powershell
Get-FileHash .\upii-<version>-windows-x86_64.exe -Algorithm SHA256   # compare with SHA256SUMS
```

---

## Quick demo

A sample corpus lives in `demo_dataset/`.

**macOS / Linux**
```bash
rm -f upii.db upii.log && rm -rf upii_vectors      # clean slate
upii doctor
upii ingest ./demo_dataset --recursive
upii ask "What is the budget?"
```

**Windows (PowerShell)**
```powershell
Remove-Item upii.db, upii.log -ErrorAction SilentlyContinue
Remove-Item upii_vectors -Recurse -ErrorAction SilentlyContinue
upii doctor
upii ingest .\demo_dataset --recursive
upii ask "What is the budget?"
```

For a deterministic re-ingestion check, run
`pytest tests/test_chunk_determinism.py tests/test_incremental.py -q`.

---

## Versioning

UPII follows **Semantic Versioning** (`MAJOR.MINOR.PATCH`). The canonical
version is `version` in `pyproject.toml`; release asset names take it from there.

Pushing a `v*` tag builds and publishes a release. **Tagging and publishing are
decisions for the maintainer**, not for automation or contributors. The tag must
match the `pyproject.toml` version (`v0.9.1` for `0.9.1`); the build stops if it does not.

---

## Release pipeline (GitHub Actions)

`.github/workflows/release.yml`:

| Trigger | What runs |
|---|---|
| Pull request that changes `release.yml`, `requirements.txt`, `upii.spec`, `pyproject.toml`, `scripts/build.*` or `scripts/release/**` | Build job only |
| Manual run (`workflow_dispatch`, Actions tab → *Release UPII* → *Run workflow*), from a branch or a tag | Build job only |
| Push of a `v*` tag | Build job, then the release job |

1. **Build job.** One job per platform, on pinned runner images:

   | Runner | Asset |
   |---|---|
   | `macos-15` (Apple Silicon) | `upii-<version>-macos-arm64` |
   | `windows-2022` | `upii-<version>-windows-x86_64.exe` |
   | `ubuntu-22.04` | `upii-<version>-linux-x86_64` |

   Each job: checkout → Python 3.11 → `pip install -r requirements.txt` →
   `pyinstaller --clean --noconfirm upii.spec` (with `PYTHONHASHSEED=0` and
   `SOURCE_DATE_EPOCH` = commit time) → `upii doctor` from the binary in an empty
   folder with empty model caches (the job fails on a non-zero exit or any `FAIL`)
   → `scripts/release/smoke_binary.py`: ingest one file and find its sentence by search → name the binary, write its `.sha256` and a `*-BUILD_MANIFEST.txt`. The three
   files are uploaded as the workflow artifact `upii-<os>-<arch>`.
2. **Release job** (tag push only). Downloads all artifacts, stops unless all three
   platforms are there, combines the checksums into one `SHA256SUMS`, checks them with `sha256sum -c`, and publishes
   a GitHub Release with the three binaries, the three build manifests and
   `SHA256SUMS`.

> **Maintenance note:** the workflow uses `actions/upload-artifact@v4` /
> `download-artifact@v4` (the v3 versions GitHub disabled in early 2025). Keep
> these on a supported major version or the release job will fail.

### What "reproducible" means here

Each build is pinned and recorded so it can be re-run and audited:

- Runner images are pinned by name (GitHub still updates the image behind a name), Python is 3.11, and the build definition is the
  committed `upii.spec`.
- `BUILD_MANIFEST.txt` records the asset's SHA-256, the commit, the ref, the
  workflow run, the runner image and version, the Python and PyInstaller versions,
  `SOURCE_DATE_EPOCH`, `PYTHONHASHSEED`, and `pip freeze --all` (every package
  version in the build environment).

What is **not** claimed: byte-for-byte identical binaries across two builds. This
has not been verified, and dependency versions are not locked (`pyproject.toml`
uses ranges), so a later build can pick up newer packages. The manifest shows
exactly which ones were used. To rebuild a release as closely as possible: check
out the manifest's commit, use the same runner image and Python version, install
the versions from the manifest's `pip freeze` list (leave out the `upii` line, which
points at the runner's own checkout, and on Linux add
`--extra-index-url https://download.pytorch.org/whl/cpu`), then install the checkout with
`pip install --no-deps -e .` and run
`pyinstaller --clean --noconfirm upii.spec` with the same `SOURCE_DATE_EPOCH` and
`PYTHONHASHSEED`.

---

## Code signing — MANUAL STEPS (not automated)

> **Status:** CI does **not** sign anything, and no signing keys or certificates
> are stored in this repository or in GitHub secrets. Every step below is done by
> hand by the maintainer, on a machine that holds the certificate. The
> certificates are not bought yet, so these steps have **not** been run against a
> UPII binary. Check each command on the first signed release.

Signing changes the file, so its checksum changes. Order for each release:
download the CI assets → sign → verify → recompute `SHA256SUMS` → replace the
assets on the GitHub Release (`gh release upload v<version> <files> SHA256SUMS --clobber`).
Keep the build manifests as they are; they describe the unsigned build. Add a
note to the release that the binaries were signed after the build.

### macOS — codesign + notarytool (MANUAL)

Needs: an Apple Developer Program membership, a **Developer ID Application**
certificate in the login keychain, and Xcode command-line tools.

1. One-time: store notary credentials in the keychain:
   ```bash
   xcrun notarytool store-credentials "upii-notary" \
     --apple-id "<apple-id>" --team-id "<TEAMID>" --password "<app-specific-password>"
   ```
2. Sign with the hardened runtime and a secure timestamp:
   ```bash
   codesign --force --timestamp --options runtime \
     --sign "Developer ID Application: <Name> (<TEAMID>)" \
     upii-<version>-macos-arm64
   codesign --verify --strict --verbose=2 upii-<version>-macos-arm64
   ```
   A single-file PyInstaller binary unpacks its libraries into a temporary folder
   at launch. If the signed binary fails to start under the hardened runtime,
   re-sign with an entitlements file that allows
   `com.apple.security.cs.disable-library-validation`, or build on the signing
   machine with `codesign_identity` set in `upii.spec` so PyInstaller signs the
   bundled libraries as well. Record which way was used.
3. Notarize (notarytool takes a zip, dmg or pkg, not a bare binary):
   ```bash
   ditto -c -k --keepParent upii-<version>-macos-arm64 upii-<version>-macos-arm64.zip
   xcrun notarytool submit upii-<version>-macos-arm64.zip --keychain-profile "upii-notary" --wait
   xcrun notarytool log <submission-id> --keychain-profile "upii-notary"   # if it is rejected
   ```
4. A bare binary cannot be stapled (`xcrun stapler` works on app bundles, dmg and
   pkg only), so Gatekeeper checks the notarization online at first launch.
   Check on a second Mac: download the binary through a browser (so it is
   quarantined), then
   ```bash
   spctl --assess --type execute --verbose upii-<version>-macos-arm64
   ./upii-<version>-macos-arm64 doctor
   ```

### Windows — signtool (MANUAL)

Needs: an OV or EV code-signing certificate. Since June 2023 the private key must
sit on a hardware token or a cloud HSM, so signing happens on the machine or
service that holds it. `signtool` comes with the Windows SDK.

1. Sign with SHA-256 and an RFC 3161 timestamp from your certificate authority:
   ```powershell
   signtool sign /fd SHA256 /tr <CA timestamp URL> /td SHA256 /a upii-<version>-windows-x86_64.exe
   ```
   (`/a` picks the best certificate in the store; use `/sha1 <thumbprint>` to pick
   one by thumbprint.)
2. Verify:
   ```powershell
   signtool verify /pa /v upii-<version>-windows-x86_64.exe
   ```
3. Check on a clean Windows machine: download through a browser and run
   `doctor`. SmartScreen reputation builds up over time, so a new OV certificate
   can still show a warning at first.

### Linux

No platform signing. Users check `SHA256SUMS`. A detached GPG signature of
`SHA256SUMS` can be added later; it is not part of the pipeline today.
