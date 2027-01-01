"""Unit tests for v0.6.0: /data/RB4DX/override/ hook, RB4DX FTP delta console sync, and UI."""
import ftplib
import hashlib
import importlib.util
import json
import os
import posixpath
import shutil
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path
from unittest.mock import patch

from rb4builder import common, pipeline
from rb4builder.gui import GUI_VERSION
from rb4builder.gui.rb4dx_nightly import NightlyDownloadAsset
from rb4builder.gui.rb4dx_sync import (
    GOLDHEN_PLUGIN_DIR,
    HEN_ASSET_DIR,
    NEXHEN_PLUGIN_DIR,
    PLUGIN_PRX_NAME,
    STANDALONE_OVERRIDE_DIR,
    SYNC_MANIFEST_NAME,
    ConsoleSyncResult,
    NightlySyncStatus,
    check_nightly_update_status,
    compute_sync_diff,
    index_deluxe_bundle,
    is_protected_user_config,
    sync_deluxe_bundle_to_console,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_deluxe_zip(dest: Path, files: dict[str, bytes], *, prefix: str = 'RB4DX/', plugin_bytes: bytes | None = b'PRX-V1'):
    with zipfile.ZipFile(dest, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for rel, payload in files.items():
            zf.writestr(prefix + rel, payload)
        if plugin_bytes is not None:
            zf.writestr('plugins/RB4DX-Plugin.prx', plugin_bytes)
    return dest


class _FakeFtpServer:
    """In-memory fake FTP client implementing the subset of ftplib.FTP used by rb4dx_sync."""

    def __init__(self, *, dirs=None, files=None, fail_on_file=None):
        self.dirs = {'/'} | {('/' + d.strip('/')) for d in (dirs or [])}
        self.files: dict[str, bytes] = {}
        for k, v in (files or {}).items():
            norm = '/' + k.strip('/')
            self.files[norm] = v
            parent = posixpath.dirname(norm)
            while parent and parent != '/':
                self.dirs.add(parent)
                parent = posixpath.dirname(parent)
        self.fail_on_file = fail_on_file
        self.connected = None
        self.logged_in = None
        self.pasv = False
        self.uploaded_paths: list[str] = []
        self.deleted_paths: list[str] = []
        self.closed = False

    def connect(self, host, port=21, timeout=None):
        self.connected = (host, port)
        return '220 FakeFTP Ready'

    def login(self, user='anonymous', passwd=''):
        self.logged_in = (user, passwd)
        return '230 Logged in'

    def set_pasv(self, val):
        self.pasv = bool(val)

    def cwd(self, path):
        norm = '/' if path == '/' else '/' + path.strip('/')
        if norm not in self.dirs:
            raise ftplib.error_perm(f'550 No such directory: {norm}')
        return '250 OK'

    def mkd(self, path):
        norm = '/' + path.strip('/')
        if norm in self.dirs:
            raise ftplib.error_perm(f'550 Exists: {norm}')
        self.dirs.add(norm)
        return norm

    def retrbinary(self, cmd, callback, blocksize=8192):
        path = '/' + cmd.split(' ', 1)[1].strip().strip('/')
        if path not in self.files:
            raise ftplib.error_perm(f'550 Not found: {path}')
        callback(self.files[path])
        return '226 OK'

    def storbinary(self, cmd, fp, blocksize=8192, callback=None):
        path = '/' + cmd.split(' ', 1)[1].strip().strip('/')
        chunks = []
        while True:
            buf = fp.read(blocksize)
            if not buf:
                break
            if self.fail_on_file and path.endswith(self.fail_on_file):
                raise RuntimeError('Simulated network drop')
            chunks.append(buf)
            if callback:
                callback(buf)
        self.files[path] = b''.join(chunks)
        self.uploaded_paths.append(path)
        return '226 OK'

    def delete(self, path):
        norm = '/' + path.strip('/')
        if norm not in self.files:
            raise ftplib.error_perm(f'550 Not found: {norm}')
        del self.files[norm]
        self.deleted_paths.append(norm)
        return '250 Deleted'

    def quit(self):
        self.closed = True
        return '221 Bye'

    def close(self):
        self.closed = True


class StaticOverrideHookAndReportTests(unittest.TestCase):
    def test_static_fs_override_hook_and_native_verify_fs(self):
        fs_c = (REPO_ROOT / 'core/static/fs.c').read_text(encoding='utf-8')
        check_fs_c = (REPO_ROOT / 'core/static/verification/check_fs.c').read_text(encoding='utf-8')
        self.assertIn('/data/RB4DX/override/', fs_c)
        self.assertIn('dx_app0_override', fs_c)
        self.assertIn('format_bounded', fs_c)
        self.assertIn('/data/RB4DX/override/ps4/dx/asset.dta', check_fs_c)
        self.assertIn('/data/RB4DX/dx_settings.dta', check_fs_c)

        # If portable LLVM 18.1.8 is cached on this machine, compile & run verify_fs.py natively end-to-end.
        clang = common.llvm_tool_path('clang.exe')
        if clang.is_file():
            spec = importlib.util.spec_from_file_location('verify_fs_v060', REPO_ROOT / 'core/static/verify_fs.py')
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            with tempfile.TemporaryDirectory(prefix='rb4dx-vfs-v060-') as tmp:
                work = Path(tmp)
                shutil.copytree(REPO_ROOT / 'core/static', work / 'static')
                rep = mod.run_verify_fs(work_root=work, clang_exe=clang)
                self.assertEqual(rep['result'], 'passed')
                out_txt = (work / 'static/verification/output.txt').read_text(encoding='utf-8')
                self.assertIn('/data/RB4DX/override/', out_txt)

    def test_make_build_report_records_override_flag_and_plugin_prx_sha256(self):
        prx_sha = 'a' * 64
        report = pipeline.make_build_report(
            identity='20260601T000000Z-deadbeef',
            evidence={
                'package_mode': 'app',
                'update_pkg': {'sha256': '1' * 64, 'reference_sha256_match': True},
                'deluxe': {'bundled_plugin_sha256': [prx_sha], 'reference_plugin_match': True},
            },
            selection={'prefix': 'RB4DX/', 'bundled_plugin_sha256': [prx_sha]},
            tool_versions={'clang': '18.1.8'},
            source_hashes={'fs.c': '2' * 64},
            compiled={'output_sha256': '3' * 64},
            verification={'package_mode': 'app', 'sha256': '4' * 64},
        )
        self.assertTrue(report['supports_data_override'])
        self.assertEqual(report['rb4dx_plugin_prx_sha256'], prx_sha)


class Rb4dxSyncBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rb4dx-sync-test-'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_manifest_diff_and_user_config_safety_guard(self):
        # User settings/save/customization/index files are always protected.
        for protected in (
            'dx_settings.dta',
            'ps4/dx_modifiers.dta',
            'dx_values.dta',
            'dx_high_scores.dta',
            'customs.dta',
            'customs/my_song.mid',
            '.index-a',
            '.rb4dx_sync.json',
            'static.log',
        ):
            self.assertTrue(is_protected_user_config(protected), f'Expected protected: {protected}')
        self.assertFalse(is_protected_user_config('ps4/config/rb_config.dta_dta_ps4'))
        self.assertFalse(is_protected_user_config('ps4/dx/ui/dx_menu.dta'))

        local = {
            'ps4/config/rb_config.dta_dta_ps4': 'sha_same',
            'ps4/dx/menu.dta': 'sha_new_v2',
            'ps4/dx/added.dta': 'sha_added',
            'dx_settings.dta': 'sha_should_ignore',
            'customs/song.dta': 'sha_should_ignore_2',
        }
        remote = {
            'files': {
                'ps4/config/rb_config.dta_dta_ps4': 'sha_same',
                'ps4/dx/menu.dta': 'sha_old_v1',
                'ps4/dx/obsolete.dta': 'sha_removed',
                'dx_settings.dta': 'sha_user_keep',
                'customs_cache.dta': 'sha_user_keep_2',
            }
        }
        diff = compute_sync_diff(local, remote)
        self.assertEqual(diff.added, ['ps4/dx/added.dta'])
        self.assertEqual(diff.modified, ['ps4/dx/menu.dta'])
        self.assertEqual(diff.unchanged, ['ps4/config/rb_config.dta_dta_ps4'])
        self.assertEqual(diff.removed, ['ps4/dx/obsolete.dta'])

        # force_full marks unchanged files as modified too while still excluding protected configs
        diff_full = compute_sync_diff(local, remote, force_full=True)
        self.assertEqual(diff_full.modified, ['ps4/config/rb_config.dta_dta_ps4', 'ps4/dx/menu.dta'])
        self.assertEqual(diff_full.unchanged, [])

    def test_ftp_delta_sync_standalone_override_prx_change_and_build_report_fallback(self):
        prx_v1 = b'PRX-BINARY-V1'
        prx_v2 = b'PRX-BINARY-V2'
        prx_v1_sha = hashlib.sha256(prx_v1).hexdigest()
        prx_v2_sha = hashlib.sha256(prx_v2).hexdigest()

        # Simulate dist/<run>/build-report.json recording v1 PRX hash for first-time sync comparison
        report_dir = self.tmp / 'dist/run-1'
        report_dir.mkdir(parents=True)
        (report_dir / 'build-report.json').write_text(
            json.dumps({'supports_data_override': True, 'rb4dx_plugin_prx_sha256': prx_v1_sha}),
            encoding='utf-8',
        )

        zip_v2 = _make_deluxe_zip(
            self.tmp / 'RB4DX-PS4.zip',
            {
                'ps4/config/rb_config.dta_dta_ps4': b'CFG-SAME',
                'ps4/dx/menu.dta': b'MENU-V2',
                'ps4/dx/new_asset.dta': b'NEW-ASSET',
                'dx_settings.dta': b'NEVER-UPLOAD-SETTINGS',
            },
            plugin_bytes=prx_v2,
        )

        # Console already has /data/RB4DX (user settings + unmanaged file) and prior manifest with CFG-SAME + obsolete
        cfg_sha = hashlib.sha256(b'CFG-SAME').hexdigest()
        existing_manifest = {
            'schema_version': 1,
            'mode': 'standalone_override',
            'plugin_prx_sha256': prx_v1_sha,
            'files': {
                'ps4/config/rb_config.dta_dta_ps4': cfg_sha,
                'ps4/dx/menu.dta': hashlib.sha256(b'MENU-V1').hexdigest(),
                'ps4/dx/old_obsolete.dta': hashlib.sha256(b'OLD').hexdigest(),
            },
        }
        fake_ftp = _FakeFtpServer(
            dirs=['/data/RB4DX', '/data/RB4DX/override'],
            files={
                '/data/RB4DX/dx_settings.dta': b'USER-CONFIG-SAFE',
                '/data/RB4DX/override/unmanaged_user.txt': b'KEEP-ME',
                '/data/RB4DX/override/ps4/dx/old_obsolete.dta': b'OLD',
                f'{STANDALONE_OVERRIDE_DIR}/{SYNC_MANIFEST_NAME}': json.dumps(existing_manifest).encode('utf-8'),
            },
        )
        progress_events = []
        result = sync_deluxe_bundle_to_console(
            zip_v2,
            '192.168.1.50',
            ftp_port=2121,
            sync_mode='auto',
            remove_obsolete=False,
            release_tag='nightly',
            published_at='2026-06-02T12:00:00Z',
            app_root=self.tmp,
            ftp_factory=lambda: fake_ftp,
            progress_cb=progress_events.append,
        )

        self.assertEqual(result.mode, 'standalone_override')
        self.assertEqual(result.asset_dir, STANDALONE_OVERRIDE_DIR)
        self.assertIsNone(result.plugin_dir)
        self.assertEqual(result.uploaded_count, 2)  # menu.dta + new_asset.dta ONLY (cfg unchanged)
        self.assertEqual(result.unchanged_count, 1)
        self.assertEqual(result.removed_count, 0)
        self.assertTrue(result.plugin_binary_changed)
        self.assertFalse(result.plugin_uploaded)
        self.assertTrue(result.manifest_written)
        self.assertIn('rebuild', result.advisory_message.lower())
        self.assertEqual(result.plugin_prx_sha256, prx_v2_sha)

        # Verify RB4DX-Plugin.prx was NOT uploaded into /data/RB4DX/override/
        self.assertFalse(any(p.endswith(PLUGIN_PRX_NAME) for p in fake_ftp.uploaded_paths))
        # Verify unchanged file was skipped and user settings/unmanaged files stayed intact
        self.assertNotIn('/data/RB4DX/override/ps4/config/rb_config.dta_dta_ps4', fake_ftp.uploaded_paths)
        self.assertEqual(fake_ftp.files['/data/RB4DX/dx_settings.dta'], b'USER-CONFIG-SAFE')
        self.assertEqual(fake_ftp.files['/data/RB4DX/override/unmanaged_user.txt'], b'KEEP-ME')
        self.assertIn('/data/RB4DX/override/ps4/dx/old_obsolete.dta', fake_ftp.files)
        self.assertTrue(len(progress_events) >= 2)
        self.assertEqual(progress_events[-1].file_total, 2)
        self.assertEqual(progress_events[-1].bytes_sent, progress_events[-1].total_bytes)

        # Now test remove_obsolete=True removes only manifest-managed obsolete files, never unmanaged ones
        fake_ftp2 = _FakeFtpServer(
            dirs=['/data/RB4DX', '/data/RB4DX/override'],
            files={
                '/data/RB4DX/override/unmanaged_user.txt': b'KEEP-ME',
                '/data/RB4DX/override/ps4/dx/old_obsolete.dta': b'OLD',
                f'{STANDALONE_OVERRIDE_DIR}/{SYNC_MANIFEST_NAME}': json.dumps(existing_manifest).encode('utf-8'),
            },
        )
        res2 = sync_deluxe_bundle_to_console(
            zip_v2,
            '192.168.1.50',
            sync_mode='standalone_override',
            remove_obsolete=True,
            ftp_factory=lambda: fake_ftp2,
        )
        self.assertEqual(res2.removed_count, 1)
        self.assertNotIn('/data/RB4DX/override/ps4/dx/old_obsolete.dta', fake_ftp2.files)
        self.assertIn('/data/RB4DX/override/unmanaged_user.txt', fake_ftp2.files)

    def test_ftp_delta_sync_hen_plugin_nexhen_vs_goldhen_and_cancel_preserves_manifest(self):
        prx_bytes = b'PRX-HEN-BYTES'
        bundle = _make_deluxe_zip(
            self.tmp / 'RB4DX-HEN.zip',
            {
                'ps4/config/rb_config.dta_dta_ps4': b'CFG',
                'ps4/dx/a.dta': b'AAAA' * 100,
                'ps4/dx/b.dta': b'BBBB' * 100,
            },
            plugin_bytes=prx_bytes,
        )

        # 1. nexHEN present -> plugin goes to /data/nexHEN/plugins/RB4DX-Plugin.prx
        ftp_nex = _FakeFtpServer(dirs=['/data/nexHEN', '/data/GoldHEN/RB4DX'])
        res_nex = sync_deluxe_bundle_to_console(
            bundle,
            '192.168.1.60',
            sync_mode='auto',  # no /data/RB4DX -> picks hen_plugin
            ftp_factory=lambda: ftp_nex,
        )
        self.assertEqual(res_nex.mode, 'hen_plugin')
        self.assertEqual(res_nex.asset_dir, HEN_ASSET_DIR)
        self.assertEqual(res_nex.plugin_dir, NEXHEN_PLUGIN_DIR)
        self.assertTrue(res_nex.plugin_uploaded)
        self.assertEqual(ftp_nex.files[f'{NEXHEN_PLUGIN_DIR}/{PLUGIN_PRX_NAME}'], prx_bytes)
        self.assertIn(f'{HEN_ASSET_DIR}/ps4/dx/a.dta', ftp_nex.files)

        # 2. GoldHEN only (no /data/nexHEN) -> plugin goes to /data/GoldHEN/plugins/RB4DX-Plugin.prx
        ftp_gh = _FakeFtpServer(dirs=['/data/GoldHEN', '/data/GoldHEN/RB4DX'])
        res_gh = sync_deluxe_bundle_to_console(
            bundle,
            '192.168.1.61',
            sync_mode='hen_plugin',
            ftp_factory=lambda: ftp_gh,
        )
        self.assertEqual(res_gh.plugin_dir, GOLDHEN_PLUGIN_DIR)
        self.assertEqual(ftp_gh.files[f'{GOLDHEN_PLUGIN_DIR}/{PLUGIN_PRX_NAME}'], prx_bytes)

        # 3. Mid-transfer cancellation leaves existing .rb4dx_sync.json completely untouched!
        orig_manifest_bytes = json.dumps({'schema_version': 1, 'release_tag': 'orig', 'files': {}}).encode('utf-8')
        ftp_cancel = _FakeFtpServer(
            dirs=['/data/RB4DX', '/data/RB4DX/override'],
            files={f'{STANDALONE_OVERRIDE_DIR}/{SYNC_MANIFEST_NAME}': orig_manifest_bytes},
        )
        seen_files = []

        def cancel_after_first():
            return len(seen_files) >= 1

        def on_prog(p):
            seen_files.append(p.current_file)

        with self.assertRaisesRegex(RuntimeError, 'cancelled'):
            sync_deluxe_bundle_to_console(
                bundle,
                '192.168.1.62',
                sync_mode='standalone_override',
                ftp_factory=lambda: ftp_cancel,
                progress_cb=on_prog,
                cancel_check=cancel_after_first,
            )
        self.assertEqual(ftp_cancel.files[f'{STANDALONE_OVERRIDE_DIR}/{SYNC_MANIFEST_NAME}'], orig_manifest_bytes)

    def test_check_nightly_update_status_comparison(self):
        fake_release = {
            'tag_name': 'nightly',
            'name': 'Nightly',
            'assets': [
                {
                    'name': 'RB4DX-PS4.zip',
                    'size': 123456,
                    'updated_at': '2026-06-05T10:00:00Z',
                    'browser_download_url': 'https://example.invalid/RB4DX-PS4.zip',
                }
            ],
        }
        st_new = check_nightly_update_status(
            'nightly', '2026-06-01T10:00:00Z', fetcher=lambda _u: fake_release
        )
        self.assertTrue(st_new.update_available)
        self.assertIn('2026-06-05', st_new.summary)

        st_same = check_nightly_update_status(
            'nightly', '2026-06-05T10:00:00Z', fetcher=lambda _u: fake_release
        )
        self.assertFalse(st_same.update_available)
        self.assertIn('up to date', st_same.summary.lower())


class Rb4dxSyncGuiAndPolishTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def _pump(self, ms=80):
        from PySide6.QtCore import QEventLoop, QTimer
        loop = QEventLoop()
        QTimer.singleShot(ms, loop.quit)
        loop.exec()

    def test_collapsible_section_escapes_ampersand_and_version_060_and_spec(self):
        from rb4builder.gui.widgets import CollapsibleSection

        sec = CollapsibleSection('Advanced Network & Manual Options', collapsed=True)
        self.assertEqual(sec.toggle_btn.text(), '▸ Advanced Network && Manual Options')
        sec.set_expanded(True)
        self.assertEqual(sec.toggle_btn.text(), '▾ Advanced Network && Manual Options')

        # Version 0.6.0 & packaging hiddenimports consistency
        self.assertEqual(GUI_VERSION, '0.6.0')
        spec_text = (REPO_ROOT / 'packaging/rb4dx-pkgdx.spec').read_text(encoding='utf-8')
        self.assertIn("'rb4builder.gui.rb4dx_sync'", spec_text)
        iss_text = (REPO_ROOT / 'packaging/installer.iss').read_text(encoding='utf-8')
        self.assertIn('#define AppVersion "0.6.0"', iss_text)
        wf_text = (REPO_ROOT / '.github/workflows/release-windows.yml').read_text(encoding='utf-8')
        self.assertIn("$appVersion = '0.6.0'", wf_text)

    def test_opt_in_launch_check_zero_network_when_off_and_badge_when_on(self):
        from rb4builder.gui.main_window import MainWindow
        from rb4builder.gui.settings import save_settings

        with tempfile.TemporaryDirectory(prefix='rb4dx-optin-test-') as tmp:
            app_root = Path(tmp)
            settings_path = app_root / 'settings.json'

            # 1. Default rb4dx_auto_check_nightly=False -> strictly zero network calls on startup
            save_settings({'rb4dx_auto_check_nightly': False}, settings_path)
            with patch.object(urllib.request, 'urlopen', side_effect=AssertionError('No network allowed when opt-in is OFF')):
                win = MainWindow(settings_path=settings_path, app_root=app_root)
                self._pump(480)
                self.assertFalse(win.updater_tab.auto_check_nightly_cb.isChecked())
                self.assertTrue(win.updater_tab.sync_advanced_section.is_collapsed())
                self.assertEqual(win.lan_tab.advanced_section.toggle_btn.text(), '▸ Advanced Network && Manual Options')
                # Console IP sync between UpdaterTab and LanSenderTab
                win.lan_tab.console_ip_edit.setText('192.168.7.77')
                self.assertEqual(win.updater_tab.sync_ip_edit.text(), '192.168.7.77')
                win.updater_tab.sync_ip_edit.setText('192.168.7.88')
                self.assertEqual(win.lan_tab.console_ip_edit.text(), '192.168.7.88')
                win.close()

            # 2. Opt-in rb4dx_auto_check_nightly=True -> non-blocking check updates badge & advisory banner
            save_settings(
                {'rb4dx_auto_check_nightly': True, 'rb4dx_last_synced_published_at': '2026-06-01T00:00:00Z'},
                settings_path,
            )
            fake_status = NightlySyncStatus(
                update_available=True,
                asset=NightlyDownloadAsset('RB4DX-PS4.zip', 100, '2026-06-09T00:00:00Z', 'https://example.invalid/z'),
                latest_tag='nightly',
                latest_published_at='2026-06-09T00:00:00Z',
                last_synced_tag='nightly',
                last_synced_published_at='2026-06-01T00:00:00Z',
                summary='New RB4DX Nightly available (2026-06-09)',
            )
            with patch('rb4builder.gui.tab_updater.check_nightly_update_status', return_value=fake_status) as mock_chk:
                win2 = MainWindow(settings_path=settings_path, app_root=app_root)
                self._pump(600)
                mock_chk.assert_called_once()
                self.assertIn('2026-06-09', win2.updater_tab.sync_status_badge.text())
                self.assertFalse(win2.updater_tab.sync_advisory_frame.isHidden())
                self.assertIn('2026-06-09', win2.updater_tab.sync_advisory_label.text())
                win2.close()

    def test_updater_tab_console_sync_ui_and_plugin_change_advisory_jump(self):
        from rb4builder.gui.main_window import MainWindow
        from rb4builder.gui.settings import save_settings

        with tempfile.TemporaryDirectory(prefix='rb4dx-sync-ui-') as tmp:
            app_root = Path(tmp)
            settings_path = app_root / 'settings.json'
            save_settings({'lan_console_ip': '192.168.1.99', 'rb4dx_auto_check_nightly': False}, settings_path)
            fake_zip = _make_deluxe_zip(
                app_root / 'inputs/RB4DX-PS4.zip',
                {'ps4/config/rb_config.dta_dta_ps4': b'CFG', 'ps4/dx/menu.dta': b'MENU'},
            ) if (app_root / 'inputs').mkdir(parents=True, exist_ok=True) is None else None

            win = MainWindow(settings_path=settings_path, app_root=app_root)
            tab = win.updater_tab

            def fake_sync_runner(console_ip, **kwargs):
                res = ConsoleSyncResult(
                    mode='standalone_override',
                    asset_dir=STANDALONE_OVERRIDE_DIR,
                    plugin_dir=None,
                    uploaded_count=3,
                    removed_count=0,
                    unchanged_count=10,
                    bytes_sent=1024,
                    elapsed_seconds=0.4,
                    release_tag='nightly',
                    published_at='2026-06-10T08:00:00Z',
                    plugin_prx_sha256='b' * 64,
                    plugin_binary_changed=True,
                    plugin_uploaded=False,
                    manifest_written=True,
                    advisory_message='RB4DX-Plugin.prx changed — rebuild standalone PKG for new C++ hooks.',
                )
                return res, fake_zip, 'RB4DX-PS4.zip · Nightly updated (2026-06-10)'

            tab._sync_runner = fake_sync_runner
            tab._confirm_close_cb = lambda _ip: True
            tab.start_console_sync()
            self._pump(250)

            self.assertIn('2026-06-10', tab.sync_status_badge.text())
            self.assertFalse(tab.sync_advisory_frame.isHidden())
            self.assertFalse(tab.jump_to_merger_btn.isHidden())
            self.assertIn('RB4DX-Plugin.prx changed', tab.sync_advisory_label.text())
            self.assertEqual(win.log_drawer.progress_bar.format(), 'Transfer Complete')

            # Clicking Open Game Merger jumps cleanly to Game Merger tab
            tab.jump_to_merger_btn.click()
            self.assertIs(win.tabs.currentWidget(), win.merger_tab)
            win.close()


if __name__ == '__main__':
    unittest.main()
