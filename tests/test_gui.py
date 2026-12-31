"""Unit tests for GUI PKG role detection, GitHub nightly/plugin updater, DLC filtering, and workspace safety."""
from pathlib import Path
import shutil
import struct
import tempfile
import unittest

from rb4builder.inputs import parse_sfo_bytes
from rb4builder.gui.console_utils import delete_workspace_items, scan_workspace_cleanup
from rb4builder.gui.dlc import (
    build_ac_sfo_bytes, classify_dlc_entries, increment_content_id,
    parse_img_file_list_output, plan_dlc_batches, resolve_dlc_duplicates,
)
from rb4builder.gui.inspector import (
    can_safely_replace_in_place, classify_game_pkgs, classify_rb4dx_pkg_from_files,
    classify_sfo_role, detect_rb4dx_pkg_kind, evaluate_compatibility,
    format_pkg_summary, inspect_pkg_file, route_dropped_game_pkgs,
)
from rb4builder.gui.settings import DEFAULTS, load_settings, save_settings
from rb4builder.gui.universal import (
    atomic_replace_pkg_after_verify, build_cli_command, get_compiled_eboot_cache,
    run_rb4dx_updater_task, save_compiled_eboot_cache,
)
from rb4builder.gui.updater import (
    CANONICAL_PS4_URL, check_github_updates, parse_nightly_release,
    parse_plugin_commit,
)


