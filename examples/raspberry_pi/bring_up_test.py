"""Board bring-up: is this the right board, is its header sound, and does it boot every time?

The console records each boot from the kernel's first line to the login
prompt, which no network tool can see. See rpi-bring-up.yaml.
"""

from __future__ import annotations

import os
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
from rpi_plugs import BenchLan, Console, Pi, wait_until

SLOW_BOOT_S = int(os.environ.get("RPI_SLOW_BOOT_S", "60"))

# GPIO2 and GPIO3 have 1.8 kOhm pull-ups on the board, and GPIO14 and GPIO15 are the console.
FREE_PINS = [*range(4, 14), *range(16, 28)]
PULLED_UP_PINS = [2, 3]
CONSOLE_PINS = [14, 15]

GPIO_PIN = Dimension("GPIO")


# -- identity ---------------------------------------------------------------


@htf.PhaseDiagnoser(Diag, name="board_diagnoser")
def diagnose_board(phase_record):
    if phase_record.outcome is not None and phase_record.outcome.name == "FAIL":
        return htf.Diagnosis(Diag.WRONG_BOARD, "The board is not the Unit the Station holds", is_failure=True)
    return None


@htf.diagnose(diagnose_board)
@htf.measures(
    htf.Measurement("model").equals("2B"),
    htf.Measurement("soc").equals("BCM2836"),
    htf.Measurement("ram").equals(1024).with_units(units.MEBIBYTE),
    htf.Measurement("serial_matches_unit").equals(True),
    htf.Measurement("board_code_matches_unit").equals(True),
)
@htf.plug(console=Console)
def board_identity(test, console):
    """Reads the fuses over the console, so it works on a board with no network."""
    cpuinfo = console.run("grep -E '^(Serial|Revision)' /proc/cpuinfo")
    fields = {k.strip(): v.strip() for k, _, v in (line.partition(":") for line in cpuinfo.splitlines())}
    board = parse.board_revision(fields["Revision"])
    test.logger.info("Board %s revision %s, serial %s", board.model, board.revision, fields["Serial"])
    test.measurements.model = board.model
    test.measurements.soc = board.soc
    test.measurements.ram = board.ram_mb
    test.measurements.serial_matches_unit = fields["Serial"] == os.environ.get("MIMICK_UNIT_SERIAL")
    test.measurements.board_code_matches_unit = fields["Revision"] == os.environ.get("MIMICK_UNIT_BOARD_CODE")


@htf.measures(
    htf.Measurement("lease_mac_matches").equals(True).doc("The Station's lease, the Pi's port and the Unit agree"),
    htf.Measurement("hostname").with_validator(bool),
)
@htf.plug(console=Console, lan=BenchLan)
def network_identity(test, console, lan):
    """Proves that the console and the Ethernet cable go to the same board."""
    mac = console.run("cat /sys/class/net/eth0/address")
    lease = lan.lease()
    test.measurements.lease_mac_matches = (
        lease is not None and mac == lease.mac_address.lower() == os.environ.get("MIMICK_UNIT_MAC", mac).lower()
    )
    test.measurements.hostname = console.run("hostname")


@htf.measures(
    htf.Measurement("os_release").matches_regex(r"^(Raspbian|Debian) GNU/Linux 1[23]"),
    htf.Measurement("kernel").matches_regex(r"^6\.\d+"),
    htf.Measurement("firmware_date").with_validator(bool),
)
@htf.plug(pi=Pi)
def software_identity(test, pi):
    test.measurements.os_release = pi.run('. /etc/os-release && echo "$PRETTY_NAME"')
    test.measurements.kernel = pi.run("uname -r")
    version = pi.run("vcgencmd version")
    test.measurements.firmware_date = version.splitlines()[0].strip()
    config = pi.run("cat /boot/firmware/config.txt /boot/firmware/cmdline.txt")
    test.attach("boot-config.txt", config.encode(), mimetype="text/plain")


# -- GPIO header ------------------------------------------------------------


def read_pins(pi: Pi, pins: list[int], pulls: dict[int, str]) -> dict[int, int]:
    """Sets each pin's pull, lets the levels settle, then reads them all."""
    commands = [f"pinctrl set {pin} ip {pull}" for pin, pull in pulls.items()]
    listing = ",".join(map(str, pins))
    levels = pi.run("; ".join([*commands, "sleep 0.05", f"pinctrl lev {listing}"])).split()
    return dict(zip(pins, map(int, levels), strict=True))


@htf.PhaseDiagnoser(Diag, name="header_diagnoser")
def diagnose_header(phase_record):
    if phase_record.outcome is not None and phase_record.outcome.name == "FAIL":
        return htf.Diagnosis(Diag.HEADER_FAULT, "A header pin did not follow its pull resistor")
    return None


def all_equal(expected: int):
    return lambda points: all(level == expected for *_, level in points)


