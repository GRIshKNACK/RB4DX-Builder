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
    atomic_replace_pkg_after_verify, build_app_gp4_create_command,
    build_cli_command, build_gp4_file_add_command, get_compiled_eboot_cache,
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

    def test_game_merger_tab_cusa02084_toggle_rb4dx_and_blocks_unsupported_title_id(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from rb4builder.gui.main_window import MainWindow

        cid_us = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        base_pkg = _write_fake_pkg(
            self.tmp / 'Rock.Band.4_CUSA02084_v1.00_[2.50].pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        )
        upd_pkg = _write_fake_pkg(
            self.tmp / 'Rock.Band.4_CUSA02084_v2.21_[5.05].pkg', cid_us,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        )
        other_base = _write_fake_pkg(
            self.tmp / 'Other_CUSA99999_v1.00.pkg', 'UP0001-CUSA99999_00-OTHERGAME0000000',
            {'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        )
        other_upd = _write_fake_pkg(
            self.tmp / 'Other_CUSA99999_v1.05.pkg', 'UP0001-CUSA99999_00-OTHERGAME0000000',
            {'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gp', 'APP_VER': '01.05', 'VERSION': '01.00'},
        )
        dx_zip = self.tmp / 'RB4DX-PS4.zip'
        dx_zip.write_bytes(b'PK\x05\x06' + b'\x00' * 18)

        # Reproduce stale saved EU profile_id in settings while loading US CUSA02084 pair on Tab 2
        cfg_path = self.tmp / 'merger-settings.json'
        save_settings({'profile_id': 'eu-02.21', 'apply_rb4dx_on_merge': False}, path=cfg_path)

        app = QApplication.instance() or QApplication([])
        win = MainWindow(settings_path=cfg_path)
        try:
            tab = win.merger_tab
            tab._set_deluxe(dx_zip)
            tab._handle_drop([base_pkg, upd_pkg], 'base')

            # Unchecked "Also apply RB4DX" -> Universal Merge Ready & enabled
            self.assertFalse(tab.apply_rb4dx_cb.isChecked())
            self.assertIn('Universal Merge Ready', tab.compat_badge.text())
            self.assertIn('CUSA02084', tab.compat_badge.text())
            self.assertTrue(tab.merge_btn.isEnabled())

            # Checked "Also apply RB4DX" -> Verified RB4DX Profile (NOT Unsupported Title ID) & enabled
            tab.apply_rb4dx_cb.setChecked(True)
            self.assertNotIn('Unsupported Title ID', tab.compat_badge.text())
            self.assertIn('Verified RB4DX Profile', tab.compat_badge.text())
            self.assertIn('CUSA02084', tab.compat_badge.text())
            self.assertTrue(tab.merge_btn.isEnabled())

            # Toggle off again -> back to Universal Merge Ready & enabled
            tab.apply_rb4dx_cb.setChecked(False)
            self.assertIn('Universal Merge Ready', tab.compat_badge.text())
            self.assertTrue(tab.merge_btn.isEnabled())

            # Genuinely unsupported Title ID -> enabled in Universal Merge, blocked when RB4DX checked
            tab._clear_base()
            tab._clear_update()
            tab._handle_drop([other_base, other_upd], 'base')
            self.assertIn('Universal Merge Ready', tab.compat_badge.text())
            self.assertTrue(tab.merge_btn.isEnabled())

            tab.apply_rb4dx_cb.setChecked(True)
            self.assertIn('Unsupported Title ID (CUSA99999)', tab.compat_badge.text())
            self.assertFalse(tab.merge_btn.isEnabled())
        finally:
            win.close()
            app.processEvents()

    def test_pkg_ps4_app_gp4_storage_type_is_digital50_and_file_add_is_positional(self):
        from unittest.mock import patch
        from rb4builder.gui import universal as universal_mod

        packager = self.tmp / 'tools/orbis-pub-cmd.exe'
        packager.parent.mkdir(parents=True)
        packager.write_bytes(b'MZ')
        gp4 = self.tmp / 'merged.gp4'
        cid = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'

        # Default and even explicit 'digital25' map to 'digital50' for pkg_ps4_app
        cmd_default = build_app_gp4_create_command(packager, gp4, cid)
        self.assertEqual(cmd_default[cmd_default.index('--volume_type') + 1], 'pkg_ps4_app')
        self.assertEqual(cmd_default[cmd_default.index('--storage_type') + 1], 'digital50')
        self.assertNotIn('digital25', cmd_default)

        cmd_mapped = build_app_gp4_create_command(packager, gp4, cid, storage_type='digital25')
        self.assertEqual(cmd_mapped[cmd_mapped.index('--storage_type') + 1], 'digital50')
        self.assertNotIn('digital25', cmd_mapped)

        # Positional gp4_file_add command (no invalid --src_path / --dst_path flags)
        add_cmd = build_gp4_file_add_command(packager, self.tmp / 'stage/eboot.bin', 'eboot.bin', gp4)
        self.assertEqual(add_cmd[:5], [str(packager), 'gp4_file_add', '--force', '--pfs_compression', 'enable'])
        self.assertNotIn('--src_path', add_cmd)
        self.assertNotIn('--dst_path', add_cmd)

        # Verify run_universal_merge step 3/6 uses REAL stage_package.py + REAL fix_playgo.py,
        # emits --storage_type digital50, adds files positionally, reads PlayGo from PKG, and patches GP4
        import xml.etree.ElementTree as ET
        fake_pkgtool = self.tmp / 'PkgTool.Local.exe'
        fake_pkgtool.write_bytes(b'MZ')

        def _write_pkg_with_playgo(path, content_id, sfo_fields, chunk_count):
            sfo = _make_sfo({'CONTENT_ID': content_id, **sfo_fields})
            manifest_xml = (
                f'<?xml version="1.0" encoding="utf-8"?>'
                f'<psproject><volume><chunk_info chunk_count="{chunk_count}">'
                f'<scenarios><scenario initial_chunk_count="2">0-{chunk_count - 1}</scenario></scenarios>'
                f'</chunk_info></volume></psproject>'
            ).encode('utf-8')
            table_off = 0x100
            sfo_off = 0x200
            xml_off = sfo_off + ((len(sfo) + 0xF) & ~0xF)
            buf = bytearray(max(xml_off + len(manifest_xml), 0x440))
            buf[0:4] = b'\x7fCNT'
            struct.pack_into('>I', buf, 0x10, 2)
            struct.pack_into('>I', buf, 0x18, table_off)
            cid_bytes = content_id.encode('ascii')[:36]
            buf[0x40:0x40 + len(cid_bytes)] = cid_bytes
            struct.pack_into('>IIIIII', buf, table_off, 0x1000, 0, 0, 0, sfo_off, len(sfo))
            struct.pack_into('>IIIIII', buf, table_off + 32, 0x1003, 0, 0, 0, xml_off, len(manifest_xml))
            buf[sfo_off:sfo_off + len(sfo)] = sfo
            buf[xml_off:xml_off + len(manifest_xml)] = manifest_xml
            Path(path).write_bytes(buf)
            return Path(path)

        base_pkg = inspect_pkg_file(_write_pkg_with_playgo(
            self.tmp / 'base.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
            chunk_count=5,
        ))
        upd_pkg = inspect_pkg_file(_write_pkg_with_playgo(
            self.tmp / 'update.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
            chunk_count=12,
        ))

        seen_cmds = []
        created_gp4 = []

        def fake_stream(args, **kwargs):
            cmd = [str(a) for a in args]
            seen_cmds.append(cmd)
            if len(cmd) > 1 and cmd[1] == 'pkg_extract':
                out_dir = Path(cmd[-1])
                (out_dir / 'uroot/sce_sys').mkdir(parents=True, exist_ok=True)
                (out_dir / 'uroot/eboot.bin').write_bytes(b'EBOOT')
                (out_dir / 'uroot/sce_sys/param.sfo').write_bytes(_make_sfo({
                    'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00',
                }))
            elif len(cmd) > 1 and cmd[1] == 'gp4_proj_create':
                gp4_file = Path(cmd[-1])
                gp4_file.write_text(
                    '<?xml version="1.0" encoding="utf-8"?>\n'
                    '<psproject fmt="gp4" version="1000"><volume><chunk_info chunk_count="1">'
                    '<chunks><chunk id="0" layer_no="0" label="Chunk #0"/></chunks>'
                    '<scenarios><scenario initial_chunk_count="1">0</scenario></scenarios>'
                    '</chunk_info></volume><files img_no="0">'
                    '<file targ_path="eboot.bin" orig_path="eboot.bin"/>'
                    '<file targ_path="sce_sys/changeinfo/changeinfo.xml" orig_path="changeinfo.xml"/>'
                    '</files><rootdir><dir targ_name="sce_sys"><dir targ_name="changeinfo"/></dir></rootdir></psproject>\n',
                    encoding='utf-8',
                )
                created_gp4.append(gp4_file)
            elif len(cmd) > 1 and cmd[1] == 'img_create':
                raise RuntimeError('stop-after-step3-playgo')
            return ''

        # Use real core/static/stage_package.py and core/static/fix_playgo.py (only ROOT overridden for workdir)
        repo_root = Path(__file__).resolve().parents[1]

        def _load_real_from_repo(name, rel_path):
            import importlib.util
            spec = importlib.util.spec_from_file_location(name, repo_root / rel_path)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        with patch.object(universal_mod, 'PKGTOOL_EXE', fake_pkgtool), \
             patch.object(universal_mod, 'ROOT', self.tmp), \
             patch.object(universal_mod, '_load_core_module', side_effect=_load_real_from_repo), \
             patch.object(universal_mod, '_stream_subprocess', side_effect=fake_stream):
            with self.assertRaisesRegex(RuntimeError, 'stop-after-step3-playgo'):
                universal_mod.run_universal_merge(
                    base_pkg=base_pkg,
                    update_pkg=upd_pkg,
                    packager_path=packager,
                )

        gp4_cmds = [c for c in seen_cmds if len(c) > 1 and c[1] == 'gp4_proj_create']
        self.assertEqual(len(gp4_cmds), 1)
        self.assertEqual(gp4_cmds[0][gp4_cmds[0].index('--volume_type') + 1], 'pkg_ps4_app')
        self.assertEqual(gp4_cmds[0][gp4_cmds[0].index('--storage_type') + 1], 'digital50')
        self.assertNotIn('digital25', gp4_cmds[0])

        # Confirm real fix_playgo.read_base_playgo + patch_gp4 patched the GP4 to 12 chunks (from update_pkg)
        self.assertEqual(len(created_gp4), 1)
        patched_xml = ET.parse(created_gp4[0]).getroot()
        chunk_info = patched_xml.find('volume/chunk_info')
        self.assertEqual(chunk_info.attrib['chunk_count'], '12')
        scenario = chunk_info.find('scenarios/scenario')
        self.assertEqual(scenario.text, '0-11')
        self.assertEqual(scenario.attrib['initial_chunk_count'], '2')
        targets = [el.attrib['targ_path'] for el in patched_xml.findall('files/file')]
        self.assertNotIn('sce_sys/changeinfo/changeinfo.xml', targets)

    def test_post_merge_rb4dx_handoff_stages_dist_merged_pkg_outside_dist_and_passes_resolve_inputs(self):
        from unittest.mock import patch
        from rb4builder import inputs as inputs_mod
        from rb4builder.gui import universal as universal_mod

        cid = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        (self.tmp / 'inputs').mkdir(parents=True, exist_ok=True)
        base_pkg = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'inputs/base.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        ))
        upd_pkg = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'inputs/update.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        ))
        dx_dir = self.tmp / 'inputs/RB4DX'
        (dx_dir / 'ps4/config').mkdir(parents=True)
        (dx_dir / 'ps4/dx').mkdir(parents=True)
        (dx_dir / 'ps4/config/rb_config.dta_dta_ps4').write_bytes(b'cfg')
        (dx_dir / 'ps4/dx/menu.dta_dta_ps4').write_bytes(b'menu')
        packager = self.tmp / 'inputs/tools/orbis-pub-cmd.exe'
        packager.parent.mkdir(parents=True)
        packager.write_bytes(b'MZ')

        # Simulate a step 6/6 merged artifact located inside dist/merged-CUSA02084-...
        dist_merged_dir = self.tmp / 'dist/merged-CUSA02084-20261231T000000Z-abc123'
        dist_merged_dir.mkdir(parents=True)
        dist_merged_pkg = _write_fake_pkg(
            dist_merged_dir / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
        )

        # Confirm user-input guard in resolve_inputs() still rejects raw dist/ paths directly
        with patch.object(inputs_mod, 'ROOT', self.tmp):
            with self.assertRaisesRegex(ValueError, r'Inputs cannot be inside \.work or dist'):
                inputs_mod.resolve_inputs(
                    update=str(dist_merged_pkg), deluxe=str(dx_dir),
                    packager=str(packager), standalone_app=True,
                )

        captured_cmds = []
        observed_update_paths = []

        def fake_stream(args, **kwargs):
            cmd = [str(a) for a in args]
            captured_cmds.append(cmd)
            upd_arg = Path(cmd[cmd.index('--update') + 1])
            observed_update_paths.append(upd_arg)
            # Inside the builder.py handoff, resolve_inputs() MUST accept the staged merged PKG
            with patch.object(inputs_mod, 'ROOT', self.tmp):
                resolved = inputs_mod.resolve_inputs(
                    update=str(upd_arg),
                    deluxe=cmd[cmd.index('--deluxe') + 1],
                    packager=cmd[cmd.index('--packager') + 1],
                    standalone_app='--standalone-app' in cmd,
                )
            self.assertEqual(resolved['update_pkg'], upd_arg.resolve())
            return f'Done. PKG and report: {self.tmp / "dist/final-rb4dx"}\n'

        with patch.object(universal_mod, 'ROOT', self.tmp), \
             patch.object(universal_mod, 'run_universal_merge', return_value=dist_merged_dir) as mock_merge, \
             patch.object(universal_mod, '_stream_subprocess', side_effect=fake_stream):
            dest = universal_mod.run_builder_task(
                mode='rb4dx_standalone',
                pkgs=[base_pkg, upd_pkg],
                deluxe_path=dx_dir,
                packager_path=packager,
                standalone_app=True,
            )

        # run_universal_merge was requested to output outside dist/ (.cache/merged-staging)
        self.assertEqual(mock_merge.call_args.kwargs['output_root'], self.tmp / '.cache/merged-staging')
        # Even when a dist/merged-* dir was returned, handoff staged it outside dist/.work before calling builder.py
        self.assertEqual(len(observed_update_paths), 1)
        staged_arg = observed_update_paths[0].resolve()
        self.assertFalse(staged_arg.is_relative_to((self.tmp / 'dist').resolve()))
        self.assertFalse(staged_arg.is_relative_to((self.tmp / '.work').resolve()))
        self.assertTrue(staged_arg.is_relative_to((self.tmp / '.cache/merged-staging').resolve()))
        self.assertEqual(dest, self.tmp / 'dist/final-rb4dx')
        # Temporary handoff folder and temp merged dir are cleaned up after handoff
        self.assertFalse(staged_arg.parent.exists())
        self.assertFalse(dist_merged_dir.exists())

    def test_universal_merge_restores_rb4_npbind_and_restore_npbind_diagnostics_and_no_window_flags(self):
        import hashlib
        import importlib.util
        import json
        from unittest.mock import patch
        from rb4builder.gui import universal as universal_mod

        repo_root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location('test_restore_npbind_mod', repo_root / 'core/static/restore_npbind.py')
        restore_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(restore_mod)

        # Build a valid 532-byte RB4 NPBIND_DAT (magic d294a018 + NPWR09056_00 + SHA-1 footer)
        body = bytearray(512)
        body[0:4] = bytes.fromhex('d294a018')
        body[0x80:0x80 + 12] = b'NPWR09056_00'
        valid_npbind = bytes(body) + hashlib.sha1(body).digest()
        self.assertEqual(len(valid_npbind), 532)
        self.assertEqual(restore_mod.validate_npbind_bytes(valid_npbind, source_label='update.pkg'), valid_npbind)

        # Clear diagnostic errors for all-zero, wrong-length, bad-SHA1, and missing-NPWR bindings
        with self.assertRaisesRegex(RuntimeError, r'empty/all-zero.*0xd294a018'):
            restore_mod.validate_npbind_bytes(b'\x00' * 532, source_label='merged.pkg')
        with self.assertRaisesRegex(RuntimeError, r'expected 532 bytes'):
            restore_mod.validate_npbind_bytes(b'short', source_label='bad.pkg')
        bad_sha = bytes(body) + (b'\xff' * 20)
        with self.assertRaisesRegex(RuntimeError, r'SHA-1 footer'):
            restore_mod.validate_npbind_bytes(bad_sha, source_label='corrupt.pkg')
        no_id_body = bytearray(512)
        no_id_body[0:4] = bytes.fromhex('d294a018')
        no_id = bytes(no_id_body) + hashlib.sha1(no_id_body).digest()
        with self.assertRaisesRegex(RuntimeError, r'NPWR09056_00'):
            restore_mod.validate_npbind_bytes(no_id, source_label='other.pkg')

        # Verify run_universal_merge restores npbind.dat via pkg_restorenpbind after img_create & before img_verify
        cid = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        packager = self.tmp / 'tools/orbis-pub-cmd.exe'
        packager.parent.mkdir(parents=True, exist_ok=True)
        packager.write_bytes(b'MZ')
        fake_pkgtool = self.tmp / 'PkgTool.Local.exe'
        fake_pkgtool.write_bytes(b'MZ')
        base_pkg = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'base.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        ))
        upd_pkg = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'update.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        ))

        def _load_real(name, rel_path):
            sp = importlib.util.spec_from_file_location(name, repo_root / rel_path)
            m = importlib.util.module_from_spec(sp)
            sp.loader.exec_module(m)
            return m

        verbs_in_order = []
        restore_cmds = []

        def fake_stream(args, **kwargs):
            cmd = [str(a) for a in args]
            verb = cmd[1] if len(cmd) > 1 else ''
            verbs_in_order.append(verb)
            if verb == 'pkg_extract':
                out_dir = Path(cmd[-1])
                (out_dir / 'uroot/sce_sys').mkdir(parents=True, exist_ok=True)
                (out_dir / 'uroot/eboot.bin').write_bytes(b'EBOOT')
            elif verb == 'img_extract':
                meta_dir = Path(cmd[-1])
                meta_dir.mkdir(parents=True, exist_ok=True)
                (meta_dir / 'param.sfo').write_bytes(_make_sfo({
                    'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00',
                }))
                (meta_dir / 'npbind.dat').write_bytes(valid_npbind)
            elif verb == 'gp4_proj_create':
                Path(cmd[-1]).write_text(
                    '<?xml version="1.0" encoding="utf-8"?>'
                    '<psproject><volume><chunk_info chunk_count="1">'
                    '<chunks><chunk id="0" layer_no="0" label="Chunk #0"/></chunks>'
                    '<scenarios><scenario initial_chunk_count="1">0</scenario></scenarios>'
                    '</chunk_info></volume><files img_no="0"/><rootdir/></psproject>',
                    encoding='utf-8',
                )
            elif verb == 'img_create':
                out_dir = Path(cmd[-1])
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / f'{cid}-A0100-V0221.pkg').write_bytes(b'\x7fCNT' + b'\x00' * 128)
            elif verb == 'pkg_restorenpbind':
                restore_cmds.append(cmd)
                self.assertEqual(Path(cmd[3]).read_bytes(), valid_npbind)
            return ''

        with patch.object(universal_mod, 'PKGTOOL_EXE', fake_pkgtool), \
             patch.object(universal_mod, 'ROOT', self.tmp), \
             patch.object(universal_mod, '_load_core_module', side_effect=_load_real), \
             patch.object(universal_mod, '_stream_subprocess', side_effect=fake_stream):
            dest = universal_mod.run_universal_merge(
                base_pkg=base_pkg,
                update_pkg=upd_pkg,
                packager_path=packager,
            )

        self.assertEqual(len(restore_cmds), 1)
        self.assertEqual(restore_cmds[0][0], str(fake_pkgtool))
        self.assertLess(verbs_in_order.index('img_create'), verbs_in_order.index('pkg_restorenpbind'))
        self.assertLess(verbs_in_order.index('pkg_restorenpbind'), verbs_in_order.index('img_verify'))
        merge_report = json.loads((dest / 'merge-report.json').read_text(encoding='utf-8'))
        self.assertTrue(merge_report['npbind_preserved'])

        # Audit all core/static/*.py scripts that invoke subprocess to ensure CREATE_NO_WINDOW is applied
        for rel in (
            'core/static/build.py',
            'core/static/compile.py',
            'core/static/package.py',
            'core/static/recover_original.py',
            'core/static/restore_npbind.py',
            'core/static/stage_package.py',
            'core/static/verify_fs.py',
            'core/static/verify_package.py',
        ):
            src = (repo_root / rel).read_text(encoding='utf-8')
            self.assertIn('creationflags=', src, f'{rel} is missing creationflags=CREATE_NO_WINDOW')
        stage_src = (repo_root / 'core/static/stage_package.py').read_text(encoding='utf-8')
        self.assertEqual(stage_src.count('creationflags=creation'), 2)

    def test_frozen_path_resolution_byo_setup_card_and_packaging_specs(self):
        import os
        import sys
        import zipfile
        from unittest.mock import patch
        from rb4builder import common as common_mod
        from rb4builder.gui import universal as universal_mod
        from rb4builder.gui.byo import (
            CYB1K_RELEASES_URL, ByoToolsSetupCard, import_packager_into_tools, is_packager_installed,
        )
        from rb4builder.gui.main_window import MainWindow

        repo_root = Path(__file__).resolve().parents[1]

        # 1. Frozen vs unfrozen path resolution in rb4builder/common.py
        unfrozen_root, unfrozen_bundle = common_mod.resolve_roots()
        self.assertEqual(unfrozen_root, repo_root)
        self.assertEqual(unfrozen_bundle, repo_root)

        fake_app_dir = self.tmp / 'installed-app'
        fake_meipass = fake_app_dir / '_internal'
        fake_meipass.mkdir(parents=True)
        fake_exe = fake_app_dir / 'RB4DX-PKGDX.exe'
        fake_exe.write_bytes(b'MZ')
        with patch.object(sys, 'frozen', True, create=True), \
             patch.object(sys, '_MEIPASS', str(fake_meipass), create=True), \
             patch.object(sys, 'executable', str(fake_exe)):
            f_root, f_bundle = common_mod.resolve_roots()
            self.assertEqual(f_root, fake_app_dir.resolve())
            self.assertEqual(f_bundle, fake_meipass.resolve())

            # Frozen build_cli_command uses rb4dx-cli.exe instead of python builder.py
            cid = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
            standalone = inspect_pkg_file(_write_fake_pkg(
                self.tmp / 'rb4_merged.pkg', cid,
                {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
            ))
            dx_dir = self.tmp / 'dx_frozen'
            (dx_dir / 'ps4/dx').mkdir(parents=True)
            (dx_dir / 'ps4/dx/test.dta').write_text('ok', encoding='utf-8')
            pair = classify_game_pkgs([standalone])
            with patch.object(universal_mod, 'ROOT', fake_app_dir):
                frozen_cmd = build_cli_command(
                    mode='rb4dx_standalone', pair=pair, deluxe_path=dx_dir,
                    packager_path=fake_app_dir / 'inputs/tools/orbis-pub-cmd.exe',
                )
            self.assertEqual(frozen_cmd[0], str(fake_app_dir / 'rb4dx-cli.exe'))
            self.assertEqual(frozen_cmd[1], 'build')

        # 2. First-run BYO Setup Card visibility & local import (.exe with siblings + .zip archive)
        app_root = self.tmp / 'byo-app'
        app_root.mkdir()
        self.assertFalse(is_packager_installed(root=app_root))

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        settings_file = self.tmp / 'byo-settings.json'
        win = MainWindow(settings_path=settings_file, app_root=app_root, dotnet_detector=lambda: '8.0.404')
        try:
            self.assertFalse(win.byo_card.isHidden())
            self.assertFalse(win.byo_card.byo_actions_widget.isHidden())
            self.assertFalse(win.windowIcon().isNull())
            self.assertIn(CYB1K_RELEASES_URL, win.byo_card.download_link.text())
            self.assertEqual(win.byo_card.open_folder_btn.text(), 'Open Tools Folder')
            self.assertIn('inputs/tools/', win.byo_card.import_btn.text())

            # Import from a local folder containing orbis-pub-cmd.exe + sibling DLL + ext/
            src_tools = self.tmp / 'user-fpkg-387'
            (src_tools / 'ext').mkdir(parents=True)
            (src_tools / 'orbis-pub-cmd.exe').write_bytes(b'MZ-FAKE-PACKAGER')
            (src_tools / 'helper.dll').write_bytes(b'DLL')
            (src_tools / 'ext/sub.bin').write_bytes(b'EXT')

            installed, _ = import_packager_into_tools(src_tools / 'orbis-pub-cmd.exe', root=app_root)
            self.assertEqual(installed, app_root / 'inputs/tools/orbis-pub-cmd.exe')
            self.assertTrue((app_root / 'inputs/tools/helper.dll').is_file())
            self.assertTrue((app_root / 'inputs/tools/ext/sub.bin').is_file())
            self.assertTrue(is_packager_installed(root=app_root))

            win._on_byo_packager_imported(str(installed))
            # BYO import row hides immediately; readiness bar stays visible until toolchain cache is also ready
            self.assertTrue(win.byo_card.byo_actions_widget.isHidden())
            self.assertTrue(win.byo_card.readiness.packager.ready)
            self.assertFalse(win.byo_card.isHidden())
            self.assertEqual(win.updater_tab.packager_edit.text(), str(installed))

            # Also test importing from a ZIP archive into a clean app root
            app_root_zip = self.tmp / 'byo-app-zip'
            app_root_zip.mkdir()
            zip_src = self.tmp / 'PS4-Fake-PKG-Tools-3.87.zip'
            with zipfile.ZipFile(zip_src, 'w') as zf:
                zf.writestr('FakePKG/orbis-pub-cmd.exe', b'MZ-ZIP-PACKAGER')
                zf.writestr('FakePKG/lib.dll', b'LIB')
                zf.writestr('FakePKG/ext/data.bin', b'DATA')
            installed_zip, _ = import_packager_into_tools(zip_src, root=app_root_zip)
            self.assertEqual(installed_zip, app_root_zip / 'inputs/tools/orbis-pub-cmd.exe')
            self.assertTrue((app_root_zip / 'inputs/tools/lib.dll').is_file())
            self.assertTrue((app_root_zip / 'inputs/tools/ext/data.bin').is_file())
        finally:
            win.close()
            app.processEvents()

        # 3. Verify banner-styled icon assets, packaging spec, Inno Setup script, and GitHub Actions workflow invariants
        ico_path = repo_root / 'docs/images/app-icon.ico'
        png_path = repo_root / 'docs/images/app-icon.png'
        self.assertTrue(ico_path.is_file())
        self.assertTrue(png_path.is_file())
        ico_hdr = ico_path.read_bytes()[:6]
        reserved, img_type, img_count = struct.unpack('<HHH', ico_hdr)
        self.assertEqual((reserved, img_type), (0, 1))
        self.assertGreaterEqual(img_count, 5)

        spec_text = (repo_root / 'packaging/rb4dx-pkgdx.spec').read_text(encoding='utf-8')
        for expected in ('RB4DX-PKGDX', 'rb4dx-cli', 'app-icon.ico', 'core', 'patches', 'dependencies.lock.json'):
            self.assertIn(expected, spec_text)
        self.assertNotIn('orbis-pub-cmd.exe', spec_text)

        iss_text = (repo_root / 'packaging/installer.iss').read_text(encoding='utf-8')
        self.assertIn('PrivilegesRequired=lowest', iss_text)
        self.assertIn(r'SetupIconFile=..\docs\images\app-icon.ico', iss_text)
        self.assertIn(r'{localappdata}\Programs\RB4DX-PKGDX', iss_text)
        self.assertIn('{autodesktop}', iss_text)
        self.assertIn('{autoprograms}', iss_text)
        self.assertIn('uninsneveruninstall', iss_text)
        self.assertIn(r'Excludes: "inputs\*,dist\*,.portable"', iss_text)

        wf_text = (repo_root / '.github/workflows/release-windows.yml').read_text(encoding='utf-8')
        self.assertIn('packaging/rb4dx-pkgdx.spec', wf_text)
        self.assertIn('packaging\\installer.iss', wf_text)
        self.assertIn('RB4DX-PKGDX-$version-win-x64.zip', wf_text)
        self.assertIn('RB4DX-PKGDX-$version-Setup.exe', wf_text)
        self.assertIn('SHA256SUMS.txt', wf_text)
        self.assertIn('python -m unittest discover -s tests -v', wf_text)
        self.assertIn('python gui.py --smoke-test', wf_text)

    def test_readiness_checklist_three_items_and_background_setup_worker(self):
        import os
        import sys
        import time
        from unittest.mock import patch
        from rb4builder.gui.byo import (
            ByoToolsSetupCard, build_setup_cli_command, evaluate_readiness,
        )
        from rb4builder.setup import LLVM_REQUIRED_BINS

        app_root = self.tmp / 'readiness-root'
        app_root.mkdir()

        # 1. All 3 items missing
        def missing_dotnet():
            raise RuntimeError('Windows .NET 8+ SDK is required.')

        st0 = evaluate_readiness(root=app_root, dotnet_detector=missing_dotnet)
        self.assertFalse(st0.packager.ready)
        self.assertFalse(st0.dotnet.ready)
        self.assertFalse(st0.toolchain.ready)
        self.assertFalse(st0.all_ready)
        self.assertTrue(st0.needs_setup)

        # 2. Setup CLI command builds correctly for unfrozen & frozen modes
        self.assertEqual(build_setup_cli_command(app_root)[-2:], [str(app_root / 'builder.py'), 'setup'])
        with patch.object(sys, 'frozen', True, create=True):
            self.assertEqual(build_setup_cli_command(app_root), [str(app_root / 'rb4dx-cli.exe'), 'setup'])

        # 3. Widget reflects missing .NET 8 (Run Setup disabled) -> .NET ready -> Run First-Time Setup worker -> all ready hides card
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        def populate_toolchain_cache(root, log_cb=None, progress_cb=None, cancel_check=None):
            if log_cb:
                log_cb('Publishing native Windows PkgTool.Local.exe (win-x64)...')
            if progress_cb:
                progress_cb(5, 5, 'Native toolchain setup complete.')
            cache = Path(root) / '.cache'
            (cache / 'tools/pkgtool-win-x64').mkdir(parents=True, exist_ok=True)
            (cache / 'tools/pkgtool-win-x64/PkgTool.Local.exe').write_bytes(b'MZ')
            llvm_bin = cache / 'tools/llvm-18.1.8/bin'
            llvm_bin.mkdir(parents=True, exist_ok=True)
            for name in LLVM_REQUIRED_BINS:
                (llvm_bin / name).write_bytes(b'MZ')
            (cache / 'oo-sdk/include').mkdir(parents=True, exist_ok=True)
            (cache / 'oo-sdk/include/stdio.h').write_text('// ok\n', encoding='utf-8')
            (cache / 'oo-sdk/bin/windows').mkdir(parents=True, exist_ok=True)
            (cache / 'oo-sdk/bin/windows/create-fself.exe').write_bytes(b'MZ')
            (cache / 'setup.json').write_text('{"mode":"native-windows"}\n', encoding='utf-8')
            return True

        card_no_dotnet = ByoToolsSetupCard(root=app_root, dotnet_detector=missing_dotnet, setup_runner=populate_toolchain_cache)
        self.assertFalse(card_no_dotnet.isHidden())
        self.assertFalse(card_no_dotnet.run_setup_btn.isEnabled())
        card_no_dotnet.close()

        # Now with .NET 8 SDK present: Run First-Time Setup runs in background and updates readiness
        (app_root / 'inputs/tools').mkdir(parents=True, exist_ok=True)
        (app_root / 'inputs/tools/orbis-pub-cmd.exe').write_bytes(b'MZ')
        card = ByoToolsSetupCard(root=app_root, dotnet_detector=lambda: '8.0.404', setup_runner=populate_toolchain_cache)
        try:
            self.assertFalse(card.isHidden())
            self.assertTrue(card.byo_actions_widget.isHidden())
            self.assertTrue(card.run_setup_btn.isEnabled())
            done_events = []
            card.setup_completed.connect(lambda: done_events.append(True))

            card.start_first_time_setup()
            deadline = time.monotonic() + 5.0
            while card._setup_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()

            self.assertEqual(done_events, [True])
            self.assertTrue(card.readiness.all_ready)
            self.assertTrue(card.readiness.toolchain.ready)
            self.assertTrue(card.run_setup_btn.isHidden())
            self.assertTrue(card.isHidden())
        finally:
            card.close()
            app.processEvents()

    def test_disk_space_preflight_thresholds_and_tab_cancel_or_proceed(self):
        import os
        from collections import namedtuple
        from types import SimpleNamespace
        from unittest.mock import patch
        from rb4builder.gui import tab_dlc as tab_dlc_mod
        from rb4builder.gui import tab_merger as tab_merger_mod
        from rb4builder.gui import tab_updater as tab_updater_mod
        from rb4builder.gui.preflight import (
            GIB, MIN_BASE_UPDATE_MERGE_BYTES, MIN_DLC_MERGE_BYTES,
            MIN_RB4DX_REPACK_BYTES, MIN_RB4DX_STOCK_UPDATE_BYTES,
            check_workspace_disk_space, estimate_dlc_merge_required_bytes,
            estimate_game_merge_required_bytes, estimate_rb4dx_update_required_bytes,
        )

        DiskUsage = namedtuple('DiskUsage', ['total', 'used', 'free'])

        # 1. Floor & scaling thresholds
        small_pair = [SimpleNamespace(size=1 * GIB, path=None), SimpleNamespace(size=2 * GIB, path=None)]
        self.assertEqual(estimate_game_merge_required_bytes(small_pair, apply_rb4dx=False), MIN_BASE_UPDATE_MERGE_BYTES)
        large_pair = [SimpleNamespace(size=16 * GIB, path=None), SimpleNamespace(size=6 * GIB, path=None)]
        self.assertGreater(estimate_game_merge_required_bytes(large_pair, apply_rb4dx=False), 45 * GIB)
        self.assertGreater(
            estimate_game_merge_required_bytes(large_pair, apply_rb4dx=True),
            estimate_game_merge_required_bytes(large_pair, apply_rb4dx=False),
        )

        small_pkg = SimpleNamespace(size=1 * GIB, path=None)
        self.assertEqual(estimate_rb4dx_update_required_bytes(small_pkg, asset_only_repack=False), MIN_RB4DX_STOCK_UPDATE_BYTES)
        self.assertEqual(estimate_rb4dx_update_required_bytes(small_pkg, asset_only_repack=True), MIN_RB4DX_REPACK_BYTES)

        dlc_items = [
            SimpleNamespace(size=4 * GIB, keep=True, error=''),
            SimpleNamespace(size=10 * GIB, keep=False, error=''),  # skipped -> excluded
            SimpleNamespace(size=6 * GIB, keep=True, error='bad'),  # errored -> excluded
        ]
        self.assertEqual(estimate_dlc_merge_required_bytes([]), MIN_DLC_MERGE_BYTES)
        self.assertEqual(estimate_dlc_merge_required_bytes(dlc_items), int(4 * GIB * 2.5) + GIB)

        # 2. Low vs sufficient free space detection
        low_res = check_workspace_disk_space(
            35 * GIB,
            workspace_path=self.tmp / '.work',
            disk_usage_fn=lambda _p: DiskUsage(500 * GIB, 480 * GIB, 20 * GIB),
        )
        self.assertFalse(low_res.ok)
        self.assertAlmostEqual(low_res.required_gb, 35.0, places=1)
        self.assertAlmostEqual(low_res.available_gb, 20.0, places=1)
        self.assertAlmostEqual(low_res.shortfall_gb, 15.0, places=1)
        self.assertIn('35.0 GB', low_res.message)
        self.assertIn('20.0 GB', low_res.message)

        ok_res = check_workspace_disk_space(
            35 * GIB,
            workspace_path=self.tmp / '.work',
            disk_usage_fn=lambda _p: DiskUsage(500 * GIB, 400 * GIB, 100 * GIB),
        )
        self.assertTrue(ok_res.ok)
        self.assertEqual(ok_res.shortfall_bytes, 0)

        # 3. Verify GameMergerTab, UpdaterTab, and DlcMergerTab abort when user cancels low-disk warning
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        cid = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        base_info = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'disk_base.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        ))
        upd_info = inspect_pkg_file(_write_fake_pkg(
            self.tmp / 'disk_upd.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        ))

        merger = tab_merger_mod.GameMergerTab({'apply_rb4dx_on_merge': False})
        merger.base_pkg = base_info
        merger.update_pkg = upd_info
        with patch.object(tab_merger_mod, 'check_workspace_disk_space', return_value=low_res), \
             patch.object(tab_merger_mod, 'confirm_disk_space_or_warn', return_value=False) as mock_warn:
            merger._start_merge()
            mock_warn.assert_called_once()
            self.assertIsNone(merger._worker)
        merger.close()

        updater = tab_updater_mod.UpdaterTab({})
        updater.pkg_info = base_info
        updater.deluxe_path = self.tmp / 'dx.zip'
        with patch.object(tab_updater_mod, 'check_workspace_disk_space', return_value=low_res), \
             patch.object(tab_updater_mod, 'confirm_disk_space_or_warn', return_value=False) as mock_warn:
            updater._start_update()
            mock_warn.assert_called_once()
            self.assertIsNone(updater._worker)
        updater.close()

        dlc_tab = tab_dlc_mod.DlcMergerTab({'dlc_content_id': 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001'})
        dlc_tab.items = [SimpleNamespace(size=4 * GIB, keep=True, error='', path=self.tmp / 'song.pkg')]
        with patch.object(tab_dlc_mod, 'check_workspace_disk_space', return_value=low_res), \
             patch.object(tab_dlc_mod, 'confirm_disk_space_or_warn', return_value=False) as mock_warn:
            dlc_tab._start_merge()
            mock_warn.assert_called_once()
            self.assertIsNone(dlc_tab._build_worker)
        dlc_tab.close()
        app.processEvents()

    def test_visual_polish_version_info_inno_bmps_live_telemetry_and_taskbar_alert(self):
        import importlib.util
        import os
        import struct
        import time
        from types import SimpleNamespace
        from unittest.mock import patch
        from rb4builder.gui.main_window import MainWindow
        from rb4builder.gui.theme import DARK_STYLESHEET
        from rb4builder.gui.widgets import (
            GIB, MIB, find_active_output_pkg_size, format_byte_size,
            format_elapsed, format_telemetry_text,
        )

        repo_root = Path(__file__).resolve().parents[1]

        # 1. Banner-aligned theme palette (orange -> crimson -> electric blue)
        self.assertIn('#f97316', DARK_STYLESHEET)
        self.assertIn('#e11d48', DARK_STYLESHEET)
        self.assertIn('#2563eb', DARK_STYLESHEET)
        self.assertNotIn('#0284c7', DARK_STYLESHEET)
        self.assertNotIn('#38bdf8', DARK_STYLESHEET)

        # 2. Windows EXE VSVersionInfo builder & PyInstaller spec wiring
        vi_spec = importlib.util.spec_from_file_location('packaging_version_info', repo_root / 'packaging/version_info.py')
        vi_helper = importlib.util.module_from_spec(vi_spec)
        vi_spec.loader.exec_module(vi_helper)

        self.assertEqual(vi_helper.parse_version_tuple('0.2.1'), (0, 2, 1, 0))
        self.assertEqual(vi_helper.parse_version_tuple('v1.4.2.9'), (1, 4, 2, 9))
        with patch.dict(os.environ, {'APP_VERSION': 'v0.2.1'}):
            self.assertEqual(vi_helper.read_app_version(repo_root), '0.2.1')

        meta = vi_helper.build_version_metadata(
            original_filename='RB4DX-PKGDX.exe',
            file_description='RB4DX PKGDX GUI',
            internal_name='RB4DX-PKGDX',
            version='0.2.1',
        )
        self.assertEqual(meta['filevers'], (0, 2, 1, 0))
        self.assertEqual(meta['strings']['ProductName'], 'RB4DX PKGDX')
        self.assertEqual(meta['strings']['OriginalFilename'], 'RB4DX-PKGDX.exe')
        self.assertEqual(meta['strings']['InternalName'], 'RB4DX-PKGDX')
        self.assertEqual(meta['strings']['FileVersion'], '0.2.1.0')
        self.assertEqual(meta['strings']['ProductVersion'], '0.2.1')

        fake_vi = SimpleNamespace(
            VSVersionInfo=lambda **kw: ('VSVersionInfo', kw),
            FixedFileInfo=lambda **kw: ('FixedFileInfo', kw),
            StringFileInfo=lambda kids: ('StringFileInfo', kids),
            StringTable=lambda lang, entries: ('StringTable', lang, entries),
            StringStruct=lambda k, v: (k, v),
            VarFileInfo=lambda kids: ('VarFileInfo', kids),
            VarStruct=lambda k, v: (k, v),
        )
        built_vi = vi_helper.build_vs_version_info(
            original_filename='rb4dx-cli.exe',
            file_description='CLI Helper',
            version='0.2.1',
            vi_module=fake_vi,
        )
        self.assertEqual(built_vi[0], 'VSVersionInfo')
        self.assertEqual(built_vi[1]['ffi'][1]['filevers'], (0, 2, 1, 0))

        spec_text = (repo_root / 'packaging/rb4dx-pkgdx.spec').read_text(encoding='utf-8')
        self.assertIn('from version_info import build_vs_version_info', spec_text)
        self.assertIn('version=GUI_VERSION_INFO', spec_text)
        self.assertIn('version=CLI_VERSION_INFO', spec_text)

        # 3. Inno Setup 24-bit BMP wizard branding assets & .iss wiring
        for rel, exp_w, exp_h in (
            ('docs/images/installer-sidebar.bmp', 164, 314),
            ('docs/images/installer-small.bmp', 58, 58),
        ):
            raw = (repo_root / rel).read_bytes()
            self.assertEqual(raw[:2], b'BM', rel)
            w, h, planes, bpp = struct.unpack_from('<iiHH', raw, 18)
            self.assertEqual((w, abs(h), planes, bpp), (exp_w, exp_h, 1, 24), rel)

        iss_text = (repo_root / 'packaging/installer.iss').read_text(encoding='utf-8')
        self.assertIn('WizardStyle=modern', iss_text)
        self.assertIn(r'WizardImageFile=..\docs\images\installer-sidebar.bmp', iss_text)
        self.assertIn(r'WizardSmallImageFile=..\docs\images\installer-small.bmp', iss_text)

        # 4. Elapsed timer formatting, active output PKG polling, and taskbar completion alert
        self.assertEqual(format_elapsed(0), '00:00')
        self.assertEqual(format_elapsed(102.7), '01:42')
        self.assertEqual(format_byte_size(512 * MIB), '512.0 MiB')
        self.assertEqual(format_byte_size(int(4.82 * GIB)), '4.82 GiB')
        self.assertEqual(format_telemetry_text(102, None), 'Elapsed 01:42')
        self.assertEqual(format_telemetry_text(102, int(4.82 * GIB)), 'Elapsed 01:42 · Output 4.82 GiB')

        work_root = self.tmp / '.work'
        run_out = work_root / 'merge-CUSA02084-test/out'
        run_out.mkdir(parents=True)
        started_wall = time.time() - 0.5
        self.assertIsNone(find_active_output_pkg_size(work_root, since_timestamp=started_wall))
        out_pkg = run_out / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg'
        out_pkg.write_bytes(b'\x7fCNT' + b'\x00' * (2 * MIB))
        self.assertEqual(find_active_output_pkg_size(work_root, since_timestamp=started_wall), out_pkg.stat().st_size)

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        win = MainWindow(
            settings_path=self.tmp / 'telemetry-settings.json',
            app_root=self.tmp,
            dotnet_detector=lambda: '8.0.404',
        )
        try:
            with patch.object(QApplication, 'alert') as mock_alert:
                # Start worker -> telemetry timer active and visible
                win.merger_tab.busy_changed.emit(True)
                self.assertTrue(win.log_drawer._telemetry_timer.isActive())
                self.assertFalse(win.log_drawer.telemetry_label.isHidden())
                # Simulate img_create writing an active output PKG after build start
                live_pkg = run_out / 'live-build.pkg'
                live_pkg.write_bytes(b'\x7fCNT' + b'\x00' * (2 * MIB))
                win.log_drawer._tick_telemetry()
                self.assertIn('Elapsed ', win.log_drawer.telemetry_label.text())
                self.assertIn('Output 2.0 MiB', win.log_drawer.telemetry_label.text())

                # Finish while unfocused -> stops timer and triggers QApplication.alert(win, 0)
                with patch.object(win, 'isActiveWindow', return_value=False):
                    win.merger_tab.busy_changed.emit(False)
                self.assertFalse(win.log_drawer._telemetry_timer.isActive())
                mock_alert.assert_called_once_with(win, 0)

                # Finish while active -> does NOT flash taskbar unnecessarily
                mock_alert.reset_mock()
                win.updater_tab.busy_changed.emit(True)
                with patch.object(win, 'isActiveWindow', return_value=True):
                    win.updater_tab.busy_changed.emit(False)
                mock_alert.assert_not_called()
        finally:
            win.close()
            app.processEvents()

    def test_copy_diagnostics_scrubbing_console_rename_and_app_update_checker_v021(self):
        import io
        import json
        import os
        import time
        import urllib.error
        from rb4builder.gui import GUI_VERSION
        from rb4builder.gui.tab_utilities import UtilitiesTab
        from rb4builder.gui.updater import (
            APP_LATEST_RELEASE_URL, check_app_update, compare_app_versions, parse_semver_tuple,
        )
        from rb4builder.gui.widgets import (
            CollapsibleLogDrawer, build_diagnostics_text, scrub_sensitive_paths,
        )

        repo_root = Path(__file__).resolve().parents[1]

        # 1. Version bump check (0.5.0)
        self.assertEqual(GUI_VERSION, '0.5.0')
        iss_text = (repo_root / 'packaging/installer.iss').read_text(encoding='utf-8')
        self.assertIn('#define AppVersion "0.5.0"', iss_text)

        # 2. Username / home-path scrubbing + build-report summary + 100-line tail in Copy Diagnostics
        dirty = (
            r'Failed at C:\Users\secretalice\Desktop\RB4DX\inputs\base.pkg '
            'and D:/Users/secretalice/AppData/Local/Temp/run.log for user secretalice'
        )
        clean = scrub_sensitive_paths(dirty, username='secretalice', home_dir=r'C:\Users\secretalice')
        self.assertNotIn('secretalice', clean.lower())
        self.assertIn(r'C:\Users\<user>', clean)

        diag_root = self.tmp / 'diag-root'
        rep_dir = diag_root / 'dist/20261231T000000Z-abc123'
        rep_dir.mkdir(parents=True)
        (rep_dir / 'build-report.json').write_text(json.dumps({
            'id': '20261231T000000Z-abc123',
            'profile': 'us-02.21',
            'package': {'mode': 'app', 'output_name': 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg', 'sha256': 'a' * 64},
            'executable': {'output_sha256': 'b' * 64},
            'warnings': ['non-reference dump'],
        }), encoding='utf-8')

        many_lines = '\n'.join(f'line {i}: C:\\Users\\secretalice\\work\\f{i}' for i in range(1, 131))
        diag = build_diagnostics_text(
            many_lines,
            app_version=GUI_VERSION,
            root=diag_root,
            tail_lines=100,
            username='secretalice',
            home_dir=r'C:\Users\secretalice',
        )
        self.assertIn(f'App Version: {GUI_VERSION}', diag)
        self.assertIn('build-report.json', diag)
        self.assertIn('warnings_count: 1', diag)
        self.assertIn('last 100 line(s)', diag)
        self.assertNotIn('line 30:', diag)
        self.assertIn('line 31:', diag)
        self.assertIn('line 130:', diag)
        self.assertNotIn('secretalice', diag.lower())

        # 3. Version comparison & on-demand app update checker (update, up-to-date, rate-limit, offline)
        self.assertEqual(parse_semver_tuple('v0.2.1'), (0, 2, 1))
        self.assertEqual(compare_app_versions('0.2.1', 'v0.2.2'), -1)
        self.assertEqual(compare_app_versions('0.2.1', 'v0.2.1'), 0)
        self.assertEqual(compare_app_versions('0.2.10', 'v0.2.2'), 1)
        self.assertEqual(compare_app_versions('0.2.1', 'v0.2.0'), 1)

        seen_urls = []
        def fake_newer(url):
            seen_urls.append(url)
            return {
                'tag_name': 'v0.2.2',
                'name': 'v0.2.2',
                'html_url': 'https://github.com/GRIshKNACK/RB4DX-Builder/releases/tag/v0.2.2',
                'published_at': '2027-01-02T00:00:00Z',
            }
        newer = check_app_update('0.2.1', fetcher=fake_newer)
        self.assertEqual(seen_urls, [APP_LATEST_RELEASE_URL])
        self.assertTrue(newer.update_available)
        self.assertEqual(newer.latest_version, '0.2.2')
        self.assertEqual(newer.error, '')

        same = check_app_update('0.2.1', fetcher=lambda _u: {'tag_name': 'v0.2.1', 'html_url': 'https://github.com/GRIshKNACK/RB4DX-Builder/releases/tag/v0.2.1'})
        self.assertFalse(same.update_available)
        self.assertEqual(same.error, '')

        def rate_limited(_u):
            raise urllib.error.HTTPError(_u, 403, 'rate limit', hdrs={}, fp=io.BytesIO(b''))
        rl = check_app_update('0.2.1', fetcher=rate_limited)
        self.assertFalse(rl.update_available)
        self.assertIn('rate limit', rl.error.lower())

        def offline(_u):
            raise urllib.error.URLError('offline')
        off = check_app_update('0.2.1', fetcher=offline)
        self.assertFalse(off.update_available)
        self.assertIn('offline', off.error.lower())

        # 4. UI checks: Copy Diagnostics clipboard feedback + Renamed Console Quick Check + On-demand Utilities update button
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        drawer = CollapsibleLogDrawer(expanded=False, app_root=diag_root, app_version=GUI_VERSION)
        try:
            drawer.append_log(r'Loaded C:\Users\secretalice\pkg.pkg')
            copied = drawer.copy_diagnostics_to_clipboard()
            self.assertEqual(drawer.copy_diag_btn.text(), 'Copied!')
            self.assertTrue(drawer._copy_reset_timer.isActive())
            self.assertIn(f'App Version: {GUI_VERSION}', copied)
            self.assertEqual(QApplication.clipboard().text(), copied)
        finally:
            drawer.close()

        fetch_calls = []
        util_tab = UtilitiesTab({}, update_fetcher=lambda u: (fetch_calls.append(u) or {'tag_name': 'v9.9.9', 'html_url': 'https://github.com/GRIshKNACK/RB4DX-Builder/releases/tag/v9.9.9'}))
        try:
            # Must NEVER query GitHub on startup
            self.assertEqual(fetch_calls, [])
            self.assertEqual(util_tab.console_title_label.text(), 'Console Quick Check (PS4 / PS5)')
            self.assertIn('PS4', util_tab.ps5_output.placeholderText())
            self.assertIn('PS5', util_tab.ps5_output.placeholderText())
            self.assertIn('GoldHEN', util_tab.ps5_output.placeholderText())

            util_tab.check_for_app_updates()
            deadline = time.monotonic() + 5.0
            while util_tab._app_update_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertEqual(len(fetch_calls), 1)
            self.assertIn('v9.9.9', util_tab.app_update_label.text())
            self.assertIn('https://github.com/GRIshKNACK/RB4DX-Builder/releases/tag/v9.9.9', util_tab.app_update_label.text())
        finally:
            util_tab.close()
            app.processEvents()

    def test_standalone_pkg_inspector_npbind_badges_streaming_sha256_and_img_verify(self):
        import hashlib
        import json
        import os
        import struct
        import time
        from unittest.mock import patch
        from rb4builder.gui import pkg_verifier as pv_mod
        from rb4builder.gui.tab_utilities import UtilitiesTab

        def _write_pkg_with_npbind(path, content_id, sfo_dict, npbind_bytes=None, npbind_encrypted=False):
            sfo = _make_sfo(sfo_dict)
            entries = [(0x1000, 0, 0, sfo)]
            if npbind_bytes is not None:
                flags1 = 0x80000000 if npbind_encrypted else 0
                entries.append((pv_mod.NPBIND_ENTRY_ID, flags1, 0x3000 if npbind_encrypted else 0, npbind_bytes))
            table_off = 0x100
            data_cursor = table_off + len(entries) * 32
            header = bytearray(table_off)
            header[0:4] = b'\x7fCNT'
            struct.pack_into('>I', header, 0x10, len(entries))
            struct.pack_into('>I', header, 0x18, table_off)
            header[0x40:0x40 + len(content_id)] = content_id.encode('ascii')
            table = bytearray()
            payload = bytearray()
            for eid, f1, f2, blob in entries:
                table.extend(struct.pack('>IIIIII', eid, 0, f1, f2, data_cursor, len(blob)) + b'\x00' * 8)
                payload.extend(blob)
                data_cursor += len(blob)
            path.write_bytes(bytes(header) + bytes(table) + bytes(payload))
            return path

        body = bytearray(512)
        body[0:4] = bytes.fromhex('d294a018')
        body[0x80:0x80 + 12] = b'NPWR09056_00'
        valid_npbind = bytes(body) + hashlib.sha1(body).digest()
        zero_npbind = b'\x00' * 532

        cid_rb4 = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        cid_other = 'UP0001-CUSA99999_00-OTHERGAMEPS40000'

        # 1. Valid RB4 patched standalone PKG + valid npbind.dat
        patched_dir = self.tmp / 'insp-patched'
        patched_dir.mkdir()
        patched_pkg = _write_pkg_with_npbind(
            patched_dir / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg',
            cid_rb4,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
            npbind_bytes=valid_npbind,
        )
        (patched_dir / 'build-report.json').write_text(json.dumps({
            'package': {'output_name': patched_pkg.name},
            'executable': {'output_sha256': 'c' * 64},
        }), encoding='utf-8')
        res_patched = pv_mod.inspect_standalone_pkg(patched_pkg, root=self.tmp)
        self.assertEqual(res_patched.pkg_info.title_id, 'CUSA02084')
        self.assertEqual(res_patched.pkg_info.effective_version, '02.21')
        self.assertIn('Standalone App', res_patched.package_type)
        self.assertEqual(res_patched.rb4dx_status.badge, 'RB4DX Patched')
        self.assertEqual(res_patched.rb4dx_status.level, 'ok')
        self.assertEqual(res_patched.npbind_status.badge, 'Valid')
        self.assertEqual(res_patched.npbind_status.level, 'ok')

        # 2. Stock RB4 standalone PKG with zeroed/invalid npbind.dat
        stock_pkg = _write_pkg_with_npbind(
            self.tmp / 'stock_zero_npbind.pkg',
            cid_rb4,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
            npbind_bytes=zero_npbind,
        )
        res_stock = pv_mod.inspect_standalone_pkg(stock_pkg, root=self.tmp)
        self.assertEqual(res_stock.rb4dx_status.badge, 'Stock')
        self.assertEqual(res_stock.npbind_status.badge, 'Zeroed / Invalid')
        self.assertEqual(res_stock.npbind_status.level, 'block')

        # 3. Non-RB4 PKG with no npbind.dat & DLC PKG (ac) -> Non-RB4 / N/A + Not Present / N/A
        other_pkg = _write_pkg_with_npbind(
            self.tmp / 'other_game.pkg',
            cid_other,
            {'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
            npbind_bytes=None,
        )
        res_other = pv_mod.inspect_standalone_pkg(other_pkg, root=self.tmp)
        self.assertEqual(res_other.rb4dx_status.badge, 'Non-RB4 / N/A')
        self.assertEqual(res_other.npbind_status.badge, 'Not Present / N/A')

        dlc_pkg = _write_pkg_with_npbind(
            self.tmp / 'song_dlc.pkg',
            'UP8802-CUSA02084_00-SONG000000000001',
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'ac', 'VERSION': '01.00'},
            npbind_bytes=valid_npbind,
        )
        res_dlc = pv_mod.inspect_standalone_pkg(dlc_pkg, root=self.tmp)
        self.assertEqual(res_dlc.rb4dx_status.badge, 'Non-RB4 / N/A')
        self.assertEqual(res_dlc.npbind_status.badge, 'Not Present / N/A')

        # 4. Encrypted NPBIND_DAT when PkgTool.Local.exe is absent -> Encrypted (Run Setup)
        enc_pkg = _write_pkg_with_npbind(
            self.tmp / 'encrypted_npbind.pkg',
            cid_rb4,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
            npbind_bytes=b'\xab' * 532,
            npbind_encrypted=True,
        )
        res_enc = pv_mod.inspect_standalone_pkg(enc_pkg, root=self.tmp)
        self.assertEqual(res_enc.npbind_status.badge, 'Encrypted (Run Setup)')
        self.assertEqual(res_enc.npbind_status.level, 'warn')

        # 5. Streaming SHA-256 matches hashlib.sha256 with progress callbacks
        prog_ticks = []
        streamed_digest = pv_mod.compute_file_sha256_streaming(
            patched_pkg, chunk_size=128, progress_cb=lambda c, t, m: prog_ticks.append((c, t, m)),
        )
        self.assertEqual(streamed_digest, hashlib.sha256(patched_pkg.read_bytes()).hexdigest())
        self.assertGreaterEqual(len(prog_ticks), 2)

        # 6. img_verify command construction & missing orbis-pub-cmd.exe handling
        missing_root = self.tmp / 'no-packager-root'
        missing_root.mkdir()
        with self.assertRaisesRegex(RuntimeError, r'orbis-pub-cmd\.exe not found'):
            pv_mod.run_pkg_integrity_verify(patched_pkg, packager_path=None, root=missing_root)

        fake_packager = self.tmp / 'inputs/tools/orbis-pub-cmd.exe'
        fake_packager.parent.mkdir(parents=True, exist_ok=True)
        fake_packager.write_bytes(b'MZ')
        verify_cmd = pv_mod.build_img_verify_command(fake_packager, patched_pkg)
        self.assertEqual(
            verify_cmd,
            [str(fake_packager), 'img_verify', '--passcode', '0' * 32,
             '--format_check', 'off', '--integrity_check', 'on', str(patched_pkg)],
        )

        # 7. UtilitiesTab UI integration: missing packager disables verify button, hashing & verify workers update UI
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        util_no_pkg = UtilitiesTab({'last_packager': ''}, app_root=missing_root)
        try:
            util_no_pkg.load_pkg_for_inspection(patched_pkg)
            deadline = time.monotonic() + 5.0
            while util_no_pkg._inspect_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertEqual(util_no_pkg.meta_title_id.text(), 'CUSA02084')
            self.assertEqual(util_no_pkg.meta_rb4dx_badge.text(), 'RB4DX Patched')
            self.assertEqual(util_no_pkg.meta_npbind_badge.text(), 'Valid')
            self.assertTrue(util_no_pkg.compute_sha_btn.isEnabled())
            self.assertFalse(util_no_pkg.verify_pkg_btn.isEnabled())
            self.assertFalse(util_no_pkg.inspector_byo_hint.isHidden())

            # Compute SHA-256 in background worker & copy to clipboard
            util_no_pkg.start_sha256_hash()
            deadline = time.monotonic() + 5.0
            while util_no_pkg._hash_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertEqual(util_no_pkg.computed_sha256, streamed_digest)
            self.assertTrue(util_no_pkg.copy_sha_btn.isEnabled())
            util_no_pkg._copy_sha256()
            self.assertEqual(QApplication.clipboard().text(), streamed_digest)
        finally:
            util_no_pkg.close()

        # With packager present, Verify PKG Integrity runs img_verify via _stream_subprocess and updates badge
        util_with_pkg = UtilitiesTab({'last_packager': str(fake_packager)}, app_root=self.tmp)
        try:
            util_with_pkg.load_pkg_for_inspection(patched_pkg)
            deadline = time.monotonic() + 5.0
            while util_with_pkg._inspect_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertTrue(util_with_pkg.verify_pkg_btn.isEnabled())
            self.assertTrue(util_with_pkg.inspector_byo_hint.isHidden())

            seen_cmds = []
            def fake_verify_stream(args, **kwargs):
                seen_cmds.append([str(a) for a in args])
                return '[Debug] Verification succeeded.\n'

            with patch.object(pv_mod, '_stream_subprocess', side_effect=fake_verify_stream):
                util_with_pkg.start_pkg_verify()
                deadline = time.monotonic() + 5.0
                while util_with_pkg._verify_worker is not None and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
                app.processEvents()
            self.assertEqual(len(seen_cmds), 1)
            self.assertEqual(seen_cmds[0][1], 'img_verify')
            self.assertIn('PASS', util_with_pkg.verify_status_badge.text())
        finally:
            util_with_pkg.close()
            app.processEvents()

    def test_dlc_merger_search_filter_export_and_content_id_memory_v030(self):
        import csv
        import importlib.util
        import os
        from unittest.mock import patch
        from rb4builder.gui import GUI_VERSION
        from rb4builder.gui.dlc import (
            DlcPkgItem, dlc_item_matches_filter, export_song_list,
            next_content_id, resolve_initial_dlc_content_id,
        )
        from rb4builder.gui.settings import load_settings, save_settings
        from rb4builder.gui.tab_dlc import DlcMergerTab

        repo_root = Path(__file__).resolve().parents[1]

        # 1. Version 0.5.0 consistency across GUI, version_info, Inno Setup, and workflow
        self.assertEqual(GUI_VERSION, '0.5.0')
        vi_spec = importlib.util.spec_from_file_location('packaging_version_info_050', repo_root / 'packaging/version_info.py')
        vi_helper = importlib.util.module_from_spec(vi_spec)
        vi_spec.loader.exec_module(vi_helper)
        with os.environ.get('APP_VERSION') and patch.dict(os.environ, {'APP_VERSION': ''}) or patch.dict(os.environ, {}, clear=False):
            self.assertEqual(vi_helper.read_app_version(repo_root), '0.5.0')
        self.assertIn('#define AppVersion "0.5.0"', (repo_root / 'packaging/installer.iss').read_text(encoding='utf-8'))
        self.assertIn("$appVersion = '0.5.0'", (repo_root / '.github/workflows/release-windows.yml').read_text(encoding='utf-8'))

        # 2. Content ID auto-increment helper (default, custom prefix, rollover, no-digits)
        cid_0001 = 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001'
        self.assertEqual(next_content_id(cid_0001), 'UP8802-CUSA02084_00-RB4DXDLCMEGA0002')
        self.assertEqual(len(next_content_id(cid_0001)), 36)

        custom_99 = 'UP8802-CUSA02084_00-MYCUSTOMPACK0099'
        self.assertEqual(next_content_id(custom_99), 'UP8802-CUSA02084_00-MYCUSTOMPACK0100')
        self.assertEqual(len(next_content_id(custom_99)), 36)

        rollover = next_content_id('UP8802-CUSA02084_00-RB4DXDLCMEGA9999')
        self.assertEqual(len(rollover), 36)
        self.assertEqual(rollover, 'UP8802-CUSA02084_00-RB4DXDLCMEG10000')

        no_digits = next_content_id('UP8802-CUSA02084_00-RB4DXDLCMEGAPACK')
        self.assertEqual(len(no_digits), 36)
        self.assertTrue(no_digits.endswith('02'))

        # 3. DLC song search filter & TXT / CSV export formatting + escaping
        items = [
            DlcPkgItem(
                path=self.tmp / 'foo_everlong.pkg',
                size=42 * 1024 * 1024,
                title_id='CUSA02084',
                content_id='UP8802-CUSA02084_00-SONG000000000001',
                title='"Everlong" - Foo Fighters',
                song_shortnames=['everlong'],
                keep=True,
            ),
            DlcPkgItem(
                path=self.tmp / 'comma_pack.pkg',
                size=65 * 1024 * 1024,
                title_id='CUSA02084',
                content_id='UP8802-CUSA02084_00-SONG000000000002',
                title='Crosby, Stills & "Nash" Pack',
                artist='CSN, Band',
                song_shortnames=['suitejudyblueeyes', 'teachyourchildren'],
                keep=False,
            ),
        ]
        self.assertTrue(dlc_item_matches_filter(items[0], 'FOO FIGHTERS'))
        self.assertTrue(dlc_item_matches_filter(items[0], 'everlong'))
        self.assertTrue(dlc_item_matches_filter(items[0], 'SONG000000000001'))
        self.assertFalse(dlc_item_matches_filter(items[0], 'teachyourchildren'))
        self.assertTrue(dlc_item_matches_filter(items[1], 'csn, band'))
        self.assertTrue(dlc_item_matches_filter(items[1], 'comma_pack.pkg'))

        csv_out = self.tmp / 'songs.csv'
        csv_count = export_song_list(items, csv_out)
        self.assertEqual(csv_count, 3)
        with csv_out.open('r', encoding='utf-8', newline='') as fh:
            parsed_rows = list(csv.reader(fh))
        self.assertEqual(parsed_rows[0], ['Title', 'Artist', 'Shortname', 'Source PKG', 'Content ID', 'Status'])
        self.assertEqual(len(parsed_rows), 4)
        # Properly quoted/escaped comma and quote characters round-trip intact
        titles_artists = {(r[0], r[1], r[2]) for r in parsed_rows[1:]}
        self.assertIn(('Everlong', 'Foo Fighters', 'everlong'), titles_artists)
        self.assertIn(('Crosby, Stills & "Nash" Pack', 'CSN, Band', 'suitejudyblueeyes'), titles_artists)

        txt_out = self.tmp / 'songs.txt'
        txt_count = export_song_list(items, txt_out)
        self.assertEqual(txt_count, 3)
        txt_body = txt_out.read_text(encoding='utf-8')
        self.assertIn('Everlong — Foo Fighters [everlong]', txt_body)
        self.assertIn('Crosby, Stills & "Nash" Pack — CSN, Band [teachyourchildren]', txt_body)

        # 4. UI: live filtering hides non-matching rows without losing items/check states, and CID advances + persists across reload
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        settings_file = self.tmp / 'dlc-qol-settings.json'
        s1 = load_settings(settings_file)
        tab1 = DlcMergerTab(s1)
        try:
            tab1.items = list(items)
            tab1._refresh_table()
            self.assertTrue(tab1.export_btn.isEnabled())
            self.assertEqual(tab1.filter_count_label.text(), '3 songs')
            self.assertFalse(tab1.table.isRowHidden(0))
            self.assertFalse(tab1.table.isRowHidden(1))

            # Filter to 'everlong' -> hides row 1, keeps row 0, preserves underlying items and check state
            tab1.filter_edit.setText('Everlong')
            self.assertFalse(tab1.table.isRowHidden(0))
            self.assertTrue(tab1.table.isRowHidden(1))
            self.assertEqual(tab1.filter_count_label.text(), 'Showing 1 / 3 songs')
            self.assertEqual(len(tab1.items), 2)
            self.assertTrue(tab1.items[0].keep)
            self.assertFalse(tab1.items[1].keep)

            # Clear filter -> restores both rows and exact check states
            tab1.filter_clear_btn.click()
            self.assertFalse(tab1.table.isRowHidden(0))
            self.assertFalse(tab1.table.isRowHidden(1))
            self.assertEqual(tab1.filter_count_label.text(), '3 songs')
            self.assertTrue(tab1.items[0].keep)
            self.assertFalse(tab1.items[1].keep)

            # Simulate successful 2-part DLC merge -> CID advances past last built part (0002 -> 0003) & persists
            out_dir = self.tmp / 'dlc-out'
            out_dir.mkdir()
            tab1.cid_edit.setText('UP8802-CUSA02084_00-MYCUSTOMPACK0001')
            tab1._active_merge_cid = 'UP8802-CUSA02084_00-MYCUSTOMPACK0001'
            tab1._on_merge_done((out_dir, [
                {'content_id': 'UP8802-CUSA02084_00-MYCUSTOMPACK0001'},
                {'content_id': 'UP8802-CUSA02084_00-MYCUSTOMPACK0002'},
            ]))
            self.assertEqual(tab1.cid_edit.text(), 'UP8802-CUSA02084_00-MYCUSTOMPACK0003')
            save_settings(tab1.collect_settings(), settings_file)
        finally:
            tab1.close()

        # Reload settings into a brand-new tab -> pre-fills next unused Content ID (...0003)
        s2 = load_settings(settings_file)
        self.assertEqual(s2['dlc_last_built_content_id'], 'UP8802-CUSA02084_00-MYCUSTOMPACK0002')
        self.assertEqual(resolve_initial_dlc_content_id(s2), 'UP8802-CUSA02084_00-MYCUSTOMPACK0003')
        tab2 = DlcMergerTab(s2)
        try:
            self.assertEqual(tab2.cid_edit.text(), 'UP8802-CUSA02084_00-MYCUSTOMPACK0003')
        finally:
            tab2.close()
            app.processEvents()

    def test_nightly_rb4dx_downloader_cross_tab_sync_missing_hint_and_post_setup_refresh(self):
        import io
        import os
        import time
        import urllib.error
        import zipfile
        from unittest.mock import patch
        from rb4builder.gui import rb4dx_nightly as nightly_mod
        from rb4builder.gui.main_window import MainWindow
        from rb4builder.setup import LLVM_REQUIRED_BINS

        # 1. Asset selection: prefer exact RB4DX-PS4.zip, exclude shadps4, fallback to /releases on 404 prerelease
        rel_mixed = {
            'tag_name': 'nightly',
            'name': 'Rock Band 4 Deluxe Nightly',
            'assets': [
                {'name': 'RB4DX-ShadPS4.zip', 'size': 100, 'updated_at': '2026-12-31T00:00:00Z', 'browser_download_url': 'https://example.invalid/shad.zip'},
                {'name': 'RB4DX-PS4-Alt.zip', 'size': 200, 'updated_at': '2026-12-31T00:00:00Z', 'browser_download_url': 'https://example.invalid/alt.zip'},
                {'name': 'RB4DX-PS4.zip', 'size': 300, 'updated_at': '2026-12-31T01:00:00Z', 'browser_download_url': 'https://example.invalid/RB4DX-PS4.zip'},
            ],
        }
        chosen = nightly_mod.select_ps4_nightly_asset(rel_mixed)
        self.assertEqual(chosen.name, 'RB4DX-PS4.zip')

        # Exclude shadps4 when no real PS4 asset exists
        only_shad = {
            'tag_name': 'nightly',
            'assets': [
                {'name': 'RB4DX-ShadPS4.zip', 'size': 100, 'browser_download_url': 'https://example.invalid/shad.zip'},
                {'name': 'RB4DX-Xbox.zip', 'size': 100, 'browser_download_url': 'https://example.invalid/xbox.zip'},
            ],
        }
        with self.assertRaisesRegex(RuntimeError, r'Rock-Band-4-Deluxe/releases'):
            nightly_mod.select_ps4_nightly_asset(only_shad)

        # Prerelease fallback: /releases/latest -> 404, /releases -> returns prerelease list with PS4 ZIP
        seen_urls = []
        def prerelease_fetcher(url):
            seen_urls.append(url)
            if url == nightly_mod.RB4DX_LATEST_RELEASE_URL:
                raise urllib.error.HTTPError(url, 404, 'Not Found', hdrs={}, fp=io.BytesIO(b''))
            return [
                {'tag_name': 'v1.0', 'prerelease': False, 'assets': []},
                {'tag_name': 'nightly', 'prerelease': True, 'assets': [
                    {'name': 'RB4DX-ShadPS4.zip', 'size': 50, 'browser_download_url': 'https://example.invalid/shad.zip'},
                    {'name': 'RB4DX-Custom-PS4.zip', 'size': 400, 'updated_at': '2026-12-31T02:00:00Z', 'browser_download_url': 'https://example.invalid/ps4.zip'},
                ]},
            ]
        fallback_asset = nightly_mod.fetch_latest_ps4_nightly_asset(fetcher=prerelease_fetcher)
        self.assertEqual(seen_urls, [nightly_mod.RB4DX_LATEST_RELEASE_URL, nightly_mod.RB4DX_RELEASES_URL])
        self.assertEqual(fallback_asset.name, 'RB4DX-Custom-PS4.zip')

        # Rate-limit (403/429) and offline (URLError) give actionable messages linking to Releases page
        for code in (403, 429):
            with self.assertRaisesRegex(RuntimeError, r'rate limit.*Rock-Band-4-Deluxe/releases'):
                nightly_mod.fetch_latest_ps4_nightly_asset(
                    fetcher=lambda u, c=code: (_ for _ in ()).throw(urllib.error.HTTPError(u, c, 'limit', hdrs={}, fp=io.BytesIO(b'')))
                )
        with self.assertRaisesRegex(RuntimeError, r'offline.*Rock-Band-4-Deluxe/releases'):
            nightly_mod.fetch_latest_ps4_nightly_asset(
                fetcher=lambda u: (_ for _ in ()).throw(urllib.error.URLError('offline'))
            )

        # 2. Streaming download -> .part atomic replace -> ZIP validation (valid + corrupt rejection)
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w') as zf:
            zf.writestr('RB4DX/ps4/config/rb_config.dta_dta_ps4', b'cfg')
            zf.writestr('RB4DX/ps4/dx/menu.dta_dta_ps4', b'menu')
        valid_zip_bytes = zip_buf.getvalue()

        class _FakeResp(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.headers = {'Content-Length': str(len(data))}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.close()

        app_root = self.tmp / 'nightly-app'
        app_root.mkdir()
        prog_events = []
        dl_res = nightly_mod.download_nightly_rb4dx_to_inputs(
            app_root=app_root,
            fetcher=lambda _u: rel_mixed,
            opener=lambda _u: _FakeResp(valid_zip_bytes),
            progress_cb=lambda cur, tot, msg: prog_events.append((cur, tot, msg)),
        )
        self.assertEqual(dl_res.path, (app_root / 'inputs/RB4DX-PS4.zip').resolve())
        self.assertTrue(dl_res.path.is_file())
        self.assertFalse((app_root / 'inputs/RB4DX-PS4.zip.part').exists())
        self.assertTrue(zipfile.is_zipfile(dl_res.path))
        self.assertIn('Nightly updated', dl_res.badge_text)
        self.assertGreaterEqual(len(prog_events), 2)

        # Corrupt download MUST fail ZIP verification, clean up .part, and preserve existing valid ZIP
        with self.assertRaisesRegex(RuntimeError, r'not a valid ZIP'):
            nightly_mod.download_nightly_rb4dx_to_inputs(
                app_root=app_root,
                fetcher=lambda _u: rel_mixed,
                opener=lambda _u: _FakeResp(b'NOT A ZIP FILE'),
            )
        self.assertFalse((app_root / 'inputs/RB4DX-PS4.zip.part').exists())
        self.assertEqual(dl_res.path.read_bytes(), valid_zip_bytes)

        # 3. GUI end-to-end: zero network on startup, amber missing-ZIP hint, Get Nightly sync across both tabs,
        #    post-setup immediate tab refresh, and saved ZIP auto-restore on relaunch
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        clean_root = self.tmp / 'fresh-install-root'
        clean_root.mkdir()
        settings_file = self.tmp / 'fresh-install-settings.json'

        cid = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        base_pkg = _write_fake_pkg(
            self.tmp / 'rb4_base.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
        )
        upd_pkg = _write_fake_pkg(
            self.tmp / 'rb4_upd.pkg', cid,
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
        )

        def fake_setup_runner(root, log_cb=None, progress_cb=None, cancel_check=None):
            cache = Path(root) / '.cache'
            (cache / 'tools/pkgtool-win-x64').mkdir(parents=True, exist_ok=True)
            (cache / 'tools/pkgtool-win-x64/PkgTool.Local.exe').write_bytes(b'MZ')
            llvm_bin = cache / 'tools/llvm-18.1.8/bin'
            llvm_bin.mkdir(parents=True, exist_ok=True)
            for name in LLVM_REQUIRED_BINS:
                (llvm_bin / name).write_bytes(b'MZ')
            (cache / 'oo-sdk/include').mkdir(parents=True, exist_ok=True)
            (cache / 'oo-sdk/include/stdio.h').write_text('// ok\n', encoding='utf-8')
            (cache / 'oo-sdk/bin/windows').mkdir(parents=True, exist_ok=True)
            (cache / 'oo-sdk/bin/windows/create-fself.exe').write_bytes(b'MZ')
            (cache / 'setup.json').write_text('{"mode":"native-windows"}\n', encoding='utf-8')
            return True

        # Ensure zero automatic network calls on MainWindow startup
        with patch.object(nightly_mod.urllib.request, 'urlopen', side_effect=AssertionError('Unexpected startup network call')):
            win = MainWindow(
                settings_path=settings_file,
                app_root=clean_root,
                dotnet_detector=lambda: '8.0.404',
                setup_runner=fake_setup_runner,
            )
        try:
            # Load Base + Update in Game Merger and toggle Also apply RB4DX without a ZIP
            win.merger_tab._handle_drop([base_pkg, upd_pkg], 'base')
            win.merger_tab.apply_rb4dx_cb.setChecked(True)
            self.assertFalse(win.merger_tab.merge_btn.isEnabled())
            self.assertFalse(win.merger_tab.merge_blocker_hint.isHidden())
            self.assertIn('Get Nightly', win.merger_tab.merge_blocker_hint.text())
            self.assertIn('#fcd34d', win.merger_tab.dx_label.styleSheet())

            # Unchecking Also apply RB4DX hides hint & enables stock merge immediately
            win.merger_tab.apply_rb4dx_cb.setChecked(False)
            self.assertTrue(win.merger_tab.merge_blocker_hint.isHidden())
            self.assertTrue(win.merger_tab.merge_btn.isEnabled())

            # Re-check Also apply RB4DX, run First-Time Setup -> refreshes all tabs cleanly without restart
            win.merger_tab.apply_rb4dx_cb.setChecked(True)
            win._active_workers = 1  # simulate stale busy lock
            win.byo_card.start_first_time_setup()
            deadline = time.monotonic() + 5.0
            while win.byo_card._setup_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertEqual(win._active_workers, 0)
            self.assertTrue(win.byo_card.readiness.toolchain.ready)

            # Click Get Nightly in Game Merger -> downloads into clean_root/inputs/RB4DX-PS4.zip and syncs to BOTH tabs
            win.merger_tab._nightly_downloader = lambda **kw: nightly_mod.download_nightly_rb4dx_to_inputs(
                app_root=kw['app_root'],
                fetcher=lambda _u: rel_mixed,
                opener=lambda _u: _FakeResp(valid_zip_bytes),
                log_cb=kw.get('log_cb'),
                progress_cb=kw.get('progress_cb'),
                cancel_check=kw.get('cancel_check'),
            )
            win.merger_tab.start_get_nightly()
            deadline = time.monotonic() + 5.0
            while win.merger_tab._nightly_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()

            expected_zip = (clean_root / 'inputs/RB4DX-PS4.zip').resolve()
            self.assertTrue(expected_zip.is_file())
            self.assertEqual(win.merger_tab.deluxe_path, expected_zip)
            self.assertEqual(win.updater_tab.deluxe_path, expected_zip)
            self.assertTrue(win.merger_tab.merge_blocker_hint.isHidden())
            self.assertTrue(win.merger_tab.merge_btn.isEnabled())
            self.assertFalse(win.merger_tab.dx_nightly_badge.isHidden())
            self.assertFalse(win.updater_tab.dx_nightly_badge.isHidden())
        finally:
            win.close()
            app.processEvents()

        # Relaunch MainWindow with same settings -> saved RB4DX-PS4.zip auto-restored in BOTH tabs
        win2 = MainWindow(
            settings_path=settings_file,
            app_root=clean_root,
            dotnet_detector=lambda: '8.0.404',
        )
        try:
            self.assertEqual(win2.merger_tab.deluxe_path.resolve(), expected_zip)
            self.assertEqual(win2.updater_tab.deluxe_path.resolve(), expected_zip)
        finally:
            win2.close()
            app.processEvents()

    def test_footer_progress_bar_completion_states_clear_reset_and_ascii_setup_logs(self):
        import hashlib
        import io
        import os
        import sys
        import time
        import zipfile
        from unittest.mock import patch
        from rb4builder import setup as setup_mod
        from rb4builder.gui import rb4dx_nightly as nightly_mod
        from rb4builder.gui.lan_sender import FtpTransferResult
        from rb4builder.gui.main_window import MainWindow
        from rb4builder.gui.pkg_verifier import PkgVerifyResult
        from rb4builder.gui.universal import _stream_subprocess

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        app_root = self.tmp / 'progress-states-root'
        app_root.mkdir()
        settings_file = self.tmp / 'progress-states-settings.json'

        def fake_setup_runner(root, log_cb=None, progress_cb=None, cancel_check=None):
            if progress_cb:
                progress_cb(3, 5, 'Preparing OpenOrbis SDK...')
                progress_cb(5, 5, 'Native toolchain setup complete.')
            cache = Path(root) / '.cache'
            (cache / 'tools/pkgtool-win-x64').mkdir(parents=True, exist_ok=True)
            (cache / 'tools/pkgtool-win-x64/PkgTool.Local.exe').write_bytes(b'MZ')
            llvm_bin = cache / 'tools/llvm-18.1.8/bin'
            llvm_bin.mkdir(parents=True, exist_ok=True)
            for name in setup_mod.LLVM_REQUIRED_BINS:
                (llvm_bin / name).write_bytes(b'MZ')
            (cache / 'oo-sdk/include').mkdir(parents=True, exist_ok=True)
            (cache / 'oo-sdk/include/stdio.h').write_text('// ok\n', encoding='utf-8')
            (cache / 'oo-sdk/bin/windows').mkdir(parents=True, exist_ok=True)
            (cache / 'oo-sdk/bin/windows/create-fself.exe').write_bytes(b'MZ')
            (cache / 'setup.json').write_text('{"mode":"native-windows"}\n', encoding='utf-8')
            return True

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w') as zf:
            zf.writestr('RB4DX/ps4/dx/menu.dta_dta_ps4', b'menu')
        valid_zip_bytes = zip_buf.getvalue()

        class _FakeResp(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.headers = {'Content-Length': str(len(data))}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.close()

        rel_payload = {
            'tag_name': 'nightly',
            'name': 'Rock Band 4 Deluxe Nightly',
            'assets': [{
                'name': 'RB4DX-PS4.zip',
                'size': len(valid_zip_bytes),
                'updated_at': '2026-12-31T01:00:00Z',
                'browser_download_url': 'https://example.invalid/RB4DX-PS4.zip',
            }],
        }

        win = MainWindow(
            settings_path=settings_file,
            app_root=app_root,
            dotnet_detector=lambda: '8.0.404',
            setup_runner=fake_setup_runner,
        )
        try:
            pb = win.log_drawer.progress_bar
            # Fresh app_root missing packager + toolchain -> active tab (RB4DX Updater) shows 'Setup Required'
            self.assertEqual(pb.text(), 'Setup Required')
            self.assertEqual(pb.value(), 0)

            # Stage BYO orbis-pub-cmd.exe so setup completion brings readiness to full ready state
            packager_exe = app_root / 'inputs/tools/orbis-pub-cmd.exe'
            packager_exe.parent.mkdir(parents=True, exist_ok=True)
            packager_exe.write_bytes(b'MZ')

            # 1. First-time setup finishes -> transitions directly to active tab readiness (never '5/5 (100%)')
            win.byo_card.start_first_time_setup()
            deadline = time.monotonic() + 5.0
            while win.byo_card._setup_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertEqual(pb.text(), 'Select Update PKG')
            self.assertEqual(win.log_drawer.status_label.text(), 'Native toolchain cache ready.')
            self.assertNotIn('5/5', pb.text())

            # 2. Single-step / byte-percentage progress uses clean '%p%' (never '0/1' or '42/100')
            win.log_drawer.set_progress(42, 100, 'Downloading...')
            self.assertEqual(pb.text(), '42%')
            win.log_drawer.set_progress(500, 1000, 'Hashing...')
            self.assertEqual(pb.text(), '50%')
            win.log_drawer.set_progress(0, 1, 'Starting...')
            self.assertEqual(pb.text(), '0%')

            # 3. Context-aware Game Merger readiness + Nightly download transition
            cid_us = 'UP8802-CUSA02084_00-ROCKBAND4PS40000'
            base_pkg = _write_fake_pkg(
                self.tmp / 'rb4_base_ready.pkg', cid_us,
                {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'},
            )
            upd_pkg = _write_fake_pkg(
                self.tmp / 'rb4_upd_ready.pkg', cid_us,
                {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
            )
            win.tabs.setCurrentWidget(win.merger_tab)
            self.assertEqual(pb.text(), 'Select Base & Update PKGs')
            win.merger_tab._handle_drop([base_pkg], 'base')
            self.assertEqual(pb.text(), 'Select Update PKG')
            win.merger_tab._handle_drop([upd_pkg], 'update')
            self.assertEqual(pb.text(), 'Ready to Merge')
            win.merger_tab.apply_rb4dx_cb.setChecked(True)
            self.assertEqual(pb.text(), 'Select or Download RB4DX')

            # Nightly RB4DX download finishes -> directly shows 'Ready to Merge RB4DX', clears stale Elapsed,
            # and preserves the left status text ('RB4DX-PS4.zip · Nightly updated (...)')
            win.merger_tab._nightly_downloader = lambda **kw: nightly_mod.download_nightly_rb4dx_to_inputs(
                app_root=kw['app_root'],
                fetcher=lambda _u: rel_payload,
                opener=lambda _u: _FakeResp(valid_zip_bytes),
                log_cb=kw.get('log_cb'),
                progress_cb=kw.get('progress_cb'),
                cancel_check=kw.get('cancel_check'),
            )
            win.merger_tab.start_get_nightly()
            deadline = time.monotonic() + 5.0
            while win.merger_tab._nightly_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()
            self.assertEqual(pb.text(), 'Ready to Merge RB4DX')
            self.assertNotIn('1/1', pb.text())
            self.assertNotEqual(pb.text(), 'Nightly Ready')
            self.assertEqual(win.log_drawer.telemetry_label.text(), '')
            self.assertTrue(win.log_drawer.telemetry_label.isHidden())
            self.assertIn('Nightly updated', win.log_drawer.status_label.text())

            # Unchecking RB4DX immediately switches footer to 'Ready to Merge'
            win.merger_tab.apply_rb4dx_cb.setChecked(False)
            self.assertEqual(pb.text(), 'Ready to Merge')

            # Tab switching updates footer bar immediately across all 5 tabs
            win.tabs.setCurrentWidget(win.dlc_tab)
            self.assertEqual(pb.text(), 'Add DLC PKGs')
            win.tabs.setCurrentWidget(win.lan_tab)
            self.assertEqual(pb.text(), 'Select PKG to Send')
            win.tabs.setCurrentWidget(win.utilities_tab)
            self.assertEqual(pb.text(), 'Ready')
            win.tabs.setCurrentWidget(win.merger_tab)
            self.assertEqual(pb.text(), 'Ready to Merge')

            # 4. Starting a subsequent multi-step job restores active numeric formatting
            win.log_drawer.set_progress(2, 6, 'Extracting update...')
            self.assertEqual(pb.text(), '2/6 (33%)')

            # 5. Major completion/failure/cancel transitions are preserved across tabs
            out_dir = self.tmp / 'fake-out'
            out_dir.mkdir()
            (out_dir / 'built.pkg').write_bytes(b'\x7fCNT' + b'\x00' * 128)
            win.merger_tab._on_done(out_dir)
            self.assertEqual(pb.text(), 'Build Complete')

            win.updater_tab._on_build_done(out_dir)
            self.assertEqual(pb.text(), 'Build Complete')

            win.dlc_tab._on_merge_done((out_dir, []))
            self.assertEqual(pb.text(), 'Build Complete')

            win.lan_tab._on_ftp_done(FtpTransferResult(
                host='192.168.1.50', port=2121, remote_path='/data/pkg/a.pkg',
                bytes_sent=1024, elapsed_seconds=1.0, avg_mb_per_s=1.0,
            ))
            self.assertEqual(pb.text(), 'Transfer Complete')

            win.utilities_tab.inspected_pkg_path = self.tmp / 'sample.pkg'
            win.utilities_tab._on_hash_done('a' * 64)
            self.assertEqual(pb.text(), 'Complete')

            win.utilities_tab._on_verify_done(PkgVerifyResult(ok=True, exit_code=0, output='OK', summary='OK'))
            self.assertEqual(pb.text(), 'Verified')

            win.lan_tab._on_ftp_failed('FTP upload cancelled by user.')
            self.assertEqual(pb.text(), 'Canceled')

            win.utilities_tab._on_verify_done(PkgVerifyResult(ok=False, exit_code=1, output='Corrupt', summary='Fail'))
            self.assertEqual(pb.text(), 'Failed')

            # 6. Clicking Clear clears sticky badge, resets Elapsed, and syncs to active tab readiness
            win.tabs.setCurrentWidget(win.utilities_tab)
            win.utilities_tab.inspected_pkg_path = None
            win.log_drawer.start_activity(work_root=self.tmp)
            win.log_drawer.stop_activity()
            self.assertFalse(win.log_drawer.telemetry_label.isHidden())
            self.assertIn('Elapsed', win.log_drawer.telemetry_label.text())
            win.log_drawer.clear_btn.click()
            self.assertEqual(pb.value(), 0)
            self.assertEqual(pb.text(), 'Ready')
            self.assertEqual(win.log_drawer.telemetry_label.text(), '')
            self.assertTrue(win.log_drawer.telemetry_label.isHidden())
            self.assertEqual(win.log_drawer.log_view.toPlainText(), '')
        finally:
            win.close()
            app.processEvents()

        # 7. setup.py progress logs use pure ASCII separators (zero non-ASCII mojibake)
        captured_logs = []
        payload = b'RB4DX_SETUP_TEST' * 64
        expected_sha = hashlib.sha256(payload).hexdigest()
        dest_file = self.tmp / 'openorbis.tar.gz'
        with patch.object(setup_mod, '_log', side_effect=captured_logs.append):
            setup_mod._download_file_verified(
                'https://example.invalid/openorbis.tar.gz',
                dest_file,
                expected_sha,
                label='OpenOrbis v0.5.4',
                opener=lambda _u: _FakeResp(payload),
            )
        self.assertTrue(captured_logs)
        for line in captured_logs:
            self.assertTrue(line.isascii(), f'Non-ASCII character in setup.py log: {line!r}')
            self.assertNotIn('\ufffd', line)
        self.assertTrue(any('| SHA-256 OK.' in line for line in captured_logs))

        # 8. _stream_subprocess injects PYTHONUTF8=1 & PYTHONIOENCODING=utf-8 and decodes UTF-8 cleanly
        streamed_lines = []
        out = _stream_subprocess(
            [
                sys.executable,
                '-c',
                "import os; print(os.environ.get('PYTHONUTF8'), os.environ.get('PYTHONIOENCODING'), 'UTF8-OK | SHA-256 OK.')",
            ],
            cwd=self.tmp,
            log_cb=streamed_lines.append,
        )
        self.assertIn('1 utf-8 UTF8-OK | SHA-256 OK.', out)
        self.assertNotIn('\ufffd', out)

    def test_frozen_core_imports_ascii_stage_headers_and_bounded_error_dialogs_v043(self):
        import os
        import re
        import subprocess
        import sys
        from rb4builder.common import collect_core_script_imports
        from rb4builder.gui.widgets import show_error_dialog, summarize_error_for_dialog

        repo_root = Path(__file__).resolve().parents[1]

        # 1. AST scan of core/**/*.py finds difflib & all other required stdlib/3rd-party modules
        core_mods = collect_core_script_imports(repo_root / 'core')
        for expected in (
            'base64', 'capstone', 'capstone.x86_const', 'ctypes', 'datetime',
            'difflib', 'elftools.elf.elffile', 'hashlib', 'json', 'os',
            'pathlib', 're', 'shutil', 'struct', 'subprocess', 'sys',
            'tempfile', 'xml.etree.ElementTree',
        ):
            self.assertIn(expected, core_mods)

        spec_text = (repo_root / 'packaging/rb4dx-pkgdx.spec').read_text(encoding='utf-8')
        self.assertIn('collect_core_script_imports', spec_text)
        for mod in core_mods:
            self.assertIn(f"'{mod}'", spec_text, f'Expected explicit hiddenimport {mod!r} in rb4dx-pkgdx.spec')

        workflow_text = (repo_root / '.github/workflows/release-windows.yml').read_text(encoding='utf-8')
        self.assertIn('--check-frozen-imports', workflow_text)

        # 2. builder.py --check-frozen-imports passes cleanly with exit 0
        res = subprocess.run(
            [sys.executable, str(repo_root / 'builder.py'), '--check-frozen-imports'],
            cwd=str(repo_root),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding='utf-8',
            errors='replace',
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
        self.assertEqual(res.returncode, 0, res.stdout)
        self.assertIn('Frozen imports OK:', res.stdout)

        # 3. Pure ASCII stage progress headers in pipeline.py & universal.py (no middle-dot mojibake)
        for rel in ('rb4builder/pipeline.py', 'rb4builder/gui/universal.py'):
            src = (repo_root / rel).read_text(encoding='utf-8')
            for lineno, line in enumerate(src.splitlines(), 1):
                if re.search(r'\b\d+(?:-\d+)?/[68]\b', line):
                    self.assertNotIn('\u00b7', line, f'Non-ASCII middle dot in {rel}:{lineno}: {line}')
                    self.assertTrue(line.isascii(), f'Non-ASCII char in stage header {rel}:{lineno}: {line}')

        # 4. Bounded error dialog caps main text and tucks long multi-line tracebacks into detailedText
        long_output = '\n'.join(
            ['Command failed with exit code 1.']
            + [f'stdout progress line {i}: processing entry {i}' for i in range(1, 65)]
            + [
                'Traceback (most recent call last):',
                '  File "core/native/prepare_adapter.py", line 12, in <module>',
                "ModuleNotFoundError: No module named 'difflib'",
            ]
        )
        summary, details = summarize_error_for_dialog(long_output)
        self.assertLessEqual(len(summary.splitlines()), 4)
        self.assertLessEqual(len(summary), 360)
        self.assertIn("ModuleNotFoundError: No module named 'difflib'", summary)
        self.assertEqual(details, long_output)

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])
        box = show_error_dialog(None, 'Merge Failed', long_output, exec_dialog=False)
        try:
            self.assertEqual(box.windowTitle(), 'Merge Failed')
            self.assertLessEqual(len(box.text().splitlines()), 4)
            self.assertIn("ModuleNotFoundError: No module named 'difflib'", box.text())
            self.assertEqual(box.detailedText(), long_output)
        finally:
            box.close()

        short_box = show_error_dialog(None, 'Short Error', 'Missing base PKG file.', exec_dialog=False)
        try:
            self.assertEqual(short_box.text(), 'Missing base PKG file.')
            self.assertEqual(short_box.detailedText(), '')
        finally:
            short_box.close()
            app.processEvents()

    def test_advanced_collapsible_sections_default_collapsed_across_all_tabs_v050(self):
        import os
        from rb4builder.gui.main_window import MainWindow

        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance() or QApplication([])

        win = MainWindow(
            settings_path=self.tmp / 'v050-collapsed-settings.json',
            app_root=self.tmp,
            dotnet_detector=lambda: '8.0.404',
        )
        try:
            # All 4 build/transfer tabs have Advanced sections collapsed by default
            self.assertTrue(win.updater_tab.advanced_section.is_collapsed())
            self.assertTrue(win.merger_tab.advanced_section.is_collapsed())
            self.assertTrue(win.dlc_tab.advanced_section.is_collapsed())
            self.assertTrue(win.lan_tab.advanced_section.is_collapsed())

            # Game Merger preserves default Standalone App = checked while collapsed
            self.assertTrue(win.merger_tab.standalone_app_cb.isChecked())
            self.assertEqual(win.merger_tab.advanced_section.badge_label.text(), '')

            # Enabling a non-default advanced flag surfaces a compact badge even while collapsed
            win.merger_tab.allow_sfo_mismatch_cb.setChecked(True)
            self.assertEqual(win.merger_tab.advanced_section.badge_label.text(), 'Custom')
            self.assertTrue(win.merger_tab.advanced_section.is_collapsed())

            # Toggling expands and collapses cleanly
            win.merger_tab.advanced_section.toggle()
            self.assertTrue(win.merger_tab.advanced_section.is_expanded())
            win.merger_tab.advanced_section.toggle()
            self.assertTrue(win.merger_tab.advanced_section.is_collapsed())
        finally:
            win.close()
            app.processEvents()


if __name__ == '__main__':
    unittest.main()
