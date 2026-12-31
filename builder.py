"""Command-line entry point; build locally, never deploy to a console."""
import argparse
import json
import sys
import tarfile
import zipfile
from rb4builder.common import ROOT


def main(argv=None):
    parser = argparse.ArgumentParser(description='Build a static Rock Band 4 Deluxe PKG locally using your own files.')
    parser.add_argument('command', choices=('setup', 'check', 'build'))
    parser.add_argument('--base', help='US base 01.00 PKG (required for default pkg_ps4_patch mode)')
    parser.add_argument('--update', help='Original US 02.21 update PKG (or merged full-app PKG in --standalone-app mode)')
    parser.add_argument('--deluxe', help='ZIP or folder containing RB4DX assets')
    parser.add_argument('--packager', help='Validated orbis-pub-cmd.exe or its folder')
    parser.add_argument('--allow-base-sha256', metavar='SHA256',
                        help='64-char hex SHA256 to allow a non-reference base.pkg (local-dev only)')
    parser.add_argument('--allow-update-sha256', metavar='SHA256',
                        help='64-char hex SHA256 to allow a non-reference update.pkg (local-dev only)')
    parser.add_argument('--allow-plugin-prx-sha256', metavar='SHA256',
                        help='64-char hex SHA256 to allow a non-reference RB4DX-Plugin.prx in the Deluxe bundle (local-dev only)')
    parser.add_argument('--allow-eboot-sha256', metavar='SHA256',
                        help='64-char hex SHA256 to allow a non-reference stock eboot.bin (local-dev only)')
    parser.add_argument('--allow-unverified-output-eboot', action='store_true',
                        help='Allow compiled eboot.bin to differ from reference_eboot_sha256 (local-dev only)')
    parser.add_argument('--allow-sfo-mismatch', action='store_true',
                        help='Allow PARAM_SFO (CATEGORY/APP_VER/VERSION) mismatches in preflight (local-dev only)')
    parser.add_argument('--keep-redundant-files', action='store_true',
                        help='Omit --delete_redundant_file in img_create when building a patch against a merged base.pkg')
    parser.add_argument('--standalone-app', action='store_true',
                        help='Build a standalone full-app pkg_ps4_app PKG from a merged gd/02.21 input instead of pkg_ps4_patch')
    parser.add_argument('--reuse-work', metavar='DIR',
                        help='Reuse verified compiled eboot.bin and staged Deluxe assets from a prior .work folder')
    parser.add_argument('--distro', default=None,
                        help='WSL Ubuntu distribution name (auto-detected via wsl -l -q if omitted)')
    parser.add_argument('--skip-system-packages', action='store_true', help='Skip apt; requires tools to be preinstalled')
    parser.add_argument('--compile-only', action='store_true', help='Compile and statically audit eboot.bin without building a PKG')
    args = parser.parse_args(argv)
    if sys.version_info < (3, 11):
        parser.error('Python 3.11 or later is required.')
    if args.command == 'setup':
        from rb4builder.setup import install
        install(args.distro, args.skip_system_packages)
        return
    from rb4builder.inputs import preflight, resolve_inputs
    values = resolve_inputs(args.base, args.update, args.deluxe, args.packager,
                            standalone_app=args.standalone_app)
    evidence = preflight(
        values,
        allow_base_sha256=args.allow_base_sha256,
        allow_update_sha256=args.allow_update_sha256,
        allow_plugin_prx_sha256=args.allow_plugin_prx_sha256,
        allow_sfo_mismatch=args.allow_sfo_mismatch,
        standalone_app=args.standalone_app,
    )
    if args.command == 'check':
        print(json.dumps(evidence, indent=2, ensure_ascii=False))
        print('Inputs are compatible with the selected profile. Nothing was compiled or installed.')
        return
    from rb4builder.setup import install
    install(args.distro, args.skip_system_packages)
    from rb4builder.pipeline import build
    build(
        values, evidence, args.distro, args.compile_only,
        allow_plugin_prx_sha256=args.allow_plugin_prx_sha256,
        allow_eboot_sha256=args.allow_eboot_sha256,
        allow_unverified_output_eboot=args.allow_unverified_output_eboot,
        keep_redundant_files=args.keep_redundant_files,
        standalone_app=args.standalone_app,
        reuse_work=args.reuse_work,
    )


if __name__ == '__main__':
    try:
        main()
    except (ValueError, RuntimeError, OSError, zipfile.BadZipFile, tarfile.TarError) as error:
        print('\nProcess could not be completed:\n' + str(error), file=sys.stderr)
        sys.exit(1)
