"""Comprueba en Windows o macOS que el programa empaquetado arranca: python packaging/smoke_windows.py dist/BoxEmu/BoxEmu.exe"""
import subprocess
import sys
from pathlib import Path

program = sys.argv[1]
if not list(Path(program).parent.parent.rglob("qtbase_es.qm")):
    sys.exit("Faltan las traducciones de Qt: «Cancelar» saldría en inglés")


def opened(*args):
    return subprocess.Popen([program, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                            errors="replace")


def stays_open(process, seconds=15) -> str:
    """Su salida, si la ventana sigue abierta al agotarse el tiempo."""
    try:
        out, _ = process.communicate(timeout=seconds)
        sys.exit(f"Se cerró sola, con código {process.returncode}:\n{out}")
    except subprocess.TimeoutExpired:
        process.kill()
        out, _ = process.communicate()
    if "Traceback" in out:
        sys.exit(out)
    return out


check = subprocess.run([program, "--check"], capture_output=True, text=True, encoding="utf-8", timeout=60)
print(check.stdout, check.stderr)
if "VirtualBox" not in check.stdout or "Traceback" in check.stderr:
    sys.exit("La verificación del equipo no funciona")
main, docker = opened(), opened("-c", "docker:///system")  # a la vez
print("== ventana principal", stays_open(main))
print("== solo Docker", stays_open(docker, 1))
viewer = subprocess.run([program, "--module", "qtviewer", "--help"], capture_output=True, text=True, timeout=60)
if viewer.returncode or "secret-file" not in viewer.stdout:
    sys.exit(f"El visor no abre:\n{viewer.stdout}{viewer.stderr}")
print("== visor\n== correcto")
