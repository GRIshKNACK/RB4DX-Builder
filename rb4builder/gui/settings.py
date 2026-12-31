"""Persistent local GUI settings stored in .gui-settings.json (gitignored)."""
from pathlib import Path
import json
from ..common import ROOT

SETTINGS_PATH = ROOT / '.gui-settings.json'

DEFAULTS = {
    'saved_rb4_pkg': '',
    'saved_deluxe_source': '',
    'last_game_dir': str(ROOT / 'inputs'),
    'last_deluxe_dir': str(ROOT / 'inputs'),
    'last_dlc_dir': str(ROOT / 'inputs'),
    'last_packager': str(ROOT / 'inputs/tools/orbis-pub-cmd.exe'),
    'wsl_distro': '',
    'skip_system_packages': True,
    'keep_staging_cache': False,
    'replace_existing_pkg': False,
    'apply_rb4dx_on_merge': False,
    'standalone_app': True,
    'allow_sfo_mismatch': False,
    'keep_redundant_files': False,
    'profile_id': 'us-02.21',
    'ps5_ip': '192.168.6.217',
    'ps5_port': 2121,
    'dlc_content_id': 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001',
    'dlc_pack_title': 'RB4DX Merged DLC Pack',
    'dlc_max_split_gib': 20,
    'window_geometry': '',
    'log_drawer_open': False,
    'advanced_open': False,
}


def load_settings(path=SETTINGS_PATH):
    data = dict(DEFAULTS)
    path = Path(path)
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                data.update(loaded)
        except Exception:
            pass
    return data


def save_settings(values, path=SETTINGS_PATH):
    path = Path(path)
    merged = dict(DEFAULTS)
    merged.update(values or {})
    tmp = path.with_name(path.name + '.tmp')
    tmp.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    tmp.replace(path)
    return merged
