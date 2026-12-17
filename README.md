# MIMICK SDK

Drive a MIMICK Station's peripherals and report a test's structure and results
from Python, inside a runbook.

## Install

In the runbook image's Dockerfile, install a tagged release:

```dockerfile
RUN pip install "mimick-sdk @ git+https://github.com/CriticalShift/MIMICK-sdk@v0.10.7"
```

Use the release that matches your MIMICK Cloud.

## Report a run

```python
from mimick import run

plan = run.plan(
    run.node("flash", kind="phase", name="Flash"),
    run.node("power", kind="group", name="Power rails", children=[
        run.node("vbat", kind="phase", name="VBAT",
                 observations=[run.measure("vbat", unit="V", lower=3.6, upper=4.3, marginal=(3.7, 4.2))]),
    ]),
)

with run.start(plan) as r:
    for s in r.retry("flash", tries=3):
        with s:
            flash(r.unit.serial)
            s.attach("flash.log")
    with r.step("power"):
        with r.step("vbat") as s:
            s.observe("vbat", read_vbat())
```

- `run.start` reads the run and the Unit from the environment the runner sets,
  and declares the plan. The run page shows planned steps before they run.
- `r.unit` is the Unit on the Station: its `id`, `part` and `revision`, and each
  field of its Part by name, such as `r.unit.serial`.
- `r.step(key)` opens a step inside the open one. It passes unless its body
  sets another outcome (`s.fail()`, `s.skip()`, `s.error()`), an observation in
  it fails, or a child fails. An exception that escapes it records an error.
- `r.retry(key, tries=n)` yields attempts of a step until one passes.
- `s.observe(name, value)` records a value and judges it against the plan's
  limits, or the limits you pass.
- `s.log(message, level=..., code=...)` logs against the step. A code such as
  `FLASH_TIMEOUT` is a diagnosis that reports can search.
- `s.attach(path)` stores a file with the step.

Each record goes to the Station's collector, which delivers it to MIMICK even
across a lost connection. Outside a runbook, the SDK prints the records instead.

## Report an OpenHTF test

Install the `openhtf` extra, which pins OpenHTF 1.6.3:

```dockerfile
RUN pip install "mimick-sdk[openhtf] @ git+https://github.com/CriticalShift/MIMICK-sdk@v0.10.7"
```

Then run the test through the library instead of `test.execute()`:

```python
import openhtf as htf
from mimick import openhtf as mimick_htf

test = htf.Test(power_on, htf.Subtest("Rails", vbat), flash, boot)
mimick_htf.execute(test)
```

The library sends the phase tree as the run's plan, then reports each phase,
group, subtest, branch and checkpoint as it runs, with OpenHTF's own outcomes,
measurements, diagnoses, attachments and logs. A node's key is its path of
names, such as `HWI v2/main/flash`, so it stays the same from run to run: name
every branch and checkpoint. `examples/hwi_v2` is a complete runbook for the
HWI v2 board, and runs off the bench with `python hwi_test.py --fake`.

The example needs no image of its own. Its manifest, `hwi-v2.yaml`, runs the
test in `python:3.13-slim` and bundles `dist`, where pip installs the test beside
its dependencies, so a run installs nothing:

```bash
cd examples/hwi_v2
python3.13 -m pip install --upgrade --no-compile --target dist .
mimick runbook run hwi-v2.yaml        # try it on a Station
mimick runbook push hwi-v2.yaml       # publish it
```

`dist` holds compiled packages, so install it on x86-64 Linux with the image's
Python version. From any other machine, `uv` can install for the image instead:

```bash
uv pip install --reinstall --target dist --python-version 3.13 \
    --python-platform x86_64-manylinux_2_28 .
```

`examples/raspberry_pi` holds three larger tests that run on a Raspberry Pi 2:
bring-up, compute and thermal, and network and storage. They share their plugs
and one bundle. See [its README](examples/raspberry_pi/README.md).

## Report another test framework

An adapter for a framework such as pytest uses the same `run` module.
`mimick.openhtf` is built this way, on public names only. Names that start with
an underscore can change in any release.

```python
with run.start(plan) as r:
    step = r.step("boot", name="Boot", kind="phase").begin()
    r.set_current_step(step)      # for threads the framework starts
    ...                           # the framework runs the test
    r.set_current_step(None)
    step.attach_bytes("console.log", console)
    step.end(run.FAIL, "No login prompt")
```

- `step.begin()` and `step.end(outcome, reason)` open and close a step from any
  thread. `end` records the framework's outcome as is: a failed observation or
  child does not change it.
- `r.set_current_step(step)` names the step that `r.log` and peripheral calls
  are recorded under on threads that entered no step with `with`. It applies to
  the whole process, so it suits one running step at a time.
- `r.end(outcome, reason)` records the framework's outcome for the run.
- `r.in_runbook` is false off the bench, where files cannot be attached.

## Drive peripherals

```python
from mimick import peripherals
from mimick.appliance.v1 import gpio_pb2

level = peripherals.gpio().ReadPin(
    gpio_pb2.GpioReadPinRequest(handle=peripherals.handle("io0"), pin=3)).level
```

`mimick.appliance.v1` holds the generated client for every service the Station
serves. A call made inside a step is recorded under that step.

## Test without a Station

`mimick.testing.FakeBench` runs a fake collector and a fake Station daemon:

```python
from mimick import run, testing

with testing.FakeBench() as bench:
    with run.start(environ=bench.environ) as r:
        with r.step("flash") as s:
            s.observe("vbat", 4.1)
    print(bench.collector.records)
```

## Develop

The generated code under `src/mimick/appliance` and the plan test vectors under
`tests/testdata` come from MIMICK-Cloud: run `task --dir common sdk:sync` there.
Do not edit them here.

`nix develop` gives a shell with Python, Ruff, mypy and the SDK installed in
`.venv`. In it:

```bash
task fmt    # format, and apply safe lint fixes
task lint   # check formatting, lint rules and types
task test   # run the tests
task ci     # lint and test, as CI does
```
