import argparse
import signal
import sys

from . import __doc__ as description
from . import launcher, system_check
from .i18n import LANGUAGE, tr


def main():
    parser = argparse.ArgumentParser(prog="boxemu", description=description)
    parser.add_argument("-c", "--connect", action="append", metavar="URI",
                        help=tr("use only this libvirt connection (repeatable)"))
    parser.add_argument("--check", action="store_true",
                        help=tr("print the computer check in the terminal and exit"))
    if launcher.available():
        parser.add_argument("--launcher", choices=("install", "remove"),
                            help=tr("add BoxEmu to your applications menu, or remove it, and exit"))
    args = parser.parse_args()
    if getattr(args, "launcher", None) == "install":
        print(tr("BoxEmu is in the applications menu:"), launcher.install())
        return
    if getattr(args, "launcher", None) == "remove":
        launcher.remove()
        print(tr("BoxEmu is no longer in the applications menu."))
        return
    if args.check:
        system = system_check.detect_system()
        checks = system_check.run_checks(system)
        print(system_check.as_text(system, checks))
        sys.exit(bool(system_check.missing_required(checks)))
    try:
        from PySide6.QtCore import QLibraryInfo, QSettings, QTranslator
        from PySide6.QtWidgets import QApplication
    except ImportError:
        sys.exit(tr("PySide6, the interface library, is missing. Install it with:\n  pip install --user PySide6\n\nTo "
                    "check the rest of the computer: python3 -m boxemu --check"))
    from .ui.check_dialog import CheckDialog
    from .ui import theme
    from .ui.icons import app_icon

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication([launcher.APP_ID])
    translator = QTranslator(app)  # botones estándar (Cancelar, Siguiente…)
    if translator.load("qtbase_" + LANGUAGE, QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    app.setApplicationName("BoxEmu")
    app.setDesktopFileName(launcher.APP_ID)
    app.setWindowIcon(app_icon())

    settings = QSettings("boxemu", "boxemu")
    theme.setup(settings.value("theme", theme.SYSTEM))
    if sys.platform not in ("win32", "darwin") and not system_check.Probe().has_module("libvirt"):
        # Sin libvirt no hay ventana principal: solo se puede explicar cómo resolverlo.
        CheckDialog().exec()
        if not system_check.Probe().has_module("libvirt"):
            sys.exit(1)
    from .ui.main_window import MainWindow
    window = MainWindow(args.connect)
    window.show()
    if not args.connect and not settings.value("checked", False, bool):
        settings.setValue("checked", True)
        window.show_check()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