@htf.diagnose(diagnose_header)
@htf.measures(
    htf.Measurement("pulled_up_level").with_dimensions(GPIO_PIN).with_validator(all_equal(1)),
    htf.Measurement("pulled_down_level").with_dimensions(GPIO_PIN).with_validator(all_equal(0)),
)
@htf.plug(pi=Pi)
def stuck_pins(test, pi):
    """Every free pin follows its internal pull, so none is shorted to ground or a rail.
    The pins stay inputs, which is safe whatever is wired to the header."""
    for pin, level in read_pins(pi, FREE_PINS, dict.fromkeys(FREE_PINS, "pu")).items():
        test.measurements.pulled_up_level[pin] = level
    for pin, level in read_pins(pi, FREE_PINS, dict.fromkeys(FREE_PINS, "pd")).items():
        test.measurements.pulled_down_level[pin] = level


@htf.diagnose(diagnose_header)
@htf.PhaseOptions(name="checkerboard_{high}_high")
@htf.measures(
    htf.Measurement("wrong_level").with_dimensions(GPIO_PIN).with_validator(all_equal(0)).doc("1 where a pin was wrong")
)
@htf.plug(pi=Pi)
def checkerboard(test, pi, high):
    """Neighbours pull opposite ways, so a bridge between two pins moves one of them."""
    up = {pin: (pin % 2 == 0) == (high == "even") for pin in FREE_PINS}
    levels = read_pins(pi, FREE_PINS, {pin: "pu" if is_up else "pd" for pin, is_up in up.items()})
    for pin, level in levels.items():
        test.measurements.wrong_level[pin] = int(level != up[pin])


@htf.diagnose(diagnose_header)
@htf.measures(
    htf.Measurement("i2c_pull_up_level").with_dimensions(GPIO_PIN).with_validator(all_equal(1)),
    htf.Measurement("console_pins_function")
    .with_dimensions(GPIO_PIN)
    .with_validator(lambda points: all(function in ("TXD0", "RXD0") for *_, function in points)),
)
@htf.plug(pi=Pi)
def fixed_pins(test, pi):
    """The board's own I2C pull-ups beat the internal pull-down, which proves the resistors are fitted."""
    for pin, level in read_pins(pi, PULLED_UP_PINS, dict.fromkeys(PULLED_UP_PINS, "pd")).items():
        test.measurements.i2c_pull_up_level[pin] = level
    for pin in CONSOLE_PINS:
        test.measurements.console_pins_function[pin] = pi.run(f"pinctrl get {pin}").rpartition("= ")[2]


@htf.plug(pi=Pi)
def restore_header(test, pi):
    """The SoC's reset state: GPIO0 to 8 pull up, the rest pull down."""
    pins = [*PULLED_UP_PINS, *FREE_PINS]
    read_pins(pi, pins, {pin: "pu" if pin <= 8 else "pd" for pin in pins})


# -- reboots ----------------------------------------------------------------


@htf.PhaseDiagnoser(Diag, name="boot_diagnoser")
def diagnose_boot(phase_record):
    boot = value(phase_record, "login_prompt")
    if boot is not None and boot > SLOW_BOOT_S:
        return htf.Diagnosis(Diag.SLOW_BOOT, f"The login prompt took {boot:.0f} s")
    return None


@htf.PhaseOptions(timeout_s=240)
@htf.diagnose(diagnose_boot)
@htf.measures(
    htf.Measurement("shutdown").in_range(maximum=45, marginal_maximum=30).with_units(units.SECOND),
    htf.Measurement("login_prompt")
    .in_range(maximum=120, marginal_maximum=SLOW_BOOT_S)
    .with_units(units.SECOND)
    .doc("From the kernel's first line to the login prompt, on the console"),
    htf.Measurement("ssh_ready").in_range(maximum=150).with_units(units.SECOND),
    htf.Measurement("boot_id_changed").equals(True).doc("Proof that the Pi really restarted"),
    htf.Measurement("kernel_panics").equals(0),
)
@htf.plug(console=Console, pi=Pi)
def reboot(test, console, pi, cycle):
    """Reboots over SSH and watches the console, which keeps printing while the network is down."""
    before = pi.run("cat /proc/sys/kernel/random/boot_id")
    with console.capture() as capture:
        asked = time.time()
        pi.start("systemctl reboot", sudo=True)
        try:
            kernel = capture.wait_for(r"Booting Linux on physical CPU", 90)
            # The capture keeps its own times, so waiting for SSH first hides nothing.
            wait_until(pi.answers, 150, "SSH after the reboot", every_s=0.25)
            ssh = time.time()
            login = capture.wait_for(r"login: ", 150)
        finally:
            test.attach(f"console-boot-{cycle}.log", capture.text.encode(), mimetype="text/plain")
        log = capture.text
    pi.close()
    test.measurements.shutdown = round(kernel - asked, 2)
    test.measurements.ssh_ready = round(ssh - kernel, 2)
    test.measurements.login_prompt = round(login - kernel, 2)
    test.measurements.boot_id_changed = pi.run("cat /proc/sys/kernel/random/boot_id") != before
    test.measurements.kernel_panics = log.count("Kernel panic") + log.count("Oops")
    test.state.setdefault("boots", []).append(login - kernel)
    test.state["boot_log"] = log


