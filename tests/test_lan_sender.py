"""Unit tests for v0.4.0 self-contained portable mode and LAN PKG Sender (FTP, HTTP Range, RPI)."""
from pathlib import Path
from unittest.mock import patch
import ftplib
import hashlib
import http.client
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import zipfile

from rb4builder import common, setup
from rb4builder.gui import GUI_VERSION
from rb4builder.gui.lan_sender import (
    DiscoveredConsole, NEXHEN_FTP_DIR, RpiPushResult, SingleFilePkgServer,
    TransferCancelledError, build_ddp_search_packet, build_ps5_dpi_payload,
    build_rpi_install_payload, detect_local_lan_ip, discover_consoles_on_lan,
    find_latest_dist_pkg, format_discovered_console, intervals_byte_total,
    merge_byte_intervals, normalize_remote_dir, parse_byte_range,
    parse_ddp_response, push_to_nexhen_ps5_dpi,
    push_to_remote_package_installer, query_rpi_task_progress,
    resolve_direct_install_target, test_ftp_connection, upload_pkg_via_ftp,
)
from rb4builder.gui.settings import load_settings, resolve_settings_path, save_settings

REPO_ROOT = Path(__file__).resolve().parents[1]


class PortableModeIsolationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rb4dx-portable-test-'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_portable_settings_path_and_non_portable_localappdata_isolation(self):
        local_app_data = self.tmp / 'LocalAppData'
        app_root = self.tmp / 'InstalledApp'
        app_root.mkdir()

        # Non-portable Windows without legacy .gui-settings.json -> %LocalAppData%/RB4DX-PKGDX/settings.json
        non_portable_path = resolve_settings_path(
            app_root,
            env={'LOCALAPPDATA': str(local_app_data)},
            platform_name='nt',
        )
        self.assertEqual(non_portable_path, local_app_data / 'RB4DX-PKGDX/settings.json')

        # Portable via RB4DX_PORTABLE_CACHE=1 -> <app_root>/settings.json
        env_portable_path = resolve_settings_path(
            app_root,
            env={'LOCALAPPDATA': str(local_app_data), 'RB4DX_PORTABLE_CACHE': '1'},
            platform_name='nt',
        )
        self.assertEqual(env_portable_path, app_root / 'settings.json')

        # Portable via .portable marker file -> <app_root>/settings.json + <app_root>/.cache
        portable_root = self.tmp / 'PortableUSB'
        portable_root.mkdir()
        (portable_root / '.portable').write_text('portable\n', encoding='utf-8')
        self.assertTrue(common.is_portable_mode(portable_root, env={'LOCALAPPDATA': str(local_app_data)}))
        self.assertEqual(
            resolve_settings_path(portable_root, env={'LOCALAPPDATA': str(local_app_data)}, platform_name='nt'),
            portable_root / 'settings.json',
        )
        self.assertEqual(
            common.resolve_cache_dir(portable_root, env={'LOCALAPPDATA': str(local_app_data)}, platform_name='nt'),
            portable_root / '.cache',
        )

    def test_portable_mode_skips_host_system_llvm_reuse_and_caches_inside_app_root(self):
        portable_root = self.tmp / 'PortableRoot'
        portable_root.mkdir()
        (portable_root / '.portable').write_text('portable\n', encoding='utf-8')

        # Build a valid minimal LLVM ZIP payload
        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, 'w') as zf:
            for name in setup.LLVM_REQUIRED_BINS:
                zf.writestr(f'bin/{name}', b'MZ')
            zf.writestr('lib/clang/18/include/stddef.h', b'// stddef\n')
        min_bytes = zip_buf.getvalue()
        min_sha = hashlib.sha256(min_bytes).hexdigest()

        class _FakeResp(io.BytesIO):
            def __init__(self, data):
                super().__init__(data)
                self.headers = {'Content-Length': str(len(data))}
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.close()

        system_called = []

        def fail_if_system_checked():
            system_called.append(True)
            return (self.tmp / 'HostSystemLLVM', {'clang': 'clang version 18.1.8', 'lld': 'LLD 18.1.8'})

        cache_dir = common.resolve_cache_dir(portable_root, env={'LOCALAPPDATA': str(self.tmp / 'LAD')}, platform_name='nt')
        with patch.object(setup, 'verify_llvm_native', return_value={'clang': 'clang version 18.1.8', 'lld': 'LLD 18.1.8'}):
            res = setup.setup_llvm(
                spec={'version': '18.1.8', 'url': 'https://example.invalid/up.tar.xz', 'sha256': 'a' * 64},
                minimal_spec={'version': '18.1.8', 'url': 'https://example.invalid/min.zip', 'sha256': min_sha},
                cache_dir=cache_dir,
                allow_system_llvm=True,
                app_root=portable_root,
                system_detector=fail_if_system_checked,
                opener=lambda _u: _FakeResp(min_bytes),
            )
        self.assertEqual(system_called, [])
        self.assertEqual(res['source'], 'minimal-zip')
        self.assertEqual(Path(res['llvm_dir']), portable_root / '.cache/tools/llvm-18.1.8')
        self.assertTrue((portable_root / '.cache/tools/llvm-18.1.8/bin/clang.exe').is_file())

    def test_release_workflow_and_packaging_v040_and_portable_marker_rules(self):
        workflow_text = (REPO_ROOT / '.github/workflows/release-windows.yml').read_text(encoding='utf-8')
        iss_text = (REPO_ROOT / 'packaging/installer.iss').read_text(encoding='utf-8')
        spec_text = (REPO_ROOT / 'packaging/rb4dx-pkgdx.spec').read_text(encoding='utf-8')

        # Portable ZIP includes .portable marker, while Inno Setup excludes .portable
        self.assertIn('Join-Path $stage ".portable"', workflow_text)
        self.assertIn("n.endswith('/.portable')", workflow_text)
        self.assertIn('Remove-Item -Force $portableMarker', workflow_text)
        self.assertIn('Excludes: "inputs\\*,dist\\*,.portable"', iss_text)

        # Hidden imports for new LAN modules
        self.assertIn("'rb4builder.gui.lan_sender'", spec_text)
        self.assertIn("'rb4builder.gui.tab_lan'", spec_text)

        # Version 0.5.0 consistency everywhere
        self.assertEqual(GUI_VERSION, '0.5.0')
        self.assertIn('#define AppVersion "0.5.0"', iss_text)
        self.assertIn("$appVersion = '0.5.0'", workflow_text)
        vi_spec = importlib.util.spec_from_file_location('packaging_version_info_check', REPO_ROOT / 'packaging/version_info.py')
        vi_mod = importlib.util.module_from_spec(vi_spec)
        vi_spec.loader.exec_module(vi_mod)
        with patch.dict(os.environ, {'APP_VERSION': ''}):
            self.assertEqual(vi_mod.read_app_version(REPO_ROOT), '0.5.0')


class LanHttpServerAndRpiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rb4dx-lan-http-test-'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_range_header_parser_edge_cases(self):
        self.assertEqual(parse_byte_range('bytes=0-9', 100), (0, 9))
        self.assertEqual(parse_byte_range('bytes=90-999', 100), (90, 99))
        self.assertEqual(parse_byte_range('bytes=50-', 100), (50, 99))
        self.assertEqual(parse_byte_range('bytes=-16', 100), (84, 99))
        self.assertEqual(parse_byte_range('bytes=-500', 100), (0, 99))
        self.assertIsNone(parse_byte_range('bytes=100-', 100))
        self.assertIsNone(parse_byte_range('bytes=50-10', 100))
        self.assertIsNone(parse_byte_range('bytes=0-1, 2-3', 100))
        self.assertIsNone(parse_byte_range('bytes=-0', 100))
        self.assertIsNone(parse_byte_range('items=0-5', 100))
        self.assertIsNone(parse_byte_range('bytes=0-0', 0))

    def test_loopback_http_server_head_get_range_416_404_brackets_and_shutdown(self):
        payload = bytes((i * 37) & 0xFF for i in range(4096))
        pkg_name = 'Rock.Band.4_CUSA02084_v2.21_[5.05].pkg'
        pkg_file = self.tmp / pkg_name
        pkg_file.write_bytes(payload)
        (self.tmp / 'secret.txt').write_text('DO NOT EXPOSE', encoding='utf-8')

        server = SingleFilePkgServer(pkg_file, port=0, bind_host='127.0.0.1', chunk_size=64 * 1024)
        port = server.start()
        try:
            self.assertTrue(server.is_running)
            self.assertGreater(port, 0)
            url = server.pkg_url('127.0.0.1')
            self.assertIn('%5B5.05%5D', url)
            quoted_path = urllib.parse.urlsplit(url).path

            def _req(method, path, headers=None):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    conn.request(method, path, headers=headers or {})
                    resp = conn.getresponse()
                    body = resp.read()
                    return resp.status, dict(resp.getheaders()), body
                finally:
                    conn.close()

            # 1. HEAD -> 200 OK, Accept-Ranges: bytes, exact Content-Length, empty body
            st, hdrs, body = _req('HEAD', quoted_path)
            self.assertEqual(st, 200)
            self.assertEqual(hdrs.get('Accept-Ranges'), 'bytes')
            self.assertEqual(hdrs.get('Content-Length'), str(len(payload)))
            self.assertEqual(body, b'')

            # 2. Full GET -> 200 OK and exact bytes
            st, hdrs, body = _req('GET', quoted_path)
            self.assertEqual(st, 200)
            self.assertEqual(body, payload)

            # 3. Partial GET (Range: bytes=100-299) -> 206 Partial Content
            st, hdrs, body = _req('GET', quoted_path, {'Range': 'bytes=100-299'})
            self.assertEqual(st, 206)
            self.assertEqual(hdrs.get('Content-Range'), f'bytes 100-299/{len(payload)}')
            self.assertEqual(hdrs.get('Content-Length'), '200')
            self.assertEqual(body, payload[100:300])

            # 4. Open-ended & suffix Range requests -> 206 Partial Content
            st, hdrs, body = _req('GET', quoted_path, {'Range': 'bytes=4000-'})
            self.assertEqual(st, 206)
            self.assertEqual(body, payload[4000:])
            st, hdrs, body = _req('GET', quoted_path, {'Range': 'bytes=-32'})
            self.assertEqual(st, 206)
            self.assertEqual(body, payload[-32:])

            # 5. Unsatisfiable Range -> 416 Range Not Satisfiable
            st, hdrs, body = _req('GET', quoted_path, {'Range': 'bytes=99999-'})
            self.assertEqual(st, 416)
            self.assertEqual(hdrs.get('Content-Range'), f'bytes */{len(payload)}')

            # 6. Directory listing, other files, and traversal attempts -> strict 404
            for bad_path in (
                '/',
                '/secret.txt',
                '/other.pkg',
                '/../secret.txt',
                '/%2e%2e/secret.txt',
                '/sub/' + quoted_path.lstrip('/'),
            ):
                st, _, _ = _req('GET', bad_path)
                self.assertEqual(st, 404, f'Expected 404 for {bad_path}, got {st}')

            stats = server.get_stats()
            self.assertGreaterEqual(stats.requests, 6)
            self.assertEqual(stats.bytes_served, len(payload) + 200 + 96 + 32)
        finally:
            server.stop()

        self.assertFalse(server.is_running)
        with self.assertRaises(OSError):
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
            try:
                conn.request('HEAD', '/')
                conn.getresponse()
            finally:
                conn.close()

    def test_rpi_payload_and_response_handling(self):
        pkg_url = 'http://192.168.1.10:8088/Rock.Band.4_%5B5.05%5D.pkg'
        self.assertEqual(
            build_rpi_install_payload(pkg_url),
            {'type': 'direct', 'packages': [pkg_url]},
        )

        captured = {}

        class _FakeResp(io.BytesIO):
            def __init__(self, data, status=200):
                super().__init__(data)
                self.status = status
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.close()

        def ok_opener(req):
            captured['url'] = req.full_url
            captured['method'] = req.get_method()
            captured['content_type'] = req.get_header('Content-type')
            captured['body'] = json.loads(req.data.decode('utf-8'))
            return _FakeResp(json.dumps({'status': 'success', 'task_id': 42}).encode('utf-8'), 200)

        res = push_to_remote_package_installer('192.168.1.50', pkg_url, rpi_port=12800, opener=ok_opener)
        self.assertTrue(res.ok)
        self.assertEqual(res.task_id, '42')
        self.assertEqual(captured['url'], 'http://192.168.1.50:12800/api/install')
        self.assertEqual(captured['method'], 'POST')
        self.assertEqual(captured['content_type'], 'application/json')
        self.assertEqual(captured['body'], {'type': 'direct', 'packages': [pkg_url]})

        # Console JSON fail response
        fail_res = push_to_remote_package_installer(
            '192.168.1.50',
            pkg_url,
            opener=lambda _r: _FakeResp(json.dumps({'status': 'fail', 'error': 'Already installed'}).encode('utf-8'), 200),
        )
        self.assertFalse(fail_res.ok)
        self.assertIn('Already installed', fail_res.message)

        # HTTP error (500)
        http_err_res = push_to_remote_package_installer(
            '192.168.1.50',
            pkg_url,
            opener=lambda r: (_ for _ in ()).throw(
                urllib.error.HTTPError(r.full_url, 500, 'Internal Error', hdrs={}, fp=io.BytesIO(b'bad payload'))
            ),
        )
        self.assertFalse(http_err_res.ok)
        self.assertEqual(http_err_res.status_code, 500)
        self.assertIn('bad payload', http_err_res.message)

        # Network unreachable (URLError)
        net_err_res = push_to_remote_package_installer(
            '192.168.1.50',
            pkg_url,
            opener=lambda _r: (_ for _ in ()).throw(urllib.error.URLError('Connection refused')),
        )
        self.assertFalse(net_err_res.ok)
        self.assertIn('Could not reach Remote Package Installer', net_err_res.message)


class LanFtpAndGuiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='rb4dx-lan-ftp-test-'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mocked_ftp_test_chunked_upload_progress_and_cancellation(self):
        pkg_file = self.tmp / 'Game_Merged.pkg'
        payload = b'A' * (300 * 1024)
        pkg_file.write_bytes(payload)

        state = {
            'connected': None,
            'login': None,
            'pasv': None,
            'mkd': [],
            'cwd': [],
            'stored_cmd': None,
            'stored_bytes': bytearray(),
            'closed': False,
        }

        class _FakeFtp:
            def __init__(self):
                self._dirs = {'/', '/data'}

            def connect(self, host, port, timeout=None):
                state['connected'] = (host, port)
                return '220 GoldHEN FTP Ready'

            def login(self, user, passwd):
                state['login'] = (user, passwd)

            def set_pasv(self, val):
                state['pasv'] = val

            def cwd(self, path):
                state['cwd'].append(path)
                if path not in self._dirs:
                    raise ftplib.error_perm('550 Directory not found')

            def mkd(self, path):
                state['mkd'].append(path)
                self._dirs.add(path)

            def storbinary(self, cmd, fp, blocksize=8192, callback=None):
                state['stored_cmd'] = cmd
                while True:
                    buf = fp.read(blocksize)
                    if not buf:
                        break
                    state['stored_bytes'].extend(buf)
                    if callback:
                        callback(buf)

            def quit(self):
                state['closed'] = True

            def close(self):
                state['closed'] = True

        # 1. Connection test reports welcome + missing remote dir cleanly
        test_res = test_ftp_connection('192.168.1.99', 1337, remote_dir='/data/pkg/', ftp_cls=_FakeFtp)
        self.assertTrue(test_res.ok)
        self.assertEqual(state['connected'], ('192.168.1.99', 1337))
        self.assertTrue(state['pasv'])
        self.assertFalse(test_res.remote_dir_exists)
        self.assertEqual(normalize_remote_dir('\\data\\pkg\\'), '/data/pkg')

        # 2. Chunked passive upload creates /data/pkg, streams chunks, reports progress & speed
        progress_events = []
        telemetry_events = []
        up_res = upload_pkg_via_ftp(
            pkg_file,
            '192.168.1.99',
            2121,
            remote_dir='/data/pkg/',
            chunk_size=64 * 1024,
            progress_cb=lambda c, t, m: progress_events.append((c, t, m)),
            telemetry_cb=telemetry_events.append,
            ftp_cls=_FakeFtp,
        )
        self.assertEqual(state['stored_cmd'], 'STOR Game_Merged.pkg')
        self.assertEqual(bytes(state['stored_bytes']), payload)
        self.assertIn('/data/pkg', state['mkd'])
        self.assertEqual(up_res.bytes_sent, len(payload))
        self.assertEqual(up_res.remote_path, '/data/pkg/Game_Merged.pkg')
        self.assertGreaterEqual(len(telemetry_events), 1)
        self.assertEqual(telemetry_events[-1].percent, 100)
        self.assertTrue(any('MB/s' in m for _, _, m in progress_events))

        # 3. Clean mid-upload cancellation closes socket and raises TransferCancelledError
        state['stored_bytes'] = bytearray()
        state['closed'] = False
        chunks_seen = [0]

        def cancel_after_first_chunk():
            return chunks_seen[0] >= 1

        class _CancelTrackingFtp(_FakeFtp):
            def storbinary(self, cmd, fp, blocksize=8192, callback=None):
                while True:
                    buf = fp.read(blocksize)
                    if not buf:
                        break
                    chunks_seen[0] += 1
                    state['stored_bytes'].extend(buf)
                    if callback:
                        callback(buf)

        with self.assertRaises(TransferCancelledError):
            upload_pkg_via_ftp(
                pkg_file,
                '192.168.1.99',
                2121,
                chunk_size=64 * 1024,
                cancel_check=cancel_after_first_chunk,
                ftp_cls=_CancelTrackingFtp,
            )
        self.assertTrue(state['closed'])
        self.assertLess(len(state['stored_bytes']), len(payload))

    def test_lan_sender_tab_settings_no_password_persistence_latest_build_and_close_cleanup(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from rb4builder.gui.main_window import MainWindow

        # Portable app root with .portable marker -> saves to <portable_root>/settings.json
        portable_root = self.tmp / 'PortableApp'
        (portable_root / 'dist/run1').mkdir(parents=True)
        (portable_root / 'dist/run2').mkdir(parents=True)
        (portable_root / '.portable').write_text('portable\n', encoding='utf-8')

        older_pkg = portable_root / 'dist/run1/older.pkg'
        older_pkg.write_bytes(b'\x7fCNT' + b'\x00' * 1024)
        os.utime(older_pkg, (1700000000, 1700000000))
        newer_pkg = portable_root / 'dist/run2/newest_game.pkg'
        newer_pkg.write_bytes(b'\x7fCNT' + b'\x00' * 2048)
        os.utime(newer_pkg, (1800000000, 1800000000))

        self.assertEqual(find_latest_dist_pkg(portable_root), newer_pkg.resolve())
        self.assertTrue(bool(detect_local_lan_ip('127.0.0.1')))

        # Confirm save_settings strips password keys even if passed explicitly
        guard_cfg = self.tmp / 'guard-settings.json'
        save_settings({'lan_console_ip': '192.168.1.44', 'lan_ftp_password': 'top-secret-password'}, path=guard_cfg)
        raw_text = guard_cfg.read_text(encoding='utf-8')
        self.assertNotIn('top-secret-password', raw_text)
        self.assertNotIn('lan_ftp_password', raw_text)

        app = QApplication.instance() or QApplication([])
        win = MainWindow(app_root=portable_root, dotnet_detector=lambda: '8.0.404')
        try:
            # 5 tabs in exact order: Updater, Game Merger, DLC Merger, LAN Sender, Utilities
            self.assertEqual(win.tabs.count(), 5)
            tab_titles = [win.tabs.tabText(i) for i in range(win.tabs.count())]
            self.assertEqual(tab_titles, ['RB4DX Updater', 'Game Merger', 'DLC Merger', 'LAN Sender', 'Utilities'])

            lan = win.lan_tab
            lan.console_ip_edit.setText('192.168.1.88')
            lan.port_1337_btn.click()
            self.assertEqual(lan.ftp_port_spin.value(), 1337)
            lan.port_2121_btn.click()
            self.assertEqual(lan.ftp_port_spin.value(), 2121)
            lan.ftp_dir_edit.setText('/data/pkg/')
            lan.ftp_pass_edit.setText('never-save-this-pw')
            lan.http_port_spin.setValue(0 if lan.http_port_spin.minimum() == 0 else 18088)
            lan.rpi_port_spin.setValue(12801)

            # Load Latest Build grabs newest_game.pkg
            loaded = lan.load_latest_build()
            self.assertEqual(loaded, newer_pkg.resolve())
            self.assertEqual(lan.selected_pkg_path, newer_pkg.resolve())

            # Start HTTP server bound to loopback, then close MainWindow -> MUST stop server cleanly
            lan.start_http_server(bind_host='127.0.0.1')
            srv = lan._http_server
            self.assertIsNotNone(srv)
            self.assertTrue(srv.is_running)

            win.close()
            app.processEvents()
            self.assertFalse(srv.is_running)
            self.assertIsNone(lan._http_server)

            # Settings saved inside <portable_root>/settings.json with LAN fields and ZERO password
            portable_settings = portable_root / 'settings.json'
            self.assertTrue(portable_settings.is_file())
            saved_raw = portable_settings.read_text(encoding='utf-8')
            self.assertNotIn('never-save-this-pw', saved_raw)
            reloaded = load_settings(portable_settings)
            self.assertEqual(reloaded['lan_console_ip'], '192.168.1.88')
            self.assertEqual(reloaded['lan_ftp_port'], 2121)
            self.assertEqual(reloaded['lan_ftp_dir'], '/data/pkg/')
            self.assertEqual(reloaded['lan_http_port'], 18088)
            self.assertEqual(reloaded['lan_rpi_port'], 12801)
            self.assertTrue(reloaded['lan_auto_load_latest_build'])
        finally:
            if win.lan_tab._http_server is not None:
                win.lan_tab.stop_http_server()
            app.processEvents()

    def test_detect_local_lan_ip_prefers_rfc1918_and_target_subnet_over_tailscale_cgnat(self):
        # 1. Even if UDP probe returns a Tailscale CGNAT IP (100.64.0.0/10), prefer real 192.168.x.x LAN host IP
        picked = detect_local_lan_ip(
            '192.168.6.22',
            route_probe=lambda host, port=80: '100.100.50.12',
            host_addrs_provider=lambda: ['127.0.0.1', '100.100.50.12', '169.254.10.5', '192.168.6.15', '10.0.0.8'],
        )
        self.assertEqual(picked, '192.168.6.15')

        # 2. Matching target /24 subnet beats another RFC 1918 subnet
        picked_subnet = detect_local_lan_ip(
            '10.20.30.40',
            route_probe=lambda host, port=80: '100.88.1.2',
            host_addrs_provider=lambda: ['192.168.1.50', '10.20.30.5', '100.88.1.2'],
        )
        self.assertEqual(picked_subnet, '10.20.30.5')

        # 3. With no target IP, still prefers 192.168.x.x over 100.64.0.0/10 Tailscale VPN
        picked_default = detect_local_lan_ip(
            '',
            route_probe=lambda host, port=80: '100.70.1.9',
            host_addrs_provider=lambda: ['100.70.1.9', '192.168.50.12'],
        )
        self.assertEqual(picked_default, '192.168.50.12')

        # 4. Falls back to CGNAT only if NO RFC 1918 or other routable LAN IP exists
        picked_cgnat = detect_local_lan_ip(
            '',
            route_probe=lambda host, port=80: '100.70.1.9',
            host_addrs_provider=lambda: ['127.0.0.1', '169.254.1.2', '100.70.1.9'],
        )
        self.assertEqual(picked_cgnat, '100.70.1.9')

    def test_auto_fill_send_to_lan_status_reset_scroll_area_and_port_widths(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication, QScrollArea
        from rb4builder.gui.lan_sender import FtpTestResult
        from rb4builder.gui.main_window import MainWindow

        app_root = self.tmp / 'handoff-app'
        app_root.mkdir()
        merge_out = app_root / 'dist/merged-run'
        merge_out.mkdir(parents=True)
        merged_pkg = merge_out / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg'
        merged_pkg.write_bytes(b'\x7fCNT' + b'\x00' * 1024)

        upd_out = app_root / 'dist/updater-run'
        upd_out.mkdir(parents=True)
        upd_pkg = upd_out / 'RB4DX_Updated.pkg'
        upd_pkg.write_bytes(b'\x7fCNT' + b'\x00' * 1024)

        dlc_out = app_root / 'dist/dlc-run'
        dlc_out.mkdir(parents=True)
        dlc_pkg = dlc_out / 'RB4DX_DLC_Mega.pkg'
        dlc_pkg.write_bytes(b'\x7fCNT' + b'\x00' * 1024)

        app = QApplication.instance() or QApplication([])
        win = MainWindow(
            settings_path=self.tmp / 'handoff-settings.json',
            app_root=app_root,
            dotnet_detector=lambda: '8.0.404',
        )
        try:
            lan = win.lan_tab

            # 1. Scroll container & widened port inputs fitting 5-digit port 12800 without clipping
            self.assertIsInstance(lan.scroll_area, QScrollArea)
            self.assertTrue(lan.scroll_area.widgetResizable())
            self.assertGreaterEqual(lan.http_port_spin.minimumWidth(), 80)
            self.assertGreaterEqual(lan.rpi_port_spin.minimumWidth(), 80)
            lan.rpi_port_spin.setValue(12800)
            self.assertEqual(lan.rpi_port_spin.text(), '12800')

            # 2. Auto-fill enabled by default -> Game Merger completion populates LAN Sender automatically
            self.assertTrue(lan.auto_load_cb.isChecked())
            self.assertFalse(win.merger_tab.send_to_lan_btn.isEnabled())
            win.merger_tab._on_done(merge_out)
            self.assertTrue(win.merger_tab.send_to_lan_btn.isEnabled())
            self.assertEqual(lan.selected_pkg_path, merged_pkg.resolve())

            # 3. When auto-fill is UNCHECKED, RB4DX Updater completion does NOT overwrite LAN Sender
            lan.auto_load_cb.setChecked(False)
            win.updater_tab._on_build_done(upd_out)
            self.assertTrue(win.updater_tab.send_to_lan_btn.isEnabled())
            self.assertEqual(lan.selected_pkg_path, merged_pkg.resolve())

            # 4. Clicking Send to LAN on RB4DX Updater loads upd_pkg and switches to LAN Sender tab
            win.tabs.setCurrentWidget(win.updater_tab)
            win.updater_tab.send_to_lan_btn.click()
            self.assertEqual(win.tabs.currentWidget(), lan)
            self.assertEqual(lan.selected_pkg_path, upd_pkg.resolve())

            # 5. Re-enable auto-fill, start HTTP server -> active server protects LAN Sender from auto-overwrite
            lan.auto_load_cb.setChecked(True)
            lan.http_port_spin.setValue(18089)
            lan.start_http_server(bind_host='127.0.0.1')
            self.assertTrue(lan.is_transfer_active())
            win.dlc_tab._on_merge_done((dlc_out, [{'content_id': 'UP8802-CUSA02084_00-RB4DXDLCMEGA0001'}]))
            self.assertTrue(win.dlc_tab.send_to_lan_btn.isEnabled())
            self.assertEqual(lan.selected_pkg_path, upd_pkg.resolve())  # untouched while server active

            # Stop server -> DLC Send to LAN loads dlc_pkg and switches tab cleanly
            lan.stop_http_server()
            win.tabs.setCurrentWidget(win.dlc_tab)
            win.dlc_tab.send_to_lan_btn.click()
            self.assertEqual(win.tabs.currentWidget(), lan)
            self.assertEqual(lan.selected_pkg_path, dlc_pkg.resolve())

            # 6. Prior red 'Error — see log.' footer status is cleared by successful FTP Test Connection
            win.log_drawer.append_error('FTP connection failed (192.168.6.22:2121): timed out')
            win.log_drawer.set_failed_state('Failed')
            self.assertEqual(win.log_drawer.status_label.text(), 'Error — see log.')
            self.assertIn('#fca5a5', win.log_drawer.status_label.styleSheet())

            with patch('rb4builder.gui.tab_lan.detect_local_lan_ip', return_value='192.168.6.15'):
                lan._on_ftp_test_done(FtpTestResult(
                    ok=True,
                    host='192.168.6.22',
                    port=2121,
                    welcome='220 GoldHEN',
                    remote_dir='/data/pkg',
                    remote_dir_exists=True,
                    message='Connected to 192.168.6.22:2121 (/data/pkg ready).',
                ))
            self.assertEqual(win.log_drawer.status_label.text(), 'Connected to 192.168.6.22:2121')
            self.assertNotIn('#fca5a5', win.log_drawer.status_label.styleSheet())
            self.assertEqual(win.log_drawer.progress_bar.text(), 'Ready to Send')
            self.assertEqual(lan.lan_ip_edit.text(), '192.168.6.15')

            # 7. Editing Console IP triggers auto-detect when user hasn't manually overridden LAN IP
            with patch('rb4builder.gui.tab_lan.detect_local_lan_ip', return_value='192.168.9.10'):
                lan.console_ip_edit.setText('192.168.9.55')
                lan.console_ip_edit.editingFinished.emit()
            self.assertEqual(lan.lan_ip_edit.text(), '192.168.9.10')
        finally:
            win.close()
            app.processEvents()

    def test_ps4_ps5_ddp_parsing_discovery_fallback_sorting_and_scan_lan_ui(self):
        # 1. DDP packet construction & response parsing (PS4 200 Ok + PS5 620 Server Standby)
        pkt_ps4 = build_ddp_search_packet('00020020')
        self.assertIn(b'SRCH * HTTP/1.1', pkt_ps4)
        self.assertIn(b'device-discovery-protocol-version:00020020', pkt_ps4)

        ps4_raw = (
            b'HTTP/1.1 200 Ok\r\n'
            b'host-id:112233445566\r\n'
            b'host-type:PS4\r\n'
            b'host-name:PS4-Pro\r\n'
            b'host-request-port:997\r\n\r\n'
        )
        ps4 = parse_ddp_response(ps4_raw, '192.168.6.45', default_console_type='PS4')
        self.assertIsNotNone(ps4)
        self.assertEqual(ps4.console_type, 'PS4')
        self.assertEqual(ps4.host_name, 'PS4-Pro')
        self.assertEqual(ps4.power_state, 'Awake')
        self.assertEqual(ps4.source, 'ddp')

        ps5_standby_raw = (
            b'HTTP/1.1 620 Server Standby\r\n'
            b'host-type:PS5\r\n'
            b'host-name:PS5-902\r\n\r\n'
        )
        ps5_sb = parse_ddp_response(ps5_standby_raw, '192.168.6.30', default_console_type='PS5')
        self.assertIsNotNone(ps5_sb)
        self.assertEqual(ps5_sb.console_type, 'PS5')
        self.assertEqual(ps5_sb.host_name, 'PS5-902')
        self.assertEqual(ps5_sb.power_state, 'Standby')
        self.assertEqual(format_discovered_console(ps5_sb), 'PS5-902 · 192.168.6.30 (Standby / FTP not running)')
        self.assertIsNone(parse_ddp_response(b'NOT_HTTP_GARBAGE', '192.168.6.99'))

        # 2. Formatting helper matches expected UI labels
        ps5_ftp = DiscoveredConsole(
            ip='192.168.6.22', console_type='PS5', host_name='PS5-410',
            power_state='Awake', ftp_ports=[2121], rpi_available=False, source='ddp+tcp',
        )
        self.assertEqual(format_discovered_console(ps5_ftp), 'PS5-410 · 192.168.6.22 (FTP :2121 ready)')
        tcp_both = DiscoveredConsole(
            ip='192.168.6.45', console_type='Console', host_name='',
            power_state='Awake', ftp_ports=[2121], rpi_available=True, source='tcp',
        )
        self.assertEqual(format_discovered_console(tcp_both), 'Console · 192.168.6.45 (FTP :2121 · RPI :12800)')

        # 3. Rejects Tailscale CGNAT (100.64.0.0/10) and loopback as scan local_ip
        with self.assertRaisesRegex(RuntimeError, 'RFC 1918'):
            discover_consoles_on_lan(local_ip='100.100.50.12')
        with self.assertRaisesRegex(RuntimeError, 'RFC 1918'):
            discover_consoles_on_lan(local_ip='127.0.0.1')

        # 4. DDP finds Standby PS5 (no FTP) -> triggers /24 fallback sweep, deduplicates, skips local_ip, sorts active first
        probed_ips = []

        def fake_ddp(local_ip, cancel_event=None):
            return [
                DiscoveredConsole(ip='192.168.6.30', console_type='PS5', host_name='PS5-902', power_state='Standby', source='ddp'),
            ]

        def fake_tcp_probe(ip, cancel_event=None):
            probed_ips.append(ip)
            if ip == '192.168.6.22':
                return ([1337], False, '220 etaHEN FTP')
            if ip == '192.168.6.45':
                return ([2121], True, '220 GoldHEN FTP')
            return ([], False, '')

        found = discover_consoles_on_lan(
            local_ip='192.168.6.10',
            subnet_fallback=True,
            ddp_scanner=fake_ddp,
            tcp_prober=fake_tcp_probe,
            max_workers=16,
        )
        self.assertNotIn('192.168.6.10', probed_ips)  # local_ip skipped
        self.assertEqual([c.ip for c in found], ['192.168.6.22', '192.168.6.45', '192.168.6.30'])
        self.assertEqual(found[0].console_type, 'PS5')
        self.assertEqual(found[0].preferred_ftp_port, 1337)
        self.assertEqual(found[1].console_type, 'PS4')
        self.assertTrue(found[1].rpi_available)
        self.assertEqual(found[2].power_state, 'Standby')

        # 5. Zero background LAN discovery on MainWindow startup + Scan LAN UI auto-fill & readiness transition
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from rb4builder.gui.main_window import MainWindow

        app = QApplication.instance() or QApplication([])
        with patch('rb4builder.gui.lan_sender._scan_ddp_udp', side_effect=AssertionError('No startup scan allowed')):
            win = MainWindow(
                settings_path=self.tmp / 'scan-ui-settings.json',
                app_root=self.tmp,
                dotnet_detector=lambda: '8.0.404',
            )
        try:
            lan = win.lan_tab
            pkg = self.tmp / 'test_game.pkg'
            pkg.write_bytes(b'\x7fCNT' + b'\x00' * 1024)

            win.tabs.setCurrentWidget(lan)
            lan.console_ip_edit.setText('')
            lan.set_selected_pkg(pkg)
            self.assertEqual(win.log_drawer.progress_bar.text(), 'Enter or Scan Console IP')

            # Inject deterministic scanner returning 1 active etaHEN PS5 + 1 standby PS5
            lan._lan_scanner = lambda **kw: [
                DiscoveredConsole(
                    ip='192.168.6.22', console_type='PS5', host_name='PS5-410',
                    power_state='Awake', ftp_ports=[1337], rpi_available=False, source='ddp+tcp',
                ),
                DiscoveredConsole(
                    ip='192.168.6.30', console_type='PS5', host_name='PS5-902',
                    power_state='Standby', ftp_ports=[], rpi_available=False, source='ddp',
                ),
            ]
            with patch('rb4builder.gui.tab_lan.detect_local_lan_ip', return_value='192.168.6.15'):
                lan.start_lan_scan()
                deadline = time.monotonic() + 5.0
                while lan._scan_worker is not None and time.monotonic() < deadline:
                    app.processEvents()
                    time.sleep(0.02)
                app.processEvents()

            self.assertFalse(lan.discovered_row_widget.isHidden())
            self.assertEqual(lan.discovered_combo.count(), 2)
            # Single active FTP/RPI console auto-selected -> fills Console IP, FTP Port 1337, Local LAN IP, & Ready to Send
            self.assertEqual(lan.console_ip_edit.text(), '192.168.6.22')
            self.assertEqual(lan.ftp_port_spin.value(), 1337)
            self.assertEqual(lan.lan_ip_edit.text(), '192.168.6.15')
            self.assertEqual(win.log_drawer.progress_bar.text(), 'Ready to Send')
            self.assertTrue(win.log_drawer.telemetry_label.isHidden())

            # HTTP Server Active prompt while serving, returning to Ready to Send when stopped
            lan.http_port_spin.setValue(18091)
            lan.start_http_server(bind_host='127.0.0.1')
            self.assertEqual(win.log_drawer.progress_bar.text(), 'HTTP Server Active')
            lan.stop_http_server()
            self.assertEqual(win.log_drawer.progress_bar.text(), 'Ready to Send')
        finally:
            win.close()
            app.processEvents()

    def test_merged_range_progress_ps5_dpi_safety_guard_and_live_direct_install_v050(self):
        # 1. Pure interval merging & deduplication never exceeds 100%
        self.assertEqual(merge_byte_intervals([(0, 99), (50, 149), (150, 199)]), [(0, 199)])
        self.assertEqual(intervals_byte_total([(0, 99), (0, 99), (50, 149)]), 150)

        payload = bytes((i * 19) & 0xFF for i in range(4096))
        pkg_file = self.tmp / 'RB4DX_Merged_v0221.pkg'
        pkg_file.write_bytes(payload)

        server = SingleFilePkgServer(pkg_file, port=0, bind_host='127.0.0.1', chunk_size=1024)
        port = server.start()
        try:
            quoted_path = urllib.parse.urlsplit(server.pkg_url('127.0.0.1')).path

            def _get_range(rng):
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
                try:
                    conn.request('GET', quoted_path, headers={'Range': rng})
                    resp = conn.getresponse()
                    data = resp.read()
                    return resp.status, data
                finally:
                    conn.close()

            # Serve overlapping / repeated ranges covering first half (0..2047)
            self.assertEqual(_get_range('bytes=0-1023')[0], 206)
            self.assertEqual(_get_range('bytes=0-1023')[0], 206)      # duplicate retry
            self.assertEqual(_get_range('bytes=512-2047')[0], 206)    # overlapping range
            mid = server.get_transfer_stats()
            self.assertEqual(mid.unique_bytes_served, 2048)
            self.assertGreater(mid.raw_bytes_served, 2048)
            self.assertEqual(mid.percent, 50)
            self.assertFalse(mid.is_complete)

            # Serve remaining bytes + an extra overlap -> unique stays capped at 4096 (100%)
            self.assertEqual(_get_range('bytes=1536-4095')[0], 206)
            self.assertEqual(_get_range('bytes=3000-4095')[0], 206)
            done = server.get_transfer_stats()
            self.assertEqual(done.unique_bytes_served, 4096)
            self.assertEqual(done.percent, 100)
            self.assertTrue(done.is_complete)

            # reset_transfer_stats clears cleanly
            server.reset_transfer_stats()
            cleared = server.get_transfer_stats()
            self.assertEqual(cleared.unique_bytes_served, 0)
            self.assertEqual(cleared.percent, 0)
            self.assertFalse(cleared.is_complete)
        finally:
            server.stop()

        # 2. PS5 nexHEN / etaHEN TCP :9090 payload & response parsing
        pkg_url = 'http://192.168.6.15:8088/RB4DX_Merged_v0221.pkg'
        raw_payload = build_ps5_dpi_payload(pkg_url)
        self.assertTrue(raw_payload.endswith(b'\n'))
        self.assertEqual(json.loads(raw_payload.decode('utf-8')), {'url': pkg_url})

        sent_chunks = []

        class _FakeTcpSock:
            def __init__(self, reply_bytes):
                self._reply = reply_bytes
                self._read = False
            def settimeout(self, _t):
                pass
            def sendall(self, data):
                sent_chunks.append(data)
            def recv(self, _n):
                if self._read:
                    return b''
                self._read = True
                return self._reply
            def close(self):
                pass

        dpi_ok = push_to_nexhen_ps5_dpi(
            '192.168.6.22', pkg_url, port=9090,
            sock_factory=lambda addr, t: _FakeTcpSock(b'{"res": 0}\n'),
        )
        self.assertTrue(dpi_ok.ok)
        self.assertEqual(dpi_ok.endpoint, 'tcp://192.168.6.22:9090')
        self.assertEqual(sent_chunks[-1], raw_payload)

        dpi_fail = push_to_nexhen_ps5_dpi(
            '192.168.6.22', pkg_url, port=9090,
            sock_factory=lambda addr, t: _FakeTcpSock(b'{"res": -1, "error": "invalid url"}\n'),
        )
        self.assertFalse(dpi_fail.ok)
        self.assertIn('invalid url', dpi_fail.message)

        # 3. PS4 RPI /api/get_task_progress best-effort parser (and silent None on error)
        class _FakeHttpResp(io.BytesIO):
            def __enter__(self):
                return self
            def __exit__(self, *a):
                self.close()

        prog = query_rpi_task_progress(
            '192.168.6.45', '7', port=12800,
            opener=lambda _r: _FakeHttpResp(json.dumps({
                'status': 'installing', 'length': 1000, 'transferred': 600, 'rest_sec': 12,
            }).encode('utf-8')),
        )
        self.assertIsNotNone(prog)
        self.assertEqual(prog.percent, 60)
        self.assertFalse(prog.is_complete)
        self.assertIsNone(query_rpi_task_progress(
            '192.168.6.45', '7', opener=lambda _r: (_ for _ in ()).throw(urllib.error.URLError('unsupported')),
        ))

        # 4. Safety guard: discovery NEVER probes TCP :9090 on PS4 or unknown hosts; Auto targets PS4 :12800 safely
        probe_calls = []

        def tracking_prober(ip, cancel_event=None, check_ps5_dpi=False):
            probe_calls.append((ip, check_ps5_dpi))
            if ip == '192.168.6.22':
                return ([2121], False, '220 ftpsrv', True)
            if ip == '192.168.6.45':
                return ([2121], True, '220 GoldHEN', False)
            return ([], False, '', False)

        discovered = discover_consoles_on_lan(
            local_ip='192.168.6.10',
            subnet_fallback=False,
            ddp_scanner=lambda _ip, cancel_event=None: [
                DiscoveredConsole(ip='192.168.6.45', console_type='PS4', host_name='PS4-Pro', power_state='Awake', source='ddp'),
                DiscoveredConsole(ip='192.168.6.22', console_type='PS5', host_name='PS5-410', power_state='Awake', source='ddp'),
            ],
            tcp_prober=tracking_prober,
        )
        by_ip = {c.ip: c for c in discovered}
        self.assertIn(('192.168.6.45', False), probe_calls)
        self.assertIn(('192.168.6.22', True), probe_calls)
        self.assertFalse(by_ip['192.168.6.45'].ps5_dpi_available)
        self.assertTrue(by_ip['192.168.6.22'].ps5_dpi_available)
        self.assertEqual(resolve_direct_install_target('auto', by_ip['192.168.6.45']), 'ps4_rpi')
        self.assertEqual(resolve_direct_install_target('auto', by_ip['192.168.6.22']), 'ps5_dpi')
        self.assertEqual(resolve_direct_install_target('auto', None), 'ps4_rpi')

        # 5. One-click Install on Console auto-starts HTTP server, updates inline & footer progress, and no duplicate size
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from rb4builder.gui.main_window import MainWindow
        from tests.test_gui import _write_fake_pkg

        app = QApplication.instance() or QApplication([])
        real_fake_pkg = _write_fake_pkg(
            self.tmp / 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg',
            'UP8802-CUSA02084_00-ROCKBAND4PS40000',
            {'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
            extra_bytes=4096,
        )
        settings_path = self.tmp / 'v050-lan-settings.json'
        win = MainWindow(
            settings_path=settings_path,
            app_root=self.tmp,
            dotnet_detector=lambda: '8.0.404',
        )
        try:
            lan = win.lan_tab
            win.tabs.setCurrentWidget(lan)
            self.assertTrue(lan.advanced_section.is_collapsed())

            # No duplicate MiB / GiB in PKG summary line
            lan.set_selected_pkg(real_fake_pkg)
            meta_txt = lan.pkg_meta_label.text()
            self.assertEqual(meta_txt.count('MiB') + meta_txt.count('GiB'), 1, f'Duplicate size in: {meta_txt}')

            # FTP folder preset button switches cleanly to /data/nexHEN/pkgs/
            lan.dir_nexhen_btn.click()
            self.assertEqual(lan.ftp_dir_edit.text(), NEXHEN_FTP_DIR)

            # One-click Install on Console with PS5 target auto-starts HTTP server and pushes to TCP :9090
            dpi_calls = []
            lan._dpi_pusher = lambda ip, url, port=9090: (
                dpi_calls.append((ip, url, port))
                or RpiPushResult(ok=True, status_code=200, endpoint=f'tcp://{ip}:{port}', message='Accepted by PS5 DPI')
            )
            lan.console_ip_edit.setText('192.168.6.22')
            lan.console_target_combo.setCurrentIndex(lan.console_target_combo.findData('ps5_dpi'))
            lan.http_port_spin.setValue(18092)
            lan.start_direct_install(bind_host='127.0.0.1')

            deadline = time.monotonic() + 5.0
            while lan._rpi_worker is not None and time.monotonic() < deadline:
                app.processEvents()
                time.sleep(0.02)
            app.processEvents()

            self.assertIsNotNone(lan._http_server)
            self.assertTrue(lan._http_server.is_running)
            self.assertEqual(len(dpi_calls), 1)
            self.assertEqual(dpi_calls[0][2], 9090)

            # Pull 50% then 100% over loopback HTTP -> inline & footer telemetry update cleanly to Transfer Complete
            srv_port = lan._http_server.actual_port
            srv_path = lan._http_server.url_path
            total_sz = real_fake_pkg.stat().st_size
            half = total_sz // 2

            conn = http.client.HTTPConnection('127.0.0.1', srv_port, timeout=5)
            try:
                conn.request('GET', srv_path, headers={'Range': f'bytes=0-{half - 1}'})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 206)
            finally:
                conn.close()
            lan._poll_http_stats()
            self.assertGreaterEqual(lan.inline_progress_bar.value(), 45)
            self.assertLess(lan.inline_progress_bar.value(), 100)
            self.assertIn('MB/s', lan.inline_telemetry_label.text())
            self.assertIn('%', win.log_drawer.progress_bar.text())

            conn = http.client.HTTPConnection('127.0.0.1', srv_port, timeout=5)
            try:
                conn.request('GET', srv_path, headers={'Range': f'bytes={half}-{total_sz - 1}'})
                resp = conn.getresponse()
                resp.read()
                self.assertEqual(resp.status, 206)
            finally:
                conn.close()
            lan._poll_http_stats()
            self.assertEqual(lan.inline_progress_bar.value(), 100)
            self.assertEqual(lan.inline_progress_bar.text(), 'Transfer Complete')
            self.assertEqual(win.log_drawer.progress_bar.text(), 'Transfer Complete')
            self.assertIn('Transfer Complete', lan.inline_telemetry_label.text())

            # Persist settings & confirm lan_transfer_mode / lan_console_target saved
            win.persist_settings()
            saved = load_settings(settings_path)
            self.assertEqual(saved['lan_transfer_mode'], 'direct')
            self.assertEqual(saved['lan_console_target'], 'ps5_dpi')
        finally:
            win.close()
            app.processEvents()


if __name__ == '__main__':
    unittest.main()
