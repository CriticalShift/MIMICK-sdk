"""Plugs for a Raspberry Pi on a Station.

The Station reaches the Pi two ways, and the tests use each to check the other:

- `Console` is the Pi's serial console, through the Station's UART. It works
  while the network is down and while the Pi boots.
- `Pi` is a shell on the Pi over SSH, through the Station's Ethernet port.

`BenchLan` is the Station's end of the Ethernet link. Which peripherals these
are comes from the runbook's inputs, and the login from its secrets.
"""

from __future__ import annotations

import os
import queue
import re
import shlex
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import grpc
import paramiko
import rpi_agent
from openhtf import plugs

from mimick import peripherals
from mimick.appliance.v1 import common_pb2, network_pb2, network_pb2_grpc, uart_pb2, uart_pb2_grpc

CARD_FILE = ".mimick-card-test"  # in the login's home directory
GOVERNOR = "/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"
GOVERNOR_TIMER = "mimick-governor"
# Prints one line for each thing a test can leave behind. The brackets keep
# pgrep from matching the shell that runs it.
LEFTOVERS = (
    f"[ $(cat {GOVERNOR}) = ondemand ] || echo a fixed CPU clock; "
    "pgrep -f '[r]pi_agent.py' >/dev/null && echo a running agent; "
    "pgrep -x openssl >/dev/null && echo a running load; "
    f"[ -e {CARD_FILE} ] && echo a card test file; true"
)


class CommandError(RuntimeError):
    """A command on the Pi exited with an error."""


def wait_until(check, timeout_s: float, what: str, every_s: float = 0.1):
    """The first true result of check(), or TimeoutError."""
    deadline = time.monotonic() + timeout_s
    while True:
        result = check()
        if result:
            return result
        if time.monotonic() > deadline:
            raise TimeoutError(f"{what} took over {timeout_s:g} s")
        time.sleep(every_s)


class BenchLan(plugs.BasePlug):
    """The Station's network port that the Pi is plugged into."""

    def __init__(self) -> None:
        self._handle = peripherals.handle(os.environ.get("RPI_LAN", "rpi_lan.ethernet0"))
        self._network = network_pb2_grpc.NetworkServiceStub(peripherals.channel())

    def status(self) -> network_pb2.NetworkInterfaceStatus:
        return self._network.GetStatus(network_pb2.GetNetworkStatusRequest(handle=self._handle)).network

    def lease(self) -> network_pb2.DhcpLease | None:
        """The lease of the Unit's MAC address, or the only lease when the Unit records none."""
        mac = os.environ.get("MIMICK_UNIT_MAC", "").lower()
        leases = [x for x in self.status().leases if not mac or x.mac_address.lower() == mac]
        return leases[0] if len(leases) == 1 else None


class ConsoleCapture:
    """What the console prints while the capture runs, and when each part arrived.

    It uses the UART's full-duplex Stream, which passes on a prompt as soon as the
    line goes quiet. ReadStream waits for a full frame, so a prompt would not arrive.
    """

    def __init__(self, uart: uart_pb2_grpc.UartServiceStub, handle: common_pb2.PeripheralHandle) -> None:
        self._requests: queue.SimpleQueue[uart_pb2.UartStreamClientMessage | None] = queue.SimpleQueue()
        self._requests.put(uart_pb2.UartStreamClientMessage(open=uart_pb2.UartStreamOpen(handle=handle)))
        self._replies = uart.Stream(iter(self._requests.get, None))
        self._parts: list[tuple[float, str]] = []
        self._changed = threading.Condition()
        self._open = threading.Event()
        self._ended = ""
        self._reader = threading.Thread(target=self._read, name="console-capture", daemon=True)
        self._reader.start()
        if not self._open.wait(10) or self._ended:
            raise RuntimeError(f"the console stream did not open: {self._ended or 'no answer'}")

    def _read(self) -> None:
        ended = "the Station closed the console stream"
        try:
            for reply in self._replies:
                self._open.set()  # the Station sends the line settings first
                if reply.WhichOneof("msg") == "data":
                    with self._changed:
                        self._parts.append((time.time(), reply.data.decode(errors="replace")))
                        self._changed.notify_all()
        except grpc.RpcError as err:
            ended = str(err)
        with self._changed:
            self._ended = ended
            self._changed.notify_all()
        self._open.set()

    def close(self) -> None:
        """Ends the stream, which frees the console for other calls."""
        self._requests.put(None)
        self._reader.join(timeout=5)

    @property
    def text(self) -> str:
        with self._changed:
            return "".join(part for _, part in self._parts)

    def wait_for(self, pattern: str, timeout_s: float) -> float:
        """When the text first matched, in epoch seconds."""
        with self._changed:
            self._changed.wait_for(lambda: self._ended or self._matched_at(pattern) is not None, timeout_s)
            at = self._matched_at(pattern)
        if at is None:
            raise TimeoutError(f"the console did not print {pattern!r} in {timeout_s:g} s. {self._ended}")
        return at

    def _matched_at(self, pattern: str) -> float | None:
        match = re.search(pattern, "".join(part for _, part in self._parts))
        if not match:
            return None
        length = 0
        for at, part in self._parts:
            length += len(part)
            if length >= match.end():
                return at
        return None