def _make_sfo(fields):
    items = sorted((k, v.encode('utf-8') + b'\x00') for k, v in fields.items())
    key_table = bytearray()
    val_table = bytearray()
    index = bytearray()
    for name, raw in items:
        k_off = len(key_table)
        key_table.extend(name.encode('ascii') + b'\x00')
        while len(val_table) % 4:
            val_table.append(0)
        v_off = len(val_table)
        max_len = ((len(raw) + 3) // 4) * 4
        val_table.extend(raw.ljust(max_len, b'\x00'))
        index.extend(struct.pack('<HHIII', k_off, 0x0204, len(raw), max_len, v_off))
    keys_off = 20 + len(index)
    while (keys_off + len(key_table)) % 4:
        key_table.append(0)
    vals_off = keys_off + len(key_table)
    hdr = struct.pack('<4sIIII', b'\x00PSF', 0x00000101, keys_off, vals_off, len(items))
    return bytes(hdr + index + key_table + val_table)


def _write_fake_pkg(path, content_id, sfo_fields, extra_bytes=0):
    sfo = _make_sfo({'CONTENT_ID': content_id, **sfo_fields})
    table_off = 0x100
    sfo_off = 0x200
    buf = bytearray(max(sfo_off + len(sfo), 0x440) + extra_bytes)
    buf[0:4] = b'\x7fCNT'
    struct.pack_into('>I', buf, 0x10, 1)
    struct.pack_into('>I', buf, 0x18, table_off)
    cid_bytes = content_id.encode('ascii')[:36]
    buf[0x40:0x40 + len(cid_bytes)] = cid_bytes
    struct.pack_into('>IIIIII', buf, table_off, 0x1000, 0, 0, 0, sfo_off, len(sfo))
    buf[sfo_off:sfo_off + len(sfo)] = sfo
    Path(path).write_bytes(buf)
    return Path(path)


class GuiInspectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rb4dx-gui-test-'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_sfo_role_detection_for_standalone_base_update_and_dlc(self):
        self.assertEqual(classify_sfo_role({'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'}), 'standalone_merged')
        self.assertEqual(classify_sfo_role({'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'}), 'base')
        self.assertEqual(classify_sfo_role({'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'}), 'update')
        self.assertEqual(classify_sfo_role({'CATEGORY': 'ac', 'VERSION': '01.00'}), 'dlc')
        self.assertEqual(classify_sfo_role({}), 'unknown')

    def test_pkg_pair_classification_and_compatibility_badges(self):
        cid_us = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        merged = _write_fake_pkg(
            self.tmp / 'merged.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
        )
        base = _write_fake_pkg(
            self.tmp / 'base.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        )
        upd = _write_fake_pkg(
            self.tmp / 'update.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        )
        other_base = _write_fake_pkg(
            self.tmp / 'other_base.pkg', 'UP0001-CUSA99999_00-OTHERGAME0000000',
            {'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        )
        other_upd = _write_fake_pkg(
            self.tmp / 'other_upd.pkg', 'UP0001-CUSA99999_00-OTHERGAME0000000',
            {'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gp', 'APP_VER': '01.05', 'VERSION': '01.00'},
        )
        dlc = _write_fake_pkg(
            self.tmp / 'song_dlc.pkg', 'UP8802-CUSA02084_00-RB4SONG000000001',
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'ac', 'VERSION': '01.00'},
        )

        # Standalone single merged CUSA02084 v02.21 -> green for RB4DX standalone, blocked for universal merge
        m_info = inspect_pkg_file(merged)
        self.assertEqual(m_info.role, 'standalone_merged')
        self.assertEqual(evaluate_compatibility('rb4dx_standalone', [m_info], 'us-02.21').level, 'ok')
        self.assertEqual(evaluate_compatibility('universal_merge', [m_info], 'us-02.21').level, 'block')
        self.assertEqual(evaluate_compatibility('rb4dx_standalone', [m_info], 'eu-02.21').level, 'block')

        # Base + Update pair (in reverse order) auto-sorts cleanly
        b_info, u_info = inspect_pkg_file(base), inspect_pkg_file(upd)
        pair = classify_game_pkgs([u_info, b_info])
        self.assertEqual(pair.kind, 'base_and_update')
        self.assertEqual(pair.base_pkg.path, base)
        self.assertEqual(pair.update_pkg.path, upd)
        self.assertEqual(evaluate_compatibility('rb4dx_standalone', [u_info, b_info], 'us-02.21').level, 'ok')
        self.assertEqual(evaluate_compatibility('rb4dx_patch', [u_info, b_info], 'us-02.21').level, 'ok')
        self.assertEqual(evaluate_compatibility('universal_merge', [u_info, b_info], 'us-02.21').level, 'ok')

        # Other PS4 game works in Universal Merger, blocked in RB4DX mode
        ob, ou = inspect_pkg_file(other_base), inspect_pkg_file(other_upd)
        self.assertEqual(evaluate_compatibility('universal_merge', [ob, ou], 'us-02.21').level, 'ok')
        self.assertEqual(evaluate_compatibility('rb4dx_standalone', [ob, ou], 'us-02.21').level, 'block')

        # Mismatched Title IDs and DLC in Game tab are rejected
        self.assertEqual(classify_game_pkgs([b_info, ou]).kind, 'invalid')
        self.assertEqual(classify_game_pkgs([inspect_pkg_file(dlc)]).kind, 'invalid')

    def test_two_slot_smart_drop_routing_preserves_base_and_update(self):
        cid_us = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        base = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'base.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        ))
        upd = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'update.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        ))
        dlc = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'dlc.pkg', 'UP8802-CUSA02084_00-RB4SONG000000001',
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'ac', 'VERSION': '01.00'},
        ))

        # 1. Drop Base, then drop Update onto the BASE slot -> Base preserved, Update populated!
        b, u, _ = route_dropped_game_pkgs(None, None, [base], target_slot='base')
        self.assertEqual(b.path, base.path)
        self.assertIsNone(u)
        b, u, note = route_dropped_game_pkgs(b, u, [upd], target_slot='base')
        self.assertEqual(b.path, base.path)
        self.assertEqual(u.path, upd.path)
        self.assertIn('Update', note)

        # 2. Drop Update first, then drop Base onto the UPDATE slot -> Update preserved, Base populated!
        b2, u2, _ = route_dropped_game_pkgs(None, None, [upd], target_slot='update')
        self.assertIsNone(b2)
        self.assertEqual(u2.path, upd.path)
        b2, u2, note2 = route_dropped_game_pkgs(b2, u2, [base], target_slot='update')
        self.assertEqual(b2.path, base.path)
        self.assertEqual(u2.path, upd.path)
        self.assertIn('Base', note2)

        # 3. Drop both simultaneously (reversed order) -> auto-assigned by CATEGORY
        b3, u3, note3 = route_dropped_game_pkgs(None, None, [upd, base], target_slot='base')
        self.assertEqual(b3.path, base.path)
        self.assertEqual(u3.path, upd.path)
        self.assertEqual(note3, '')

        # 4. Dropping DLC onto Builder slots leaves existing Base/Update untouched with clear note
        b4, u4, note4 = route_dropped_game_pkgs(b3, u3, [dlc], target_slot='base')
        self.assertEqual(b4.path, base.path)
        self.assertEqual(u4.path, upd.path)
        self.assertIn('DLC', note4)

        # 5. Compact one-line summary format
        self.assertIn('CUSA02084 · gp · v02.21', format_pkg_summary(upd))

    def test_gd_remaster_drop_onto_update_slot_and_cli_command_args(self):
        cid_us = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        base = inspect_pkg_file(_write_fake_pkg(
            self.tmp / '1.00_Game.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        ))
        remaster = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
        ))
        gp_upd = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'patch_0221.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        ))

        # A. Dropping gd v02.21 remaster onto Update slot when Base is EMPTY -> routes to Base / Standalone with explanation
        b, u, note = route_dropped_game_pkgs(None, None, [remaster], target_slot='update')
        self.assertEqual(b.path, remaster.path)
        self.assertIsNone(u)
        self.assertIn('Base / Standalone', note)
        self.assertIn('CATEGORY=gd', note)

        # B. Dropping gd v02.21 remaster onto Update slot when v01.00 Base IS loaded -> stays in Update slot + inline hint
        b, u, note = route_dropped_game_pkgs(base, None, [remaster], target_slot='update')
        self.assertEqual(b.path, base.path)
        self.assertEqual(u.path, remaster.path)
        self.assertIn('Standalone v02.21 remaster (gd)', note)

        # C. Dropping gd v01.00 + gd v02.21 together -> lower to Base, higher to Update
        b2, u2, note2 = route_dropped_game_pkgs(None, None, [remaster, base], target_slot='base')
        self.assertEqual(b2.path, base.path)
        self.assertEqual(u2.path, remaster.path)
        self.assertIn('Standalone v02.21 remaster (gd)', note2)

        # Compatibility checks for Base (gd 01.00) + Remaster (gd 02.21)
        self.assertEqual(evaluate_compatibility('rb4dx_standalone', [base, remaster], 'us-02.21').level, 'ok')
        self.assertEqual(evaluate_compatibility('rb4dx_patch', [base, remaster], 'us-02.21').level, 'warn')
        self.assertEqual(evaluate_compatibility('universal_merge', [base, remaster], 'us-02.21').level, 'block')

        # Build a minimal valid Deluxe asset folder for build_cli_command inspection
        dx_dir = self.tmp / 'RB4DX'
        (dx_dir / 'ps4/config').mkdir(parents=True)
        (dx_dir / 'ps4/dx').mkdir(parents=True)
        (dx_dir / 'ps4/config/rb_config.dta_dta_ps4').write_bytes(b'cfg')
        (dx_dir / 'ps4/dx/menu.dta_dta_ps4').write_bytes(b'menu')
        packager = self.tmp / 'orbis-pub-cmd.exe'
        packager.write_bytes(b'MZ')

        # CLI Combination 1: Single standalone gd v02.21 in Base/Standalone slot (Update empty)
        pair_single = classify_game_pkgs([remaster])
        cmd_single = build_cli_command(
            mode='rb4dx_standalone', pair=pair_single, deluxe_path=dx_dir,
            packager_path=packager,
        )
        self.assertIn('--standalone-app', cmd_single)
        self.assertNotIn('--base', cmd_single)
        self.assertIn('--update', cmd_single)
        self.assertEqual(cmd_single[cmd_single.index('--update') + 1], str(remaster.path))
        self.assertIn('--allow-update-sha256', cmd_single)
        self.assertNotIn('--distro', cmd_single)
        self.assertNotIn('--skip-system-packages', cmd_single)

        # CLI Combination 2: gd v01.00 Base + gp v02.21 Update in Patch mode
        pair_patch = classify_game_pkgs([base, gp_upd])
        cmd_patch = build_cli_command(
            mode='rb4dx_patch', pair=pair_patch, deluxe_path=dx_dir,
            packager_path=packager,
        )
        self.assertNotIn('--standalone-app', cmd_patch)
        self.assertEqual(cmd_patch[cmd_patch.index('--base') + 1], str(base.path))
        self.assertEqual(cmd_patch[cmd_patch.index('--update') + 1], str(gp_upd.path))

        # CLI Combination 3: gd v01.00 Base + gd v02.21 remaster in Update slot
        pair_remaster = classify_game_pkgs([base, remaster])
        cmd_rem_standalone = build_cli_command(
            mode='rb4dx_standalone', pair=pair_remaster, deluxe_path=dx_dir,
            packager_path=packager,
        )
        self.assertIn('--standalone-app', cmd_rem_standalone)
        self.assertEqual(cmd_rem_standalone[cmd_rem_standalone.index('--base') + 1], str(base.path))
        self.assertEqual(cmd_rem_standalone[cmd_rem_standalone.index('--update') + 1], str(remaster.path))

        cmd_rem_patch = build_cli_command(
            mode='rb4dx_patch', pair=pair_remaster, deluxe_path=dx_dir,
            packager_path=packager,
        )
        self.assertIn('--allow-sfo-mismatch', cmd_rem_patch)
        self.assertEqual(cmd_rem_patch[cmd_rem_patch.index('--base') + 1], str(base.path))
        self.assertEqual(cmd_rem_patch[cmd_rem_patch.index('--update') + 1], str(remaster.path))

        # Explicit GUI parity flags (--standalone-app, --allow-sfo-mismatch, --keep-redundant-files) and zero WSL flags
        cmd_flags = build_cli_command(
            mode='rb4dx_patch', pair=pair_patch, deluxe_path=dx_dir,
            packager_path=packager,
            standalone_app=True, allow_sfo_mismatch=True, keep_redundant_files=True,
        )
        self.assertNotIn('--distro', cmd_flags)
        self.assertNotIn('--skip-system-packages', cmd_flags)
        self.assertIn('--standalone-app', cmd_flags)
        self.assertIn('--allow-sfo-mismatch', cmd_flags)
        self.assertIn('--keep-redundant-files', cmd_flags)

    def test_stock_vs_patched_detection_safe_overwrite_guard_and_repack_dispatch(self):
        from unittest.mock import patch
        import hashlib, json

        cid_us = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        stock_dir = self.tmp / 'stock_dir'
        stock_dir.mkdir()
        stock_pkg = _write_fake_pkg(
            stock_dir / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
        )
        stock_info = inspect_pkg_file(stock_pkg)
        self.assertEqual(classify_rb4dx_pkg_from_files(stock_info, ['eboot.bin', 'sce_sys/param.sfo']), 'stock_merged')
        self.assertEqual(classify_rb4dx_pkg_from_files(stock_info, ['eboot.bin', 'RB4DX/ps4/dx/menu.dta']), 'rb4dx_patched')
        self.assertEqual(stock_info.rb4dx_kind, 'stock_merged')
        self.assertIn('Stock Merged', format_pkg_summary(stock_info))

        # Safe-overwrite guard MUST block stock PKGs
        ok_stock, reason_stock = can_safely_replace_in_place(stock_info)
        self.assertFalse(ok_stock)
        self.assertIn('stock', reason_stock.lower())
        new_verified = self.tmp / 'new_verified.pkg'
        new_verified.write_bytes(b'NEW_VERIFIED_PKG_BYTES')
        with self.assertRaisesRegex(RuntimeError, 'stock'):
            atomic_replace_pkg_after_verify(new_verified, stock_pkg, stock_info)

        # Sibling build-report.json detects already-patched RB4DX PKG
        patched_dir = self.tmp / 'patched_dir'
        patched_dir.mkdir()
        patched_pkg = _write_fake_pkg(
            patched_dir / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
        )
        (patched_dir / 'build-report.json').write_text(json.dumps({
            'package': {'output_name': patched_pkg.name},
            'executable': {'output_sha256': '5' * 64},
        }), encoding='utf-8')
        patched_info = inspect_pkg_file(patched_pkg)
        self.assertEqual(detect_rb4dx_pkg_kind(patched_info), 'rb4dx_patched')
        self.assertEqual(patched_info.rb4dx_kind, 'rb4dx_patched')
        self.assertIn('RB4DX Patched', format_pkg_summary(patched_info))

        # Safe-overwrite guard ALLOWS atomic in-place replacement of already-patched RB4DX PKG
        ok_patched, _ = can_safely_replace_in_place(patched_info)
        self.assertTrue(ok_patched)
        replaced = atomic_replace_pkg_after_verify(new_verified, patched_pkg, patched_info)
        self.assertEqual(replaced, patched_pkg.resolve())
        self.assertEqual(patched_pkg.read_bytes(), b'NEW_VERIFIED_PKG_BYTES')
        self.assertFalse((patched_dir / (patched_pkg.name + '.rb4dx-new.tmp')).exists())

        # run_rb4dx_updater_task dispatches patched PKG -> asset-only repack, and blocks stock overwrite
        dx_zip = self.tmp / 'RB4DX-PS4.zip'
        dx_zip.write_bytes(b'PK\x05\x06' + b'\x00' * 18)
        with self.assertRaisesRegex(RuntimeError, 'stock'):
            run_rb4dx_updater_task(
                pkg_info=stock_info, deluxe_path=dx_zip, packager_path=self.tmp / 'orbis.exe',
                replace_in_place=True,
            )
        with patch('rb4builder.gui.universal.run_patched_pkg_asset_repack', return_value=patched_dir) as mock_repack:
            res = run_rb4dx_updater_task(
                pkg_info=patched_info, deluxe_path=dx_zip, packager_path=self.tmp / 'orbis.exe',
                replace_in_place=True,
            )
            self.assertEqual(res, patched_dir)
            mock_repack.assert_called_once()

        # Compiled eboot.bin cache (~30 MB) save + load round-trip
        fake_work = self.tmp / 'work'
        (fake_work / 'static/build1').mkdir(parents=True)
        eboot_bytes = b'FAKE_PIE_EBOOT'
        (fake_work / 'static/build1/eboot.bin').write_bytes(eboot_bytes)
        (fake_work / 'static/build-report.json').write_text(json.dumps({
            'two_builds_identical': True,
            'input_sha256': 'a' * 64,
            'output_sha256': hashlib.sha256(eboot_bytes).hexdigest(),
        }), encoding='utf-8')
        (fake_work / 'static/binary-audit.json').write_text('{}', encoding='utf-8')
        cache_dir = self.tmp / 'eboot-cache'
        saved = save_compiled_eboot_cache(fake_work, plugin_commit='93a2962', cache_root=cache_dir)
        self.assertIsNotNone(saved)
        loaded = get_compiled_eboot_cache(plugin_commit='93a2962', cache_root=cache_dir)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded['output_sha256'], hashlib.sha256(eboot_bytes).hexdigest())
        self.assertIsNone(get_compiled_eboot_cache(plugin_commit='different', cache_root=cache_dir))


