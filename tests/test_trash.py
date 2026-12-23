import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from boxemu.trash import Trash


def vm(name, active=False, uri="h"):
    return SimpleNamespace(uri=uri, uuid=name, name=name, kind="kvm", is_container=False, active=active,
                           key=(uri, name))


class TrashTest(unittest.TestCase):
    def test_survives_and_forgets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "a/trash.json")
            Trash(path).put([vm("ñ"), vm("b"), vm("c", uri="otro")])
            trash = Trash(path)
            self.assertEqual([v.name for v in trash.visible("h", [vm("ñ"), vm("b", active=True), vm("d")])], ["b", "d"])
            self.assertEqual(set(Trash(path).items), {("h", "ñ"), ("otro", "c")})
            self.assertEqual(trash.visible("h", []), [])  # «ñ» se borró desde otro programa
            self.assertEqual(set(Trash(path).items), {("otro", "c")})
            path.write_text("{roto")
            self.assertEqual(Trash(path).items, {})


if __name__ == "__main__":
    unittest.main()