class Console(plugs.BasePlug):
    """The Pi's serial console."""

    def __init__(self) -> None:
        self._handle = peripherals.handle(os.environ.get("RPI_CONSOLE", "rpi_console.uart0"))
        self._uart = peripherals.uart()
        self._logged_in = False

    def config(self) -> uart_pb2.UartConfig:
        return self._uart.GetConfig(uart_pb2.UartGetConfigRequest(handle=self._handle)).config

    def _exec(self, data: str, expect: str, timeout_s: float) -> str:
        reply = self._uart.Exec(
            uart_pb2.UartExecRequest(
                handle=self._handle, command=data.encode(), expect_pattern=expect, timeout_ms=int(timeout_s * 1000)
            )
        )
        output = reply.output.decode(errors="replace")
        if not reply.matched:
            raise TimeoutError(f"the console did not print {expect!r} in {timeout_s:g} s: {output[-200:]!r}")
        return output

    def _send(self, data: str) -> None:
        self._uart.Send(uart_pb2.UartSendRequest(handle=self._handle, data=data.encode()))

    def login(self) -> None:
        # Ctrl-C then Ctrl-D end a session that an earlier run left open. Ctrl-C
        # flushes the terminal's input, so a key sent right behind it is lost.
        self._send("\x03")
        time.sleep(0.3)
        self._exec("\x04", r"login: *$", 20)
        self._exec(os.environ["RPI_USER"] + "\r", r"Password: *$", 10)
        answer = self._exec(os.environ["RPI_PASSWORD"] + "\r", r"[$#] *$|Login incorrect", 30)
        if "Login incorrect" in answer:
            raise PermissionError("the console refused the RPI_USER and RPI_PASSWORD secrets")
        # A shell with no prompt, echo or line editing answers with the output alone.
        self._exec("exec env PS1=@@ sh\r", r"[\r\n]@@$", 10)
        self._exec("PS1=; stty -echo; echo rea''dy\r", r"ready\r?\n", 10)
        self._logged_in = True

    def run(self, command: str, sudo: bool = False, timeout_s: float = 15) -> str:
        """The output of a command, or CommandError."""
        line = command
        if sudo:
            # `read` takes the password from the next line, so no process list shows it.
            line = f"read -r P; printf '%s\\n' \"$P\" | sudo -S -p '' sh -c {shlex.quote(command)}"
        data = f'{line}; echo "rc"=$?\r' + (os.environ["RPI_PASSWORD"] + "\r" if sudo else "")
        output = self._exec(data, r"rc=\d+\r?\n", timeout_s)
        body, _, code = output.replace("\r", "").rpartition("rc=")
        if int(code) != 0:
            raise CommandError(f"{command!r} exited {int(code)} on the console: {body[-300:]}")
        return body.strip()

    def logout(self) -> None:
        if self._logged_in:
            self._logged_in = False
            self._exec("exit\r", r"login: *$", 15)

    @contextmanager
    def capture(self) -> Iterator[ConsoleCapture]:
        """Records the console. Nothing else can use the console meanwhile."""
        capture = ConsoleCapture(self._uart, self._handle)
        try:
            yield capture
        finally:
            capture.close()

    def tearDown(self) -> None:
        self.logout()


