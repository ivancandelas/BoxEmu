import ast
import gettext
import os
import re
import string
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from boxemu import i18n

SPANISH = re.compile(r"[áéíóúñÁÉÍÓÚÑ¿¡«»]|\b(de|la|las|el|los|con|por|para|una?|que|se|sin|está|más)\b", re.I)
# Nombres propios, rutas reales y datos que ya están guardados en las máquinas de los usuarios.
ALLOWED = {"Descargas"}


def sources():
    for path in sorted(Path(i18n.__file__).parent.rglob("*.py")):
        if path.name not in ("i18n.py", "launcher.py"):  # el .desktop lleva sus dos idiomas
            yield path, ast.parse(path.read_text(encoding="utf-8"))


def calls(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "trc", "trn"):
            yield node


def fields(text):
    return {name for _, name, _, _ in string.Formatter().parse(text) if name}


class CatalogTest(unittest.TestCase):
    def test_every_text_is_translated(self):
        problems = []
        for code in i18n.NAMES:
            if code == "en":
                continue
            with open(i18n.FOLDER / code / "LC_MESSAGES/boxemu.mo", "rb") as file:
                catalog = gettext.GNUTranslations(file)
            known, forms = catalog._catalog, sorted({catalog.plural(n) for n in range(200)})
            for path, tree in sources():
                for call in calls(tree):
                    where = f"{code} {path.name}:{call.lineno}"
                    count = 1 if call.func.id == "tr" else 2
                    if not all(isinstance(a, ast.Constant) for a in call.args[:count]):
                        problems.append(f"{where}: el texto debe ser literal")
                        continue
                    texts = [a.value for a in call.args[:count]]
                    given = {k.arg for k in call.keywords} | ({"count"} if call.func.id == "trn" else set())
                    if call.func.id == "trn":
                        found = [known.get((texts[0], n)) for n in forms]
                    else:
                        found = [known.get("\x04".join(texts))]
                        texts = texts[-1:]
                    if not all(found):
                        problems.append(f"{where}: sin traducir {texts[0]!r}")
                    elif given and any(fields(t) - given for t in texts + found):
                        problems.append(f"{where}: datos que no coinciden en {texts[0]!r}")
                    elif given and fields(texts[-1]) != fields(found[-1]):
                        problems.append(f"{where}: la traducción pierde datos de {texts[0]!r}")
        self.assertEqual(problems, [], "Ejecuta python3 tools/translations.py y completa los .po")

    def test_texts_outside_f_strings(self):
        """xgettext no mira dentro de las f-strings: esos textos no llegarían a los traductores."""
        self.assertEqual([f"{path.name}:{n.lineno}" for path, tree in sources() for n in ast.walk(tree)
                          if isinstance(n, ast.JoinedStr) and any(calls(n))], [])

    def test_no_spanish_left_in_code(self):
        left = []
        for path, tree in sources():
            docs = {id(n.body[0].value) for n in ast.walk(tree)
                    if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef)) and n.body and isinstance(n.body[0], ast.Expr)}
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs \
                        and SPANISH.search(node.value) and not any(node.value.startswith(a) for a in ALLOWED) \
                        and not re.search(r"<\w+[ >]", node.value):
                    left.append(f"{path.name}:{node.lineno} {node.value[:60]!r}")
        self.assertEqual(left, [])


class LanguageTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        change = mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": folder.name, "APPDATA": folder.name})
        change.start()
        self.addCleanup(change.stop)
        for key in ("BOXEMU_LANG", "LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
            os.environ.pop(key, None)

    def test_follows_the_system(self):
        for value, code in (("es_MX.UTF-8", "es"), ("en_US.UTF-8", "en"), ("nl_NL.UTF-8", "en"), ("C", "en"),
                            ("pt_PT.UTF-8", "pt_BR"), ("zh_CN.UTF-8", "zh_CN"), ("zh-Hans-CN", "zh_CN"), ("zh_TW", "en"),
                            ("de_DE@euro", "de"), ("German_Germany.1252", "de")):
            with mock.patch.dict(os.environ, LANG=value):
                self.assertEqual(i18n._decide(), code, value)
        with mock.patch.dict(os.environ, LANG="en_US.UTF-8", LANGUAGE="nl:es:en"):
            self.assertEqual(i18n._decide(), "es")

    def test_choice_wins(self):
        os.environ["LANG"] = "es_MX.UTF-8"
        i18n.choose("en")
        self.assertEqual((i18n.chosen(), i18n._decide()), ("en", "en"))
        i18n.choose(i18n.SYSTEM)
        self.assertEqual((i18n.chosen(), i18n._decide()), ("", "es"))
        i18n._setting().write_text("inventado")
        self.assertEqual(i18n._decide(), "es")


if __name__ == "__main__":
    unittest.main()
