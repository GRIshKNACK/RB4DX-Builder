"""PKG param.sfo inspection, role classification, and RB4DX profile compatibility checks."""
from dataclasses import dataclass, field
from pathlib import Path
import struct
from ..common import profile as load_default_profile
from ..inputs import read_pkg_sfo

PROFILES = {
    'us-02.21': {
        'id': 'us-02.21',
        'label': 'US — Rock Band 4 (CUSA02084 v02.21) [Verified PIE/GOT]',
        'title_id': 'CUSA02084',
        'content_id': 'UP8802-CUSA02084_00-ROCKBAND4PS40000',
        'app_version': '02.21',
        'base_version': '01.00',
        'supported': True,
    },
    'eu-02.21': {
        'id': 'eu-02.21',
        'label': 'EU — Rock Band 4 (CUSA02901 v02.21) [Experimental — Anchor-Gated]',
        'title_id': 'CUSA02901',
        'content_id': 'EP8802-CUSA02901_00-ROCKBAND4PS40000',
        'app_version': '02.21',
        'base_version': '01.00',
        'supported': True,
        'experimental': True,
    },
}

BUILD_MODES = (
    ('rb4dx_standalone', 'RB4DX Standalone App (pkg_ps4_app)'),
    ('rb4dx_patch', 'RB4DX Update Patch (pkg_ps4_patch)'),
    ('universal_merge', 'Universal Base + Update Merger (no mod)'),
)


@dataclass
class PkgInfo:
    path: Path
    size: int
    content_id: str = ''
    title_id: str = ''
    title: str = ''
    category: str = ''
    app_ver: str = ''
    version: str = ''
    role: str = 'unknown'  # 'standalone_merged', 'base', 'update', 'dlc', 'unknown'
    rb4dx_kind: str = ''   # '', 'stock_merged', 'rb4dx_patched'
    sfo: dict = field(default_factory=dict)
    error: str = ''

    @property
    def effective_version(self):
        if self.role == 'update':
            return self.app_ver or self.version or ''
        if self.version and self.version != '01.00':
            return self.version
        return self.app_ver or self.version or ''

    @property
    def size_gib(self):
        return self.size / (1024 ** 3)


@dataclass
class PairClassification:
    kind: str  # 'empty', 'standalone_single', 'base_and_update', 'base_and_remaster', 'invalid'
    base_pkg: PkgInfo | None = None
    update_pkg: PkgInfo | None = None
    standalone_pkg: PkgInfo | None = None
    error: str = ''


def _version_tuple(ver):
    parts = []
    for token in str(ver or '').strip().split('.'):
        try:
            parts.append(int(token))
        except ValueError:
            parts.append(0)
    return tuple(parts) if parts else (0,)


@dataclass
class CompatibilityResult:
    level: str  # 'ok', 'warn', 'block', 'idle'
    badge: str
    detail: str


def classify_sfo_role(sfo):
    """Classify a PS4 PKG from its parsed param.sfo dictionary."""
    if not sfo:
        return 'unknown'
    category = (sfo.get('CATEGORY') or '').strip().lower()
    app_ver = (sfo.get('APP_VER') or '').strip()
    version = (sfo.get('VERSION') or '').strip()
    if category == 'ac':
        return 'dlc'
    if category == 'gp':
        return 'update'
    if category == 'gd':
        # Merged full-app repacks have CATEGORY=gd with VERSION > 01.00 (or APP_VER > 01.00)
        if (version and version != '01.00') or (app_ver and app_ver != '01.00'):
            return 'standalone_merged'
        return 'base'
    return 'unknown'


def inspect_pkg_file(path):
    """Read header Content ID and param.sfo from a PS4 PKG without extracting."""
    path = Path(path)
    if not path.is_file():
        return PkgInfo(path=path, size=0, error=f'File not found: {path}')
    size = path.stat().st_size
    try:
        with path.open('rb') as stream:
            header = stream.read(0x80)
        if len(header) < 0x64 or header[:4] != b'\x7fCNT':
            return PkgInfo(path=path, size=size, error='Not a valid PS4 PKG (missing \\x7fCNT header).')
        hdr_content_id = header[0x40:0x64].split(b'\x00', 1)[0].decode('ascii', errors='replace')
        sfo = read_pkg_sfo(path) or {}
    except OSError as exc:
        return PkgInfo(path=path, size=size, error=str(exc))

    role = classify_sfo_role(sfo)
    info = PkgInfo(
        path=path,
        size=size,
        content_id=sfo.get('CONTENT_ID') or hdr_content_id,
        title_id=sfo.get('TITLE_ID') or (hdr_content_id[7:16] if len(hdr_content_id) >= 16 else ''),
        title=sfo.get('TITLE') or '',
        category=sfo.get('CATEGORY') or '',
        app_ver=sfo.get('APP_VER') or '',
        version=sfo.get('VERSION') or '',
        role=role,
        sfo=sfo,
        error='' if sfo else 'PKG header is valid, but param.sfo could not be parsed.',
    )
    if not info.error and info.role == 'standalone_merged':
        info.rb4dx_kind = detect_rb4dx_pkg_kind(info)
    return info


