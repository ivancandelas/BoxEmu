import os

# Las pruebas comprueban los textos en español; test_i18n.py revisa que ningún texto se quede sin traducir.
os.environ["BOXEMU_LANG"] = "es"
