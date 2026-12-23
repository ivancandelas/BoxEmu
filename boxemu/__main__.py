import argparse
import signal
import sys

from . import __doc__ as description
from . import system_check


def main():
    parser = argparse.ArgumentParser(prog="boxemu", description=description)
    parser.add_argument("-c", "--connect", action="append", metavar="URI",
                        help="usar solo esta conexión de libvirt (repetible)")
    parser.add_argument("--check", action="store_true",
                        help="mostrar la verificación del equipo en la terminal y salir")
    args = parser.parse_args()
    if args.check:
        system = system_check.detect_system()
        checks = system_check.run_checks(system)
        print(system_check.as_text(system, checks))
        sys.exit(bool(system_check.missing_required(checks)))
    try:
        from PySide6.QtCore import QLibraryInfo, QSettings, QTranslator
        from PySide6.QtWidgets import QApplication
    except ImportError:
        sys.exit("Falta PySide6, la biblioteca de la interfaz. Instálala con:\n"
                 "  pip install --user PySide6\n\n"
                 "Para revisar el resto del equipo: python3 -m boxemu --check")
    from .ui.check_dialog import CheckDialog
    from .ui import theme
    from .ui.icons import icon

    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication(sys.argv[:1])
    translator = QTranslator(app)  # botones estándar (Cancelar, Siguiente…)
    if translator.load("qtbase_es", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    app.setApplicationName("BoxEmu")
    app.setDesktopFileName("boxemu")
    app.setWindowIcon(icon("general"))

    settings = QSettings("boxemu", "boxemu")
    theme.setup(settings.value("theme", theme.SYSTEM))
    if not system_check.Probe().has_module("libvirt"):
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
