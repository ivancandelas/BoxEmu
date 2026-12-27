"""Construye los paquetes de Linux en dist/: python3 packaging/build.py [deb] [appimage]

Necesita pip, dpkg-deb, mksquashfs (squashfs-tools), readelf (binutils) e internet.
"""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = ROOT / "packaging"
BUILD, DIST = ROOT / "build", ROOT / "dist"
VERSION = re.search(r'__version__ = "([^"]+)"', (ROOT / "boxemu/__init__.py").read_text())[1]
RUNTIME = ("https://github.com/AppImage/type2-runtime/releases/download/20251108/runtime-x86_64",
           "2fca8b443c92510f1483a883f60061ad09b46b978b2631c807cd873a47ec260d")

MODULES = ("QtCore", "QtDBus", "QtGui", "QtNetwork", "QtOpenGL", "QtOpenGLWidgets", "QtSvg",
           "QtWidgets")
PLUGINS = ("platforms/libqwayland.so", "platforms/libqxcb.so", "platforms/libqoffscreen.so", "platformthemes",
           "platforminputcontexts/libcompose*", "platforminputcontexts/libibus*", "imageformats/libqgif.so",
           "imageformats/libqico.so", "imageformats/libqjpeg.so", "imageformats/libqsvg.so", "iconengines",
           "wayland-shell-integration/libxdg-shell.so", "wayland-decoration-client",
           "wayland-graphics-integration-client/libqt-plugin-wayland-egl.so", "xcbglintegrations")

# En orden: cada una puede necesitar las anteriores. libxkbcommon-x11 no: comparte estructuras internas con
# libxkbcommon y mezclar versiones cierra el programa. GNOME y KDE ya la traen.
SPARE = ("libxcb-util.so.1", "libxcb-render-util.so.0", "libxcb-image.so.0", "libxcb-cursor.so.0", "libxcb-icccm.so.4",
         "libxcb-keysyms.so.1", "libxcb-shape.so.0", "libxcb-xkb.so.1")
OLDEST_GLIBC = (2, 34)  # la que pide PySide6

DEPENDS = ("python3 (>= 3.10)", "python3-libvirt", "libc6 (>= 2.34)", "libdbus-1-3", "libegl1", "libfontconfig1",
           "libfreetype6", "libgl1", "libglib2.0-0t64 | libglib2.0-0", "libwayland-client0", "libwayland-cursor0",
           "libwayland-egl1", "libx11-xcb1", "libxcb-cursor0", "libxcb-icccm4", "libxcb-image0", "libxcb-keysyms1",
           "libxcb-randr0", "libxcb-render-util0", "libxcb-shape0", "libxcb-shm0", "libxcb-sync1", "libxcb-xfixes0",
           "libxcb-xkb1", "libxkbcommon0", "libxkbcommon-x11-0")
RECOMMENDS = ("libvirt-daemon-system", "qemu-system-x86", "qemu-utils", "swtpm", "ovmf", "python3-gi",
              "gir1.2-spiceclientgtk-3.0", "gir1.2-libosinfo-1.0", "gir1.2-secret-1", "virt-viewer", "xorriso")


def run(*args, **options):
    return subprocess.run([str(a) for a in args], check=True, **options)


def needed(path) -> list[str]:
    out = run("readelf", "-d", path, capture_output=True, text=True, env={**os.environ, "LC_ALL": "C"}).stdout
    return re.findall(r"\(NEEDED\).*\[(.+?)\]", out)


def vendor(target: Path):
    """Solo las partes de PySide6 que usa BoxEmu, con las bibliotecas que cada una necesita."""
    full = BUILD / "full"
    run(sys.executable, "-m", "pip", "install", "--quiet", "--no-compile", "--only-binary=:all:", "--no-deps",
        "--require-hashes", "--target", full, "-r", HERE / "requirements.txt")
    source, qt = full / "PySide6", full / "PySide6/Qt"
    chosen = [*source.glob("*.py"), *source.glob("libpyside6.abi3.so*"), *qt.glob("translations/qtbase_*.qm")]
    chosen += [source / f"{name}.abi3.so" for name in MODULES]
    for pattern in PLUGINS:
        found = list((qt / "plugins").glob(pattern))
        if not found:
            sys.exit(f"PySide6 ya no trae {pattern}: revisa PLUGINS.")
        chosen += [f for p in found for f in (p.rglob("*.so") if p.is_dir() else [p])]
    known, pending = set(chosen), [p for p in chosen if ".so" in p.name]
    while pending:
        for name in needed(pending.pop()):
            library = qt / "lib" / name
            if library.exists() and library not in known:
                known.add(library)
                pending.append(library)
    for path in known:
        place = target / path.relative_to(full)
        place.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, place)
    shutil.copytree(full / "shiboken6", target / "shiboken6", ignore=shutil.ignore_patterns("*.pyi", "include"))
    for info in full.glob("*.dist-info"):  # incluye sus licencias
        shutil.copytree(info, target / info.name)


def program(target: Path):
    """run.py, boxemu/ y vendor/."""
    target.mkdir(parents=True)
    shutil.copytree(ROOT / "boxemu", target / "boxemu", ignore=shutil.ignore_patterns("__pycache__", "*.po"))
    shutil.copy2(HERE / "run.py", target)
    shutil.copytree(BUILD / "vendor", target / "vendor")


def desktop(command: str) -> str:
    sys.path.insert(0, str(ROOT))
    from boxemu import launcher
    return launcher.content(command)