def classify_rb4dx_pkg_from_files(pkg_info, file_paths):
    """Classify a standalone gd v02.21 PKG as already-patched RB4DX vs. stock merged from its file list."""
    if pkg_info is None or pkg_info.error or pkg_info.role != 'standalone_merged':
        return ''
    for entry in (file_paths or []):
        norm = str(entry).replace('\\', '/').lstrip('/').lower()
        if norm.startswith('rb4dx/'):
            return 'rb4dx_patched'
    return 'stock_merged'


def detect_rb4dx_pkg_kind(pkg_info, packager=None):
    """Fast non-destructive detection of whether a standalone gd PKG is stock-merged or already RB4DX-patched."""
    if pkg_info is None or pkg_info.error or pkg_info.role != 'standalone_merged':
        return ''
    # 1. Fast check: sibling build-report.json produced by RB4DX-Builder
    report_path = pkg_info.path.parent / 'build-report.json'
    if report_path.is_file():
        try:
            import json
            rep = json.loads(report_path.read_text(encoding='utf-8'))
            pkg_meta = rep.get('package') or {}
            if pkg_meta.get('output_name') == pkg_info.path.name and rep.get('executable', {}).get('output_sha256'):
                return 'rb4dx_patched'
        except Exception:
            pass
    # 2. Fast file-list probe via orbis-pub-cmd.exe (when available)
    import os
    import subprocess
    from ..common import ROOT
    tool = Path(packager) if packager else (ROOT / 'inputs/tools/orbis-pub-cmd.exe')
    if tool.is_file() and pkg_info.path.is_file():
        try:
            creation = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
            res = subprocess.run(
                [str(tool), 'img_file_list', '--passcode', '0' * 32, str(pkg_info.path)],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors='replace',
                timeout=15, creationflags=creation,
            )
            if res.returncode == 0 and res.stdout:
                lines = [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]
                if any('rb4dx/' in ln.lower() for ln in lines):
                    return 'rb4dx_patched'
                return 'stock_merged'
        except Exception:
            pass
    # 3. Fallback: unmodified standalone merged PKG
    return 'stock_merged'


def can_safely_replace_in_place(pkg_info):
    """Allow atomic in-place overwrite ONLY when input is an already-patched RB4DX PKG (never stock)."""
    if pkg_info is None or pkg_info.error:
        return False, 'Select an already-patched RB4DX PKG to enable in-place replacement.'
    if pkg_info.rb4dx_kind == 'rb4dx_patched':
        return True, 'Replaces the existing RB4DX PKG atomically only after full verification succeeds.'
    return False, 'Disabled for stock unpatched PKG to protect your clean stock backup.'