@htf.measures(
    htf.Measurement("milestone")
    .with_dimensions(Dimension("Milestone"))
    .with_units(units.SECOND)
    .with_validator(lambda points: len(points) == len(parse.BOOT_MILESTONES))
    .doc("Kernel time at each landmark of the console log")
)
def boot_milestones(test):
    reached = parse.boot_milestones(test.state["boot_log"])
    for name, seconds in reached.items():
        test.measurements.milestone[name] = seconds
    for name in parse.BOOT_MILESTONES.keys() - reached.keys():
        test.logger.warning("The console log has no %s line", name)


@htf.PhaseOptions(timeout_s=120)
@htf.measures(
    htf.Measurement("failed_units").equals(0),
    htf.Measurement("userspace_startup").in_range(maximum=120, marginal_maximum=60).with_units(units.SECOND),
    htf.Measurement("clock_error").in_range(-2, 2).with_units(units.SECOND).doc("The Pi has no RTC: NTP set this"),
)
@htf.plug(pi=Pi)
def services(test, pi):
    """Waits for systemd to finish, then checks what it started."""
    pi.run("systemctl is-system-running --wait", timeout_s=100, check=False)
    failed = pi.run("systemctl --failed --no-legend --plain")
    test.measurements.failed_units = len(failed.splitlines())
    if failed:
        test.logger.error("Failed units: %s", failed)
    test.measurements.userspace_startup = parse.startup_seconds(pi.run("systemd-analyze"))["userspace"]
    wait_until(lambda: pi.run("timedatectl show -P NTPSynchronized") == "yes", 60, "NTP", every_s=2)
    start = time.time()
    board = float(pi.run("date +%s.%N"))
    test.measurements.clock_error = round(board - (start + time.time()) / 2, 3)


@htf.measures(
    htf.Measurement("boot_spread")
    .in_range(maximum=15, marginal_maximum=8)
    .with_units(units.SECOND)
    .doc("The slowest boot less the fastest"),
)
def boot_repeatability(test):
    boots = test.state["boots"]
    test.logger.info("Boots took %s s", ", ".join(f"{x:.1f}" for x in boots))
    test.measurements.boot_spread = round(max(boots) - min(boots), 2)


@htf.PhaseOptions(timeout_s=90)
@htf.plug(pi=Pi)
def explain_slow_boot(test, pi):
    """Runs only after a slow boot: which services took the time."""
    blame = pi.run("systemd-analyze blame --no-pager")
    test.logger.info("Slowest: %s", "; ".join(line.strip() for line in blame.splitlines()[:5]))
    test.attach("systemd-blame.txt", blame.encode(), mimetype="text/plain")
    test.attach("boot-plot.svg", pi.run("systemd-analyze plot").encode(), mimetype="image/svg+xml")


def build(cycles: int) -> htf.Test:
    boots = [
        htf.Subtest(f"Boot {n}", reboot.with_args(cycle=n), boot_milestones, services, power_health)
        for n in range(1, cycles + 1)
    ]
    return htf.Test(
        htf.PhaseGroup(
            name="Raspberry Pi 2",
            setup=[bench_ready, open_ssh],
            main=[
                htf.PhaseGroup(
                    name="Identity",
                    setup=[open_console],
                    main=[board_identity, network_identity, software_identity],
                    teardown=[close_console],
                ),
                # Every later result would be recorded against the wrong Unit.
                htf.DiagnosisCheckpoint("Right board", htf.DiagnosisCondition.on_all(Diag.WRONG_BOARD)),
                htf.PhaseGroup(
                    name="GPIO header",
                    main=[
                        stuck_pins,
                        htf.PhaseSequence(
                            name="Adjacent pins", nodes=[checkerboard.with_args(high=x) for x in ("even", "odd")]
                        ),
                        fixed_pins,
                    ],
                    teardown=[restore_header],
                ),
                # A board that failed so far needs a person, not another reboot.
                htf.PhaseFailureCheckpoint.all_previous("Fit to reboot"),
                htf.PhaseSequence(name="Reboot endurance", nodes=[*boots, boot_repeatability]),
                htf.BranchSequence(
                    htf.DiagnosisCondition.on_all(Diag.SLOW_BOOT), explain_slow_boot, name="Slow boot detail"
                ),
            ],
            teardown=[restore_board],
        ),
        test_name="rpi-bring-up",
    )


if __name__ == "__main__":
    main(build(cycles=int(os.environ.get("RPI_BOOT_CYCLES", "3"))))
