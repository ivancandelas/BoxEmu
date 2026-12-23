"""Traducciones de BoxEmu. Necesita gettext (sudo apt install gettext).

    python3 tools/translations.py          actualiza los .po con los textos del código y compila los .mo
    python3 tools/translations.py fr       empieza una traducción nueva; después añádela a NAMES en i18n.py

Los textos se traducen en boxemu/locale/<idioma>/LC_MESSAGES/boxemu.po, a mano o con Poedit.
"""
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "boxemu/locale"


def run(*args):
    subprocess.run([str(a) for a in args], cwd=ROOT, check=True)


def main():
    files = sorted(p.relative_to(ROOT) for p in (ROOT / "boxemu").rglob("*.py"))
    with tempfile.TemporaryDirectory() as folder:
        pot = Path(folder) / "boxemu.pot"
        run("xgettext", "-L", "Python", "--from-code=UTF-8", "-k", "-ktr:1", "-ktrc:1c,2", "-ktrn:1,2",
            "--no-location", "--no-wrap", "--package-name=BoxEmu", "-o", pot, *files)
        for code in sys.argv[1:]:
            target = FOLDER / code / "LC_MESSAGES/boxemu.po"
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                run("msginit", "--no-translator", "--no-wrap", "-l", code, "-i", pot, "-o", target)
        for po in sorted(FOLDER.glob("*/LC_MESSAGES/boxemu.po")):
            run("msgmerge", "--quiet", "--update", "--backup=none", "--no-fuzzy-matching", "--no-wrap", po, pot)
            # sin --check-format: toma cualquier «%» por formato de Python; los datos los revisa tests/test_i18n.py
            run("msgfmt", "--check-header", "--check-domain", "--statistics", "-o", po.with_suffix(".mo"), po)


if __name__ == "__main__":
    main()
