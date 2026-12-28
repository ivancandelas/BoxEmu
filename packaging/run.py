"""Arranque de BoxEmu desde un paquete: python3 run.py [--module viewer] argumentos.

Las bibliotecas incluidas se añaden aquí y no con PYTHONPATH, que heredarían las terminales y demás
programas que abre BoxEmu.
"""
import ctypes
import os
import runpy
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if sys.version_info < (3, 10):
    sys.exit("BoxEmu needs Python 3.10 or later.")
if not getattr(sys, "frozen", False):  # BoxEmu.exe ya trae todo, y lo primero de su ruta es la biblioteca de Python
    sys.path[:1] = [ROOT, os.path.join(ROOT, "vendor")]
if not os.access(ROOT, os.W_OK):
    sys.dont_write_bytecode = True
spare = os.path.join(ROOT, "spare")  # bibliotecas de X11 que no todos los sistemas traen: solo si faltan
for library in sorted(os.listdir(spare)) if os.path.isdir(spare) else ():
    try:
        ctypes.CDLL(library[3:])  # «00-libxcb…»
    except OSError:
        try:
            ctypes.CDLL(os.path.join(spare, library))
        except OSError:  # Qt dirá cuál le falta, si llega a necesitarla
            pass
name = "boxemu"
if sys.argv[1:2] == ["--module"] and len(sys.argv) > 2:
    name = "boxemu." + sys.argv[2]
    del sys.argv[1:3]
runpy.run_module(name, run_name="__main__", alter_sys=True)
