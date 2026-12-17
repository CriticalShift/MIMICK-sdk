"""Compute, power and thermal: does the SoC clock, compute and cool as it should?

Every core checks its arithmetic against an answer the bench worked out, and
the soak shows the heating and cooling curves. See rpi-compute-thermal.yaml.
"""

from __future__ import annotations

import hashlib
import json
import os
import time

import openhtf as htf
import rpi_parse as parse
from openhtf.core.measurements import Dimension
from openhtf.util import units
from rpi_phases import Diag, bench_ready, close_console, main, open_console, open_ssh, power_health, restore_board
from rpi_plugs import GOVERNOR, GOVERNOR_TIMER, Console, Pi

CORES = 4
CLOCKS_MHZ = [600, 700, 800, 900]
CPUFREQ = "/sys/devices/system/cpu/cpu0/cpufreq"
SAMPLE_S = 2
# The sensor moves in steps of half a degree, so a slope over less time is mostly noise.
SLOPE_S = 60
# Before this, the board is still warming up at the start of the slope.
SHORTEST_SOAK_S = 90
IDLE_LOAD = 0.5

ELAPSED = Dimension("Elapsed", units.SECOND)
SET_CLOCK = Dimension("Set clock", units.MEGAHERTZ)


def temperature(pi: Pi) -> float:
    return parse.vcgencmd_value(pi.run("vcgencmd measure_temp"))


def clock_mhz(pi: Pi) -> float:
    return parse.vcgencmd_value(pi.run("vcgencmd measure_clock arm")) / 1e6


def sha_rate(pi: Pi, core: int | None = None, seconds: int = 2) -> float:
    """SHA-256 throughput in MB/s, on one core or on all of them."""
    where = f"-multi {CORES}" if core is None else ""
    pin = "" if core is None else f"taskset -c {core} "
    return parse.openssl_rate(pi.run(f"{pin}openssl speed {where} -seconds {seconds} -bytes 16384 sha256 2>/dev/null"))


# -- idle -------------------------------------------------------------------


@htf.PhaseOptions(timeout_s=300)
@htf.measures(
    htf.Measurement("settling_time").in_range(maximum=240, marginal_maximum=180).with_units(units.SECOND),
    htf.Measurement("idle_load").in_range(maximum=IDLE_LOAD).doc("The one-minute load average"),
)
@htf.plug(pi=Pi)
def settle(test, pi):
    """Waits for the board to go idle. The load average takes minutes to forget a boot or an earlier test."""
    start = time.monotonic()
    while (load := float(pi.run("cut -d' ' -f1 /proc/loadavg"))) > IDLE_LOAD and time.monotonic() - start <= 240:
        time.sleep(SAMPLE_S)
    test.measurements.settling_time = round(time.monotonic() - start, 1)
    test.measurements.idle_load = load


@htf.measures(
    htf.Measurement("idle_temperature")
    .in_range(5, 60, marginal_minimum=10, marginal_maximum=50)
    .with_units(units.DEGREE_CELSIUS),
    htf.Measurement("sdram_voltage").in_range(1.14, 1.3).with_units(units.VOLT),
)
@htf.plug(pi=Pi)
def idle_baseline(test, pi):
    test.state["idle_c"] = test.measurements.idle_temperature = temperature(pi)
    test.measurements.sdram_voltage = parse.vcgencmd_value(pi.run("vcgencmd measure_volts sdram_c"))


# -- clock and voltage scaling ----------------------------------------------


@htf.plug(pi=Pi)
def take_clock_control(test, pi):
    """Fixes the clock by hand. A timer on the Pi gives it back even if the run is killed."""
    pi.run(
        f"systemd-run --quiet --collect --on-active=120 --unit={GOVERNOR_TIMER}"
        f" sh -c 'echo ondemand > {GOVERNOR}' && echo userspace > {GOVERNOR}",
        sudo=True,
    )


