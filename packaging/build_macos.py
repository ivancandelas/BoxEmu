"""Construye BoxEmu.app y su .dmg en dist/. Hay que correrlo en un Mac; sale para el procesador de ese Mac:

    pip install -r packaging/requirements-macos.txt
    python3 packaging/build_macos.py
"""
import os
import platform
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD, DIST = ROOT / "build", ROOT / "dist"
APP = DIST / "BoxEmu.app"
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "boxemu/__init__.py").read_text(encoding="utf-8"))[1]


def icon(target: Path):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication, QIcon
    app, folder = QGuiApplication([]), BUILD / "boxemu.iconset"
    folder.mkdir()
    drawing = QIcon(str(ROOT / "boxemu/boxemu.svg"))
    for size in (16, 32, 128, 256, 512):
        for scale, end in ((1, ""), (2, "@2x")):
            if not drawing.pixmap(size * scale, size * scale).save(str(folder / f"icon_{size}x{size}{end}.png")):
                sys.exit("No se pudo crear el icono.")
    del app
    subprocess.run(["iconutil", "-c", "icns", "-o", target, folder], check=True)


def main():
    for folder in (BUILD, DIST):
        shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir()
    icon(BUILD / "boxemu.icns")
    data = [(ROOT / "boxemu/boxemu.svg", "boxemu")]
    data += [(p, p.parent.relative_to(ROOT)) for p in (ROOT / "boxemu/locale").rglob("*.mo")]
    subprocess.run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed", "--name", "BoxEmu",
                    "--icon", BUILD / "boxemu.icns", "--osx-bundle-identifier", "io.github.boxemu.BoxEmu", "--paths", ROOT,
                    "--collect-submodules", "boxemu", "--python-option", "X utf8",
                    "--specpath", BUILD, "--workpath", BUILD, "--distpath", DIST,
                    *(a for source, where in data for a in ("--add-data", f"{source}{os.pathsep}{where}")),
                    ROOT / "packaging/run.py"], check=True, cwd=ROOT)
    info = APP / "Contents/Info.plist"
    values = plistlib.loads(info.read_bytes())
    values.update(CFBundleShortVersionString=VERSION, CFBundleVersion=VERSION, LSMinimumSystemVersion="13.0", NSHighResolutionCapable=True,
                  NSLocalNetworkUsageDescription="BoxEmu connects to the Proxmox VE and Docker servers you add.",
                  LSApplicationCategoryType="public.app-category.utilities", CFBundleDevelopmentRegion="en",
                  CFBundleLocalizations=["en", *(p.name.replace("_", "-") for p in (ROOT / "boxemu/locale").iterdir() if p.is_dir())])
    info.write_bytes(plistlib.dumps(values))
    # Sin cuenta de Apple: esta firma no dice de quién es, pero Apple Silicon no abre nada sin una.
    subprocess.run(["codesign", "--force", "--deep", "--sign", "-", APP], check=True)
    subprocess.run(["codesign", "--verify", "--deep", "--strict", APP], check=True)
    disk = BUILD / "dmg"
    disk.mkdir()
    subprocess.run(["ditto", APP, disk / "BoxEmu.app"], check=True)
    (disk / "Applications").symlink_to("/Applications")
    shutil.copy2(ROOT / "LICENSE", disk / "LICENSE.txt")
    target = DIST / f"BoxEmu-{VERSION}-macos-{platform.machine()}.dmg"
    subprocess.run(["hdiutil", "create", "-volname", "BoxEmu", "-srcfolder", disk, "-format", "UDZO", "-ov", target], check=True)
    print(f"{target.stat().st_size / 1e6:.1f} MB  {target}")


if __name__ == "__main__":
    main()
