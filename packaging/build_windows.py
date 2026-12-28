"""Construye BoxEmu para Windows en dist/BoxEmu/, y dist/BoxEmu-VERSIÓN-windows-x64.zip. Hay que correrlo en Windows:

    pip install -r packaging/requirements-windows.txt
    python packaging/build_windows.py
"""
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD, DIST = ROOT / "build", ROOT / "dist"
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "boxemu/__init__.py").read_text(encoding="utf-8"))[1]


def icon(target: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication, QIcon
    app = QGuiApplication([])
    if not QIcon(str(ROOT / "boxemu/boxemu.svg")).pixmap(256, 256).save(str(target), "ICO"):
        sys.exit("No se pudo crear el icono.")
    del app


def main():
    for folder in (BUILD, DIST):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
    icon(BUILD / "boxemu.ico")
    data = [(ROOT / "boxemu/boxemu.svg", "boxemu")]
    data += [(p, p.parent.relative_to(ROOT)) for p in (ROOT / "boxemu/locale").rglob("*.mo")]
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed", "--name", "BoxEmu",
                    "--icon", BUILD / "boxemu.ico", "--paths", ROOT, "--collect-submodules", "boxemu", "--python-option", "X utf8",
                    "--specpath", BUILD, "--workpath", BUILD, "--distpath", DIST,
                    *(a for source, where in data for a in ("--add-data", f"{source}{os.pathsep}{where}")),
                    ROOT / "packaging/run.py"], check=True, cwd=ROOT)
    shutil.copy2(ROOT / "LICENSE", DIST / "BoxEmu/LICENSE.txt")
    name = shutil.make_archive(str(DIST / f"BoxEmu-{VERSION}-windows-x64"), "zip", DIST, "BoxEmu")
    print(f"{Path(name).stat().st_size / 1e6:.1f} MB  {name}")


if __name__ == "__main__":
    main()
