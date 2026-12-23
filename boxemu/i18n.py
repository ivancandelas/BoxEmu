"""Idioma de BoxEmu: textos en inglés en el código y traducciones gettext en locale/. Sin Qt.

El idioma se decide al importar este módulo, porque muchos textos son constantes: cambiarlo pide reiniciar.
"""
from __future__ import annotations

import gettext
import locale
import os
import sys
from pathlib import Path

DOMAIN = "boxemu"
FOLDER = Path(__file__).with_name("locale")
SYSTEM = ""
NAMES = {"en": "English", "es": "Español"}


def _setting() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA")
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / "boxemu" / "language"


def chosen() -> str:
    """El idioma elegido por el usuario; vacío para seguir el del sistema."""
    try:
        code = _setting().read_text(encoding="ascii").strip()
    except (OSError, UnicodeDecodeError):
        return SYSTEM
    return code if code in NAMES else SYSTEM


def choose(code: str):
    path = _setting()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code + "\n", encoding="ascii")


def _system() -> str:
    names = [v for k in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG") if (v := os.environ.get(k))]
    if not names:  # Windows y macOS no siempre usan esas variables
        names = [locale.getlocale()[0] or ""]
    for name in names[0].split(":"):
        code = name.replace("-", "_").split("_")[0].split(".")[0].lower()
        code = "es" if code == "spanish" else code
        if code in NAMES:
            return code
    return "en"


def _decide() -> str:
    forced = os.environ.get("BOXEMU_LANG", "")
    return forced if forced in NAMES else chosen() or _system()


LANGUAGE = _decide()
_catalog = gettext.translation(DOMAIN, FOLDER, [LANGUAGE], fallback=True)


def tr(text: str, **values) -> str:
    text = _catalog.gettext(text)
    return text.format(**values) if values else text


def trc(context: str, text: str, **values) -> str:
    """Para textos iguales en inglés que en otro idioma cambian según dónde aparecen."""
    text = _catalog.pgettext(context, text)
    return text.format(**values) if values else text


def trn(one: str, many: str, count: int, **values) -> str:
    return _catalog.ngettext(one, many, count).format(count=count, **values)


def decimal(text: str) -> str:
    """Un número ya escrito con punto, con el separador decimal del idioma."""
    return text.replace(".", tr("."))
