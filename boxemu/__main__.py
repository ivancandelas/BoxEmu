import argparse
import signal
import sys

from PySide6.QtCore import QLibraryInfo, QTranslator
from PySide6.QtWidgets import QApplication

from .ui.icons import icon
from .ui.main_window import MainWindow


def main():
    parser = argparse.ArgumentParser(prog="boxemu", description=__import__("boxemu").__doc__)
    parser.add_argument("-c", "--connect", action="append", metavar="URI",
                        help="usar solo esta conexión de libvirt (repetible)")
    args = parser.parse_args()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication(sys.argv[:1])
    translator = QTranslator(app)  # botones estándar (Cancelar, Siguiente…)
    if translator.load("qtbase_es", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    app.setApplicationName("BoxEmu")
    app.setDesktopFileName("boxemu")
    app.setWindowIcon(icon("general"))
    window = MainWindow(args.connect)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
