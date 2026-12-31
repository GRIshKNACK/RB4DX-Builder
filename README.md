![RB4DX PKGDX — Rock Band 4 Deluxe Package Builder Deluxe](docs/images/banner.png)

# RB4DX PKGDX — Static PKG Builder (v0.2.0 Native Windows)

Build a self-contained, firmware-independent **Rock Band 4 Deluxe** PS4/PS5 PKG locally on **pure native Windows** (no WSL 2 or Ubuntu required) from your own decrypted game dumps — either via the **PySide6 desktop GUI** or the **PowerShell / Python CLI**.

The RB4DX plugin is compiled directly into `eboot.bin` as a **100% position-independent (PIE/GOT, ASLR-safe)** static payload with zero hardcoded PS5 firmware offsets, so no runtime PRX loader is required.

**Hardware tested on PS5 firmware 14.42** with the **latest RB4DX Nightly**, **latest `kstuff-ng`**, and **latest `ShadowMount`** (19/19 static hooks active under ASLR, existing saves preserved via `sce_sys/keystone`, zero runtime PRX required).

> **BYO Files Only**: This repository contains source code and scripts only. No game files, Deluxe assets, encryption keys, or `orbis-pub-cmd.exe` binaries are included.

---

## How It Works

```mermaid
flowchart LR
    A["BYO Inputs (inputs/)<br/>• Decrypted FPKGs (Base+Update or Merged)<br/>• Deluxe ZIP / RB4DX folder<br/>• orbis-pub-cmd.exe (3.87)"]
    B["Preflight & Anchor Validation<br/>• PKG Header + Title ID + SFO Check<br/>• Non-Reference SHA Warnings<br/>• 19 ELF Hook Anchors + SortStars"]
    C["Static Patch & Repack<br/>• Compile PIE/GOT eboot.bin (2x Reproducible)<br/>• Stage Deluxe Assets + Preserve Keystone<br/>• Build PKG via orbis-pub-cmd & Restore npbind"]
    D["Verified Output (dist/&lt;build&gt;/)<br/>• Verified PS4/PS5 PKG<br/>• build-report.json & SHA256SUMS.txt<br/>• INSTALL.txt"]

    A --> B --> C --> D
```

---

## Prerequisites (Bring Your Own Files)

### System Requirements
- **Windows 10 / 11 (64-bit)** — **no WSL 2 or Ubuntu required**.
- **Python 3.11+**, **Git for Windows**, and the **Windows .NET 8+ SDK**.
- **60–80 GiB free NTFS disk space** for staging, verification, and PKG creation.
- If you do not already have the .NET 8+ SDK installed on Windows, install it once from PowerShell and reopen your terminal:

```powershell
winget install Microsoft.DotNet.SDK.8
```

`install.ps1` / `Install.bat` automatically downloads and SHA-256-verifies portable **Windows LLVM 18.1.8** (`clang.exe`, `ld.lld.exe`, `lld-link.exe`) and the **OpenOrbis Windows toolchain**, and publishes native Windows **`PkgTool.Local.exe`** (`win-x64`) into `.cache/tools/`.

### User-Supplied Input Files (`inputs/`)

Drop your own files into `inputs/` using the layout below (all PKGs, ZIPs, and tools inside `inputs/` are ignored by Git):

```text
RB4DX-Builder/
└── inputs/
    ├── base.pkg                # Decrypted US CUSA02084 Base 01.00 FPKG (patch mode only)
    ├── update.pkg              # Decrypted US CUSA02084 Update 02.21 FPKG (or merged gd v02.21 FPKG)
    ├── RB4DX-PS4.zip           # Deluxe PS4/ShadPS4 ZIP (or extracted inputs/RB4DX/ps4/ folder)
    └── tools/
        ├── orbis-pub-cmd.exe   # User-supplied Fake PKG Tools 3.87 (keep DLLs & ext/ alongside)
        ├── orbis-pub-prx.dll
        └── ext/
```

