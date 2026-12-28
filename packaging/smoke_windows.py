"""Comprueba en Windows que BoxEmu.exe arranca: python packaging/smoke_windows.py dist/BoxEmu/BoxEmu.exe"""
import subprocess
import sys

program = sys.argv[1]


def stays_open(*args, seconds=15) -> str:
    """Su salida, si la ventana sigue abierta al agotarse el tiempo."""
    process = subprocess.Popen([program, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                               errors="replace")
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
print("== ventana principal", stays_open())
print("== solo Docker", stays_open("-c", "docker:///system"))
viewer = subprocess.run([program, "--module", "qtviewer", "--help"], capture_output=True, text=True, timeout=60)
if viewer.returncode or "secret-file" not in viewer.stdout:
    sys.exit(f"El visor no abre:\n{viewer.stdout}{viewer.stderr}")
print("== visor\n== correcto")
