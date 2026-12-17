"""The Raspberry Pi example, off the bench: its parsers on output from a real
Pi 2, its agent over loopback, and the plan of each test."""

import hashlib
import os
import pathlib
import sys
import tempfile
import threading
import unittest

EXAMPLE = pathlib.Path(__file__).parent.parent / "examples" / "raspberry_pi"
sys.path.insert(0, str(EXAMPLE))

import rpi_agent  # noqa: E402
import rpi_parse as parse  # noqa: E402

try:
    import bring_up_test
    import compute_thermal_test
    import network_storage_test

    from mimick import openhtf as mimick_htf
except ImportError:  # openhtf or paramiko is not installed
    mimick_htf = None

CONSOLE = """\
[ 5865.429149] reboot: Restarting system\r
[    0.000000] Booting Linux on physical CPU 0xf00\r
[    3.055106] usbcore: registered new interface driver smsc95xx\r
[    4.412933] mmcblk0: mmc0:0001 SD32G 29.1 GiB\r
[    5.567346] smsc95xx 1-1.1:1.0 eth0: register 'smsc95xx' at usb-3f980000.usb-1.1, smsc95xx USB 2.0 Ethernet\r
[    6.266268] EXT4-fs (mmcblk0p2): mounted filesystem af74ac06 ro with ordered data mode.\r
[    7.466054] systemd[1]: systemd 257.9-1~deb13u1+rpi1 running in system mode (+PAM)\r
"""

# Degrees every 2 s of a real soak at full load.
SOAK = [
    40.1, 41.2, 42.2, 42.8, 43.3, 44.4, 44.4, 44.4, 44.4, 45.5, 45.5, 44.9, 45.5, 45.5, 45.5,
    45.5, 45.5, 46, 46.5, 45.5, 46.5, 46, 46.5, 46.5, 47.1, 46.5, 47.1, 46.5, 47.1, 46.5,
    47.1, 47.1, 47.1, 46.5, 47.1, 47.1, 46.5, 47.1, 47.1, 47.1, 46.5, 47.1, 47.1, 47.1, 47.6,
    47.6, 47.1, 47.1, 47.6, 47.6, 47.1, 47.6, 47.6, 47.1, 47.6, 47.6, 47.6, 47.6, 47.6, 47.6,
]  # fmt: skip


class Parsers(unittest.TestCase):
    def test_vcgencmd(self):
        self.assertEqual(parse.vcgencmd_value("temp=35.8'C"), 35.8)
        self.assertEqual(parse.vcgencmd_value("frequency(48)=900094000"), 900094000)
        self.assertEqual(parse.throttle_flags("throttled=0x50005\n"), 0x50005)
        self.assertEqual(parse.throttle_reasons(0x10001), ["under-voltage now", "under-voltage since boot"])
        with self.assertRaises(ValueError):
            parse.vcgencmd_value("VCHI initialization failed")

    def test_board_revision(self):
        self.assertEqual(parse.board_revision("a01041"), parse.BoardRevision(1024, "BCM2836", "2B", "1.1"))
        with self.assertRaises(ValueError):
            parse.board_revision("000e")

    def test_boot_milestones_take_the_new_boot(self):
        reached = parse.boot_milestones(CONSOLE)
        self.assertEqual(
            reached,
            {"kernel": 0.0, "sd_card": 4.412933, "ethernet": 5.567346, "root_mounted": 6.266268, "systemd": 7.466054},
        )

    def test_startup(self):
        text = "Startup finished in 6.971s (kernel) + 1min 3.878s (userspace) = 1min 10.850s"
        self.assertEqual(parse.startup_seconds(text), {"kernel": 6.971, "userspace": 63.878})

    def test_ping(self):
        result = parse.ping(
            "64 bytes from 192.168.77.1: icmp_seq=1 ttl=64 time=0.479 ms\n\n"
            "4 packets transmitted, 1 received, 75% packet loss, time 3ms"
        )
        self.assertEqual((result.loss_pct, result.rtt_ms), (75.0, [0.479]))

    def test_statistics(self):
        self.assertEqual(parse.percentile([3, 1, 2], 50), 2)
        self.assertEqual(parse.percentile([3, 1, 2], 99), 3)
        self.assertAlmostEqual(parse.linear_fit_r2([(600, 20.0), (700, 23.0), (800, 26.0)]), 1.0)
        self.assertLess(parse.linear_fit_r2([(600, 20.0), (700, 30.0), (800, 20.0)]), 0.1)


class Agent(unittest.TestCase):
    def test_memory(self):
        self.assertEqual(set(rpi_agent.memory(2).values()), {0})

    @unittest.skipIf(mimick_htf is None, "openhtf or paramiko is not installed")
    def test_transfers(self):
        with rpi_agent.Server(("127.0.0.1", 0), rpi_agent.Transfer) as server, tempfile.TemporaryDirectory() as tmp:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(setattr, network_storage_test, "PORT", network_storage_test.PORT)
            network_storage_test.PORT = server.server_address[1]
            data, path = os.urandom(1 << 20), os.path.join(tmp, "stored")
            reply = network_storage_test.transfer("127.0.0.1", "store", 3 << 20, path, data)
            self.assertEqual(reply["sha256"], hashlib.sha256(data * 3).hexdigest())
            self.assertEqual(pathlib.Path(path).read_bytes(), data * 3)
            for op in ("sink", "source"):
                self.assertGreater(network_storage_test.rate_mbit("127.0.0.1", op, 2, 4 << 20), 0)
            server.shutdown()


@unittest.skipIf(mimick_htf is None, "openhtf or paramiko is not installed")
class Plans(unittest.TestCase):
    def test_final_slope_ignores_the_steps_of_the_sensor(self):
        curve = [(2.0 * i, celsius) for i, celsius in enumerate(SOAK)]
        self.assertAlmostEqual(compute_thermal_test.final_slope(curve), 0.88, places=1)
        jumpy = [(at, celsius + (1 if at >= 108 else 0)) for at, celsius in curve]
        self.assertLess(compute_thermal_test.final_slope(jumpy), 2.5)
        warming = [(at, 40 + at / 10) for at, _ in curve]
        self.assertAlmostEqual(compute_thermal_test.final_slope(warming), 6.0)

    def test_a_short_soak_is_refused(self):
        with self.assertRaises(ValueError):
            compute_thermal_test.build(soak_s=60, memory_mb=256)

    def test_every_node_has_a_key(self):
        tests = [
            bring_up_test.build(cycles=3),
            compute_thermal_test.build(soak_s=120, memory_mb=256),
            network_storage_test.build(megabytes=64),
        ]
        for test in tests:
            walked = mimick_htf.walk(test)
            self.assertEqual(len(walked.nodes), len(set(walked.nodes)))
            # A reporter finds a phase's step by its descriptor.
            self.assertEqual(len(walked.phases), sum(kind == "phase" for kind, _ in walked.nodes.values()))


if __name__ == "__main__":
    unittest.main()
