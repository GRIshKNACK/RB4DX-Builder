"""Preflight free disk space estimation and warning dialogs for GUI PKG workflows."""
from dataclasses import dataclass
from pathlib import Path
import shutil
from PySide6.QtWidgets import QMessageBox
from ..common import ROOT

GIB = 1024 ** 3

# Conservative workspace floors (extraction + img_create temp + final output PKG)
MIN_BASE_UPDATE_MERGE_BYTES = 35 * GIB
MIN_RB4DX_STOCK_UPDATE_BYTES = 25 * GIB
MIN_RB4DX_REPACK_BYTES = 20 * GIB
MIN_DLC_MERGE_BYTES = 2 * GIB


@dataclass
class DiskSpaceCheckResult:
    ok: bool
    drive_label: str
    workspace_path: Path
    required_bytes: int
    available_bytes: int
    total_bytes: int
    shortfall_bytes: int
    message: str

    @property
    def required_gb(self) -> float:
        return self.required_bytes / GIB

    @property
    def available_gb(self) -> float:
        return self.available_bytes / GIB

    @property
    def shortfall_gb(self) -> float:
        return self.shortfall_bytes / GIB


def _path_size(path) -> int:
    if not path:
        return 0
    p = Path(path)
    try:
        if p.is_file():
            return p.stat().st_size
        if p.is_dir():
            return sum(f.stat().st_size for f in p.rglob('*') if f.is_file())
    except OSError:
        return 0
    return 0


def estimate_game_merge_required_bytes(pkgs, *, apply_rb4dx=False, deluxe_path=None) -> int:
    """Estimate workspace free bytes needed for Game Merger (Base+Update, optionally + RB4DX)."""
    pkg_total = sum(getattr(p, 'size', 0) or _path_size(getattr(p, 'path', None)) for p in (pkgs or []))
    if apply_rb4dx:
        deluxe_bytes = _path_size(deluxe_path)
        scaled = int(pkg_total * 2.8) + int(deluxe_bytes * 2.5)
    else:
        scaled = int(pkg_total * 2.3)
    return max(MIN_BASE_UPDATE_MERGE_BYTES, scaled)


def estimate_rb4dx_update_required_bytes(pkg_info, *, deluxe_path=None, asset_only_repack=False) -> int:
    """Estimate workspace free bytes needed for Tab 1 RB4DX Updater."""
    pkg_bytes = (getattr(pkg_info, 'size', 0) or _path_size(getattr(pkg_info, 'path', None))) if pkg_info else 0
    deluxe_bytes = _path_size(deluxe_path)
    if asset_only_repack:
        scaled = int(pkg_bytes * 2.1) + int(deluxe_bytes * 2.0)
        return max(MIN_RB4DX_REPACK_BYTES, scaled)
    scaled = int(pkg_bytes * 2.3) + int(deluxe_bytes * 2.5)
    return max(MIN_RB4DX_STOCK_UPDATE_BYTES, scaled)


def estimate_dlc_merge_required_bytes(items) -> int:
    """Estimate workspace free bytes needed for Tab 3 DLC Merger."""
    kept_bytes = sum(
        (getattr(it, 'size', 0) or _path_size(getattr(it, 'path', None)))
        for it in (items or [])
        if getattr(it, 'keep', True) and not getattr(it, 'error', '')
    )
    scaled = int(kept_bytes * 2.5) + GIB
    return max(MIN_DLC_MERGE_BYTES, scaled)


def _nearest_existing_path(path: Path) -> Path:
    probe = Path(path).resolve()
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return probe


def check_workspace_disk_space(required_bytes: int, *, workspace_path=None, disk_usage_fn=None) -> DiskSpaceCheckResult:
    """Compare available free space on the workspace drive against required_bytes."""
    target = Path(workspace_path) if workspace_path is not None else (ROOT / '.work')
    probe = _nearest_existing_path(target)
    usage = (disk_usage_fn or shutil.disk_usage)(str(probe))
    available = int(getattr(usage, 'free', usage[2]))
    total = int(getattr(usage, 'total', usage[0]))
    required = max(0, int(required_bytes))
    shortfall = max(0, required - available)
    ok = available >= required
    drive_label = probe.drive or str(probe)
    if ok:
        message = (
            f'Disk space OK on {drive_label}: '
            f'{available / GIB:.1f} GB available ({required / GIB:.1f} GB estimated).'
        )
    else:
        message = (
            f'Low free disk space on {drive_label}.\n\n'
            f'Estimated space required: {required / GIB:.1f} GB\n'
            f'Available free space: {available / GIB:.1f} GB '
            f'(short by {shortfall / GIB:.1f} GB)\n\n'
            'Extraction and PKG creation may fail if the workspace drive runs out of space. '
            'Free up space in Utilities → Workspace Cleanup, or choose Proceed Anyway.'
        )
    return DiskSpaceCheckResult(
        ok=ok,
        drive_label=drive_label,
        workspace_path=probe,
        required_bytes=required,
        available_bytes=available,
        total_bytes=total,
        shortfall_bytes=shortfall,
        message=message,
    )


def confirm_disk_space_or_warn(parent, result: DiskSpaceCheckResult, operation_label: str) -> bool:
    """Return True if disk space is sufficient or the user explicitly confirms Proceed Anyway."""
    if result.ok:
        return True
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Warning)
    box.setWindowTitle(f'Low Disk Space — {operation_label}')
    box.setText(f'Insufficient free disk space on {result.drive_label} for {operation_label}.')
    box.setInformativeText(result.message)
    proceed_btn = box.addButton('Proceed Anyway', QMessageBox.AcceptRole)
    cancel_btn = box.addButton('Cancel', QMessageBox.RejectRole)
    box.setDefaultButton(cancel_btn)
    box.exec()
    return box.clickedButton() == proceed_btn