def clocks_within(tolerance_mhz: float):
    return lambda points: all(abs(actual - wanted) <= tolerance_mhz for wanted, actual in points)


@htf.PhaseOptions(timeout_s=90)
@htf.measures(
    htf.Measurement("actual_clock")
    .with_dimensions(SET_CLOCK)
    .with_units(units.MEGAHERTZ)
    .with_validator(clocks_within(5)),
    htf.Measurement("core_voltage")
    .with_dimensions(SET_CLOCK)
    .with_units(units.VOLT)
    .with_validator(lambda points: all(1.15 <= volts <= 1.40 for *_, volts in points)),
    htf.Measurement("hash_rate").with_dimensions(SET_CLOCK).with_units(units.MEGABYTE_PER_SECOND),
    htf.Measurement("scaling_fit")
    .in_range(minimum=0.98, marginal_minimum=0.995)
    .doc("R squared of hash rate against clock. A core that does not really change speed breaks the line."),
)
@htf.plug(pi=Pi)
def clock_sweep(test, pi):
    """The firmware's clock and voltage, and the work done, at each operating point."""
    points = []
    for mhz in CLOCKS_MHZ:
        pi.run(f"echo {mhz}000 > {CPUFREQ}/scaling_setspeed", sudo=True)
        time.sleep(0.3)
        rate = sha_rate(pi, core=0)
        test.measurements.actual_clock[mhz] = clock_mhz(pi)
        test.measurements.core_voltage[mhz] = parse.vcgencmd_value(pi.run("vcgencmd measure_volts core"))
        test.measurements.hash_rate[mhz] = rate
        points.append((float(mhz), rate))
    test.measurements.scaling_fit = parse.linear_fit_r2(points)


@htf.plug(pi=Pi)
def release_clock_control(test, pi):
    pi.run(f"echo ondemand > {GOVERNOR}; systemctl stop {GOVERNOR_TIMER}.timer", sudo=True)


# -- cores ------------------------------------------------------------------


@htf.PhaseOptions(name="core_{core}", timeout_s=60)
@htf.measures(
    htf.Measurement("digest_correct").equals(True).doc("The core's SHA-256 of 32 MiB matches the bench's"),
    htf.Measurement("core_hash_rate").in_range(minimum=25, marginal_minimum=29).with_units(units.MEGABYTE_PER_SECOND),
)
@htf.plug(pi=Pi)
def core(test, pi, core):
    size = 32 << 20
    digest = pi.run(f"head -c {size} /dev/zero | taskset -c {core} sha256sum").split()[0]
    test.measurements.digest_correct = digest == hashlib.sha256(bytes(size)).hexdigest()
    rate = sha_rate(pi, core=core)
    test.measurements.core_hash_rate = rate
    test.state.setdefault("core_rates", {})[core] = rate


@htf.PhaseOptions(timeout_s=60)
@htf.measures(
    htf.Measurement("core_mismatch")
    .in_range(maximum=10, marginal_maximum=5)
    .with_units(units.PERCENT)
    .doc("The slowest core against the fastest"),
    htf.Measurement("parallel_speedup").in_range(minimum=3.5, marginal_minimum=3.8).doc("Four cores against one"),
)
@htf.plug(pi=Pi)
def core_scaling(test, pi):
    rates = test.state["core_rates"].values()
    test.measurements.core_mismatch = round(100 * (1 - min(rates) / max(rates)), 2)
    test.measurements.parallel_speedup = round(sha_rate(pi) / (sum(rates) / len(rates)), 3)


# -- memory -----------------------------------------------------------------


@htf.PhaseOptions(timeout_s=180)
@htf.measures(
    htf.Measurement("bad_blocks")
    .with_dimensions(Dimension("Pattern"))
    .with_validator(lambda points: all(bad == 0 for *_, bad in points))
    .doc("1 MiB blocks that did not read back as written"),
    htf.Measurement("memory_errors_logged").equals(0),
)
@htf.plug(pi=Pi)
def memory_patterns(test, pi, megabytes):
    errors = json.loads(pi.run(pi.agent("memory", megabytes), timeout_s=170))
    for pattern, bad in errors.items():
        test.measurements.bad_blocks[pattern] = bad
    log = pi.run("dmesg | grep -ciE 'out of memory|bad page|segfault' || true", sudo=True)
    test.measurements.memory_errors_logged = int(log)


