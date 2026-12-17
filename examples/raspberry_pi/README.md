# Raspberry Pi 2 tests

Three Runbooks that test a Raspberry Pi 2 under OpenHTF. The Station reaches the
board two ways, and the tests use each to check the other: the serial console
through a UART, and SSH through an Ethernet port that serves DHCP.

| Runbook                    | Time  | What it tests                                                                                                                                            |
| -------------------------- | ----- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `rpi-bring-up.yaml`        | 4 min | The board against its Unit record, shorts on the GPIO header, and repeated reboots timed on the console from the kernel's first line to the login prompt |
| `rpi-compute-thermal.yaml` | 5 min | Clock and voltage scaling, each core's arithmetic and speed, memory patterns, and a full-load soak with its heating and cooling curves                   |
| `rpi-network-storage.yaml` | 3 min | Link, latency, MTU and throughput, recovery from a dropped link, SD card speed, and data streamed from the network to the card                           |

## What each feature looks like

| Feature                                          | Where                                                                             |
| ------------------------------------------------ | --------------------------------------------------------------------------------- |
| Nested groups whose teardown always runs         | `Soak`, inside the `Thermal` subtest, stops the load even when the soak fails     |
| One phase run with several arguments             | `core_{core}`, `checkerboard_{high}_high`, and a `Boot n` subtest for each cycle  |
| Measurements over a dimension, with a validator  | `soak_temperature` by time, `hash_rate` by clock, `pulled_up_level` by pin        |
| Marginal limits                                  | `login_prompt`, `temperature_rise`, `network_to_card`                             |
| A diagnosis that stops the test                  | `WRONG_BOARD`, at the `Right board` checkpoint, before anything reboots           |
| A diagnosis that collects more                   | `SLOW_BOOT` runs `Slow boot detail`, which attaches a plot of the boot            |
| A phase that repeats when a measurement fails    | `throughput_to_pi` and `throughput_from_pi`                                       |
| A teardown that proves the board is as it was     | `restore_board`, the last step of every test                                      |
| Two peripherals in one phase                     | `link_drop` drops Ethernet from the console, and times the Station's view of it   |
| The Unit's fields, secrets, inputs, requirements | The manifests, and `board_identity`, which compares the board with its Unit       |

## Set up the Station

1. Connect the Pi's header UART (GPIO14 and GPIO15, 3.3 V) to an FT232H, and its
   Ethernet port to a Station port in `dhcp-server` mode. The manifests default
   to peripherals called `rpi_console` and `rpi_lan`.
2. On the Pi, turn on the serial console (`enable_uart=1`) and SSH. The login
   needs `sudo`, and the `gpio` and `video` groups.
3. Store the login as secrets:

   ```bash
   printf %s "$user" | mimick secrets set RPI_USER
   printf %s "$password" | mimick secrets set RPI_PASSWORD
   ```

4. Record the board and put it on the Station. The tests read these fields:

   ```bash
   mimick part create "Raspberry Pi 2 Model B" 1.1 --part-number RPI-2B-1.1 \
     --field board_code:text --field mac:text
   mimick unit add --part "Raspberry Pi 2 Model B" --revision 1.1 \
     --value serial=000000009937495e --value board_code=a01041 --value mac=b8:27:eb:37:49:5e
   mimick station unit <station> 000000009937495e
   ```

## Run

```bash
cd examples/raspberry_pi
python3.13 -m pip install --upgrade --no-compile --target dist .
mimick runbook run rpi-bring-up.yaml
mimick runbook run rpi-bring-up.yaml -p RPI_BOOT_CYCLES=1 -p RPI_SLOW_BOOT_S=30   # force the slow boot path
```

The bring-up test reboots the Pi. The others load it, and write 128 MiB at a
time to a file on its card, which they delete. Every test ends with
`restore_board`, which puts back all that the tests change and checks that
systemd reports a healthy system. If a run is killed first, timers on the Pi stop
the load and free the CPU clock, and the next run clears up the rest.

The limits come from one Pi 2 with a Class 10 card, so adjust them for another
board.

## Files

- `rpi_plugs.py` has the plugs: `Console`, `Pi` and `BenchLan`.
- `rpi_agent.py` runs on the Pi. The tests copy it there over SFTP.
- `rpi_parse.py` parses what the Pi prints, and `rpi_phases.py` has the shared phases.
- `bring_up_test.py`, `compute_thermal_test.py` and `network_storage_test.py` are the tests.