def classify_game_pkgs(pkgs):
    """Auto-detect whether 1 or 2 dropped PKGs form a standalone app or Base + Update pair."""
    valid = [p for p in pkgs if p is not None]
    if not valid:
        return PairClassification(kind='empty')
    for p in valid:
        if p.error:
            return PairClassification(kind='invalid', error=f'{p.path.name}: {p.error}')
        if p.role == 'dlc':
            return PairClassification(
                kind='invalid',
                error=f'{p.path.name} is a DLC package (CATEGORY=ac). Drop DLC packages on Tab 2 (DLC Merger).',
            )
    if len(valid) == 1:
        p = valid[0]
        if p.role in ('standalone_merged', 'base'):
            return PairClassification(kind='standalone_single', standalone_pkg=p)
        if p.role == 'update':
            return PairClassification(
                kind='invalid',
                error=f'{p.path.name} is an update patch (CATEGORY=gp, v{p.effective_version}). Also drop the matching Base (CATEGORY=gd) PKG.',
            )
        return PairClassification(kind='invalid', error=f'Unrecognized PKG category: {p.category!r}.')
    if len(valid) == 2:
        a, b = valid
        if a.path.resolve() == b.path.resolve():
            return PairClassification(kind='invalid', error='Both slots point to the same PKG file.')
        if a.title_id and b.title_id and a.title_id != b.title_id:
            return PairClassification(
                kind='invalid',
                error=f'Title ID mismatch: {a.path.name} ({a.title_id}) vs {b.path.name} ({b.title_id}).',
            )
        bases = [p for p in (a, b) if p.role in ('base', 'standalone_merged')]
        updates = [p for p in (a, b) if p.role == 'update']
        if len(bases) == 1 and len(updates) == 1:
            return PairClassification(kind='base_and_update', base_pkg=bases[0], update_pkg=updates[0])
        if len(bases) == 2:
            va, vb = _version_tuple(bases[0].effective_version), _version_tuple(bases[1].effective_version)
            if va != vb:
                low, high = (bases[0], bases[1]) if va < vb else (bases[1], bases[0])
                return PairClassification(kind='base_and_remaster', base_pkg=low, update_pkg=high)
        return PairClassification(
            kind='invalid',
            error='Expected one Base (CATEGORY=gd) PKG and one Update (CATEGORY=gp or higher-version gd remaster) PKG.',
        )
    return PairClassification(kind='invalid', error='Provide either 1 merged PKG or 1 Base + 1 Update PKG pair.')


def resolve_profile_for_pkgs(pkgs, fallback='us-02.21'):
    """Auto-select a matching supported RB4DX profile from loaded PKGs' Title IDs."""
    for pkg in (pkgs or []):
        if pkg is None or pkg.error or not pkg.title_id:
            continue
        tid = pkg.title_id.strip().upper()
        for key, prof in PROFILES.items():
            if prof.get('supported') and prof.get('title_id', '').upper() == tid:
                return key
    return fallback if fallback in PROFILES else 'us-02.21'


