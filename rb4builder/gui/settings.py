"""Persistent local GUI settings with self-contained portable mode support."""
from pathlib import Path
import json
import os
from ..common import ROOT, is_portable_mode

NON_PERSISTED_KEYS = frozenset({
    'lan_ftp_password',
    'ftp_password',
    'password',
})


def resolve_settings_path(app_root=None, *, env=None, platform_name=None):
    """Resolve GUI settings JSON path.

    Precedence:
      1. Portable mode (`.portable` marker next to app_root or RB4DX_PORTABLE_CACHE=1) -> `<app_root>/settings.json`
      2. Existing legacy `<app_root>/.gui-settings.json` -> preserve existing checkout settings
      3. Non-portable Windows -> `%LocalAppData%/RB4DX-PKGDX/settings.json`
      4. Fallback -> `<app_root>/.gui-settings.json`
    """
    base = Path(app_root) if app_root is not None else ROOT
    environ = env if env is not None else os.environ
    plat = platform_name if platform_name is not None else os.name

    if is_portable_mode(base, env=environ):
        return base / 'settings.json'

    legacy = base / '.gui-settings.json'
    if legacy.is_file():
        return legacy

    if plat == 'nt':
        local_app_data = str(environ.get('LOCALAPPDATA', '')).strip()
        if local_app_data:
            return Path(local_app_data) / 'RB4DX-PKGDX' / 'settings.json'

    return legacy


SETTINGS_PATH = resolve_settings_path(ROOT)

DEFAULTS = {
    'saved_rb4_pkg': '',
    'saved_deluxe_source': '',
    'last_game_dir': str(ROOT / 'inputs'),
    'last_deluxe_dir': str(ROOT / 'inputs'),
    'last_dlc_dir': str(ROOT / 'inputs'),
    'last_packager': str(ROOT / 'inputs/tools/orbis-pub-cmd.exe'),
    'keep_staging_cache': False,
    'replace_existing_pkg': False,
    'apply_rb4dx_on_merge': False,
    'standalone_app': True,
    'allow_sfo_mismatch': False,
    'keep_redundant_files': False,
    'profile_id': 'us-02.21',
    'ps5_ip': '192.168.6.217',
    'ps5_port': 2121,
    'lan_console_ip': '',
    'lan_ftp_port': 2121,
    'lan_ftp_dir': '/data/pkg/',
    'lan_http_port': 8088,
    'lan_rpi_port': 12800,
    'lan_transfer_mode': 'direct',
    'lan_console_target': 'auto',
    'lan_auto_load_latest_build': True,
    'rb4dx_auto_check_nightly': False,
    'rb4dx_sync_mode': 'auto',
    'rb4dx_last_synced_tag': '',
    'rb4dx_last_synced_published_at': '',
    'dlc_content_id': 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001',
    'dlc_last_built_content_id': '',
    'dlc_pack_title': 'RB4DX Merged DLC Pack',
    'dlc_max_split_gib': 20,
    'window_geometry': '',
    'log_drawer_open': False,
    'advanced_open': False,
}


def load_settings(path=None, *, app_root=None, env=None, platform_name=None):
    data = dict(DEFAULTS)
    target = Path(path) if path is not None else resolve_settings_path(
        app_root, env=env, platform_name=platform_name,
    )
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                for key in NON_PERSISTED_KEYS:
                    loaded.pop(key, None)
                data.update(loaded)
        except Exception:
            pass
    return data


def save_settings(values, path=None, *, app_root=None, env=None, platform_name=None):
    target = Path(path) if path is not None else resolve_settings_path(
        app_root, env=env, platform_name=platform_name,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    merged = dict(DEFAULTS)
    merged.update(values or {})
    for key in NON_PERSISTED_KEYS:
        merged.pop(key, None)
    tmp = target.with_name(target.name + '.tmp')
    tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    tmp.replace(target)
    return merged