class Pi(plugs.BasePlug):
    """A shell on the Pi over SSH. It connects on first use, and again after a reboot."""

    agent_path = ""

    def __init__(self) -> None:
        self.host = ""
        self._ssh: paramiko.SSHClient | None = None

    def connect(self, host: str, timeout_s: float = 10) -> None:
        self.close()
        ssh = paramiko.SSHClient()
        # The Station's port goes to this one board, and a new image has new keys.
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(
            host,
            username=os.environ["RPI_USER"],
            password=os.environ["RPI_PASSWORD"],
            timeout=timeout_s,
            banner_timeout=timeout_s,
            allow_agent=False,
            look_for_keys=False,
        )
        self.host, self._ssh = host, ssh

    def close(self) -> None:
        if self._ssh is not None:
            self._ssh.close()
            self._ssh = None

    def start(self, command: str, sudo: bool = False) -> paramiko.Channel:
        """Starts a command and returns its channel. Closing the channel does not stop it."""
        if self._ssh is None:
            self.connect(self.host)
        assert self._ssh is not None
        channel = self._ssh.get_transport().open_session()  # type: ignore[union-attr]
        channel.exec_command(f"sudo -S -p '' sh -c {shlex.quote(command)}" if sudo else command)
        if sudo:
            channel.sendall((os.environ["RPI_PASSWORD"] + "\n").encode())
        channel.shutdown_write()
        return channel

    def run(self, command: str, sudo: bool = False, timeout_s: float = 30, check: bool = True) -> str:
        """The output of a command, or CommandError."""
        return self.finish(self.start(command, sudo), command, timeout_s, check)

    def finish(self, channel: paramiko.Channel, what: str, timeout_s: float = 30, check: bool = True) -> str:
        """Waits for a started command, and returns its output."""
        channel.settimeout(timeout_s)
        output = channel.makefile("rb").read().decode(errors="replace")
        errors = channel.makefile_stderr("rb").read().decode(errors="replace")
        code = channel.recv_exit_status()
        if check and code != 0:
            raise CommandError(f"{what!r} exited {code} on the Pi: {(errors or output)[-300:]}")
        return output.strip()

    def agent(self, *args: object) -> str:
        """The shell command that runs rpi_agent.py on the Pi, which it copies there first."""
        if not self.agent_path:
            if self._ssh is None:
                self.connect(self.host)
            assert self._ssh is not None
            path = self.run("mktemp -d /tmp/mimick-agent.XXXXXX") + "/rpi_agent.py"
            with self._ssh.open_sftp() as sftp:
                sftp.put(str(Path(rpi_agent.__file__)), path)
            self.agent_path = path
        return shlex.join(["python3", self.agent_path, *map(str, args)])

    def leftovers(self) -> list[str]:
        """What a test has changed on the Pi and not put back."""
        return self.run(LEFTOVERS).splitlines()

    def restore(self) -> None:
        """Puts back everything the tests change, whatever state a run left it in."""
        self.run("pkill -x timeout; pkill -x openssl; pkill -f '[r]pi_agent.py'; true")
        self.run(f"rm -rf {CARD_FILE} /tmp/mimick-agent.*")
        self.agent_path = ""
        self.run(f"systemctl stop {GOVERNOR_TIMER}.timer 2>/dev/null; echo ondemand > {GOVERNOR}", sudo=True)

    def answers(self) -> bool:
        """Whether the SSH server sends its banner."""
        try:
            with socket.create_connection((self.host, 22), timeout=1) as sock:
                return sock.recv(4) == b"SSH-"
        except OSError:
            return False

    def tearDown(self) -> None:
        if self._ssh is not None and self.agent_path:
            self.run(f"rm -rf {shlex.quote(str(Path(self.agent_path).parent))}", check=False)
        self.close()