def evaluate_compatibility(mode, pkgs, profile_id='us-02.21'):
    """Return UI compatibility badge state for the chosen build mode, profile, and dropped PKGs."""
    if profile_id is None or profile_id == 'auto':
        profile_id = resolve_profile_for_pkgs(pkgs)
    pair = classify_game_pkgs(pkgs)
    if pair.kind == 'empty':
        return CompatibilityResult('idle', 'Awaiting Game PKG(s)', 'Drop a merged PKG or a Base + Update PKG pair to inspect.')
    if pair.kind == 'invalid':
        return CompatibilityResult('block', 'Incompatible Input', pair.error)

    if mode == 'universal_merge':
        if pair.kind == 'base_and_remaster':
            u = pair.update_pkg
            return CompatibilityResult(
                'block',
                f'Already Merged (gd v{u.effective_version})',
                f'{u.path.name} is already a standalone full-app remaster (CATEGORY=gd). Universal Merger expects a CATEGORY=gp update patch.',
            )
        if pair.kind != 'base_and_update':
            return CompatibilityResult(
                'block',
                'Needs Base + Update Pair',
                'Universal Merger requires both a Base (CATEGORY=gd) PKG and an Update (CATEGORY=gp) PKG.',
            )
        b, u = pair.base_pkg, pair.update_pkg
        return CompatibilityResult(
            'ok',
            f'Universal Merge Ready ({b.title_id} → v{u.app_ver or u.version})',
            f'Merges {b.path.name} (gd) + {u.path.name} (gp) into a standalone pkg_ps4_app with no binary patching.',
        )

    prof = PROFILES.get(profile_id)
    if not prof:
        return CompatibilityResult('block', 'Unknown Profile', f'Profile {profile_id!r} is not registered.')
    if not prof['supported']:
        return CompatibilityResult(
            'block',
            f'{prof["title_id"]} Not Yet Supported',
            f'Profile {prof["label"]} is reserved for future support. Use US CUSA02084 v02.21 for RB4DX builds, or switch to Universal Merger.',
        )

    target_tid = prof['title_id']
    target_ver = prof['app_version']
    is_experimental = bool(prof.get('experimental'))

    if mode == 'rb4dx_standalone':
        if pair.kind == 'standalone_single':
            p = pair.standalone_pkg
            if p.title_id != target_tid:
                return CompatibilityResult(
                    'block',
                    f'Unsupported Title ID ({p.title_id})',
                    f'RB4DX requires {target_tid} v{target_ver}. Switch to Universal Merger for other PS4 titles.',
                )
            if p.version != target_ver and p.app_ver != target_ver:
                return CompatibilityResult(
                    'block',
                    f'Unsupported Version ({p.effective_version})',
                    f'RB4DX static hooks require {target_tid} v{target_ver} (found APP_VER={p.app_ver}, VERSION={p.version}).',
                )
            if is_experimental:
                return CompatibilityResult(
                    'warn',
                    f'Experimental Profile ({target_tid} v{target_ver} Standalone)',
                    'EU CUSA02901 builds are experimental and strictly gated by ELF patch-anchor validation.',
                )
            return CompatibilityResult(
                'ok',
                f'Verified RB4DX Profile ({target_tid} v{target_ver} Standalone)',
                'Pre-merged gd/02.21 full-app detected. Builds firmware-independent PIE/GOT standalone pkg_ps4_app.',
            )
        if pair.kind == 'base_and_remaster':
            b, u = pair.base_pkg, pair.update_pkg
            if b.title_id != target_tid or u.title_id != target_tid:
                return CompatibilityResult('block', f'Unsupported Title ID ({u.title_id})', f'RB4DX requires {target_tid} v{target_ver}.')
            if u.effective_version != target_ver:
                return CompatibilityResult(
                    'block',
                    f'Unsupported Version ({u.effective_version})',
                    f'RB4DX static hooks require {target_tid} v{target_ver}.',
                )
            return CompatibilityResult(
                'ok',
                f'Verified RB4DX Profile ({target_tid} v{target_ver} Standalone)',
                f'Standalone v{target_ver} remaster (gd) in Update slot — builds directly as standalone pkg_ps4_app (can also be used alone in Base / Standalone).',
            )
        # Base + Update pair -> merged standalone RB4DX app
        b, u = pair.base_pkg, pair.update_pkg
        if b.title_id != target_tid or u.title_id != target_tid:
            return CompatibilityResult(
                'block',
                f'Unsupported Title ID ({b.title_id})',
                f'RB4DX requires {target_tid} v{target_ver}.',
            )
        if u.app_ver != target_ver and u.version != target_ver:
            return CompatibilityResult(
                'block',
                f'Unsupported Update Version ({u.effective_version})',
                f'RB4DX static hooks require update v{target_ver} (found APP_VER={u.app_ver}, VERSION={u.version}).',
            )
        return CompatibilityResult(
            'ok',
            f'Verified RB4DX Profile ({target_tid} Base + v{target_ver} → Standalone)',
            'Will merge Base (gd) + Update (gp) + PIE/GOT static eboot.bin + Deluxe assets into one standalone pkg_ps4_app.',
        )

    if mode == 'rb4dx_patch':
        if pair.kind == 'base_and_remaster':
            b, u = pair.base_pkg, pair.update_pkg
            if b.title_id != target_tid or u.title_id != target_tid:
                return CompatibilityResult('block', f'Unsupported Title ID ({b.title_id})', f'RB4DX patch mode requires {target_tid}.')
            if u.effective_version != target_ver:
                return CompatibilityResult('block', f'Unsupported Update Version ({u.effective_version})', f'RB4DX patch mode requires v{target_ver}.')
            return CompatibilityResult(
                'warn',
                f'Remaster in Update Slot ({target_tid} gd v{target_ver})',
                f'Update slot holds a pre-merged gd v{target_ver} remaster; passes --allow-sfo-mismatch in Patch mode (RB4DX Standalone App mode is recommended).',
            )
        if pair.kind != 'base_and_update':
            return CompatibilityResult(
                'block',
                'Patch Mode Needs Base + Update',
                'RB4DX Update Patch (pkg_ps4_patch) requires Base 01.00 (gd) + Update 02.21 (gp). For a single merged PKG, select RB4DX Standalone App.',
            )
        b, u = pair.base_pkg, pair.update_pkg
        if b.title_id != target_tid or u.title_id != target_tid:
            return CompatibilityResult('block', f'Unsupported Title ID ({b.title_id})', f'RB4DX patch mode requires {target_tid}.')
        if u.app_ver != target_ver and u.version != target_ver:
            return CompatibilityResult('block', f'Unsupported Update Version ({u.effective_version})', f'RB4DX patch mode requires update v{target_ver}.')
        if b.role == 'standalone_merged':
            return CompatibilityResult(
                'warn',
                f'Merged Base Warning ({target_tid})',
                'Base PKG has VERSION > 01.00; patch mode will enable --keep-redundant-files to avoid stripping shared files.',
            )
        return CompatibilityResult(
            'ok',
            f'Verified Patch Profile ({target_tid} 01.00 + v{target_ver})',
            'Standard pkg_ps4_patch mode ready.',
        )

    return CompatibilityResult('block', 'Unknown Mode', f'Unsupported mode: {mode}')


