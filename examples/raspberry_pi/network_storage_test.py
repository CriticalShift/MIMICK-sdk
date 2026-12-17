"""Ethernet and SD card: link, latency, throughput, recovery from a pulled link, and data integrity.

On this board the Ethernet port hangs off USB 2.0, so the network and the card
compete for the same SoC. The last test streams from one to the other.
See rpi-network-storage.yaml.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import threading
import time

import openhtf as htf
import rpi_parse as parse
from openhtf.core.measurements import Dimension
from openhtf.util import units
from rpi_phases import (
    Diag,
    bench_ready,
    close_console,
    main,
    open_console,
    open_ssh,
    power_health,
    restore_board,
    value,
)
from rpi_plugs import CARD_FILE, BenchLan, Console, Pi, wait_until

PORT = 5201
MIB = 1 << 20
# A card pauses for housekeeping. On a good card, writes of 32 MiB ran at 9 to
# 21 MB/s and writes of 128 MiB at 13 to 16, so a short test fails by chance.
CARD_MB = 128

PAYLOAD = Dimension("Payload", units.BYTE)
STREAMS = Dimension("Streams")


# -- link -------------------------------------------------------------------


@htf.PhaseDiagnoser(Diag, name="link_diagnoser")
def diagnose_link(phase_record):
    speed, duplex = value(phase_record, "link_speed"), value(phase_record, "duplex")
    if speed is not None and (speed < 100 or duplex != "full"):
        return htf.Diagnosis(Diag.LINK_DEGRADED, f"The link came up at {speed} Mbit/s {duplex} duplex")
    return None


@htf.diagnose(diagnose_link)
@htf.measures(
    htf.Measurement("link_speed").equals(100).with_units(units.MEGABIT_PER_SECOND),
    htf.Measurement("duplex").equals("full"),
    htf.Measurement("mtu").equals(1500).with_units(units.BYTE),
    htf.Measurement("gateway_is_station").equals(True),
)
@htf.plug(pi=Pi, lan=BenchLan)
def negotiation(test, pi, lan):
    interface = "/sys/class/net/eth0"
    test.measurements.link_speed = int(pi.run(f"cat {interface}/speed"))
    test.measurements.duplex = pi.run(f"cat {interface}/duplex")
    test.measurements.mtu = int(pi.run(f"cat {interface}/mtu"))
    test.state["station"] = lan.status().ip_address
    routes = json.loads(pi.run("ip -j route show default"))
    test.measurements.gateway_is_station = [r["gateway"] for r in routes] == [test.state["station"]]


def error_counters(pi: Pi) -> dict[str, int]:
    """Every receive and transmit error counter of the port."""
    stats = json.loads(pi.run("ip -j -s link show eth0"))[0]["stats64"]
    return {f"{way}_{k}": n for way in ("rx", "tx") for k, n in stats[way].items() if k not in ("bytes", "packets")}


@htf.plug(pi=Pi)
def start_counters(test, pi):
    test.state["counters"] = error_counters(pi)


@htf.measures(
    htf.Measurement("new_port_errors")
    .with_dimensions(Dimension("Counter"))
    .with_validator(lambda points: all(n <= (10 if "dropped" in name else 0) for name, n in points))
    .doc("Errors the port counted during the traffic. A few drops are the kernel ignoring stray multicast"),
)
@htf.plug(pi=Pi)
def port_errors(test, pi):
    before = test.state["counters"]
    for name, count in error_counters(pi).items():
        if name != "rx_multicast":
            test.measurements.new_port_errors[name] = count - before.get(name, 0)


# -- latency ----------------------------------------------------------------


@htf.PhaseOptions(timeout_s=90)
@htf.measures(
    htf.Measurement("rtt_p50").with_dimensions(PAYLOAD).with_units(units.MILLISECOND),
    htf.Measurement("rtt_p99")
    .with_dimensions(PAYLOAD)
    .with_units(units.MILLISECOND)
    .with_validator(lambda points: all(ms < 5 for *_, ms in points)),
    htf.Measurement("packet_loss").in_range(maximum=1, marginal_maximum=0.2).with_units(units.PERCENT),
)
@htf.plug(pi=Pi)
def round_trip(test, pi):
    sent = received = 0
    for payload in (56, 512, 1472):
        result = parse.ping(pi.run(f"ping -c 100 -i 0.05 -s {payload} {test.state['station']}", check=False))
        sent, received = sent + result.sent, received + result.received
        if result.rtt_ms:
            test.measurements.rtt_p50[payload] = parse.percentile(result.rtt_ms, 50)
            test.measurements.rtt_p99[payload] = parse.percentile(result.rtt_ms, 99)
    test.measurements.packet_loss = round(100 * (sent - received) / sent, 2)


@htf.measures(
    htf.Measurement("largest_payload").equals(1472).with_units(units.BYTE).doc("1500 less 28 bytes of IP and ICMP"),
)
@htf.plug(pi=Pi)
def path_mtu(test, pi):
    """The largest packet that crosses unfragmented, found by bisection."""
    low, high = 1000, 1600
    while low + 1 < high:
        middle = (low + high) // 2
        output = pi.run(f"ping -M do -c 2 -i 0.1 -W 1 -s {middle} {test.state['station']} 2>&1", check=False)
        if parse.ping(output).received:
            low = middle
        else:
            high = middle
    test.measurements.largest_payload = low


# -- throughput -------------------------------------------------------------


@htf.PhaseOptions(timeout_s=30)
@htf.plug(pi=Pi)
def start_agent(test, pi):
    """Serves transfers from the Pi. Closing the channel does not stop it, so stop_agent does."""
    channel = pi.start(f"echo $$; exec {pi.agent('serve', PORT)}")
    channel.settimeout(20)
    output = b""
    while b"listening" not in output:
        data = channel.recv(1024)
        if not data:
            raise RuntimeError(f"the agent did not start: {channel.recv_stderr(2000).decode()}")
        output += data
    test.state["agent_pid"], test.state["agent"] = int(output.split()[0]), channel


@htf.plug(pi=Pi)
def stop_agent(test, pi):
    if "agent_pid" in test.state:
        pi.run(f"kill {test.state['agent_pid']}", check=False)


def transfer(host: str, op: str, size: int, path: str | None = None, data: bytes = bytes(MIB)) -> dict:
    """One transfer of `size` bytes with the agent. Returns its reply."""
    with socket.create_connection((host, PORT), timeout=60) as sock, sock.makefile("rb") as reader:
        sock.sendall(json.dumps({"op": op, "bytes": size, "path": path}).encode() + b"\n")
        if op == "source":
            left = size
            while left and (got := len(reader.read1(MIB))):
                left -= got
            if left:
                raise ConnectionError(f"the Pi stopped with {left} bytes to send")
            return {}
        for _ in range(size // len(data)):
            sock.sendall(data)
        return json.loads(reader.readline())


def rate_mbit(host: str, op: str, streams: int, size: int) -> float:
    """Mbit/s over all the streams together."""
    failures: list[Exception] = []

    def one() -> None:
        try:
            transfer(host, op, size // streams)
        except Exception as err:
            failures.append(err)

    threads = [threading.Thread(target=one) for _ in range(streams)]
    start = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if failures:
        raise failures[0]
    return round(size * 8 / (time.monotonic() - start) / 1e6, 2)


@htf.PhaseOptions(name="throughput_{direction}", timeout_s=180, repeat_limit=2, repeat_on_measurement_fail=True)
@htf.measures(
    htf.Measurement("goodput")
    .with_dimensions(STREAMS)
    .with_units(units.MEGABIT_PER_SECOND)
    .with_validator(lambda points: all(mbit >= 80 for *_, mbit in points))
    .doc("The link carries at most 94.9 Mbit/s of TCP data"),
)
@htf.plug(pi=Pi)
def throughput(test, pi, direction, megabytes):
    for streams in (1, 2, 4):
        op = {"to_pi": "sink", "from_pi": "source"}[direction]
        test.measurements.goodput[streams] = rate_mbit(pi.host, op, streams, megabytes * MIB)


# -- link recovery ----------------------------------------------------------


@htf.PhaseOptions(timeout_s=150)
@htf.measures(
    htf.Measurement("station_saw_link_drop").equals(True),
    htf.Measurement("link_back").in_range(maximum=15, marginal_maximum=8).with_units(units.SECOND),
    htf.Measurement("ssh_back").in_range(maximum=60, marginal_maximum=30).with_units(units.SECOND),
    htf.Measurement("address_kept").equals(True),
)
@htf.plug(console=Console, pi=Pi, lan=BenchLan)
def link_drop(test, console, pi, lan):
    """Drops the link from the console, the one way in that survives it, and times the recovery."""
    pi.close()
    # One background command takes the port down and up, so a lost console cannot leave it down.
    console.run("(sleep 1; ip link set eth0 down; sleep 5; ip link set eth0 up) >/dev/null 2>&1 &", sudo=True)
    try:
        wait_until(lambda: not lan.status().link_up, 6, "the Station to see the link drop")
        test.measurements.station_saw_link_drop = True
    except TimeoutError:
        test.measurements.station_saw_link_drop = False
    time.sleep(1)
    wait_until(lambda: console.run("cat /sys/class/net/eth0/flags") in ("0x1003", "0x1103"), 15, "the port to come up")
    up = time.monotonic()
    wait_until(lambda: lan.status().link_up, 60, "the link")
    test.measurements.link_back = round(time.monotonic() - up, 2)
    wait_until(pi.answers, 90, "SSH after the link drop")
    test.measurements.ssh_back = round(time.monotonic() - up, 2)
    lease = lan.lease()
    test.measurements.address_kept = lease is not None and lease.ip_address == test.state["host"]
    pi.connect(pi.host)


@htf.PhaseOptions(timeout_s=60)
@htf.plug(console=Console)
def restore_link(test, console):
    console.run("ip link set eth0 up", sudo=True)


# -- SD card ----------------------------------------------------------------


@htf.PhaseDiagnoser(Diag, name="card_diagnoser")
def diagnose_card(phase_record):
    if phase_record.outcome is not None and phase_record.outcome.name == "FAIL":
        return htf.Diagnosis(Diag.SLOW_CARD, "The SD card is slower than the limits")
    return None


@htf.measures(
    htf.Measurement("card_name").with_validator(bool),
    htf.Measurement("card_serial").with_validator(bool),
    htf.Measurement("card_made").matches_regex(r"^\d\d/20\d\d$"),
    htf.Measurement("bus_width").equals(4).with_units(units.BIT),
    htf.Measurement("bus_clock").in_range(minimum=45, maximum=50.1).with_units(units.MEGAHERTZ),
    htf.Measurement("free_space").in_range(minimum=1024).with_units(units.MEBIBYTE),
)
@htf.plug(pi=Pi)
def card_identity(test, pi):
    device = "/sys/block/mmcblk0/device"
    test.measurements.card_name = pi.run(f"cat {device}/name")
    test.measurements.card_serial = pi.run(f"cat {device}/serial")
    test.measurements.card_made = pi.run(f"cat {device}/date")
    ios = pi.run("cat /sys/kernel/debug/mmc0/ios", sudo=True)
    test.measurements.bus_width = 1 << int(re.search(r"bus width:\s*(\d+)", ios)[1])
    test.measurements.bus_clock = int(re.search(r"actual clock:\s*(\d+)", ios)[1]) / 1e6
    test.measurements.free_space = int(pi.run("df -m --output=avail $HOME | tail -1"))


def dd_rate(output: str) -> float:
    """MB/s from the byte count and the seconds of dd's last line."""
    copied, seconds = re.search(r"(\d+) bytes .* copied, ([\d.]+) s", output).groups()
    return round(int(copied) / float(seconds) / 1e6, 2)


