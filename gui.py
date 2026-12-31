"""PySide6 desktop GUI entry point for RB4DX & Universal PKG Builder."""
import argparse
import sys
from PySide6.QtWidgets import QApplication
from rb4builder.gui.main_window import MainWindow


def main(argv=None):
    parser = argparse.ArgumentParser(description='Launch the RB4DX & Universal PKG Builder desktop GUI.')
    parser.add_argument(
        '--smoke-test',
        action='store_true',
        help='Instantiate the full GUI window, verify all 3 tabs and widgets, and exit immediately.',
    )
    args = parser.parse_args(argv)

    app = QApplication(sys.argv[:1])
    app.setApplicationName('RB4DX PKG Builder')
    window = MainWindow()
    if args.smoke_test:
        assert window.tabs.count() == 4, f'Expected 4 tabs, got {window.tabs.count()}'
        window.show()
        app.processEvents()
        window.close()
        print('GUI smoke test OK: MainWindow and all 4 tabs initialized cleanly.')
        return 0
    window.show()
    return app.exec()


if __name__ == '__main__':
    sys.exit(main())