def pinned_plugin_commit():
    return load_default_profile()['plugin_commit']


def format_pkg_summary(pkg):
    """Compact one-line summary for a drop slot, e.g. 'CUSA02084 · v02.21 · 10.47 GiB · Stock Merged'."""
    if pkg is None:
        return ''
    if pkg.error:
        return f'Invalid PKG: {pkg.error}'
    ver = pkg.effective_version or '?'
    cat = pkg.category or '?'
    tid = pkg.title_id or '?'
    if pkg.rb4dx_kind == 'rb4dx_patched':
        return f'{tid} · v{ver} · {pkg.size_gib:.2f} GiB · RB4DX Patched'
    if pkg.rb4dx_kind == 'stock_merged':
        return f'{tid} · v{ver} · {pkg.size_gib:.2f} GiB · Stock Merged'
    return f'{tid} · {cat} · v{ver} · {pkg.size_gib:.2f} GiB'


def route_dropped_game_pkgs(current_base, current_update, dropped_pkgs, target_slot='auto'):
    """Smart two-slot router for Base (gd) + Update (gp or higher-version gd remaster) drag-and-drop.

    - Dropping a gp Update PKG onto either slot always populates Update without touching Base.
    - Dropping a higher-version gd remaster explicitly onto Update when a lower-version gd Base is
      already loaded places it in Update with a concise inline hint.
    - Dropping a gd PKG onto Update when Base is empty (or lower/equal version) routes it to Base /
      Standalone with a clear status message explaining why.
    - Dropping two PKGs together auto-assigns Base (gd / lower ver) and Update (gp / higher ver).
    """
    new_base = current_base
    new_update = current_update
    notes = []

    items = [p for p in (dropped_pkgs or []) if p is not None]
    if not items:
        return new_base, new_update, ''

    valid = []
    for p in items:
        if p.error:
            notes.append(f'{p.path.name}: {p.error}')
            continue
        if p.role == 'dlc':
            notes.append(f'{p.path.name} is a DLC package (ac) — drop it on the DLC Merger tab.')
            continue
        valid.append(p)

    if not valid:
        return new_base, new_update, ' '.join(notes)

    if len(valid) >= 2:
        gd_pkgs = [p for p in valid if p.role in ('base', 'standalone_merged')]
        gp_pkgs = [p for p in valid if p.role == 'update']
        if gd_pkgs and gp_pkgs:
            new_base = gd_pkgs[0]
            new_update = gp_pkgs[0]
        elif len(gd_pkgs) >= 2:
            a, b = gd_pkgs[0], gd_pkgs[1]
            va, vb = _version_tuple(a.effective_version), _version_tuple(b.effective_version)
            if va != vb:
                low, high = (a, b) if va < vb else (b, a)
                new_base = low
                new_update = high
                notes.append(
                    f'Standalone v{high.effective_version} remaster (gd) — can also be used alone in Base / Standalone.'
                )
            else:
                new_base = a
                notes.append('Both dropped PKGs are Base (gd) with the same version; loaded the first into Base / Standalone.')
        elif gp_pkgs:
            new_update = gp_pkgs[0]
            notes.append('Loaded Update (gp) into the Update slot; also drop a Base (gd) PKG.')
        else:
            notes.append('Dropped files are neither Base (gd) nor Update (gp) PKGs.')
        return new_base, new_update, ' '.join(notes)

    pkg = valid[0]
    if pkg.role == 'update':
        new_update = pkg
        if target_slot == 'base' and new_base is not None:
            notes.append(f'Detected Update (gp) — routed {pkg.path.name} to the Update slot.')
    elif pkg.role in ('base', 'standalone_merged'):
        if target_slot == 'update':
            if (current_base is not None
                    and _version_tuple(pkg.effective_version) > _version_tuple(current_base.effective_version)):
                new_update = pkg
                notes.append(
                    f'Standalone v{pkg.effective_version} remaster (gd) — can also be used alone in Base / Standalone.'
                )
            else:
                new_base = pkg
                notes.append('Loaded into Base / Standalone (CATEGORY=gd).')
        else:
            new_base = pkg
    else:
        if target_slot == 'update':
            new_update = pkg
        else:
            new_base = pkg
    return new_base, new_update, ' '.join(notes)