@htf.PhaseOptions(timeout_s=600)
@htf.diagnose(diagnose_card)
@htf.measures(
    htf.Measurement("card_write")
    .with_dimensions(Dimension("Block", units.KIBIBYTE))
    .with_units(units.MEGABYTE_PER_SECOND)
    .with_validator(lambda points: all(rate >= 10 for block, rate in points if block >= 1024))
    .doc("A Class 10 card writes at least 10 MB/s in large blocks"),
    htf.Measurement("card_read")
    .with_dimensions(Dimension("Block", units.KIBIBYTE))
    .with_units(units.MEGABYTE_PER_SECOND)
    .with_validator(lambda points: all(rate >= 15 for block, rate in points if block >= 1024)),
)
@htf.plug(pi=Pi)
def sequential(test, pi):
    """Direct I/O, so the numbers are the card's and not the page cache's."""
    for block in (64, 1024, 4096):
        count = CARD_MB * 1024 // block
        write = pi.run(
            f"dd if=/dev/zero of={CARD_FILE} bs={block}K count={count} oflag=direct conv=fsync 2>&1", timeout_s=120
        )
        read = pi.run(f"dd if={CARD_FILE} of=/dev/null bs={block}K iflag=direct 2>&1", timeout_s=120)
        test.measurements.card_write[block] = dd_rate(write)
        test.measurements.card_read[block] = dd_rate(read)


