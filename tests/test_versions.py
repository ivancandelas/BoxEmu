"""Avisos de lo que depende de la versión de libvirt y virtiofsd."""
import unittest

from boxemu import versions


class VersionsTest(unittest.TestCase):
    def test_libvirt_number(self):
        self.assertEqual(versions.of_libvirt(10_000_000), (10, 0))
        self.assertEqual(versions.of_libvirt(11_003_000), (11, 3))

    def test_shares_need_both(self):
        self.assertEqual(versions.shares_limit((11, 3), (1, 13)), "")
        for libvirt, daemon in (((10, 0), (1, 13)), ((11, 3), (1, 10)), ((11, 3), (0, 0))):
            self.assertTrue(versions.shares_limit(libvirt, daemon))
        text = versions.shares_limit((10, 0), (1, 10))
        for part in ("11.3", "1.13", "10.0", "1.10"):
            self.assertIn(part, text)

    def test_uefi_needs_version_and_format(self):
        self.assertEqual(versions.uefi_limit((10, 10), True), "")
        self.assertIn("10.10", versions.uefi_limit((10, 0), True))
        self.assertIn("qcow2", versions.uefi_limit((11, 3), False))
        self.assertNotIn("10.10", versions.uefi_limit((11, 3), False))


if __name__ == "__main__":
    unittest.main()
