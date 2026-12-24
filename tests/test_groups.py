"""Grupos de la persona, guardados por BoxEmu."""
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from boxemu.external import LOOSE
from boxemu.groups import Groups


def vm(uuid, uri="vbox:///user", group="", box=False):
    return SimpleNamespace(uri=uri, uuid=uuid, name=f"n{uuid}", group=group, is_container=box)


class GroupsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name, "x", "groups.json")

    def test_saved_and_undone(self):
        groups, a, b = Groups(self.path), vm("1"), vm("2", "qemu:///session", "Viejo")
        self.assertEqual((groups.of(a), groups.of(b)), (("", ""), ("", "Viejo")))  # el que ya traía
        groups.add("Uno")
        before = groups.move([a, b], "Dos")
        again = Groups(self.path)
        self.assertEqual((again.names, again.of(a), again.of(b)), (["Uno", "Dos"], ("", "Dos"), ("", "Dos")))
        again.put_back(before)
        self.assertEqual((again.names, again.of(a), again.of(b)), (["Uno"], ("", ""), ("", "Viejo")))
        again.move([b], "")
        self.assertEqual(Groups(self.path).of(b), ("", ""))  # salir de un grupo heredado también se recuerda

    def test_rename_and_remove(self):
        groups, a, old = Groups(), vm("1"), vm("2", group="Uno")
        away = vm("3")  # de una conexión que ahora no contesta
        groups.move([a, away], "Uno")
        groups.rename("Uno", "Dos", [a, old])
        self.assertEqual((groups.names, [groups.of(v)[1] for v in (a, old, away)]), (["Dos"], ["Dos"] * 3))
        groups.move([a], "Tres")
        groups.rename("Tres", "Dos", [a])  # se juntan
        self.assertEqual(groups.names, ["Dos"])
        groups.remove("Dos", [a, old])
        self.assertEqual((groups.names, [groups.of(v)[1] for v in (a, old, away)]), ([], [""] * 3))

    def test_containers(self):
        groups, box, shop = Groups(), vm("1", box=True), vm("2", group="tienda", box=True)
        groups.move([box], "Uno")
        self.assertEqual(groups.of(SimpleNamespace(**{**vars(box), "uuid": "otro"})), ("", "Uno"))
        self.assertEqual(groups.of(shop), (shop.uri, "tienda"))
        self.assertIn("Compose", groups.why_not([box, shop]))
        self.assertTrue(groups.why_not([vm("9", LOOSE)]))
        self.assertEqual(groups.why_not([box, vm("3")]), "")

    def test_damaged_file(self):
        self.path.parent.mkdir()
        for text in ("{", "[]", '{"names": 3}'):
            self.path.write_text(text)
            self.assertEqual(Groups(self.path).of(vm("1")), ("", ""))


if __name__ == "__main__":
    unittest.main()