@htf.PhaseOptions(timeout_s=90)
@htf.diagnose(diagnose_card)
@htf.measures(
    htf.Measurement("random_read_p50").in_range(maximum=5, marginal_maximum=2).with_units(units.MILLISECOND),
    htf.Measurement("random_read_p99").in_range(maximum=50, marginal_maximum=10).with_units(units.MILLISECOND),
    htf.Measurement("random_read_rate").in_range(minimum=200, marginal_minimum=500).doc("4 KiB reads a second"),
)
@htf.plug(pi=Pi)
def random_reads(test, pi):
    latencies = json.loads(pi.run(pi.agent("random-read", CARD_FILE, 2000), timeout_s=80))["latency_ms"]
    test.measurements.random_read_p50 = parse.percentile(latencies, 50)
    test.measurements.random_read_p99 = parse.percentile(latencies, 99)
    test.measurements.random_read_rate = round(1000 * len(latencies) / sum(latencies))


# -- network to card --------------------------------------------------------


@htf.PhaseOptions(timeout_s=180)
@htf.measures(
    htf.Measurement("received_digest_correct").equals(True),
    htf.Measurement("stored_digest_correct").equals(True).doc("Read back from the card, with the page cache dropped"),
    htf.Measurement("network_to_card").in_range(minimum=5, marginal_minimum=6.5).with_units(units.MEGABYTE_PER_SECOND),
)
@htf.plug(pi=Pi)
def stream_to_card(test, pi):
    """What an over-the-air update does: receive an image, write it, and verify what the card holds."""
    data = os.urandom(MIB)
    digest = hashlib.sha256()
    for _ in range(CARD_MB):
        digest.update(data)
    expected = digest.hexdigest()
    path = f"{pi.run('echo $HOME')}/{CARD_FILE}"
    start = time.monotonic()
    reply = transfer(pi.host, "store", CARD_MB * MIB, path, data)
    test.measurements.network_to_card = round(CARD_MB * MIB / (time.monotonic() - start) / 1e6, 2)
    test.measurements.received_digest_correct = reply["sha256"] == expected
    pi.run("sync; echo 3 > /proc/sys/vm/drop_caches", sudo=True)
    test.measurements.stored_digest_correct = pi.run(f"sha256sum {path}", timeout_s=90).split()[0] == expected


