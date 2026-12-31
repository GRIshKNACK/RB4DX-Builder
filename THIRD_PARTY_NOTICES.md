# Third-Party Notices

This repository distributes **source code and build scripts only**. No third-party binaries, game dumps, Sony SDK tools, encryption keys, or copyrighted assets are vendored in this repository.

The tools and libraries listed below are fetched automatically during setup (`.\install.ps1` / `builder.py setup`) or supplied directly by the user at runtime, and remain subject to their respective licenses and copyright holders.

## Fetched / Dynamically Installed Components

### RB4DX-Plugin
- **Upstream**: <https://github.com/LlysiX/RB4DX-Plugin>
- **Pinned commit**: `93a2962eaccb81a524b1b9f93c5d5172286d099e`
- **License**: LGPL-2.1-or-later
- **Usage**: Cloned into `.cache/plugin/` during setup and compiled locally via the static PIE/GOT adapters in `core/`.

### LibOrbisPkg
- **Upstream**: <https://github.com/maxton/LibOrbisPkg>
- **Pinned commit**: `643477263b2644e0803e0f58b8726ea4e3f3b7d4`
- **License**: LGPL-3.0
- **Usage**: Cloned into `.cache/liborbispkg/`, patched locally using `patches/liborbispkg.patch`, and built from source with .NET 8 inside WSL to produce `.cache/pkgtool/PkgTool.Local.dll`.

### OpenOrbis PS4 Toolchain
- **Upstream**: <https://github.com/OpenOrbis/OpenOrbis-PS4-Toolchain>
- **Pinned headers commit**: `0a1aaf9dd4a92695538bdeb09fb056d06dd11725`
- **Pinned sysroot release**: `v0.5.4` (`toolchain-llvm-18.tar.gz`)
- **License**: GPL-3.0 / MIT / BSD (see upstream repository for per-file notices)
- **Usage**: Downloaded into `.cache/openorbis/` and `.cache/oo-sdk/` solely for C/system headers used when compiling the static payload.

### PySide6 (Qt for Python)
- **Upstream**: <https://doc.qt.io/qtforpython-6/>
- **License**: LGPL-3.0 (The Qt Company)
- **Usage**: Installed dynamically via `pip` into `.venv` from `requirements-gui.txt` for the desktop GUI (`gui.py` / `rb4builder/gui/`). Not vendored in this repository.

### Python & Build Toolchain Dependencies
- **Capstone** (`capstone==5.0.9`, BSD) and **pyelftools** (`pyelftools==0.33`, Public Domain): installed via `pip` into `.venv` from `requirements.txt` for ELF/disassembly inspection and static binary auditing.
- **LLVM / Clang 18 / LLD 18** (Apache-2.0 with LLVM Exception) and **.NET 8 SDK** (MIT): installed via Ubuntu `apt` inside WSL 2.

## Upstream Foundation & User-Supplied Files

- **GonzaloAndrade/rb4dx-pkg-builder**: Original static builder architecture (LGPL-3.0-or-later; see `LICENSE-GPL-3.0.txt` and `THIRD_PARTY.md` for historical notices).
- **Rock Band 4 Deluxe / MiloHax** (<https://rb4dx.milohax.org/>): Deluxe game assets are supplied by the user (either downloaded locally or selected via the GUI Nightly checker) and are never distributed in this repository.
- **User-supplied `orbis-pub-cmd.exe` and PS4 FPKGs**: Provided locally by the user under `inputs/` and ignored by Git.
