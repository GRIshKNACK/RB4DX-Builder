"""Exercise bundle ingestion without game data, console access, or external tools."""
from pathlib import Path
from collections import namedtuple
import hashlib
import importlib.util
import io
import struct
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile
import builder
from rb4builder.common import profile
from rb4builder.inputs import inspect_bundle, preflight, resolve_inputs, stage_assets
import rb4builder.pipeline as pipeline


def _load_module(name, relative_path):
    path = Path(__file__).resolve().parents[1] / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_sfo(entries):
    keys = bytearray()
    vals = bytearray()
    index = []
    for key, value in entries.items():
        key_off = len(keys)
        keys.extend(key.encode('ascii') + b'\x00')
        raw = value.encode('utf-8') + b'\x00'
        val_off = len(vals)
        vals.extend(raw)
        index.append((key_off, 0x204, len(raw), len(raw), val_off))
    header_size = 20 + 16 * len(index)
    keys_off = header_size
    vals_off = keys_off + len(keys)
    out = bytearray(struct.pack('<4sIIII', b'\x00PSF', 0x00000101, keys_off, vals_off, len(index)))
    for rec in index:
        out.extend(struct.pack('<HHIII', *rec))
    out.extend(keys)
    out.extend(vals)
    return bytes(out)


def _make_pkg_with_entries(content_id, entries, magic=b'\x7fCNT'):
    table_off = 0x500
    data_off = table_off + 32 * len(entries)
    table = bytearray()
    blobs = bytearray()
    for eid, blob in entries:
        table.extend(struct.pack('>IIIIIIQ', eid, 0, 0, 0, data_off + len(blobs), len(blob), 0))
        blobs.extend(blob)
    header = bytearray(table_off)
    header[:4] = magic
    struct.pack_into('>I', header, 0x10, len(entries))
    struct.pack_into('>I', header, 0x18, table_off)
    cid = content_id.encode('ascii')
    header[0x40:0x40 + len(cid)] = cid
    return bytes(header) + bytes(table) + bytes(blobs)


def _make_plgo(chunk_count, initial_chunk_count):
    scen_off = 0x100
    buf = bytearray(scen_off + 0x20)
    struct.pack_into('<4sHHHHHH', buf, 0, b'plgo', 0x3000, 0, 1, chunk_count, 1, 1)
    struct.pack_into('<II', buf, 0xe0, scen_off, 0x20)
    struct.pack_into('<HH', buf, scen_off + 0x14, initial_chunk_count, chunk_count)
    return bytes(buf)


class BundleInputTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def archive(self, extra=(), prefix='Deluxe-GoldHEN/RB4DX/'):
        path = self.root / 'RB4DX-PS4.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            archive.writestr(prefix + 'ps4/config/rb_config.dta_dta_ps4', b'configuration')
            archive.writestr(prefix + 'ps4/dx/overshell/menu.dta_dta_ps4', b'menu')
            for name, content in extra:
                archive.writestr(name, content)
        return path

    def test_nested_bundle_selects_only_assets_and_records_their_bytes(self):
        archive = self.archive([('Deluxe-GoldHEN/README.txt', b'outside assets')])
        destination = self.root / 'assets'
        manifest, report = stage_assets(archive, destination)
        self.assertEqual(len(manifest), 2)  # No fixed 692-file requirement.
        self.assertEqual(report['asset_count'], 2)
        self.assertEqual((destination / 'ps4/dx/overshell/menu.dta_dta_ps4').read_bytes(), b'menu')
        self.assertFalse((destination / 'README.txt').exists())
        self.assertFalse(report['reference_assets_match'])

    def test_official_goldhen_and_hen_zip_selects_only_goldhen_assets(self):
        plugin = b'reference plugin'
        expected = {**profile(), 'plugin_prx_sha256': hashlib.sha256(plugin).hexdigest()}
        archive = self.archive([
            ('GoldHEN/plugins/RB4DX-Plugin.prx', plugin),
            ('GoldHEN/plugins.ini', b'plugin configuration'),
            ('hen/plugins/RB4DX-Plugin.elf', b'alternative loader'),
            ('hen/plugins.ini', b'alternative configuration'),
        ], prefix='GoldHEN/RB4DX/')
        destination = self.root / 'assets'
        with patch('rb4builder.inputs.profile', return_value=expected):
            manifest, report = stage_assets(archive, destination)
        self.assertEqual(report['prefix'], 'GoldHEN/RB4DX/')
        self.assertEqual(report['plugin_evidence'], 'reference PRX matched')
        self.assertEqual(set(manifest), {'ps4/config/rb_config.dta_dta_ps4',
                                         'ps4/dx/overshell/menu.dta_dta_ps4'})
        self.assertEqual({path.relative_to(destination).as_posix()
                          for path in destination.rglob('*') if path.is_file()}, set(manifest))

    def test_extracted_bundle_and_goldhen_and_rb4dx_folders_are_supported(self):
        archive = self.archive([('hen/plugins.ini', b'alternative configuration')],
                               prefix='GoldHEN/RB4DX/')
        extracted = self.root / 'extracted'
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(extracted)
        for source, prefix in ((extracted, 'GoldHEN/RB4DX/'),
                               (extracted / 'GoldHEN', 'RB4DX/'),
                               (extracted / 'GoldHEN/RB4DX', '')):
            with self.subTest(source=source):
                report = inspect_bundle(source)
                self.assertEqual(report['prefix'], prefix)
                self.assertEqual(report['asset_count'], 2)

    def test_zip_traversal_rejected_before_writing_any_assets(self):
        archive = self.archive([('../escaped.txt', b'bad')])
        destination = self.root / 'assets'
        with self.assertRaises(ValueError):
            stage_assets(archive, destination)
        self.assertFalse(destination.exists())
        self.assertFalse((self.root.parent / 'escaped.txt').exists())

    def test_windows_case_collisions_are_rejected(self):
        archive = self.archive([('Deluxe-GoldHEN/RB4DX/ps4/dx/TEXTURE.png', b'a'),
                                ('Deluxe-GoldHEN/RB4DX/ps4/dx/texture.png', b'b')])
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            inspect_bundle(archive)

    def test_different_plugin_warns_and_keeps_pinned_source_without_staging_prx(self):
        alt_prx = b'other revision'
        alt_sha = hashlib.sha256(alt_prx).hexdigest()
        archive = self.archive([('Deluxe-GoldHEN/plugins/RB4DX-Plugin.prx', alt_prx)])
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            report = inspect_bundle(archive)
        self.assertFalse(report['reference_plugin_match'])
        self.assertEqual(report['bundled_plugin_sha256'], [alt_sha])
        self.assertEqual(report['profile_expected_plugin_prx_sha256'], profile()['plugin_prx_sha256'])
        self.assertIn(alt_sha, report['warning'])
        self.assertIn('plugin commit pinned in the profile', report['warning'])
        self.assertIn('WARNING', stdout.getvalue())
        destination = self.root / 'assets'
        with patch('sys.stdout', io.StringIO()):
            manifest, _ = stage_assets(archive, destination)
        self.assertFalse(any(name.endswith('.prx') for name in manifest))
        self.assertFalse(any(p.suffix == '.prx' for p in destination.rglob('*')))

    def test_existing_staging_cannot_mix_assets_from_two_versions(self):
        archive = self.archive()
        destination = self.root / 'assets'
        destination.mkdir()
        (destination / 'old-only.txt').write_text('old')
        with self.assertRaisesRegex(ValueError, 'empty'):
            stage_assets(archive, destination)
        self.assertEqual((destination / 'old-only.txt').read_text(), 'old')

    def test_two_complete_rb4dx_roots_require_selecting_one(self):
        archive = self.archive([('Second/RB4DX/ps4/config/rb_config.dta_dta_ps4', b'config2')])
        with self.assertRaisesRegex(ValueError, 'single complete RB4DX'):
            inspect_bundle(archive)


class DefaultInputPathTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.inputs = self.root / 'inputs'
        (self.inputs / 'tools').mkdir(parents=True)
        for name in ('base.pkg', 'update.pkg', 'tools/orbis-pub-cmd.exe'):
            (self.inputs / name).write_bytes(b'input path fixture')
        root_patch = patch('rb4builder.inputs.ROOT', self.root)
        root_patch.start()
        self.addCleanup(root_patch.stop)
        env_patch = patch.dict('os.environ', {'RB4DX_PACKAGER': ''})
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def test_original_download_name_takes_priority_over_legacy_zip_and_folder(self):
        for name in ('RB4DX-PS4.zip', 'Deluxe.zip'):
            (self.inputs / name).write_bytes(b'bundle fixture')
        (self.inputs / 'RB4DX').mkdir()
        values = resolve_inputs()
        self.assertEqual(values['deluxe'], self.inputs / 'RB4DX-PS4.zip')
        self.assertEqual(values['packager'], self.inputs / 'tools/orbis-pub-cmd.exe')

    def test_legacy_zip_and_extracted_folder_remain_supported(self):
        legacy = self.inputs / 'Deluxe.zip'
        legacy.write_bytes(b'bundle fixture')
        folder = self.inputs / 'RB4DX'
        folder.mkdir()
        self.assertEqual(resolve_inputs()['deluxe'], legacy)
        legacy.unlink()
        self.assertEqual(resolve_inputs()['deluxe'], folder)

    def test_explicit_path_overrides_defaults_and_missing_path_does_not_fall_back(self):
        (self.inputs / 'RB4DX-PS4.zip').write_bytes(b'bundle fixture')
        explicit = self.root / 'selected.zip'
        explicit.write_bytes(b'selected bundle')
        self.assertEqual(resolve_inputs(deluxe=explicit)['deluxe'], explicit)
        with self.assertRaises(ValueError):
            resolve_inputs(deluxe=self.root / 'missing.zip')

    def test_missing_bundle_error_uses_the_original_download_filename(self):
        with self.assertRaisesRegex(ValueError, r'RB4DX-PS4\.zip'):
            resolve_inputs()


class BasePkgOverridePreflightTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        self.content_id = profile()['content_id']
        self.base_bytes = self._make_pkg(b'alternate-base-dump')
        self.update_bytes = self._make_pkg(b'reference-update-dump')
        self.packager_bytes = b'orbis-pub-cmd-3.87-fixture'
        self.base_path = self.root / 'base.pkg'
        self.update_path = self.root / 'update.pkg'
        self.packager_path = self.root / 'orbis-pub-cmd.exe'
        self.deluxe_path = self.root / 'RB4DX-PS4.zip'
        self.base_path.write_bytes(self.base_bytes)
        self.update_path.write_bytes(self.update_bytes)
        self.packager_path.write_bytes(self.packager_bytes)
        with zipfile.ZipFile(self.deluxe_path, 'w') as archive:
            archive.writestr('GoldHEN/RB4DX/ps4/config/rb_config.dta_dta_ps4', b'cfg')
            archive.writestr('GoldHEN/RB4DX/ps4/dx/overshell/menu.dta_dta_ps4', b'menu')
        self.base_sha = hashlib.sha256(self.base_bytes).hexdigest()
        self.update_sha = hashlib.sha256(self.update_bytes).hexdigest()
        self.packager_sha = hashlib.sha256(self.packager_bytes).hexdigest()
        self.values = {
            'base_pkg': self.base_path,
            'update_pkg': self.update_path,
            'deluxe': self.deluxe_path,
            'packager': self.packager_path,
        }
        self.test_profile = {
            **profile(),
            'update_pkg_sha256': self.update_sha,
        }
        self.disk_usage = namedtuple('usage', 'total used free')(100 * 1024**3, 10 * 1024**3, 90 * 1024**3)
        for p in (
            patch('rb4builder.inputs.profile', return_value=self.test_profile),
            patch('rb4builder.inputs.read_json', return_value={'packager_sha256': self.packager_sha}),
            patch('rb4builder.inputs.shutil.disk_usage', return_value=self.disk_usage),
            patch.dict('os.environ', {
                'RB4DX_ALLOW_BASE_SHA256': '',
                'RB4DX_ALLOW_UPDATE_SHA256': '',
                'RB4DX_ALLOW_PLUGIN_PRX_SHA256': '',
                'RB4DX_ALLOW_EBOOT_SHA256': '',
                'RB4DX_ALLOW_UNVERIFIED_OUTPUT_EBOOT': '',
                'RB4DX_ALLOW_SFO_MISMATCH': '',
                'RB4DX_KEEP_REDUNDANT_FILES': '',
                'RB4DX_STANDALONE_APP': '',
            }),
        ):
            p.start()
            self.addCleanup(p.stop)

    def _make_pkg(self, payload, magic=b'\x7fCNT', content_id=None):
        header = bytearray(0x438)
        header[:4] = magic
        cid = (content_id if content_id is not None else self.content_id).encode('ascii')
        header[0x40:0x40 + len(cid)] = cid
        return bytes(header) + payload

    def test_preflight_allows_non_reference_base_pkg_with_warning(self):
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            evidence = preflight(self.values)
        base_evidence = evidence['base_pkg']
        self.assertEqual(base_evidence['sha256'], self.base_sha)
        self.assertFalse(base_evidence['reference_sha256_match'])
        self.assertNotIn('local_dev_override', base_evidence)
        self.assertEqual(base_evidence['profile_expected_sha256'], self.test_profile['base_pkg_sha256'])
        self.assertIn(self.base_sha, base_evidence['warning'])
        self.assertIn('WARNING', stdout.getvalue())
        report = pipeline.make_build_report(
            identity='20261230T000000Z-dropin01',
            evidence=evidence,
            selection=evidence['deluxe'],
            tool_versions={'distro': 'Ubuntu-24.04'},
            source_hashes={'builder.py': 'b' * 64},
            compiled={'output_sha256': 'c' * 64},
            verification={'path': 'ignored', 'sha256': 'd' * 64},
            lock_sha256='e' * 64,
        )
        self.assertIn(base_evidence['warning'], report['warnings'])
        self.assertEqual(report['base_pkg_override']['actual_sha256'], self.base_sha)

    def test_preflight_accepts_drop_in_us_and_eu_v0221_dumps_without_sha_overrides(self):
        for title_id, cid, region in (
            ('CUSA02084', 'UP8802-CUSA02084_00-ROCKBAND4PS40000', 'US'),
            ('CUSA02901', 'EP8802-CUSA02901_00-ROCKBAND4PS40000', 'EU'),
        ):
            with self.subTest(title_id=title_id):
                base_sfo = _make_sfo({'TITLE_ID': title_id, 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'})
                upd_sfo = _make_sfo({'TITLE_ID': title_id, 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'})
                self.base_path.write_bytes(_make_pkg_with_entries(cid, [(0x1000, base_sfo)]))
                self.update_path.write_bytes(_make_pkg_with_entries(cid, [(0x1000, upd_sfo)]))
                alt_prx = f'drop-in-prx-{title_id}'.encode('ascii')
                with zipfile.ZipFile(self.deluxe_path, 'w') as archive:
                    archive.writestr('GoldHEN/RB4DX/ps4/config/rb_config.dta_dta_ps4', b'cfg')
                    archive.writestr('GoldHEN/RB4DX/ps4/dx/overshell/menu.dta_dta_ps4', b'menu')
                    archive.writestr('GoldHEN/plugins/RB4DX-Plugin.prx', alt_prx)
                with patch('sys.stdout', io.StringIO()):
                    evidence = preflight(self.values)
                self.assertEqual(evidence['title_id'], title_id)
                self.assertEqual(evidence['content_id'], cid)
                self.assertEqual(evidence['region'], region)
                self.assertFalse(evidence['base_pkg']['reference_sha256_match'])
                self.assertFalse(evidence['update_pkg']['reference_sha256_match'])
                self.assertFalse(evidence['deluxe']['reference_plugin_match'])
                report = pipeline.make_build_report(
                    identity=f'20261230T000000Z-{title_id.lower()}',
                    evidence=evidence,
                    selection=evidence['deluxe'],
                    tool_versions={'distro': 'Ubuntu-24.04'},
                    source_hashes={'builder.py': 'b' * 64},
                    compiled={'output_sha256': 'c' * 64},
                    verification={'path': 'ignored', 'sha256': 'd' * 64},
                    lock_sha256='e' * 64,
                )
                self.assertIn('base_pkg_override', report)
                self.assertIn('update_pkg_override', report)
                self.assertIn('plugin_prx_override', report)
                if title_id == 'CUSA02901':
                    self.assertIn('edition_warning', evidence)
                    self.assertIn(evidence['edition_warning'], report['warnings'])
                else:
                    self.assertNotIn('edition_warning', evidence)

    def test_preflight_accepts_matching_explicit_allow_base_sha256_argument(self):
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            evidence = preflight(self.values, allow_base_sha256=self.base_sha.upper())
        base_evidence = evidence['base_pkg']
        self.assertEqual(base_evidence['sha256'], self.base_sha)
        self.assertTrue(base_evidence['local_dev_override'])
        self.assertEqual(base_evidence['profile_expected_sha256'], self.test_profile['base_pkg_sha256'])
        self.assertIn(self.base_sha, base_evidence['warning'])
        self.assertIn('WARNING', stdout.getvalue())

    def test_preflight_accepts_matching_env_var_override(self):
        with patch.dict('os.environ', {'RB4DX_ALLOW_BASE_SHA256': self.base_sha}):
            evidence = preflight(self.values)
        self.assertEqual(evidence['base_pkg']['sha256'], self.base_sha)
        self.assertTrue(evidence['base_pkg']['local_dev_override'])
        self.assertIn(self.base_sha, evidence['base_pkg']['warning'])

    def test_preflight_rejects_wrong_or_malformed_allow_base_sha256(self):
        with self.assertRaisesRegex(ValueError, '64'):
            preflight(self.values, allow_base_sha256='not-a-valid-sha')
        with self.assertRaisesRegex(ValueError, self.base_sha):
            preflight(self.values, allow_base_sha256='0' * 64)

    def test_preflight_still_rejects_invalid_base_pkg_header_even_with_override(self):
        bad_base = self._make_pkg(b'bad-header', magic=b'NOPE')
        self.base_path.write_bytes(bad_base)
        bad_sha = hashlib.sha256(bad_base).hexdigest()
        with self.assertRaisesRegex(ValueError, r'valid PS4 PKG|CNT'):
            preflight(self.values, allow_base_sha256=bad_sha)
        # Truncated PKG header also fails hard
        self.base_path.write_bytes(b'\x7fCNT' + b'\x00' * 16)
        with self.assertRaisesRegex(ValueError, r'valid PS4 PKG|CNT'):
            preflight(self.values)

    def test_preflight_rejects_wrong_title_id_in_sfo_and_cross_region_mismatch(self):
        # SFO TITLE_ID mismatch fails hard even with allow_sfo_mismatch=True
        bad_sfo = _make_sfo({'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'})
        self.base_path.write_bytes(_make_pkg_with_entries(self.content_id, [(0x1000, bad_sfo)]))
        with self.assertRaisesRegex(ValueError, 'TITLE_ID'):
            preflight(self.values, allow_sfo_mismatch=True)

        # Cross-region base (US) + update (EU) fails hard
        us_sfo = _make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '01.00'})
        eu_sfo = _make_sfo({'TITLE_ID': 'CUSA02901', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'})
        self.base_path.write_bytes(_make_pkg_with_entries('UP8802-CUSA02084_00-ROCKBAND4PS40000', [(0x1000, us_sfo)]))
        self.update_path.write_bytes(_make_pkg_with_entries('EP8802-CUSA02901_00-ROCKBAND4PS40000', [(0x1000, eu_sfo)]))
        with self.assertRaisesRegex(ValueError, 'Title ID'):
            preflight(self.values)

    def test_preflight_non_reference_update_pkg_warns_and_rejects_conflicting_override(self):
        other_update = self._make_pkg(b'other-update-dump')
        self.update_path.write_bytes(other_update)
        other_update_sha = hashlib.sha256(other_update).hexdigest()
        with patch('rb4builder.inputs.profile', return_value={**self.test_profile, 'base_pkg_sha256': self.base_sha}):
            with patch('sys.stdout', io.StringIO()):
                evidence = preflight(self.values)
            self.assertFalse(evidence['update_pkg']['reference_sha256_match'])
            self.assertNotIn('local_dev_override', evidence['update_pkg'])
            self.assertIn(other_update_sha, evidence['update_pkg']['warning'])
            with self.assertRaisesRegex(ValueError, other_update_sha):
                preflight(self.values, allow_update_sha256='0' * 64)

    def test_preflight_matching_profile_base_pkg_does_not_mark_override(self):
        matching_profile = {**self.test_profile, 'base_pkg_sha256': self.base_sha}
        with patch('rb4builder.inputs.profile', return_value=matching_profile):
            evidence = preflight(self.values, allow_base_sha256=self.base_sha)
        self.assertNotIn('local_dev_override', evidence['base_pkg'])
        self.assertNotIn('warning', evidence['base_pkg'])

    def test_preflight_accepts_matching_explicit_allow_update_sha256_argument(self):
        other_update = self._make_pkg(b'alternate-update-dump')
        self.update_path.write_bytes(other_update)
        other_update_sha = hashlib.sha256(other_update).hexdigest()
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            evidence = preflight(self.values, allow_base_sha256=self.base_sha,
                                 allow_update_sha256=other_update_sha.upper())
        update_evidence = evidence['update_pkg']
        self.assertEqual(update_evidence['sha256'], other_update_sha)
        self.assertTrue(update_evidence['local_dev_override'])
        self.assertEqual(update_evidence['profile_expected_sha256'], self.test_profile['update_pkg_sha256'])
        self.assertIn(other_update_sha, update_evidence['warning'])
        self.assertIn('update_pkg', stdout.getvalue())

    def test_preflight_accepts_matching_update_env_var_override(self):
        other_update = self._make_pkg(b'alternate-update-env')
        self.update_path.write_bytes(other_update)
        other_update_sha = hashlib.sha256(other_update).hexdigest()
        with patch.dict('os.environ', {
            'RB4DX_ALLOW_BASE_SHA256': self.base_sha,
            'RB4DX_ALLOW_UPDATE_SHA256': other_update_sha,
        }):
            evidence = preflight(self.values)
        self.assertTrue(evidence['base_pkg']['local_dev_override'])
        self.assertTrue(evidence['update_pkg']['local_dev_override'])
        self.assertEqual(evidence['update_pkg']['sha256'], other_update_sha)

    def test_preflight_rejects_malformed_or_conflicting_update_override(self):
        with self.assertRaisesRegex(ValueError, '64'):
            preflight(self.values, allow_base_sha256=self.base_sha, allow_update_sha256='bad-sha')
        other_update = self._make_pkg(b'conflicting-update')
        self.update_path.write_bytes(other_update)
        other_sha = hashlib.sha256(other_update).hexdigest()
        # Passing base_sha as allow_update_sha256 fails because update_pkg does not match it
        with self.assertRaisesRegex(ValueError, other_sha):
            preflight(self.values, allow_update_sha256=self.base_sha)

    def test_preflight_still_rejects_invalid_update_pkg_header_even_with_override(self):
        bad_update = self._make_pkg(b'bad-update-header', content_id='UP8802-CUSA99999_00-WRONG00000000000')
        self.update_path.write_bytes(bad_update)
        bad_sha = hashlib.sha256(bad_update).hexdigest()
        with self.assertRaisesRegex(ValueError, 'CUSA02084'):
            preflight(self.values, allow_base_sha256=self.base_sha, allow_update_sha256=bad_sha)

    def test_preflight_and_stage_assets_support_drop_in_and_opt_in_plugin_prx(self):
        alt_prx = b'alternate-deluxe-plugin-prx'
        alt_prx_sha = hashlib.sha256(alt_prx).hexdigest()
        with zipfile.ZipFile(self.deluxe_path, 'w') as archive:
            archive.writestr('GoldHEN/RB4DX/ps4/config/rb_config.dta_dta_ps4', b'cfg')
            archive.writestr('GoldHEN/RB4DX/ps4/dx/overshell/menu.dta_dta_ps4', b'menu')
            archive.writestr('GoldHEN/plugins/RB4DX-Plugin.prx', alt_prx)
        # Drop-in non-reference PRX proceeds with explicit warning without needing an override flag
        stdout_dropin = io.StringIO()
        with patch('sys.stdout', stdout_dropin):
            dropin_ev = preflight(self.values, allow_base_sha256=self.base_sha)
        self.assertFalse(dropin_ev['deluxe']['reference_plugin_match'])
        self.assertNotIn('local_dev_override', dropin_ev['deluxe'])
        self.assertIn(alt_prx_sha, dropin_ev['deluxe']['warning'])
        self.assertIn('WARNING', stdout_dropin.getvalue())
        # Malformed or conflicting explicit override still fails hard
        with self.assertRaisesRegex(ValueError, '64'):
            preflight(self.values, allow_base_sha256=self.base_sha, allow_plugin_prx_sha256='bad-prx-sha')
        with self.assertRaisesRegex(ValueError, alt_prx_sha):
            preflight(self.values, allow_base_sha256=self.base_sha, allow_plugin_prx_sha256='0' * 64)
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            evidence = preflight(self.values, allow_base_sha256=self.base_sha,
                                 allow_plugin_prx_sha256=alt_prx_sha.upper())
        deluxe_ev = evidence['deluxe']
        self.assertTrue(deluxe_ev['local_dev_override'])
        self.assertEqual(deluxe_ev['bundled_plugin_sha256'], [alt_prx_sha])
        self.assertEqual(deluxe_ev['profile_expected_plugin_prx_sha256'], self.test_profile['plugin_prx_sha256'])
        self.assertIn(alt_prx_sha, deluxe_ev['warning'])
        self.assertIn('WARNING', stdout.getvalue())
        # Env var works in stage_assets as well
        dest = self.root / 'staged-assets'
        with patch.dict('os.environ', {'RB4DX_ALLOW_PLUGIN_PRX_SHA256': alt_prx_sha}):
            manifest, selection = stage_assets(self.deluxe_path, dest)
        self.assertEqual(len(manifest), 2)
        self.assertTrue(selection['local_dev_override'])

    def test_preflight_sfo_guard_rejects_gd_update_unless_opted_in_and_flags_redundant_risk(self):
        base_sfo = _make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'})
        update_sfo = _make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'})
        base_pkg = _make_pkg_with_entries(self.content_id, [(0x1000, base_sfo)])
        update_pkg = _make_pkg_with_entries(self.content_id, [(0x1000, update_sfo)])
        self.base_path.write_bytes(base_pkg)
        self.update_path.write_bytes(update_pkg)
        base_sha = hashlib.sha256(base_pkg).hexdigest()
        update_sha = hashlib.sha256(update_pkg).hexdigest()
        with self.assertRaisesRegex(ValueError, 'CATEGORY') as ctx:
            with patch('sys.stdout', io.StringIO()) as out:
                preflight(self.values, allow_base_sha256=base_sha, allow_update_sha256=update_sha)
        msg = str(ctx.exception)
        self.assertIn('--standalone-app --allow-sfo-mismatch', msg)
        self.assertIn('Standalone App mode in the GUI', msg)
        self.assertIn('--standalone-app --allow-sfo-mismatch', out.getvalue())
        stdout = io.StringIO()
        with patch('sys.stdout', stdout):
            evidence = preflight(self.values, allow_base_sha256=base_sha, allow_update_sha256=update_sha,
                                 allow_sfo_mismatch=True)
        self.assertEqual(evidence['update_pkg']['sfo']['CATEGORY'], 'gd')
        self.assertTrue(evidence['update_pkg']['sfo_mismatch_override'])
        self.assertIn('sfo_warning', evidence['update_pkg'])
        self.assertTrue(evidence['redundant_file_risk']['detected'])
        self.assertIn('--delete_redundant_file', evidence['redundant_file_risk']['warning'])

    def test_standalone_app_preflight_skips_base_and_accepts_gd_0221_update(self):
        update_sfo = _make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'})
        update_pkg = _make_pkg_with_entries(self.content_id, [(0x1000, update_sfo)])
        self.update_path.write_bytes(update_pkg)
        update_sha = hashlib.sha256(update_pkg).hexdigest()
        standalone_values = {
            'base_pkg': None,
            'update_pkg': self.update_path,
            'deluxe': self.deluxe_path,
            'packager': self.packager_path,
        }
        evidence = preflight(standalone_values, allow_update_sha256=update_sha, standalone_app=True)
        self.assertEqual(evidence['package_mode'], 'app')
        self.assertNotIn('base_pkg', evidence)
        self.assertNotIn('redundant_file_risk', evidence)
        self.assertEqual(evidence['update_pkg']['sfo']['CATEGORY'], 'gd')
        self.assertEqual(evidence['update_pkg']['sfo']['VERSION'], '02.21')
        self.assertNotIn('sfo_mismatch_override', evidence['update_pkg'])
        # Standalone mode rejects a gp patch update unless --allow-sfo-mismatch is set
        gp_sfo = _make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'})
        gp_pkg = _make_pkg_with_entries(self.content_id, [(0x1000, gp_sfo)])
        self.update_path.write_bytes(gp_pkg)
        gp_sha = hashlib.sha256(gp_pkg).hexdigest()
        with self.assertRaisesRegex(ValueError, 'CATEGORY'):
            preflight(standalone_values, allow_update_sha256=gp_sha, standalone_app=True)


class DownstreamSelfPlaygoAndPackageTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()

    def test_pipeline_stock_and_output_eboot_warn_and_enforce_explicit_overrides(self):
        expected_stock = profile()['eboot_sha256']
        alt_stock = '1' * 64
        with patch('sys.stdout', io.StringIO()):
            dropin_stock = pipeline.check_stock_eboot_sha256(alt_stock, expected_stock)
        self.assertEqual(dropin_stock['actual_sha256'], alt_stock)
        self.assertFalse(dropin_stock['reference_sha256_match'])
        self.assertIn(alt_stock, dropin_stock['warning'])
        # Explicit conflicting override still fails hard
        with self.assertRaises(RuntimeError):
            pipeline.check_stock_eboot_sha256(alt_stock, expected_stock, allow_eboot_sha256='0' * 64)
        with patch('sys.stdout', io.StringIO()):
            override = pipeline.check_stock_eboot_sha256(alt_stock, expected_stock, allow_eboot_sha256=alt_stock.upper())
        self.assertEqual(override['actual_sha256'], alt_stock)
        self.assertEqual(override['profile_expected_sha256'], expected_stock)
        self.assertIn(alt_stock, override['warning'])
        self.assertIsNone(pipeline.check_stock_eboot_sha256(expected_stock, expected_stock, allow_eboot_sha256=expected_stock))

        expected_out = profile()['reference_eboot_sha256']
        alt_out = '2' * 64
        with patch('sys.stdout', io.StringIO()):
            dropin_out = pipeline.check_output_eboot_sha256(alt_out, expected_out)
        self.assertEqual(dropin_out['actual_sha256'], alt_out)
        self.assertFalse(dropin_out['reference_sha256_match'])
        self.assertIn(alt_out, dropin_out['warning'])
        with patch('sys.stdout', io.StringIO()):
            out_override = pipeline.check_output_eboot_sha256(alt_out, expected_out, allow_unverified_output_eboot=True)
        self.assertEqual(out_override['actual_sha256'], alt_out)
        self.assertEqual(out_override['profile_expected_sha256'], expected_out)
        self.assertIn(alt_out, out_override['warning'])
        self.assertIsNone(pipeline.check_output_eboot_sha256(expected_out, expected_out))

    def test_core_static_build_verify_stock_eboot_warns_and_enforces_explicit_override(self):
        build_mod = _load_module('core_static_build_test', 'core/static/build.py')
        fake_eboot = b'custom-stock-eboot'
        fake_sha = hashlib.sha256(fake_eboot).hexdigest()
        with patch.dict('os.environ', {'RB4DX_ALLOW_EBOOT_SHA256': ''}), patch('sys.stdout', io.StringIO()):
            actual_dropin, non_ref = build_mod.verify_stock_eboot_sha256(fake_eboot)
            self.assertEqual(actual_dropin, fake_sha)
            self.assertTrue(non_ref)
            with self.assertRaises(AssertionError):
                build_mod.verify_stock_eboot_sha256(fake_eboot, allow_eboot_sha256='0' * 64)
            with self.assertRaises(ValueError):
                build_mod.verify_stock_eboot_sha256(fake_eboot, allow_eboot_sha256='not-hex')
            actual, overridden = build_mod.verify_stock_eboot_sha256(fake_eboot, allow_eboot_sha256=fake_sha)
        self.assertEqual(actual, fake_sha)
        self.assertTrue(overridden)

    def test_inspect_eboot_hard_fails_on_invalid_self_and_missing_patch_anchors(self):
        inspect_mod = _load_module('core_inspect_eboot_test', 'core/inspect_eboot.py')

        # 1. Invalid / missing ELF in SELF fails hard
        with self.assertRaisesRegex(ValueError, 'ELF'):
            inspect_mod.extract_self_to_elf(b'not-a-self-at-all')
        with self.assertRaisesRegex(ValueError, 'truncated'):
            inspect_mod.extract_self_to_elf(b'\x7fELF' + b'\x00' * 10)

        # 2. Build a compact synthetic ELF covering 19 hooks + SortStars + zeroed text cave + valid RW tail
        text_size = 0x2000
        cave_start, cave_end = 0x1000, 0x1800
        sort_stars = 0x0900
        rw_vaddr, rw_memsz = 0x3000, 0x500
        state_start, state_end = 0x3600, 0x4000
        text_file_off = 0x200
        # Valid 5-byte x86-64 prologue: push rbp; mov rbp, rsp; nop (55 48 89 e5 90)
        valid_prologue = b'\x55\x48\x89\xe5\x90\x90\x90\x90'
        hooks = {f'Hook{i:02d}': 0x100 + i * 0x20 for i in range(19)}

        def build_elf(*, bad_cave=False, zero_hook=None, branch_hook=None, rw_mem=rw_memsz):
            buf = bytearray(text_file_off + text_size)
            buf[:4] = b'\x7fELF'
            for name, va in list(hooks.items()) + [('SortStars', sort_stars)]:
                if name == zero_hook:
                    continue
                code = b'\xe8\x00\x00\x00\x00' if name == branch_hook else valid_prologue
                buf[text_file_off + va:text_file_off + va + len(code)] = code
            if bad_cave:
                buf[text_file_off + cave_start + 4] = 0x90
            ph = [
                # (p_type, p_flags, p_offset, p_vaddr, p_paddr, p_filesz, p_memsz, p_align)
                (1, 5, text_file_off, 0, 0, text_size, text_size, 0x1000),
                (1, 6, text_file_off + text_size, rw_vaddr, rw_vaddr, 0, rw_mem, 0x1000),
            ]
            return bytes(buf), ph

        elf_ok, ph_ok = build_elf()
        verified = inspect_mod.validate_eboot_anchors(
            elf_ok, ph_ok, hooks,
            cave_start=cave_start, cave_end=cave_end,
            state_start=state_start, state_end=state_end,
            sort_stars_offset=sort_stars,
        )
        self.assertEqual(len(verified), 20)

        # Non-zeroed text cave fails hard
        elf_cave, ph_cave = build_elf(bad_cave=True)
        with self.assertRaisesRegex(ValueError, 'text cave'):
            inspect_mod.validate_eboot_anchors(
                elf_cave, ph_cave, hooks,
                cave_start=cave_start, cave_end=cave_end,
                state_start=state_start, state_end=state_end,
                sort_stars_offset=sort_stars,
            )

        # Missing hook count fails hard
        with self.assertRaisesRegex(ValueError, '19 hook anchors'):
            inspect_mod.validate_eboot_anchors(
                elf_ok, ph_ok, dict(list(hooks.items())[:-1]),
                cave_start=cave_start, cave_end=cave_end,
                state_start=state_start, state_end=state_end,
                sort_stars_offset=sort_stars,
            )

        # Zeroed hook anchor fails hard
        elf_zero, ph_zero = build_elf(zero_hook='Hook03')
        with self.assertRaisesRegex(ValueError, 'Hook03'):
            inspect_mod.validate_eboot_anchors(
                elf_zero, ph_zero, hooks,
                cave_start=cave_start, cave_end=cave_end,
                state_start=state_start, state_end=state_end,
                sort_stars_offset=sort_stars,
            )

        # Branch/call in stolen prologue fails hard
        elf_branch, ph_branch = build_elf(branch_hook='Hook07')
        with self.assertRaisesRegex(ValueError, 'branch/call'):
            inspect_mod.validate_eboot_anchors(
                elf_branch, ph_branch, hooks,
                cave_start=cave_start, cave_end=cave_end,
                state_start=state_start, state_end=state_end,
                sort_stars_offset=sort_stars,
            )

        # Out-of-bounds hook fails hard
        oob_hooks = {**hooks, 'Hook00': text_size + 0x100}
        with self.assertRaisesRegex(ValueError, 'outside executable'):
            inspect_mod.validate_eboot_anchors(
                elf_ok, ph_ok, oob_hooks,
                cave_start=cave_start, cave_end=cave_end,
                state_start=state_start, state_end=state_end,
                sort_stars_offset=sort_stars,
            )

        # RW tail overlapping p_memsz fails hard
        elf_rw, ph_rw = build_elf(rw_mem=0x700)
        with self.assertRaisesRegex(ValueError, 'RW tail'):
            inspect_mod.validate_eboot_anchors(
                elf_rw, ph_rw, hooks,
                cave_start=cave_start, cave_end=cave_end,
                state_start=state_start, state_end=state_end,
                sort_stars_offset=sort_stars,
            )

    def test_eu_cusa02901_supported_and_unknown_title_rejected_in_packaging_and_verify(self):
        stage_mod = _load_module('core_static_stage_eu_test', 'core/static/stage_package.py')
        pkg_mod = _load_module('core_static_pkg_eu_test', 'core/static/package.py')
        verify_mod = _load_module('core_static_verify_eu_test', 'core/static/verify_package.py')

        eu_cid = 'EP8802-CUSA02901_00-ROCKBAND4PS40000'
        eu_cmd = stage_mod.build_gp4_create_command(
            Path('tool.exe'), Path('eu.gp4'), base_pkg=Path('base.pkg'),
            package_mode='patch', content_id=eu_cid,
        )
        self.assertIn(eu_cid, eu_cmd)

        eu_gp_sfo = self.root / 'eu_gp.sfo'
        eu_gp_sfo.write_bytes(_make_sfo({
            'TITLE_ID': 'CUSA02901', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00',
            'CONTENT_ID': eu_cid,
        }))
        eu_vals = pkg_mod.validate_staged_sfo(eu_gp_sfo, package_mode='patch')
        self.assertEqual(pkg_mod.output_pkg_name(eu_vals), f'{eu_cid}-A0221-V0100.pkg')

        bad_sfo = self.root / 'bad_tid.sfo'
        bad_sfo.write_bytes(_make_sfo({
            'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00',
        }))
        with self.assertRaisesRegex(RuntimeError, 'CUSA02084/CUSA02901'):
            pkg_mod.validate_staged_sfo(bad_sfo, package_mode='patch')

        eu_hdr = bytearray(0x438)
        eu_hdr[:4] = b'\x7fCNT'
        eu_hdr[0x40:0x64] = eu_cid.encode('ascii')
        eu_hdr[0x74:0x78] = (0x1e).to_bytes(4, 'big')
        eu_hdr[0x430:0x438] = (9999).to_bytes(8, 'big')
        verify_mod.validate_pkg_header(bytes(eu_hdr), 9999, package_mode='patch')
        verify_mod.validate_packaged_sfo({'TITLE_ID': 'CUSA02901', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
                                         package_mode='patch')

        bad_hdr = bytearray(eu_hdr)
        bad_hdr[0x40:0x64] = b'UP8802-CUSA99999_00-ROCKBAND4PS40000'
        with self.assertRaises(AssertionError):
            verify_mod.validate_pkg_header(bytes(bad_hdr), 9999, package_mode='patch')
        with self.assertRaises(AssertionError):
            verify_mod.validate_packaged_sfo({'TITLE_ID': 'CUSA99999', 'CATEGORY': 'gp', 'APP_VER': '02.21', 'VERSION': '01.00'},
                                             package_mode='patch')

    def test_fix_playgo_reads_manifest_xml_plgo_dat_and_falls_back_to_single_chunk(self):
        fix_playgo = _load_module('core_static_fix_playgo_test', 'core/static/fix_playgo.py')
        cid = profile()['content_id']
        xml_bytes = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<psproject fmt="playgo-manifest" version="0990"><volume>'
            '<chunk_info chunk_count="57" scenario_count="1"><scenarios default_id="0">'
            '<scenario id="0" type="sp" initial_chunk_count="25" label="Single Player">0-56</scenario>'
            '</scenarios></chunk_info></volume></psproject>'
        ).encode('utf-8')
        pkg_xml = self.root / 'base_xml.pkg'
        pkg_xml.write_bytes(_make_pkg_with_entries(cid, [(0x1003, xml_bytes)]))
        info_xml = fix_playgo.read_base_playgo(pkg_xml)
        self.assertEqual((info_xml['chunk_count'], info_xml['initial_chunk_count'], info_xml['source']),
                         (57, 25, 'playgo-manifest.xml'))

        pkg_dat = self.root / 'base_dat.pkg'
        pkg_dat.write_bytes(_make_pkg_with_entries(cid, [(0x1001, _make_plgo(29, 18))]))
        info_dat = fix_playgo.read_base_playgo(pkg_dat)
        self.assertEqual((info_dat['chunk_count'], info_dat['initial_chunk_count'], info_dat['source']),
                         (29, 18, 'playgo-chunk.dat'))

        pkg_empty = self.root / 'base_empty.pkg'
        pkg_empty.write_bytes(_make_pkg_with_entries(cid, []))
        info_fallback = fix_playgo.read_base_playgo(pkg_empty)
        self.assertEqual((info_fallback['chunk_count'], info_fallback['initial_chunk_count'], info_fallback['source']),
                         (1, 1, 'fallback-single-chunk'))

        gp4_template = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<psproject><volume><chunk_info chunk_count="1">'
            '<chunks><chunk id="0" layer_no="0" label="Chunk #0"/></chunks>'
            '<scenarios><scenario id="0" initial_chunk_count="1">0</scenario></scenarios>'
            '</chunk_info></volume>'
            '<files><file targ_path="eboot.bin" chunks="0"/><file targ_path="sce_sys/npbind.dat" chunks="0"/></files>'
            '<rootdir><dir targ_name="sce_sys"><dir targ_name="about"/></dir></rootdir></psproject>'
        )
        gp4_57 = self.root / 'patch57.gp4'
        gp4_57.write_text(gp4_template, encoding='utf-8')
        fix_playgo.patch_gp4(gp4_57, info_xml)
        root57 = ET.parse(gp4_57).getroot()
        self.assertEqual(root57.find('volume/chunk_info').attrib['chunk_count'], '57')
        self.assertEqual(len(root57.findall('volume/chunk_info/chunks/chunk')), 57)
        self.assertEqual(root57.find('volume/chunk_info/scenarios/scenario').text, '0-56')
        self.assertEqual(root57.find('volume/chunk_info/scenarios/scenario').attrib['initial_chunk_count'], '25')
        self.assertEqual([f.attrib['targ_path'] for f in root57.findall('files/file')], ['eboot.bin'])
        self.assertEqual(root57.find('files/file').attrib['chunks'], '0-56')

        gp4_1 = self.root / 'patch1.gp4'
        gp4_1.write_text(gp4_template, encoding='utf-8')
        fix_playgo.patch_gp4(gp4_1, info_fallback)
        root1 = ET.parse(gp4_1).getroot()
        self.assertEqual(root1.find('volume/chunk_info').attrib['chunk_count'], '1')
        self.assertEqual(root1.find('volume/chunk_info/scenarios/scenario').text, '0')
        self.assertEqual(root1.find('volume/chunk_info/scenarios/scenario').attrib['initial_chunk_count'], '1')
        self.assertEqual(root1.find('files/file').attrib['chunks'], '0')

    def test_package_staged_sfo_guard_and_redundant_file_flag(self):
        pkg_mod = _load_module('core_static_package_test', 'core/static/package.py')
        gd_sfo = self.root / 'gd_param.sfo'
        gd_sfo.write_bytes(_make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00'}))
        with self.assertRaisesRegex(RuntimeError, 'pkg_ps4_patch'):
            pkg_mod.validate_staged_patch_sfo(gd_sfo)
        gp_sfo = self.root / 'gp_param.sfo'
        gp_sfo.write_bytes(_make_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gp', 'APP_VER': '02.21'}))
        self.assertEqual(pkg_mod.validate_staged_patch_sfo(gp_sfo)['CATEGORY'], 'gp')

        cmd_default = pkg_mod.build_img_create_command(Path('tool.exe'), Path('tmp'), Path('p.gp4'), Path('dist'),
                                                       keep_redundant_files=False)
        self.assertIn('--delete_redundant_file', cmd_default)
        cmd_keep = pkg_mod.build_img_create_command(Path('tool.exe'), Path('tmp'), Path('p.gp4'), Path('dist'),
                                                    keep_redundant_files=True)
        self.assertNotIn('--delete_redundant_file', cmd_keep)

    def test_standalone_gp4_playgo_package_and_verify_helpers(self):
        stage_mod = _load_module('core_static_stage_package_test', 'core/static/stage_package.py')
        fix_playgo = _load_module('core_static_fix_playgo_standalone_test', 'core/static/fix_playgo.py')
        pkg_mod = _load_module('core_static_package_standalone_test', 'core/static/package.py')
        verify_mod = _load_module('core_static_verify_package_test', 'core/static/verify_package.py')

        patch_cmd = stage_mod.build_gp4_create_command(Path('tool.exe'), Path('p.gp4'), base_pkg=Path('base.pkg'),
                                                       package_mode='patch')
        self.assertIn('pkg_ps4_patch', patch_cmd)
        self.assertIn('--app_path', patch_cmd)
        self.assertIn('digital25', patch_cmd)

        app_cmd = stage_mod.build_gp4_create_command(Path('tool.exe'), Path('p.gp4'), base_pkg=None,
                                                     package_mode='app')
        self.assertIn('pkg_ps4_app', app_cmd)
        self.assertNotIn('--app_path', app_cmd)
        self.assertIn('digital50', app_cmd)

        self.assertEqual(fix_playgo.select_playgo_source({'package_mode': 'app', 'update_pkg': 'u.pkg', 'base_pkg': 'b.pkg'}), 'u.pkg')
        self.assertEqual(fix_playgo.select_playgo_source({'package_mode': 'patch', 'update_pkg': 'u.pkg', 'base_pkg': 'b.pkg'}), 'b.pkg')

        gd_sfo_path = self.root / 'standalone_param.sfo'
        gd_sfo_path.write_bytes(_make_sfo({
            'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21',
            'CONTENT_ID': 'UP8802-CUSA02084_00-ROCKBAND4PS40000',
        }))
        gd_vals = pkg_mod.validate_staged_sfo(gd_sfo_path, package_mode='app')
        self.assertEqual(pkg_mod.output_pkg_name(gd_vals), 'UP8802-CUSA02084_00-ROCKBAND4PS40000-A0100-V0221.pkg')
        pkg_mod.validate_gp4_targets(['eboot.bin', 'sce_sys/keystone', 'RB4DX/a'], 1, package_mode='app')
        with self.assertRaises(AssertionError):
            pkg_mod.validate_gp4_targets(['eboot.bin', 'RB4DX/a'], 1, package_mode='app')
        with self.assertRaises(AssertionError):
            pkg_mod.validate_gp4_targets(['eboot.bin', 'sce_sys/keystone', 'RB4DX/a'], 1, package_mode='patch')

        # verify_package header & SFO & manifest checks for standalone app vs patch
        app_hdr = bytearray(0x438)
        app_hdr[:4] = b'\x7fCNT'
        app_hdr[0x40:0x64] = b'UP8802-CUSA02084_00-ROCKBAND4PS40000'
        app_hdr[0x74:0x78] = (0x1a).to_bytes(4, 'big')
        app_hdr[0x78:0x7c] = (0x0a000000).to_bytes(4, 'big')
        app_hdr[0x430:0x438] = (12345).to_bytes(8, 'big')
        verify_mod.validate_pkg_header(bytes(app_hdr), 12345, package_mode='app')
        with self.assertRaises(AssertionError):
            verify_mod.validate_pkg_header(bytes(app_hdr), 12345, package_mode='patch')
        verify_mod.validate_packaged_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
                                         package_mode='app')
        with self.assertRaises(AssertionError):
            verify_mod.validate_packaged_sfo({'TITLE_ID': 'CUSA02084', 'CATEGORY': 'gd', 'APP_VER': '01.00', 'VERSION': '02.21'},
                                             package_mode='patch')

    def test_reuse_work_copies_verified_eboot_and_assets(self):
        src = self.root / 'prev-work'
        dst = self.root / 'new-work'
        (src / 'assets/ps4/dx').mkdir(parents=True)
        (src / 'stock').mkdir(parents=True)
        (src / 'static/build1').mkdir(parents=True)
        (dst / 'stock').mkdir(parents=True)
        (dst / 'static/build1').mkdir(parents=True)
        asset_bytes = b'deluxe-menu-data'
        (src / 'assets/ps4/dx/menu.dta_dta_ps4').write_bytes(asset_bytes)
        manifest = {'ps4/dx/menu.dta_dta_ps4': {'size': len(asset_bytes), 'sha256': hashlib.sha256(asset_bytes).hexdigest()}}
        selection = {'asset_count': 1, 'asset_bytes': len(asset_bytes), 'bundled_plugin_sha256': [], 'prefix': 'GoldHEN/RB4DX/', 'reference_assets_match': False}
        stock_eboot = b'stock-eboot-bytes'
        built_eboot = b'compiled-eboot-bytes'
        stock_sha = hashlib.sha256(stock_eboot).hexdigest()
        built_sha = hashlib.sha256(built_eboot).hexdigest()
        (src / 'stock/eboot.bin').write_bytes(stock_eboot)
        (src / 'static/build1/eboot.bin').write_bytes(built_eboot)
        (src / 'stock/assets-manifest.json').write_text(__import__('json').dumps(manifest), encoding='utf-8')
        (src / 'deluxe-selection.json').write_text(__import__('json').dumps(selection), encoding='utf-8')
        (src / 'static/build-report.json').write_text(__import__('json').dumps({
            'input_sha256': stock_sha, 'output_sha256': built_sha, 'two_builds_identical': True,
        }), encoding='utf-8')
        (src / 'static/binary-audit.json').write_text(__import__('json').dumps({'hooks': []}), encoding='utf-8')
        (src / 'build-state.json').write_text(__import__('json').dumps({
            'inputs': {'update_pkg': {'sha256': 'u' * 64}},
        }), encoding='utf-8')
        evidence = {
            'update_pkg': {'sha256': 'u' * 64},
            'deluxe': {'asset_count': 1, 'asset_bytes': len(asset_bytes), 'bundled_plugin_sha256': [], 'prefix': 'GoldHEN/RB4DX/'},
        }
        reused = pipeline.reuse_compiled_work(
            src, dst, evidence,
            expected_stock_sha=stock_sha, expected_output_sha=built_sha,
        )
        self.assertEqual(reused['compiled']['output_sha256'], built_sha)
        self.assertEqual((dst / 'static/build1/eboot.bin').read_bytes(), built_eboot)
        self.assertEqual((dst / 'assets/ps4/dx/menu.dta_dta_ps4').read_bytes(), asset_bytes)
        with self.assertRaisesRegex(RuntimeError, 'update_pkg'):
            pipeline.reuse_compiled_work(
                src, self.root / 'bad-dst', {**evidence, 'update_pkg': {'sha256': '9' * 64}},
                expected_stock_sha=stock_sha, expected_output_sha=built_sha,
            )

    def test_standalone_excludes_license_and_autogen_sce_sys_while_preserving_metadata(self):
        stage_mod = _load_module('core_static_stage_sce_sys_test', 'core/static/stage_package.py')
        fix_playgo = _load_module('core_static_fix_playgo_sce_sys_test', 'core/static/fix_playgo.py')
        pkg_mod = _load_module('core_static_package_sce_sys_test', 'core/static/package.py')

        stage_dir = self.root / 'stage'
        archive_dir = self.root / 'generated-meta'
        kept_rel = [
            'keystone', 'param.sfo', 'nptitle.dat', 'trophy/trophy00.trp',
            'icon0.png', 'pic0.png', 'pic1.png',
            'pronunciation.xml', 'pronunciation.sig', 'save_data.png', 'shareparam.json', 'snd0.at9',
        ]
        disallowed_rel = [
            'license.dat', 'license.info', 'playgo-chunk.dat',
            'playgo-chunk.sha', 'playgo-manifest.xml', 'psreserved.dat',
            'changeinfo/changeinfo.xml',
        ]
        for rel in kept_rel + disallowed_rel:
            fp = stage_dir / 'sce_sys' / Path(rel)
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(b'data-' + rel.encode('ascii'))

        moved = stage_mod.prune_disallowed_sce_sys(stage_dir, archive_dir, package_mode='app')
        self.assertEqual(set(moved), set(disallowed_rel))
        for rel in disallowed_rel:
            self.assertFalse((stage_dir / 'sce_sys' / rel).exists())
            self.assertTrue((archive_dir / rel).is_file())
        self.assertFalse((stage_dir / 'sce_sys/changeinfo').exists())
        for rel in kept_rel:
            self.assertTrue((stage_dir / 'sce_sys' / rel).is_file())

        file_elems = '\n'.join(
            [f'<file targ_path="eboot.bin" chunks="0"/>']
            + [f'<file targ_path="sce_sys/{rel}" pfs_compression="enable" chunks="0"/>' if rel == 'keystone'
               else f'<file targ_path="sce_sys/{rel}" chunks="0"/>' for rel in kept_rel]
            + [f'<file targ_path="sce_sys/{rel}" chunks="0"/>' for rel in disallowed_rel]
            + ['<file targ_path="sce_sys/npbind.dat" chunks="0"/>',
               '<file targ_path="sce_sys/about/right.sprx" chunks="0"/>']
        )
        gp4 = self.root / 'standalone.gp4'
        gp4.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<psproject><volume><chunk_info chunk_count="1">'
            '<chunks><chunk id="0" layer_no="0" label="Chunk #0"/></chunks>'
            '<scenarios><scenario id="0" initial_chunk_count="1">0</scenario></scenarios>'
            '</chunk_info></volume>'
            f'<files>{file_elems}</files>'
            '<rootdir><dir targ_name="sce_sys"><dir targ_name="about"/><dir targ_name="changeinfo"/><dir targ_name="trophy"/></dir></rootdir></psproject>',
            encoding='utf-8',
        )
        fix_playgo.patch_gp4(gp4, {'chunk_count': 57, 'initial_chunk_count': 57}, package_mode='app')
        root = ET.parse(gp4).getroot()
        targets = [f.attrib['targ_path'] for f in root.findall('files/file')]
        for rel in disallowed_rel + ['npbind.dat', 'about/right.sprx']:
            self.assertNotIn('sce_sys/' + rel, targets)
        for rel in kept_rel:
            self.assertIn('sce_sys/' + rel, targets)
        sys_dirs = [d.attrib['targ_name'] for d in root.find('rootdir/dir[@targ_name="sce_sys"]')]
        self.assertEqual(sys_dirs, ['trophy'])
        keystone_elem = next(f for f in root.findall('files/file') if f.attrib['targ_path'] == 'sce_sys/keystone')
        self.assertNotIn('pfs_compression', keystone_elem.attrib)

        with self.assertRaises(AssertionError):
            pkg_mod.validate_gp4_targets(['eboot.bin', 'sce_sys/keystone', 'sce_sys/license.dat', 'RB4DX/a'], 1, package_mode='app')
        with self.assertRaises(AssertionError):
            pkg_mod.validate_gp4_targets(['eboot.bin', 'sce_sys/keystone', 'sce_sys/license.info', 'RB4DX/a'], 1, package_mode='app')
        with self.assertRaises(AssertionError):
            pkg_mod.validate_gp4_targets(['eboot.bin', 'sce_sys/keystone', 'sce_sys/changeinfo/changeinfo.xml', 'RB4DX/a'], 1, package_mode='app')
        with self.assertRaises(AssertionError):
            pkg_mod.validate_gp4_targets(['eboot.bin', 'sce_sys/keystone', 'sce_sys/pronunciation.xml', 'RB4DX/a'], 1, package_mode='app')
        pkg_mod.validate_gp4_targets(
            ['eboot.bin', 'sce_sys/keystone', 'sce_sys/pronunciation.xml', 'sce_sys/pronunciation.sig', 'RB4DX/a'],
            1, package_mode='app',
        )

        # Patch mode keeps changeinfo/changeinfo.xml and strips pronunciation.sig as before
        gp4_patch = self.root / 'patch_mode.gp4'
        gp4_patch.write_text(
            '<?xml version="1.0" encoding="utf-8"?>'
            '<psproject><volume><chunk_info chunk_count="1">'
            '<chunks><chunk id="0" layer_no="0" label="Chunk #0"/></chunks>'
            '<scenarios><scenario id="0" initial_chunk_count="1">0</scenario></scenarios>'
            '</chunk_info></volume>'
            '<files><file targ_path="eboot.bin" chunks="0"/>'
            '<file targ_path="sce_sys/changeinfo/changeinfo.xml" chunks="0"/>'
            '<file targ_path="sce_sys/pronunciation.sig" chunks="0"/></files>'
            '<rootdir><dir targ_name="sce_sys"><dir targ_name="changeinfo"/></dir></rootdir></psproject>',
            encoding='utf-8',
        )
        fix_playgo.patch_gp4(gp4_patch, {'chunk_count': 29, 'initial_chunk_count': 18}, package_mode='patch')
        patch_targets = [f.attrib['targ_path'] for f in ET.parse(gp4_patch).getroot().findall('files/file')]
        self.assertIn('sce_sys/changeinfo/changeinfo.xml', patch_targets)
        self.assertNotIn('sce_sys/pronunciation.sig', patch_targets)


class BuildReportAndCliTests(unittest.TestCase):
    def test_make_build_report_records_warning_and_actual_sha256_when_overridden(self):
        actual_sha = 'a' * 64
        expected_sha = profile()['base_pkg_sha256']
        warning = f'WARNING (local-dev): base_pkg outside profile ({actual_sha} != {expected_sha}).'
        evidence = {
            'base_pkg': {
                'size': 1234,
                'sha256': actual_sha,
                'local_dev_override': True,
                'profile_expected_sha256': expected_sha,
                'warning': warning,
            }
        }
        report = pipeline.make_build_report(
            identity='20261230T000000Z-deadbeef',
            evidence=evidence,
            selection={'asset_count': 2},
            tool_versions={'distro': 'Ubuntu-24.04'},
            source_hashes={'builder.py': 'b' * 64},
            compiled={'output_sha256': 'c' * 64},
            verification={'path': 'ignored', 'sha256': 'd' * 64},
            lock_sha256='e' * 64,
        )
        self.assertEqual(report['warnings'], [warning])
        self.assertEqual(report['base_pkg_override'], {
            'warning': warning,
            'actual_sha256': actual_sha,
            'profile_expected_sha256': expected_sha,
        })
        self.assertEqual(report['inputs']['base_pkg']['sha256'], actual_sha)

    def test_make_build_report_omits_override_fields_for_reference_base(self):
        evidence = {
            'base_pkg': {'size': 1234, 'sha256': profile()['base_pkg_sha256']},
            'update_pkg': {'size': 5678, 'sha256': profile()['update_pkg_sha256']},
        }
        report = pipeline.make_build_report(
            identity='20261230T000000Z-deadbeef',
            evidence=evidence,
            selection={'asset_count': 2},
            tool_versions={'distro': 'Ubuntu-24.04'},
            source_hashes={'builder.py': 'b' * 64},
            compiled={'output_sha256': 'c' * 64},
            verification={'path': 'ignored', 'sha256': 'd' * 64},
            lock_sha256='e' * 64,
        )
        self.assertNotIn('warnings', report)
        self.assertNotIn('base_pkg_override', report)
        self.assertNotIn('update_pkg_override', report)

    def test_make_build_report_records_both_base_and_update_overrides(self):
        base_sha = 'a' * 64
        update_sha = 'f' * 64
        expected_base = profile()['base_pkg_sha256']
        expected_update = profile()['update_pkg_sha256']
        base_warn = f'WARNING (local-dev): base_pkg ({base_sha})'
        update_warn = f'WARNING (local-dev): update_pkg ({update_sha})'
        evidence = {
            'base_pkg': {
                'size': 1234,
                'sha256': base_sha,
                'local_dev_override': True,
                'profile_expected_sha256': expected_base,
                'warning': base_warn,
            },
            'update_pkg': {
                'size': 5678,
                'sha256': update_sha,
                'local_dev_override': True,
                'profile_expected_sha256': expected_update,
                'warning': update_warn,
            },
        }
        report = pipeline.make_build_report(
            identity='20261230T000000Z-deadbeef',
            evidence=evidence,
            selection={'asset_count': 2},
            tool_versions={'distro': 'Ubuntu-24.04'},
            source_hashes={'builder.py': 'b' * 64},
            compiled={'output_sha256': 'c' * 64},
            verification={'path': 'ignored', 'sha256': 'd' * 64},
            lock_sha256='e' * 64,
        )
        self.assertEqual(report['warnings'], [base_warn, update_warn])
        self.assertEqual(report['base_pkg_override'], {
            'warning': base_warn,
            'actual_sha256': base_sha,
            'profile_expected_sha256': expected_base,
        })
        self.assertEqual(report['update_pkg_override'], {
            'warning': update_warn,
            'actual_sha256': update_sha,
            'profile_expected_sha256': expected_update,
        })

    def test_make_build_report_records_all_local_dev_overrides(self):
        base_sha = 'a' * 64
        update_sha = 'f' * 64
        prx_sha = '7' * 64
        eboot_sha = '8' * 64
        out_sha = '9' * 64
        evidence = {
            'base_pkg': {
                'size': 1234, 'sha256': base_sha, 'local_dev_override': True,
                'profile_expected_sha256': profile()['base_pkg_sha256'],
                'warning': 'warn-base',
            },
            'update_pkg': {
                'size': 5678, 'sha256': update_sha, 'local_dev_override': True,
                'profile_expected_sha256': profile()['update_pkg_sha256'],
                'warning': 'warn-update',
                'sfo_mismatch_override': True,
                'sfo_warning': 'warn-sfo',
                'sfo': {'CATEGORY': 'gd', 'APP_VER': '01.00'},
            },
            'deluxe': {
                'local_dev_override': True,
                'bundled_plugin_sha256': [prx_sha],
                'profile_expected_plugin_prx_sha256': profile()['plugin_prx_sha256'],
                'warning': 'warn-prx',
            },
            'eboot_override': {
                'warning': 'warn-eboot',
                'actual_sha256': eboot_sha,
                'profile_expected_sha256': profile()['eboot_sha256'],
            },
            'output_eboot_override': {
                'warning': 'warn-out-eboot',
                'actual_sha256': out_sha,
                'profile_expected_sha256': profile()['reference_eboot_sha256'],
            },
            'redundant_file_risk': {'detected': True, 'warning': 'warn-redundant'},
        }
        report = pipeline.make_build_report(
            identity='20261230T000000Z-deadbeef',
            evidence=evidence,
            selection={'asset_count': 2},
            tool_versions={'distro': 'Ubuntu-24.04'},
            source_hashes={'builder.py': 'b' * 64},
            compiled={'output_sha256': out_sha},
            verification={'path': 'ignored', 'sha256': 'd' * 64},
            lock_sha256='e' * 64,
        )
        self.assertEqual(report['warnings'], [
            'warn-base', 'warn-update', 'warn-prx', 'warn-sfo', 'warn-redundant', 'warn-eboot', 'warn-out-eboot'
        ])
        self.assertEqual(report['plugin_prx_override']['actual_sha256'], prx_sha)
        self.assertEqual(report['plugin_prx_override']['profile_expected_sha256'], profile()['plugin_prx_sha256'])
        self.assertEqual(report['eboot_override']['actual_sha256'], eboot_sha)
        self.assertEqual(report['output_eboot_override']['actual_sha256'], out_sha)
        self.assertEqual(report['sfo_mismatch_override']['warning'], 'warn-sfo')

    def test_builder_cli_forwards_all_local_dev_overrides_for_check_and_build(self):
        base_digest = '5' * 64
        update_digest = '6' * 64
        prx_digest = '7' * 64
        eboot_digest = '8' * 64
        fake_values = {'base_pkg': Path('base.pkg'), 'update_pkg': Path('update.pkg')}
        fake_evidence = {'base_pkg': {'sha256': base_digest}, 'update_pkg': {'sha256': update_digest}}
        with patch('rb4builder.inputs.resolve_inputs', return_value=fake_values) as mock_resolve, \
             patch('rb4builder.inputs.preflight', return_value=fake_evidence) as mock_preflight, \
             patch('sys.stdout', io.StringIO()):
            builder.main([
                'check', '--allow-base-sha256', base_digest, '--allow-update-sha256', update_digest,
                '--allow-plugin-prx-sha256', prx_digest, '--allow-sfo-mismatch', '--standalone-app',
            ])
        mock_resolve.assert_called_once_with(None, None, None, None, standalone_app=True)
        mock_preflight.assert_called_once_with(
            fake_values,
            allow_base_sha256=base_digest,
            allow_update_sha256=update_digest,
            allow_plugin_prx_sha256=prx_digest,
            allow_sfo_mismatch=True,
            standalone_app=True,
        )

        with patch('rb4builder.inputs.resolve_inputs', return_value=fake_values) as mock_resolve, \
             patch('rb4builder.inputs.preflight', return_value=fake_evidence) as mock_preflight, \
             patch('rb4builder.setup.install') as mock_install, \
             patch('rb4builder.pipeline.build') as mock_build:
            builder.main([
                'build', '--allow-base-sha256', base_digest, '--allow-update-sha256', update_digest,
                '--allow-plugin-prx-sha256', prx_digest, '--allow-eboot-sha256', eboot_digest,
                '--allow-unverified-output-eboot', '--allow-sfo-mismatch', '--keep-redundant-files',
                '--standalone-app', '--reuse-work', '.work/prev',
                '--distro', 'Ubuntu-24.04', '--compile-only',
            ])
        mock_resolve.assert_called_once_with(None, None, None, None, standalone_app=True)
        mock_preflight.assert_called_once_with(
            fake_values,
            allow_base_sha256=base_digest,
            allow_update_sha256=update_digest,
            allow_plugin_prx_sha256=prx_digest,
            allow_sfo_mismatch=True,
            standalone_app=True,
        )
        mock_install.assert_called_once_with('Ubuntu-24.04', False)
        mock_build.assert_called_once_with(
            fake_values, fake_evidence, 'Ubuntu-24.04', True,
            allow_plugin_prx_sha256=prx_digest,
            allow_eboot_sha256=eboot_digest,
            allow_unverified_output_eboot=True,
            keep_redundant_files=True,
            standalone_app=True,
            reuse_work='.work/prev',
        )

    def test_build_ps1_exposes_and_forwards_all_local_dev_overrides(self):
        script = (Path(__file__).resolve().parents[1] / 'build.ps1').read_text(encoding='utf-8')
        for token in (
            '[string]$AllowBaseSha256',
            '[string]$AllowUpdateSha256',
            '[string]$AllowPluginPrxSha256',
            '[string]$AllowEbootSha256',
            '[switch]$AllowUnverifiedOutputEboot',
            '[switch]$AllowSfoMismatch',
            '[switch]$KeepRedundantFiles',
            '[switch]$StandaloneApp',
            '[string]$ReuseWork',
            "@('--allow-base-sha256', $AllowBaseSha256)",
            "@('--allow-update-sha256', $AllowUpdateSha256)",
            "@('--allow-plugin-prx-sha256', $AllowPluginPrxSha256)",
            "@('--allow-eboot-sha256', $AllowEbootSha256)",
            "@('--reuse-work', $ReuseWork)",
            '--allow-unverified-output-eboot',
            '--allow-sfo-mismatch',
            '--keep-redundant-files',
            '--standalone-app',
        ):
            self.assertIn(token, script)

    def test_firmware_independent_got_and_state_window_invariants(self):
        repo = Path(__file__).resolve().parents[1]
        build_src = (repo / 'core/static/build.py').read_text(encoding='utf-8')
        compile_src = (repo / 'core/static/compile.py').read_text(encoding='utf-8')
        common_src = (repo / 'core/static/include/GoldHEN/Common.h').read_text(encoding='utf-8')
        bootstrap_src = (repo / 'core/static/bootstrap.c').read_text(encoding='utf-8')
        runtime_src = (repo / 'core/static/runtime.h').read_text(encoding='utf-8')
        fs_src = (repo / 'core/static/fs.c').read_text(encoding='utf-8')
        audit_src = (repo / 'core/static/audit_binary.py').read_text(encoding='utf-8')

        self.assertIn('STATE_START=BASE+0x1b62600', build_src)
        self.assertIn('STATE_END=BASE+0x1b63000', build_src)
        self.assertIn('0x1f62600<=symbols[\'__state_start\']<=symbols[\'__state_end\']<=0x1f63000', audit_src)
        self.assertIn('-fPIE', compile_src)
        self.assertIn('-mcmodel=small', compile_src)
        self.assertIn('-fvisibility=hidden', compile_src)
        self.assertIn('-fno-jump-tables', compile_src)
        self.assertIn('--emit-relocs', compile_src)
        self.assertIn('dx_image_base', build_src)
        self.assertIn('jmp *{got_sym}(%rip)', build_src)
        self.assertIn('check_pie_relocations', build_src)
        self.assertNotIn('aslr_fallback', build_src)
        self.assertNotIn('Detour_', common_src)
        self.assertNotIn('kernel_offsets.h', runtime_src)
        self.assertNotIn('resolve_kernel', bootstrap_src)
        self.assertNotIn('sceKernelMprotect', bootstrap_src)
        self.assertIn('dx_image_base()', bootstrap_src)
        self.assertIn('GameKernelOpen', runtime_src)
        self.assertIn('GameFopen', runtime_src)
        self.assertIn('dx_vars_init', bootstrap_src)
        self.assertIn('dx_prefixes[4][24]', fs_src)
        self.assertIn('STREAM_FD_BASE', fs_src)
        self.assertIn('if (!is_stream_fd(fd)) return -1;', fs_src)


class WslAndFriendlyErrorTests(unittest.TestCase):
    def test_wsl_distro_auto_detection_utf16le_priority_and_missing_hint(self):
        import subprocess
        from rb4builder import setup as setup_mod

        # UTF-16LE with BOM + null bytes + CRLF + non-Ubuntu distros -> prefers Ubuntu-24.04
        raw_utf16 = ('docker-desktop\r\nUbuntu\r\nUbuntu-22.04\r\nUbuntu-24.04\r\n').encode('utf-16-le')
        self.assertEqual(
            setup_mod.parse_wsl_distro_list(b'\xff\xfe' + raw_utf16),
            ['docker-desktop', 'Ubuntu', 'Ubuntu-22.04', 'Ubuntu-24.04'],
        )
        self.assertEqual(
            setup_mod.parse_wsl_distro_list(raw_utf16),
            ['docker-desktop', 'Ubuntu', 'Ubuntu-22.04', 'Ubuntu-24.04'],
        )
        self.assertEqual(
            setup_mod.select_ubuntu_distro(['docker-desktop', 'Ubuntu', 'Ubuntu-22.04', 'Ubuntu-24.04']),
            'Ubuntu-24.04',
        )
        self.assertEqual(
            setup_mod.select_ubuntu_distro(['Debian', 'Ubuntu', 'Ubuntu-22.04']),
            'Ubuntu-22.04',
        )
        self.assertEqual(
            setup_mod.select_ubuntu_distro(['Debian', 'Ubuntu']),
            'Ubuntu',
        )
        self.assertEqual(
            setup_mod.select_ubuntu_distro(['Debian', 'Ubuntu-20.04']),
            'Ubuntu-20.04',
        )

        # No distros installed -> clear hint with wsl --install -d Ubuntu-24.04
        with self.assertRaisesRegex(RuntimeError, r'wsl --install -d Ubuntu-24\.04'):
            setup_mod.select_ubuntu_distro([])

        # Non-Ubuntu only -> clear hint
        with self.assertRaisesRegex(RuntimeError, r'wsl --install -d Ubuntu-24\.04'):
            setup_mod.select_ubuntu_distro(['Debian', 'Alpine'])

        # detect_wsl_distro parses subprocess UTF-16LE output cleanly
        fake_proc = subprocess.CompletedProcess(['wsl', '-l', '-q'], 0, stdout=raw_utf16, stderr=b'')
        with patch('rb4builder.setup.subprocess.run', return_value=fake_proc):
            self.assertEqual(setup_mod.detect_wsl_distro(), 'Ubuntu-24.04')
            self.assertEqual(setup_mod.resolve_wsl_distro(None), 'Ubuntu-24.04')
            self.assertEqual(setup_mod.resolve_wsl_distro('  '), 'Ubuntu-24.04')
            self.assertEqual(setup_mod.resolve_wsl_distro('Ubuntu-Custom'), 'Ubuntu-Custom')

        # Empty / failing wsl -l -q raises clear install hint
        empty_proc = subprocess.CompletedProcess(['wsl', '-l', '-q'], 1, stdout=b'', stderr=b'')
        with patch('rb4builder.setup.subprocess.run', return_value=empty_proc):
            with self.assertRaisesRegex(RuntimeError, r'wsl --install -d Ubuntu-24\.04'):
                setup_mod.detect_wsl_distro()

        # Missing wsl.exe raises clear install hint
        with patch('rb4builder.setup.subprocess.run', side_effect=FileNotFoundError('wsl')):
            with self.assertRaisesRegex(RuntimeError, r'wsl --install -d Ubuntu-24\.04'):
                setup_mod.detect_wsl_distro()

    def test_friendly_encrypted_pkg_error_formatting(self):
        for raw in (
            'System.Exception: fake key valid: False, zero passcode valid: False',
            'Error: zero passcode valid: False while opening PFS',
            'LibOrbisPkg.PFS.InvalidPfsException: Invalid PFS superblock at 0x10000',
        ):
            with self.subTest(raw=raw):
                friendly = pipeline.format_pkgtool_error(raw, pkg_label='retail-DP.pkg')
                self.assertIsNotNone(friendly)
                self.assertIn('Encrypted retail PSN PKG', friendly)
                self.assertIn('-DP', friendly)
                self.assertIn('decrypted FPKG', friendly)
                self.assertIn('retail-DP.pkg', friendly)

        self.assertIsNone(pipeline.format_pkgtool_error('Ordinary unrelated IO error'))

    def test_builder_cli_defaults_distro_to_none_for_autodetect(self):
        with patch('rb4builder.setup.install') as mock_install:
            builder.main(['setup'])
        mock_install.assert_called_once_with(None, False)


if __name__ == '__main__':
    unittest.main()