@htf.measures(
    htf.Measurement("card_errors").equals(0).doc("Card and file system errors the kernel logged since boot"),
)
@htf.plug(pi=Pi)
def card_errors(test, pi):
    log = pi.run("dmesg | grep -iE 'mmc0:.*(error|timeout|crc)|I/O error|EXT4-fs error' || true", sudo=True)
    test.measurements.card_errors = len(log.splitlines())
    if log:
        test.attach("card-errors.txt", log.encode(), mimetype="text/plain")


@htf.plug(pi=Pi)
def remove_card_file(test, pi):
    pi.run(f"rm -f {CARD_FILE}")


# -- follow-ups -------------------------------------------------------------


@htf.plug(pi=Pi)
def link_detail(test, pi):
    """Runs only after a degraded link."""
    test.attach("ethtool.txt", pi.run("ethtool eth0", sudo=True).encode(), mimetype="text/plain")
    log = pi.run("dmesg | grep eth0 || true", sudo=True)
    test.attach("link-events.txt", log.encode(), mimetype="text/plain")


@htf.plug(pi=Pi)
def card_detail(test, pi):
    """Runs only after a slow card."""
    registers = pi.run("grep -H . /sys/block/mmcblk0/device/{cid,csd,scr,ssr,fwrev,hwrev} 2>/dev/null || true")
    test.attach("card-registers.txt", registers.encode(), mimetype="text/plain")


def build(megabytes: int) -> htf.Test:
    return htf.Test(
        htf.PhaseGroup(
            name="Raspberry Pi 2",
            setup=[bench_ready, open_ssh],
            main=[
                htf.PhaseGroup(
                    name="Ethernet",
                    setup=[start_agent],
                    main=[
                        negotiation,
                        htf.BranchSequence(
                            htf.DiagnosisCondition.on_all(Diag.LINK_DEGRADED), link_detail, name="Link detail"
                        ),
                        start_counters,
                        htf.Subtest("Latency", round_trip, path_mtu),
                        htf.Subtest(
                            "Throughput",
                            throughput.with_args(direction="to_pi", megabytes=megabytes),
                            throughput.with_args(direction="from_pi", megabytes=megabytes),
                        ),
                        port_errors,
                        htf.PhaseGroup(
                            name="Link recovery",
                            setup=[open_console],
                            main=[link_drop],
                            teardown=[restore_link, close_console],
                        ),
                    ],
                    teardown=[stop_agent],
                ),
                htf.PhaseGroup(
                    name="SD card",
                    main=[
                        card_identity,
                        htf.Subtest("Performance", sequential, random_reads),
                        htf.BranchSequence(
                            htf.DiagnosisCondition.on_all(Diag.SLOW_CARD), card_detail, name="Card detail"
                        ),
                        htf.PhaseGroup(
                            name="Network to card",
                            setup=[start_agent],
                            main=[stream_to_card],
                            teardown=[stop_agent],
                        ),
                        card_errors,
                    ],
                    teardown=[remove_card_file],
                ),
                power_health,
            ],
            teardown=[restore_board],
        ),
        test_name="rpi-network-storage",
    )


if __name__ == "__main__":
    main(build(megabytes=int(os.environ.get("RPI_TRANSFER_MB", "64"))))