# -- thermal soak -----------------------------------------------------------


@htf.plug(pi=Pi)
def start_load(test, pi, soak_s):
    """Loads all four cores for longer than the soak. `timeout` ends it even if the test dies.

    It is one openssl run with one block size: in a gap between two runs the
    governor drops the clock, which looks like throttling.
    """
    test.state["soak_start_c"] = temperature(pi)
    pi.run(
        f"nohup timeout {soak_s + 60} openssl speed -multi {CORES} -seconds {soak_s + 120} -bytes 16384 sha256"
        " >/dev/null 2>&1 </dev/null & echo started"
    )


def held_clock(points) -> bool:
    """The clock stayed at 900 MHz once the governor had reacted."""
    return all(mhz >= 890 for seconds, mhz in points if seconds >= SAMPLE_S)


def final_slope(curve: list[tuple[float, float]]) -> float:
    """How fast the board still warms at the end of the soak, in degrees a minute."""
    end = curve[-1][0]
    return round(60 * parse.slope([(at, celsius) for at, celsius in curve if at >= end - SLOPE_S]), 2)


@htf.PhaseOptions(timeout_s=900)
@htf.measures(
    htf.Measurement("soak_temperature")
    .with_dimensions(ELAPSED)
    .with_units(units.DEGREE_CELSIUS)
    .with_validator(lambda points: all(celsius < 80 for *_, celsius in points)),
    htf.Measurement("soak_clock").with_dimensions(ELAPSED).with_units(units.MEGAHERTZ).with_validator(held_clock),
    htf.Measurement("temperature_rise")
    .in_range(2, 35, marginal_maximum=25)
    .with_units(units.DEGREE_CELSIUS)
    .doc("No rise at all means that the load did not run"),
    htf.Measurement("final_slope")
    .in_range(maximum=4, marginal_maximum=2.5)
    .with_units(units.DEGREE_CELSIUS_PER_MINUTE)
    .doc(f"Over the last {SLOPE_S} s of the soak: near zero once the board reaches balance"),
)
@htf.plug(pi=Pi)
def soak(test, pi, soak_s):
    curve = []
    start = time.monotonic()
    while (elapsed := time.monotonic() - start) < soak_s:
        at, celsius = round(elapsed, 1), temperature(pi)
        test.measurements.soak_temperature[at] = celsius
        test.measurements.soak_clock[at] = clock_mhz(pi)
        curve.append((at, celsius))
        time.sleep(max(0.0, start + len(curve) * SAMPLE_S - time.monotonic()))
    test.state["soak_peak_c"] = max(celsius for _, celsius in curve)
    test.measurements.temperature_rise = round(test.state["soak_peak_c"] - test.state["soak_start_c"], 1)
    test.measurements.final_slope = final_slope(curve)


@htf.PhaseOptions(timeout_s=90)
@htf.measures(
    htf.Measurement("console_reply_p50").in_range(maximum=150).with_units(units.MILLISECOND),
    htf.Measurement("console_reply_worst").in_range(maximum=1000, marginal_maximum=400).with_units(units.MILLISECOND),
    htf.Measurement("console_errors").equals(0).doc("Replies that did not come back exactly as sent"),
)
@htf.plug(console=Console)
def console_under_load(test, console):
    """A busy board must still answer its serial port, or a field engineer cannot recover it."""
    replies, errors = [], 0
    for i in range(20):
        start = time.monotonic()
        answer = console.run(f"echo token-{i * 7919}")
        replies.append((time.monotonic() - start) * 1000)
        errors += answer != f"token-{i * 7919}"
    test.measurements.console_reply_p50 = parse.percentile(replies, 50)
    test.measurements.console_reply_worst = max(replies)
    test.measurements.console_errors = errors


