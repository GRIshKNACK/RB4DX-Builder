"""Recover original game files with complete PFSC decompression and hash them."""
from pathlib import Path
import json
import os
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def _resolve_pkgtool(config):
    configured = config.get('pkgtool')
    if configured and Path(configured).is_file():
        return Path(configured)
    local_exe = ROOT / 'bin/pkgtool/PkgTool.Local.exe'
    if local_exe.is_file():
        return local_exe
    raise RuntimeError(f'Native PkgTool.Local.exe not found (checked {configured!r} and {local_exe}).')


def main():
    assert not any((ROOT / 'staging/stock-update').glob('*.recovered')), 'Review an interrupted recovery first'
    config = json.loads((ROOT / 'config.json').read_text(encoding='utf-8'))
    pkgtool = _resolve_pkgtool(config)
    creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
    subprocess.run(
        [
            str(pkgtool), 'pkg_recovergame',
            config['update_pkg'],
            'staging/stock-update',
            'static/original-game-recovery.json',
        ],
        cwd=str(ROOT),
        check=True,
        creationflags=creation,
    )


if __name__ == '__main__':
    main()
