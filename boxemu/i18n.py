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
NAMES = {"en": "English", "de": "Deutsch", "es": "Español", "fr": "Français", "it": "Italiano", "ja": "日本語",
         "ko": "한국어", "pl": "Polski", "pt_BR": "Português (Brasil)", "ru": "Русский", "zh_CN": "简体中文"}
ENGLISH_NAMES = {"ja": "Japanese", "ko": "Korean", "ru": "Russian", "zh_CN": "Chinese"}  # si falta su tipografía
# Windows da el nombre del idioma en inglés
WINDOWS = {"german": "de", "spanish": "es", "french": "fr", "italian": "it", "japanese": "ja", "korean": "ko",
           "polish": "pl", "portuguese": "pt", "russian": "ru", "chinese (simplified)": "zh"}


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


def match(name: str) -> str:
    """El idioma disponible para un nombre como es_MX.UTF-8; vacío si no hay."""
    language, _, region = name.replace("-", "_").split(".")[0].split("@")[0].partition("_")
    language = WINDOWS.get(language.lower(), language.lower())
    if language == "zh":  # quien usa la escritura tradicional no espera la simplificada
        return "" if {"tw", "hk", "mo", "hant"} & set(region.lower().split("_")) else "zh_CN"
    return next((code for code in NAMES if code.split("_")[0] == language), "")


def _system() -> str:
    names = [v for k in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG") if (v := os.environ.get(k))]
    if not names:  # Windows y macOS no siempre usan esas variables
        names = [locale.getlocale()[0] or ""]
    for name in names[0].split(":"):
        if code := match(name):
            return code
    return "en"


def _decide() -> str:
    forced = os.environ.get("BOXEMU_LANG", "")
    return forced if forced in NAMES else chosen() or _system()


LANGUAGE = _decide()
_catalog = gettext.translation(DOMAIN, FOLDER, [LANGUAGE], fallback=True)


def tr(text: str, /, **values) -> str:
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
