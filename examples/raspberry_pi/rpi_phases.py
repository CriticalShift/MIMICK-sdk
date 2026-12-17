"""Phases and diagnoses that the three Raspberry Pi tests share."""

from __future__ import annotations

import sys

import openhtf as htf
import rpi_parse as parse
from openhtf.util import units
from rpi_plugs import BenchLan, Console, Pi, wait_until

from mimick import openhtf as mimick_htf
from mimick.appliance.v1 import uart_pb2


class Diag(htf.DiagResultEnum):
    """Each code is described in the manifests' `diagnoses`."""

    WRONG_BOARD = "wrong_board"
    HEADER_FAULT = "header_fault"
    SLOW_BOOT = "slow_boot"
    UNDER_VOLTAGE = "under_voltage"
    THERMAL_LIMIT = "thermal_limit"
    LINK_DEGRADED = "link_degraded"
    SLOW_CARD = "slow_card"


def value(phase_record, name: str):
    """A measurement's value, or None when the phase did not record it."""
    measured = phase_record.measurements[name].measured_value
    return measured.value if measured.is_value_set else None


@htf.measures(
    htf.Measurement("console_baud").equals(115200).doc("The Station's UART speed"),
    htf.Measurement("bench_link_up").equals(True),
    htf.Measurement("lease_address").with_validator(bool).doc("What the Station's DHCP server gave the Pi"),
)
@htf.plug(console=Console, lan=BenchLan)
def bench_ready(test, console, lan):
    """The Station's side first, so a bench fault is not reported as a board fault."""
    config = console.config()
    test.measurements.console_baud = config.baud_rate
    if config.parity != uart_pb2.UART_PARITY_NONE or config.data_bits != 8:
        test.logger.warning("The console UART is not 8N1: %s", config)
    status = lan.status()
    test.measurements.bench_link_up = status.link_up
    lease = wait_until(lan.lease, 30, "the Pi's DHCP lease")
    test.measurements.lease_address = test.state["host"] = lease.ip_address
    test.logger.info("%s (%s) is at %s", lease.hostname, lease.mac_address, lease.ip_address)


@htf.PhaseOptions(timeout_s=90)
@htf.plug(console=Console)
def open_console(test, console):
    console.login()
    test.logger.info("Logged in on the console: %s", console.run("uname -srm"))


@htf.PhaseOptions(timeout_s=60)
@htf.plug(pi=Pi)
def open_ssh(test, pi):
    """Connects, and clears up after a run that was killed before its teardown."""
    pi.connect(test.state["host"])
    if found := pi.leftovers():
        test.logger.warning("An earlier run left %s", ", ".join(found))
    pi.restore()


@htf.PhaseOptions(timeout_s=120)
@htf.measures(
    htf.Measurement("left_behind").equals("").doc("Changes the test made to the board and did not undo"),
    htf.Measurement("system_state").equals("running").doc("systemd calls a board with a failed service degraded"),
)
@htf.plug(pi=Pi)
def restore_board(test, pi):
    """The last teardown of every test: the Unit leaves the bench as it came."""
    pi.restore()
    test.measurements.left_behind = ", ".join(pi.leftovers())
    test.measurements.system_state = pi.run("systemctl is-system-running", check=False)


@htf.PhaseOptions(timeout_s=60)
@htf.plug(console=Console)
def close_console(test, console):
    console.logout()


@htf.PhaseDiagnoser(Diag, name="power_diagnoser")
def diagnose_power(phase_record):
    flags = int(value(phase_record, "throttle_flags") or "0", 16)
    found = []
    if flags & parse.UNDER_VOLTAGE:
        found.append(htf.Diagnosis(Diag.UNDER_VOLTAGE, "The 5 V supply dropped below 4.63 V"))
    if flags & parse.THERMAL:
        found.append(htf.Diagnosis(Diag.THERMAL_LIMIT, "The SoC reached its temperature limit"))
    return found or None


@htf.diagnose(diagnose_power)
@htf.measures(
    htf.Measurement("soc_temperature")
    .in_range(5, 80, marginal_minimum=10, marginal_maximum=70)
    .with_units(units.DEGREE_CELSIUS),
    htf.Measurement("throttle_flags").equals("0x0").doc("vcgencmd get_throttled, which latches until a reboot"),
)
@htf.plug(pi=Pi)
def power_health(test, pi):
    """The firmware's own record of brownouts and throttling since the last boot."""
    flags = parse.throttle_flags(pi.run("vcgencmd get_throttled"))
    test.measurements.throttle_flags = hex(flags)
    test.measurements.soc_temperature = parse.vcgencmd_value(pi.run("vcgencmd measure_temp"))
    for reason in parse.throttle_reasons(flags):
        test.logger.warning("Firmware reports %s", reason)


def main(test: htf.Test) -> None:
    """Runs a test as a Runbook's command."""
    sys.exit(0 if mimick_htf.execute(test) else 1)
