"""Parsers for what the Raspberry Pi prints. Pure functions, tested off the bench."""

from __future__ import annotations

import re
from dataclasses import dataclass

# The bits of `vcgencmd get_throttled`. The upper half latches until a reboot.
THROTTLE_BITS = {
    0: "under-voltage now",
    1: "clock capped now",
    2: "throttled now",
    3: "soft temperature limit now",
    16: "under-voltage since boot",
    17: "clock capped since boot",
    18: "throttled since boot",
    19: "soft temperature limit since boot",
}
UNDER_VOLTAGE = 1 << 0 | 1 << 16
THERMAL = 1 << 2 | 1 << 3 | 1 << 18 | 1 << 19

# The kernel's own landmarks, in the order the Pi passes them.
BOOT_MILESTONES = {
    "kernel": r"Booting Linux on physical CPU",
    "sd_card": r"mmcblk0: mmc0:",
    "ethernet": r"smsc95xx .* register 'smsc95xx'",
    "root_mounted": r"EXT4-fs \(mmcblk0p2\): mounted",
    "systemd": r"systemd\[1\]: (?:systemd \d+|Detected architecture|Hostname set)",
}


def vcgencmd_value(text: str) -> float:
    """The number in `temp=35.8'C`, `volt=1.3125V` or `frequency(48)=900094000`."""
    match = re.search(r"=([-0-9.]+)", text)
    if not match:
        raise ValueError(f"no value in {text!r}")
    return float(match.group(1))


def throttle_flags(text: str) -> int:
    """The bits of `throttled=0x50005`."""
    return int(text.strip().partition("=")[2], 16)


def throttle_reasons(flags: int) -> list[str]:
    return [reason for bit, reason in THROTTLE_BITS.items() if flags & 1 << bit]


@dataclass(frozen=True)
class BoardRevision:
    """A new-style revision code, as /proc/cpuinfo gives it."""

    ram_mb: int
    soc: str
    model: str
    revision: str


def board_revision(code: str) -> BoardRevision:
    bits = int(code, 16)
    if not bits & 1 << 23:
        raise ValueError(f"{code} is an old-style revision code")
    socs = {0: "BCM2835", 1: "BCM2836", 2: "BCM2837", 3: "BCM2711", 4: "BCM2712"}
    models = {0x04: "2B", 0x08: "3B", 0x0D: "3B+", 0x11: "4B", 0x17: "5"}
    return BoardRevision(
        ram_mb=256 << (bits >> 20 & 0x7),
        soc=socs.get(bits >> 12 & 0xF, "unknown"),
        model=models.get(bits >> 4 & 0xFF, "unknown"),
        revision=f"1.{bits & 0xF}",
    )


def boot_milestones(console: str) -> dict[str, float]:
    """Kernel time in seconds at each landmark the console log reached."""
    reached = {}
    for name, pattern in BOOT_MILESTONES.items():
        match = re.search(r"\[\s*(\d+\.\d+)\] [^\n]*" + pattern, console)
        if match:
            reached[name] = float(match.group(1))
    return reached


def startup_seconds(text: str) -> dict[str, float]:
    """The parts of `systemd-analyze`'s first line, such as `1min 2.3s (userspace)`."""
    parts = {}
    for minutes, seconds, name in re.findall(r"(?:(\d+)min )?([\d.]+)s \((\w+)\)", text):
        parts[name] = int(minutes or 0) * 60 + float(seconds)
    return parts


@dataclass(frozen=True)
class Ping:
    sent: int
    received: int
    rtt_ms: list[float]

    @property
    def loss_pct(self) -> float:
        return 100.0 * (self.sent - self.received) / self.sent


def ping(text: str) -> Ping:
    counts = re.search(r"(\d+) packets transmitted, (\d+) received", text)
    if not counts:
        raise ValueError(f"no summary in ping output: {text[-200:]!r}")
    return Ping(int(counts[1]), int(counts[2]), [float(v) for v in re.findall(r"time=([\d.]+) ms", text)])


def percentile(values: list[float], pct: float) -> float:
    """The nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * pct / 100))]


def linear_fit_r2(points: list[tuple[float, float]]) -> float:
    """How well a straight line fits the points: 1.0 is exactly."""
    n = len(points)
    mean_x, mean_y = sum(x for x, _ in points) / n, sum(y for _, y in points) / n
    sxy = sum((x - mean_x) * (y - mean_y) for x, y in points)
    sxx = sum((x - mean_x) ** 2 for x, _ in points)
    syy = sum((y - mean_y) ** 2 for _, y in points)
    return sxy * sxy / (sxx * syy) if sxx and syy else 0.0


def slope(points: list[tuple[float, float]]) -> float:
    """The slope of the straight line that best fits the points."""
    mean_x, mean_y = sum(x for x, _ in points) / len(points), sum(y for _, y in points) / len(points)
    return sum((x - mean_x) * (y - mean_y) for x, y in points) / sum((x - mean_x) ** 2 for x, _ in points)


def openssl_rate(text: str) -> float:
    """MB/s from the last line of `openssl speed -bytes N`, which prints thousands of bytes."""
    match = re.search(r"^sha256\s+([\d.]+)k", text, re.MULTILINE)
    if not match:
        raise ValueError(f"no sha256 rate in {text[-200:]!r}")
    return round(float(match.group(1)) / 1000, 2)