@htf.plug(pi=Pi)
def stop_load(test, pi):
    pi.run("pkill -u $(id -u) -x timeout; pkill -u $(id -u) -x openssl; true")
    test.state["load_ended"] = time.monotonic()


@htf.PhaseOptions(timeout_s=300)
@htf.measures(
    htf.Measurement("cooldown_temperature").with_dimensions(ELAPSED).with_units(units.DEGREE_CELSIUS),
    htf.Measurement("cooling_time")
    .in_range(maximum=90, marginal_maximum=45)
    .with_units(units.SECOND)
    .doc("To lose 63% of the rise. A long time means poor contact with the air or a heat sink"),
)
@htf.plug(pi=Pi)
def cooldown(test, pi):
    target = test.state["soak_peak_c"] - 0.63 * (test.state["soak_peak_c"] - test.state["soak_start_c"])
    start = test.state["load_ended"]
    reached = None
    while (elapsed := time.monotonic() - start) < 120:
        celsius = temperature(pi)
        test.measurements.cooldown_temperature[round(elapsed, 1)] = celsius
        if reached is None and celsius <= target:
            reached = elapsed
        # A little past the target, so that the chart shows the curve flatten.
        if reached is not None and elapsed > reached + 10:
            break
        time.sleep(SAMPLE_S)
    if reached is not None:
        test.measurements.cooling_time = round(reached, 1)


# -- follow-ups -------------------------------------------------------------


@htf.plug(pi=Pi)
def power_detail(test, pi):
    """Runs only after a brownout or a thermal limit."""
    test.attach("firmware-config.txt", pi.run("vcgencmd get_config int").encode(), mimetype="text/plain")
    log = pi.run("dmesg | grep -iE 'voltage|thermal|throttl' || true", sudo=True)
    test.attach("power-events.txt", log.encode(), mimetype="text/plain")


def build(soak_s: int, memory_mb: int) -> htf.Test:
    if soak_s < SHORTEST_SOAK_S:
        raise ValueError(f"RPI_SOAK_SECONDS is {soak_s}, but the soak needs at least {SHORTEST_SOAK_S} s")
    limits = htf.DiagnosisCondition.on_any(Diag.UNDER_VOLTAGE, Diag.THERMAL_LIMIT)
    return htf.Test(
        htf.PhaseGroup(
            name="Raspberry Pi 2",
            setup=[bench_ready, open_ssh],
            main=[
                htf.Subtest("Idle", settle, idle_baseline, power_health),
                # A board that is already throttled gives meaningless numbers below.
                htf.DiagnosisCheckpoint("Power is sound", limits),
                htf.PhaseGroup(
                    name="Clock scaling",
                    setup=[take_clock_control],
                    main=[clock_sweep],
                    teardown=[release_clock_control],
                ),
                htf.Subtest(
                    "Cores",
                    htf.PhaseSequence(name="Each core", nodes=[core.with_args(core=n) for n in range(CORES)]),
                    core_scaling,
                ),
                htf.Subtest("Memory", memory_patterns.with_args(megabytes=memory_mb)),
                htf.Subtest(
                    "Thermal",
                    htf.PhaseGroup(
                        name="Soak",
                        setup=[open_console, start_load.with_args(soak_s=soak_s)],
                        main=[soak.with_args(soak_s=soak_s), console_under_load, power_health],
                        teardown=[close_console, stop_load],
                    ),
                    cooldown,
                ),
                htf.BranchSequence(limits, power_detail, name="Power detail"),
            ],
            teardown=[restore_board],
        ),
        test_name="rpi-compute-thermal",
    )


if __name__ == "__main__":
    main(
        build(
            soak_s=int(os.environ.get("RPI_SOAK_SECONDS", "120")), memory_mb=int(os.environ.get("RPI_MEMORY_MB", "256"))
        )
    )