| Input | Requirement | Default Path |
| --- | --- | --- |
| **Game FPKG(s)** | Your own **decrypted** Rock Band 4 **US (`CUSA02084`) v02.21** FPKGs: either `base.pkg` (`gd` 01.00) + `update.pkg` (`gp` 02.21), **or** a single pre-merged standalone `gd` v02.21 FPKG | `inputs/base.pkg` and `inputs/update.pkg` |
| **Deluxe Bundle** | Rock Band 4 Deluxe **PlayStation 4/ShadPS4 (Rivals/2.21)** ZIP or extracted `RB4DX/` folder ([rb4dx.milohax.org](https://rb4dx.milohax.org/downloads.html)) | `inputs/RB4DX-PS4.zip` (or `inputs/RB4DX/`) |
| **Packager Tool** | User-supplied **Fake PKG Tools 3.87** (`orbis-pub-cmd.exe`, DLLs, and `ext/` folder kept together) | `inputs/tools/orbis-pub-cmd.exe` |

> Drop-in user dumps do **not** need to match the reference SHA-256 hashes. Non-reference dump/PRX digests are recorded as explicit warnings in `build-report.json`, while structural PKG headers, Title IDs, SFO metadata, and all 19 ELF hook anchors + `SortStars` are strictly enforced.
>
> **Note on Native Windows LLVM 18.1.8 & Reference `eboot.bin` SHA-256**: Reproducible native Windows builds (`two_builds_identical: true`, full PIE/GOT static binary audit passing) compiled with portable LLVM 18.1.8 produce a deterministic `eboot.bin` SHA-256 that differs from the v0.1.x Ubuntu Clang 18.1.3 reference hash in `profiles/us-02.21-ps5-13.60.json`. That reference hash is intentionally left unchanged until the native Windows output is hardware-verified on PS5.

---

## Quickstart (One-Click Windows Launchers)

1. **Double-click `Install.bat`** once — it creates `.venv`, installs Python + PySide6 GUI dependencies, checks your Windows .NET 8+ SDK, downloads portable Windows LLVM 18.1.8 + OpenOrbis Windows tools, and publishes native Windows `PkgTool.Local.exe`.
2. **Drop your input files into `inputs/`** (your decrypted FPKG(s), `RB4DX-PS4.zip`, and `inputs/tools/orbis-pub-cmd.exe`).
3. **Double-click `Launch-GUI.bat`** to open the desktop app cleanly with no lingering console window.

<details>
<summary>PowerShell equivalent (for terminal / power users)</summary>

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File .\launch-gui.ps1
```

</details>

---

## GUI Overview

### 1. RB4DX Updater (Single Merged PKG Workflow)
Drop your pre-merged Rock Band 4 v02.21 FPKG (stock or already RB4DX-patched) and a local `RB4DX-PS4.zip` — or click **Check for Updates** to fetch the latest GitHub nightly release. Expand **Advanced** to adjust profile, `orbis-pub-cmd.exe` path, staging cache, or CLI compatibility flags (`--standalone-app`, `--allow-sfo-mismatch`, `--keep-redundant-files`).

![RB4DX Updater tab](docs/images/gui-updater.png)

### 2. Game Merger (Base + Update FPKG Pair)
Drag and drop separate PS4 Base (`gd`) and Update (`gp`) FPKGs onto either slot (smart drop routing auto-assigns them by `param.sfo`) to produce a single standalone `pkg_ps4_app` for any PS4 title — or check **Also apply RB4DX (CUSA02084 v02.21)** to build Rock Band 4 Deluxe directly from separate base and update dumps.

![Game Merger tab](docs/images/gui-merger.png)

### 3. DLC Merger (`CATEGORY=ac`)
Combine multiple Rock Band 4 / PS4 song DLC FPKGs into split or single `pkg_ps4_ac_data` packs. Duplicate song shortnames and entitlement-only keys such as the Rivals Expansion (`RBEXPANSIONPACK1`) are automatically detected and excluded while multi-GB song packs remain ready to merge.

![DLC Merger tab](docs/images/gui-dlc.png)

### 4. Utilities (PS5 FTP Check & Workspace Cleanup)
Verify live PIE/GOT hook initialization and ASLR image base from `/data/RB4DX/static.log` over FTP, and inspect or clean up `.work/`, `.cache/`, and old `dist/` folders while keeping `inputs/` unconditionally protected.

![Utilities tab](docs/images/gui-utilities.png)

---

## CLI Usage

### Standard Patch Mode (`pkg_ps4_patch` — separate Base 01.00 `gd` + Update 02.21 `gp`)

```powershell
# Preflight check only (no compilation or packaging)
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1 -CheckOnly

# Full build
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
```

### Merged Standalone Full-App Mode (`pkg_ps4_app` — single pre-merged `gd` v02.21 FPKG)

If your `inputs/update.pkg` is a pre-merged full-app FPKG (`CATEGORY=gd`, `VERSION=02.21`):

```powershell
# PowerShell wrapper
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1 -StandaloneApp

# Or directly via Python CLI (with explicit SFO/path flags if needed)
.\.venv\Scripts\python.exe builder.py build --standalone-app --update "inputs\update.pkg" --deluxe "inputs\RB4DX-PS4.zip"
```

If you are testing an atypical SFO layout in patch or standalone mode, you can also pass `--allow-sfo-mismatch` and/or `--keep-redundant-files` (or `-AllowSfoMismatch` / `-KeepRedundantFiles` in `build.ps1`).

Completed packages are published to `dist/<build-id>/` alongside `build-report.json`, `SHA256SUMS.txt`, and `INSTALL.txt`.

---

## Compatibility

| Target / Input | Status | Notes |
| --- | --- | --- |
| **Rock Band 4 US (`CUSA02084`) v02.21** (decrypted FPKG, Base+Update or Merged Standalone) | **Verified** | Firmware-independent PIE/GOT static hooks; verified on **PS5 14.42** with the **latest RB4DX Nightly**, **latest `kstuff-ng`**, and **latest `ShadowMount`** (ASLR-safe, preserves `sce_sys/keystone` for existing saves and `npbind.dat`/trophies). |
| **Rock Band 4 EU (`CUSA02901`) v02.21** (decrypted FPKG) | **Experimental / Anchor-Gated** | Accepted by preflight and packaging with an edition warning; strictly gated by ELF text cave, RW tail, 19 hook prologue anchors, and `SortStars` validation before compilation. |
| **Encrypted Retail PSN PKGs & Delta Patches (`-DP`)** | **Unsupported** | Cannot be decrypted with the fake-PKG zero passcode (`fake key valid: False` / `Invalid PFS superblock`). Decrypted FPKGs are required. |
| **Other PS4 Titles (Base `gd` + Update `gp` FPKGs)** | **Supported (Merger Only)** | Use **Tab 2 — Game Merger** without RB4DX binary patching. |

---

## Troubleshooting & Bug Reports

| Symptom | Fix |
| --- | --- |
| **`CATEGORY='gd'` / merged full-app error in default patch mode** | Re-run with `--standalone-app --allow-sfo-mismatch` (`-StandaloneApp` in `build.ps1`) or enable **Standalone App** in the GUI. |
| **`Encrypted retail PSN PKG or delta patch (-DP) detected`** | Replace your retail/delta PKG with a decrypted FPKG (zero passcode). |
| **`Windows .NET 8+ SDK is required`** | Run `winget install Microsoft.DotNet.SDK.8` in PowerShell, reopen PowerShell, then re-run `.\install.ps1`. |
| **Non-reference SHA-256 warnings** | Expected for drop-in dumps and newer Deluxe nightlies — these are non-fatal warnings logged in `build-report.json`. |
| **Missing or unsupported `orbis-pub-cmd.exe`** | Extract the complete Fake PKG Tools 3.87 archive (including DLLs and `ext/`) into `inputs/tools/`. |

**Opening a GitHub issue?** Please attach the generated `dist/<build-id>/build-report.json` (or `.work/<build-id>/build-state.json` and the failing log from `.work/<build-id>/logs/`) so we can diagnose the exact inputs, warnings, and stage without needing your game files.

---

## Credits & Acknowledgments

Independent, unofficial community project. Licensed under the [MIT License](LICENSE); see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for upstream component licenses and attributions:

- **[GonzaloAndrade/rb4dx-pkg-builder](https://github.com/GonzaloAndrade/rb4dx-pkg-builder)** — original static RB4DX PKG builder architecture
- **[LlysiX/RB4DX-Plugin](https://github.com/LlysiX/RB4DX-Plugin)** — Rock Band 4 Deluxe plugin source
- **[MiloHax / Rock Band 4 Deluxe](https://rb4dx.milohax.org/)** — Rock Band 4 Deluxe mod and nightly assets
- **[maxton/LibOrbisPkg](https://github.com/maxton/LibOrbisPkg)** — PS4 PKG inspection and extraction library
- **[OpenOrbis PS4 Toolchain](https://github.com/OpenOrbis/OpenOrbis-PS4-Toolchain)** — PS4 toolchain headers and sysroot
- **[PySide6 / Qt for Python](https://doc.qt.io/qtforpython-6/)** — desktop GUI framework
