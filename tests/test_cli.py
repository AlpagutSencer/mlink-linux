"""Tests that need no probe: packet rules, SWD request bytes, image loading, address guards."""
import struct
import unittest
from types import SimpleNamespace

from mlink_swd import cli


class FakeDev:
    def __init__(self):
        self.sent = []

    def control(self, req_type, req, value, index, data_or_len, timeout_ms=3000):
        if isinstance(data_or_len, int):
            return bytes(data_or_len)
        self.sent.append((req_type, req, value, bytes(data_or_len)))
        return b""

    def close(self):
        pass


def fake_probe():
    ml = cli.MLink.__new__(cli.MLink)
    ml.dev, ml.tag, ml.swd_used, ml.pid = FakeDev(), 0, False, 0x0325
    return ml


class Packets(unittest.TestCase):
    def test_layout(self):
        ml = fake_probe()
        ml.mem_write(0x20000000, b"\x11\x22\x33\x44")
        req_type, req, value, pkt = ml.dev.sent[0]
        self.assertEqual((req_type, req, value, len(pkt)), (0x21, 0x09, 0x0300, 128))
        self.assertEqual(pkt[0], 0x55)
        self.assertEqual(pkt[2:4], bytes((3, 2)))
        self.assertEqual(struct.unpack_from("<II", pkt, 4), (0x20000000, 4))
        self.assertEqual(pkt[16:20], b"\x11\x22\x33\x44")

    def test_dangerous_commands_are_refused(self):
        ml = fake_probe()
        for group, cmd in ((1, 0x09), (2, 0x02), (5, 0x01), (6, 0x04), (1, 0x10), (4, 0x09)):
            with self.assertRaises(cli.MLinkError):
                ml.command(group, cmd)
        self.assertEqual(ml.dev.sent, [])

    def test_every_allowed_command_is_outside_the_blocked_sets(self):
        for group, cmd in cli.ALLOWED:
            self.assertNotIn(group, cli.BLOCKED_GROUPS)
            self.assertNotIn((group, cmd), cli.BLOCKED)


class Swd(unittest.TestCase):
    def test_request_bytes(self):
        self.assertEqual(cli.swd_request(0, 1, 0x0), 0xA5)     # DP IDCODE read
        self.assertEqual(cli.swd_request(0, 0, 0x0), 0x81)     # DP ABORT write
        self.assertEqual(cli.swd_request(0, 0, 0x8), 0xB1)     # DP SELECT write
        self.assertEqual(cli.swd_request(0, 0, 0x4), 0xA9)     # DP CTRL/STAT write
        self.assertEqual(cli.swd_request(0, 1, 0x4), 0x8D)     # DP CTRL/STAT read
        self.assertEqual(cli.swd_request(1, 1, 0x0), 0x87)     # AP CSW read
        self.assertEqual(cli.swd_request(1, 0, 0x0), 0xA3)     # AP CSW write
        self.assertEqual(cli.swd_request(1, 1, 0xC), 0x9F)     # AP DRW read


class Images(unittest.TestCase):
    def write(self, name, text):
        import os
        import tempfile
        path = os.path.join(tempfile.mkdtemp(), name)
        with open(path, "w") as f:
            f.write(text)
        return path

    def test_intel_hex(self):
        path = self.write("a.hex", ":020000040800F2\n:0400100001020304E2\n:00000001FF\n")
        self.assertEqual(cli.load_image(path, 0), (0x08000010, b"\x01\x02\x03\x04"))

    def test_bad_checksum(self):
        path = self.write("b.hex", ":0400100001020304E3\n")
        with self.assertRaises(cli.MLinkError):
            cli.load_image(path, 0)

    def test_binary_goes_to_base(self):
        path = self.write("c.bin", "abcd")
        self.assertEqual(cli.load_image(path, 0x08000000), (0x08000000, b"abcd"))


class Guards(unittest.TestCase):
    def test_write32_refuses_flash_and_its_controller(self):
        for addr in (0x08000000, 0x1FFFF800, 0x40022004, 0x40022010, 0x00000000):
            with self.assertRaises(cli.MLinkError):
                cli.cmd_write32(fake_probe(), SimpleNamespace(addr=addr, value=0))

    def test_udev_rule_names_both_product_ids(self):
        self.assertIn('"0325"', cli.UDEV_RULE)
        self.assertIn('"0331"', cli.UDEV_RULE)


if __name__ == "__main__":
    unittest.main()