def script(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


def deb():
    root = BUILD / "deb"
    program(root / "usr/lib/boxemu")
    script(root / "usr/bin/boxemu", '#!/bin/sh\nexec /usr/bin/python3 /usr/lib/boxemu/run.py "$@"\n')
    for name, text in (("usr/share/applications/boxemu.desktop", desktop("boxemu")),
                       ("usr/share/icons/hicolor/scalable/apps/boxemu.svg", (ROOT / "boxemu/boxemu.svg").read_text()),
                       ("usr/share/doc/boxemu/copyright", COPYRIGHT)):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    size = sum(p.stat().st_size for p in root.rglob("*") if p.is_file()) // 1024
    control = root / "DEBIAN"
    control.mkdir()
    (control / "control").write_text(f"""Package: boxemu
Version: {VERSION}
Architecture: amd64
Section: admin
Priority: optional
Maintainer: Ivan Candelas <9217783+ivancandelas@users.noreply.github.com>
Installed-Size: {size}
Depends: {", ".join(DEPENDS)}
Recommends: {", ".join(RECOMMENDS)}
Homepage: https://github.com/ivancandelas/BoxEmu
Description: Manage virtual machines and containers in a single window
 Desktop app in the style of VirtualBox / VMware Player to control QEMU/KVM
 machines (libvirt), Docker and Podman containers and VirtualBox machines.
""")
    script(control / "postinst", '#!/bin/sh\nset -e\nif [ "$1" = configure ]; then\n'
                                 "    /usr/bin/python3 -m compileall -q /usr/lib/boxemu || true\nfi\n")
    script(control / "prerm", "#!/bin/sh\nset -e\n"
                              "find /usr/lib/boxemu -name __pycache__ -type d -prune -exec rm -rf {} +\n")
    fix_modes(root)
    run("dpkg-deb", "--root-owner-group", "-Zxz", "--build", root, DIST / f"boxemu_{VERSION}_amd64.deb")


def spare(target: Path, licenses: Path):
    """Bibliotecas de X11 de quien construye, para los sistemas que no las tengan. Las carga run.py."""
    target.mkdir()
    licenses.mkdir()
    for n, name in enumerate(SPARE):
        found = Path("/usr/lib/x86_64-linux-gnu") / name
        if not found.exists():
            sys.exit(f"Falta {name}: instala las bibliotecas de X11 que indica release.yml.")
        out = run("readelf", "-V", found, capture_output=True, text=True).stdout
        newest = max((tuple(map(int, v.split("."))) for v in re.findall(r"GLIBC_([\d.]+)", out)), default=(0,))
        if newest > OLDEST_GLIBC:
            sys.exit(f"{name} necesita glibc {newest}: construye en un sistema más antiguo.")
        shutil.copy2(found.resolve(), target / f"{n:02}-{name}")
        package = run("dpkg", "-S", f"*/{name}", capture_output=True, text=True).stdout.split(":")[0]
        shutil.copy2(f"/usr/share/doc/{package}/copyright", licenses / package)


def appimage():
    root = BUILD / "AppDir"
    program(root / "usr/lib/boxemu")
    spare(root / "usr/lib/boxemu/spare", root / "licenses")
    script(root / "AppRun", """#!/bin/sh
here="$(dirname "$(readlink -f "$0")")"
for python in /usr/bin/python3 python3; do
    command -v "$python" >/dev/null 2>&1 && exec "$python" "$here/usr/lib/boxemu/run.py" "$@"
done
echo "BoxEmu needs Python 3.10 or later: install the python3 package of your system." >&2
exit 1
""")
    (root / "boxemu.desktop").write_text(desktop("boxemu"), encoding="utf-8")
    shutil.copy2(ROOT / "boxemu/boxemu.svg", root / "boxemu.svg")
    shutil.copy2(ROOT / "LICENSE", root / "LICENSE")
    (root / ".DirIcon").symlink_to("boxemu.svg")
    fix_modes(root)
    with urllib.request.urlopen(RUNTIME[0], timeout=60) as answer:
        runtime = answer.read()
    if hashlib.sha256(runtime).hexdigest() != RUNTIME[1]:
        sys.exit("La base de AppImage descargada no es la esperada.")
    image, target = BUILD / "image.squashfs", DIST / f"BoxEmu-{VERSION}-x86_64.AppImage"
    run("mksquashfs", root, image, "-root-owned", "-noappend", "-comp", "zstd", "-quiet", "-no-progress")
    target.write_bytes(runtime + image.read_bytes())
    target.chmod(0o755)


def fix_modes(root: Path):
    """Los permisos no deben depender de la máscara de quien construye."""
    for path in root.rglob("*"):
        if not path.is_symlink():
            path.chmod(0o755 if path.is_dir() or path.stat().st_mode & 0o100 and path.suffix != ".so" else 0o644)
    root.chmod(0o755)


COPYRIGHT = """Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: BoxEmu
Source: https://github.com/ivancandelas/BoxEmu

Files: *
Copyright: 2026 Ivan Candelas
License: GPL-3
 On Debian systems the full text is in /usr/share/common-licenses/GPL-3.

Files: usr/lib/boxemu/vendor/*
Copyright: The Qt Company Ltd. and other contributors
License: LGPL-3
 PySide6 and Qt, unmodified, from https://pypi.org/project/PySide6-Essentials/
 On Debian systems the full text is in /usr/share/common-licenses/LGPL-3.
"""


def main():
    wanted = sys.argv[1:] or ["deb", "appimage"]
    shutil.rmtree(BUILD, ignore_errors=True)
    BUILD.mkdir()
    DIST.mkdir(exist_ok=True)
    vendor(BUILD / "vendor")
    for name in wanted:
        {"deb": deb, "appimage": appimage}[name]()
    for path in sorted(DIST.iterdir()):
        print(f"{path.stat().st_size / 1e6:6.1f} MB  {path.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
