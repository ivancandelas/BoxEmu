import tempfile
import unittest
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

from boxemu.osinfo import media_language
from boxemu.unattended import Answers, answer_file, build_iso, computer_name, iso_tool

GOOD = Answers("ana", 'a<b>&"c', "Mi máquina 1", language="es-MX", keyboard="es-MX", accept_license=True)
NS = {"u": "urn:schemas-microsoft-com:unattend"}


class UnattendedTest(unittest.TestCase):
    def test_problems(self):
        self.assertEqual(GOOD.problem(), "")
        for bad in ({"user": ""}, {"user": "a/b"}, {"user": "x" * 21}, {"user": "Administrador"}, {"password": ""},
                    {"keyboard": "<x>"}, {"accept_license": False}):
            self.assertTrue(replace(GOOD, **bad).problem(), bad)
        self.assertNotIn("a<b>", repr(GOOD))  # la contraseña no debe acabar en registros

    def test_answer_file(self):
        root = ET.fromstring(answer_file(GOOD).split("\n", 1)[1])
        values = {e.text for e in root.iterfind(".//u:Password/u:Value", NS)}
        self.assertEqual(values, {GOOD.password})
        self.assertEqual({e.text for e in root.iterfind(".//u:UILanguage", NS)}, {"es-MX"})
        self.assertEqual(root.findtext(".//u:ComputerName", namespaces=NS), "Mi-m-quina-1")
        self.assertIn("virtio-win-guest-tools", root.findtext(".//u:CommandLine", namespaces=NS))
        self.assertIsNone(ET.fromstring(answer_file(replace(GOOD, tools=False)).split("\n", 1)[1])
                          .find(".//u:FirstLogonCommands", NS))

    def test_names(self):
        self.assertEqual((computer_name("12345"), computer_name("ñ"), computer_name("a" * 30)),
                         ("BOXEMU-PC", "BOXEMU-PC", "a" * 15))
        self.assertEqual(media_language("CCCOMA_X64FRE_ES-MX_DV9"), "es-MX")
        self.assertEqual(media_language("Fedora-WS-Live-45"), "")

    @unittest.skipUnless(iso_tool(), "falta un programa para crear ISO")
    def test_iso(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "r.iso"
            build_iso(GOOD, path)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertIn(b"RESPUESTAS", path.read_bytes())
            with self.assertRaises(RuntimeError):
                build_iso(GOOD, path)


if __name__ == "__main__":
    unittest.main()