class GuiUpdaterTests(unittest.TestCase):
    def test_github_rolling_nightly_and_plugin_commit_parsing(self):
        pinned = '93a2962eaccb81a524b1b9f93c5d5172286d099e'
        releases_payload = [
            {
                'name': 'Rock Band 4 Deluxe Nightly Builds',
                'tag_name': 'nightly',
                'published_at': '2026-12-29T12:00:00Z',
                'assets': [
                    {
                        'name': 'RB4DX-Xbox.zip',
                        'size': 900_000_000,
                        'updated_at': '2026-12-29T11:55:00Z',
                        'browser_download_url': 'https://example.invalid/RB4DX-Xbox.zip',
                    },
                    {
                        'name': 'RB4DX-PS4.zip',
                        'size': 1_277_934_770,
                        'updated_at': '2026-12-29T12:00:00Z',
                        'browser_download_url': 'https://example.invalid/RB4DX-PS4.zip',
                    },
                ],
            }
        ]
        dx_commit = {
            'sha': 'c2fec93abcdef1234567890abcdef1234567890a',
            'commit': {'message': 'Add new highway presets\n\nDetails...', 'committer': {'date': '2026-12-29T11:50:00Z'}},
        }
        plugin_same = {
            'sha': pinned,
            'commit': {'message': 'Pinned release', 'committer': {'date': '2025-09-01T00:00:00Z'}},
        }
        plugin_newer = {
            'sha': 'deadbeef1234567890abcdef1234567890abcdef',
            'commit': {'message': 'New upstream hook', 'committer': {'date': '2026-12-20T00:00:00Z'}},
        }

        nightly = parse_nightly_release(releases_payload, dx_commit, local_meta={
            'name': 'RB4DX-PS4.zip', 'updated_at': '2026-12-20T00:00:00Z', 'sha256': 'a' * 64,
        })
        self.assertEqual(nightly.release_name, 'Rock Band 4 Deluxe Nightly Builds')
        self.assertEqual(nightly.main_commit_short, 'c2fec93')
        self.assertEqual(nightly.main_commit_message, 'Add new highway presets')
        self.assertTrue(nightly.assets[0].is_ps4)
        self.assertEqual(nightly.assets[0].name, 'RB4DX-PS4.zip')
        self.assertTrue(nightly.update_available)
        self.assertFalse(nightly.assets[0].matches_local)

        nightly_up_to_date = parse_nightly_release(releases_payload, dx_commit, local_meta={
            'name': 'RB4DX-PS4.zip', 'updated_at': '2026-12-29T12:00:00Z', 'sha256': 'a' * 64,
        })
        self.assertFalse(nightly_up_to_date.update_available)
        self.assertTrue(nightly_up_to_date.assets[0].matches_local)

        p_ok = parse_plugin_commit(plugin_same, pinned)
        self.assertFalse(p_ok.changed)
        self.assertEqual(p_ok.warning, '')

        p_warn = parse_plugin_commit(plugin_newer, pinned)
        self.assertTrue(p_warn.changed)
        self.assertIn('deadbee', p_warn.warning)
        self.assertIn('93a2962', p_warn.warning)

        # Verify check_github_updates calls releases/latest (dict) + main commits and uses asset updated_at (not release published_at)
        latest_release_dict = {
            'name': 'Rock Band 4 Deluxe Nightly Builds',
            'tag_name': 'nightly',
            'published_at': '2026-12-25T00:05:05Z',
            'assets': [
                {
                    'name': 'RB4DX-PS4.zip',
                    'size': 906_766_223,
                    'updated_at': '2026-12-29T00:42:26Z',
                    'browser_download_url': CANONICAL_PS4_URL,
                },
            ],
        }
        responses = {
            'releases/latest': latest_release_dict,
            'Rock-Band-4-Deluxe/commits/main': dx_commit,
            'RB4DX-Plugin/commits/main': plugin_newer,
        }
        def fake_fetch(url):
            for key, val in responses.items():
                if key in url:
                    return val
            raise AssertionError(f'Unexpected URL: {url}')

        n_res, p_res = check_github_updates(pinned, fetcher=fake_fetch)
        self.assertEqual(n_res.main_commit_short, 'c2fec93')
        self.assertEqual(n_res.asset_updated_at, '2026-12-29T00:42:26Z')
        self.assertNotEqual(n_res.asset_updated_at, n_res.release_published_at)
        self.assertEqual(n_res.primary_ps4_asset.download_url, CANONICAL_PS4_URL)
        self.assertTrue(p_res.changed)


class GuiDlcAndWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rb4dx-dlc-test-'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_dlc_entitlement_filtering_duplicates_and_batch_splitting(self):
        sfo_ac = {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-SONG1'}
        # Rivals Expansion key (RBEXPANSIONPACK1) -> explicitly auto-excluded with dedicated warning
        rivals_key = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-RBEXPANSIONPACK1'},
            ['sce_sys/param.sfo', 'sce_sys/icon0.png'],
            128 * 1024,
            path=Path('rivals_unlock.pkg'),
        )
        self.assertTrue(rivals_key.is_entitlement)
        self.assertFalse(rivals_key.keep)
        self.assertIn('RBEXPANSIONPACK1', rivals_key.entitlement_reason)
        self.assertIn('separately', rivals_key.entitlement_reason.lower())

        # Song A
        song_a = classify_dlc_entries(
            sfo_ac,
            ['sce_sys/param.sfo', 'songs/everlong/everlong.rbsong', 'songs/everlong/everlong.mogg'],
            40 * 1024 * 1024,
            path=Path('everlong_v1.pkg'),
        )
        self.assertFalse(song_a.is_entitlement)
        self.assertEqual(song_a.song_shortnames, ['everlong'])
        self.assertTrue(song_a.keep)

        # Duplicate of Song A
        song_a_dup = classify_dlc_entries(
            sfo_ac,
            ['sce_sys/param.sfo', 'songs/everlong/everlong.rbsong'],
            40 * 1024 * 1024,
            path=Path('everlong_v2.pkg'),
        )
        # Song B
        song_b = classify_dlc_entries(
            sfo_ac,
            ['sce_sys/param.sfo', 'songs/carryonwaywardson/carryonwaywardson.songdta_ps4'],
            50 * 1024 * 1024,
            path=Path('carryon.pkg'),
        )

        items = resolve_dlc_duplicates([rivals_key, song_a, song_a_dup, song_b])
        self.assertFalse(items[0].keep)  # entitlement
        self.assertTrue(items[1].keep)   # everlong first copy
        self.assertFalse(items[2].keep)  # everlong duplicate defaulted to skip
        self.assertEqual(items[2].duplicate_songs, ['everlong'])
        self.assertEqual(items[2].duplicate_of, 'everlong_v1.pkg')
        self.assertTrue(items[3].keep)   # carryon

        # Splitting at 60 MiB puts song_a (40 MiB) and song_b (50 MiB) into 2 batches
        batches = plan_dlc_batches(items, max_split_bytes=60 * 1024 * 1024)
        self.assertEqual(len(batches), 2)
        self.assertEqual(increment_content_id('UP8802-CUSA02084_00-RB4DXDLCMEGA0001', 0), 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001')
        self.assertEqual(increment_content_id('UP8802-CUSA02084_00-RB4DXDLCMEGA0001', 1), 'UP8802-CUSA02084_00-RB4DXDLCMEGA0002')

        # Non-DLC game PKG (CATEGORY=gd) is rejected cleanly by DLC Merger
        game_pkg = classify_dlc_entries(
            {'CATEGORY': 'gd', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-ROCKBAND4PS40000'},
            ['eboot.bin'],
            10 * 1024**3,
            path=Path('base.pkg'),
        )
        self.assertFalse(game_pkg.keep)
        self.assertIn('Not a DLC PKG', game_pkg.error)

        # Generated param.sfo parses cleanly with CATEGORY=ac
        sfo_bytes = build_ac_sfo_bytes('UP8802-CUSA02084_00-RB4DXDLCMEGA0001', 'CUSA02084', 'RB4DX Mega Pack')
        parsed = parse_sfo_bytes(sfo_bytes)
        self.assertEqual(parsed['CATEGORY'], 'ac')
        self.assertEqual(parsed['TITLE_ID'], 'CUSA02084')
        self.assertEqual(parsed['CONTENT_ID'], 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001')
        self.assertEqual(parsed['TITLE'], 'RB4DX Mega Pack')

    def test_large_pass_dlc_packs_not_flagged_as_unlockers_and_passcode_reported(self):
        # Verify real orbis-pub-cmd img_file_list Image0/... parsing
        raw_list = (
            'Image0\n'
            'Image0/sce_sys\n'
            'Image0/sce_sys/param.sfo\n'
            'Image0/songs/sabotage/sabotage.rbsong\n'
            'Image0/songs/sabotage/sabotage.mogg\n'
        )
        parsed_files = parse_img_file_list_output(raw_list)
        self.assertIn('songs/sabotage/sabotage.rbsong', parsed_files)

        # Large multi-GB song packs with PASS in Content ID must be kept & mergeable
        rb1_pass = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-RB1ROCKBAND1PASS'},
            parsed_files,
            int(1506.4 * 1024 * 1024),
            path=Path('RB1_Export.pkg'),
            has_pfs_data=True,
        )
        legacy_pass1 = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-RBLEGACYDLCPASS1'},
            [],  # Even if file listing was unavailable, a 15 GiB ac_data pack is NEVER an unlocker
            int(15169.8 * 1024 * 1024),
            path=Path('Legacy_Pack_1.pkg'),
            has_pfs_data=True,
        )
        legacy_pass2 = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-RBLEGACYDLCPASS2'},
            [],
            int(15960.2 * 1024 * 1024),
            path=Path('Legacy_Pack_2.pkg'),
            has_pfs_data=True,
        )
        for pack in (rb1_pass, legacy_pass1, legacy_pass2):
            self.assertFalse(pack.is_entitlement, pack.content_id)
            self.assertTrue(pack.keep, pack.content_id)
            self.assertEqual(pack.error, '', pack.content_id)

        # Tiny 1 MiB Rivals key & nodata unlocker still auto-exclude
        rivals = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-RBEXPANSIONPACK1'},
            ['sce_sys/param.sfo'],
            1024 * 1024,
            path=Path('Rivals.pkg'),
            is_nodata=True,
        )
        nodata_unlocker = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-SOMEUNLOCKER0001'},
            [],
            512 * 1024,
            path=Path('Unlocker.pkg'),
            is_nodata=True,
        )
        self.assertTrue(rivals.is_entitlement)
        self.assertFalse(rivals.keep)
        self.assertIn('RBEXPANSIONPACK1', rivals.entitlement_reason)
        self.assertTrue(nodata_unlocker.is_entitlement)
        self.assertFalse(nodata_unlocker.keep)

        # Passcode mismatch on a large ac PKG reports passcode error instead of Unlocker
        locked = classify_dlc_entries(
            {'CATEGORY': 'ac', 'TITLE_ID': 'CUSA02084', 'CONTENT_ID': 'UP8802-CUSA02084_00-LOCKEDPACK000001'},
            [],
            500 * 1024 * 1024,
            path=Path('Locked.pkg'),
            has_pfs_data=True,
            passcode_error=True,
        )
        self.assertFalse(locked.is_entitlement)
        self.assertFalse(locked.keep)
        self.assertIn('Passcode', locked.error)

        # Merge batches include the 3 valid PASS packs and exclude Rivals/unlocker/locked
        items = resolve_dlc_duplicates([rb1_pass, legacy_pass1, legacy_pass2, rivals, nodata_unlocker, locked])
        batches = plan_dlc_batches(items, max_split_bytes=20 * (1024 ** 3))
        merged_names = [it.path.name for batch in batches for it in batch]
        self.assertEqual(merged_names, ['RB1_Export.pkg', 'Legacy_Pack_1.pkg', 'Legacy_Pack_2.pkg'])
        self.assertEqual(len(batches), 2)

    def test_workspace_cleanup_protects_inputs_and_settings_roundtrip(self):
        (self.tmp / 'inputs').mkdir()
        protected = self.tmp / 'inputs/base.pkg'
        protected.write_bytes(b'protected')
        (self.tmp / '.work/old-run').mkdir(parents=True)
        (self.tmp / '.work/old-run/data.bin').write_bytes(b'x' * 1024)
        (self.tmp / 'dist/old-dist').mkdir(parents=True)
        (self.tmp / 'dist/old-dist/a.pkg').write_bytes(b'y' * 2048)
        (self.tmp / '.cache/repack-base/work').mkdir(parents=True)
        (self.tmp / '.cache/repack-base/work/eboot.bin').write_bytes(b'z' * 512)

        entries = scan_workspace_cleanup(root=self.tmp)
        categories = {e.category for e in entries}
        self.assertEqual(categories, {'.work', 'dist', '.cache/repack-base'})
        self.assertFalse(any('inputs' in str(e.path) for e in entries))

        with self.assertRaises(ValueError):
            delete_workspace_items([protected], root=self.tmp)
        self.assertTrue(protected.is_file())

        deleted, freed = delete_workspace_items([self.tmp / '.work/old-run'], root=self.tmp)
        self.assertEqual(len(deleted), 1)
        self.assertEqual(freed, 1024)
        self.assertFalse((self.tmp / '.work/old-run').exists())

        self.assertFalse(DEFAULTS['log_drawer_open'])
        self.assertFalse(DEFAULTS['advanced_open'])
        self.assertNotIn('wsl_distro', DEFAULTS)
        self.assertNotIn('skip_system_packages', DEFAULTS)
        cfg_path = self.tmp / '.gui-settings.json'
        save_settings({'ps5_ip': '192.168.1.50', 'dlc_max_split_gib': 15}, path=cfg_path)
        loaded = load_settings(path=cfg_path)
        self.assertEqual(loaded['ps5_ip'], '192.168.1.50')
        self.assertEqual(loaded['dlc_max_split_gib'], 15)

    def test_gui_exposes_cli_flag_checkboxes_and_handles_non_reference_warnings(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from rb4builder.gui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        win = MainWindow(settings_path=self.tmp / 'gui-settings.json')
        try:
            for tab in (win.updater_tab, win.merger_tab):
                self.assertIn('--standalone-app', tab.standalone_app_cb.text())
                self.assertIn('--allow-sfo-mismatch', tab.allow_sfo_mismatch_cb.text())
                self.assertIn('--keep-redundant-files', tab.keep_redundant_files_cb.text())
            self.assertFalse(hasattr(win.updater_tab, 'distro_edit'))
            self.assertFalse(hasattr(win.updater_tab, 'skip_apt_cb'))

            errors = []
            warnings = []
            win.updater_tab.error_message.connect(errors.append)
            win.updater_tab.warning_message.connect(warnings.append)
            warn_line = 'WARNING: update_pkg SHA256 differs from the reference profile (non-reference dump).'
            win.updater_tab._handle_worker_log(warn_line)
            self.assertEqual(errors, [])
            self.assertEqual(warnings, [warn_line])
            self.assertFalse(win.updater_tab.warning_banner.isHidden())
            self.assertIn('non-fatal warning', win.updater_tab.warning_banner.text())
            self.assertIn(warn_line, win.log_drawer.log_view.toPlainText())
            self.assertFalse(win.log_drawer.is_expanded())
        finally:
            win.close()
            app.processEvents()


if __name__ == '__main__':
    unittest.main()
