"""Instala, actualiza y desinstala BoxEmu en Windows: python packaging/smoke_installer.py dist

Usa la cuenta de la persona: no hay que correrlo donde BoxEmu ya esté instalado.
"""
import hashlib
import os
import subprocess
import sys
import time
import winreg
from pathlib import Path

setup, = Path(sys.argv[1]).glob("*-setup.exe")
VERSION = setup.name.split("-")[1]
LOCAL = Path(os.environ["LOCALAPPDATA"])
APP, DATA = LOCAL / "Programs/BoxEmu", LOCAL / "BoxEmu/data"
MENU = Path(os.environ["APPDATA"], "Microsoft/Windows/Start Menu/Programs/BoxEmu.lnk")
KEY = "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall"
QUIET = "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"


def listed() -> dict:
    """Lo que se ve en «Aplicaciones instaladas»."""
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, KEY) as programs:  # en una cuenta nueva todavía no existe
        for n in range(winreg.QueryInfoKey(programs)[0]):
            with winreg.OpenKey(programs, winreg.EnumKey(programs, n)) as program:
                values = dict(winreg.EnumValue(program, i)[:2] for i in range(winreg.QueryInfoKey(program)[1]))
            if values.get("DisplayName") == "BoxEmu":
                return values
    return {}


def install():
    subprocess.run([setup, *QUIET, "/LOG=install.log"], check=True, timeout=180)


def check(what, right):
    print("==" if right else "== MAL:", what, flush=True)
    if not right:
        if Path("install.log").exists():
            print(Path("install.log").read_text(encoding="utf-8", errors="replace")[-4000:])
        sys.exit(1)


if APP.exists() or listed():
    sys.exit("BoxEmu ya está instalado en esta cuenta: no se toca.")
install()
check("instalado", (APP / "BoxEmu.exe").exists() and MENU.exists())
check("en la lista de aplicaciones", listed().get("DisplayVersion") == VERSION)
told = subprocess.run([APP / "BoxEmu.exe", "--check"], capture_output=True, text=True, encoding="utf-8", timeout=60)
check("abre", "VirtualBox" in told.stdout and "Traceback" not in told.stderr)

DATA.mkdir(parents=True, exist_ok=True)
kept, old = DATA / "prueba.txt", APP / "_internal/vieja.dll"
for file in (kept, old):
    file.write_text("x")
running = subprocess.Popen([APP / "BoxEmu.exe"])
time.sleep(6)
check("sigue abierta", running.poll() is None)
# Como al pulsar «Actualizar ahora»: lo descarga y lo abre el código de BoxEmu; solo se simula GitHub.
os.environ["XDG_CACHE_HOME"] = str(LOCAL / "BoxEmu/cache")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from boxemu import download, updates, windows  # noqa: E402

whole = setup.read_bytes()
updates._asset = lambda version, name: (name, len(whole), hashlib.sha256(whole).hexdigest())
download._blocks = lambda url, size, cancelled: [whole]
sys.frozen, real, sys.executable = True, sys.executable, str(APP / "BoxEmu.exe")
check("se puede actualizar sola", updates.can_install())
updates.install(VERSION)
updates.open_installer()
del sys.frozen
sys.executable = real
check("se cerró para actualizar", running.wait(90) is not None)
until = time.monotonic() + 90
while not (again := windows.processes("BoxEmu.exe")) and time.monotonic() < until:
    time.sleep(0.5)
check("se abrió de nuevo", again and again[0].pid != running.pid)
until = time.monotonic() + 40
while updates._setup().exists() and time.monotonic() < until:
    time.sleep(0.5)
check("borró el instalador descargado", not updates._setup().exists())
check("sigue abierta tras actualizar", [p.pid for p in windows.processes("BoxEmu.exe")] == [again[0].pid])
subprocess.run(["taskkill", "/F", "/PID", str(again[0].pid)], check=True)
time.sleep(1)
check("actualizado sin restos", (APP / "BoxEmu.exe").exists() and not old.exists() and kept.exists())
told = subprocess.run([APP / "BoxEmu.exe", "--check"], capture_output=True, text=True, encoding="utf-8", timeout=60)
check("abre tras actualizar", "VirtualBox" in told.stdout and "Traceback" not in told.stderr)

subprocess.run([APP / "unins000.exe", *QUIET], check=True, timeout=120)
until = time.monotonic() + 30
while APP.exists() and time.monotonic() < until:  # termina desde una copia suya
    time.sleep(0.5)
check("desinstalado", not APP.exists() and not MENU.exists() and not listed())
check("los datos de la persona siguen", kept.exists())
kept.unlink()
