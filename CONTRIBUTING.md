# Contributing

The most useful contribution is a switch or firmware this hasn't seen yet.
Open an issue with the "My switch / firmware doesn't work" template and paste
the `show` output that looks wrong; a parser fix plus a test is usually small.

## Code

- Run the tests: `pip install paramiko pytest && python -m pytest -q tests`.
- Every CLI change must round-trip: the plan and its rollback are replayed
  through the simulator (`avswitch/sim.py`) and must land exactly on the
  desired and original config. Add a case to `tests/` for new commands.
- Never widen what the read-only guard (`transport.is_read_only`) allows
  without a reason in the PR.

## Other switch families

`avswitch/drivers.py` defines what a driver provides (read, parse, render,
generate CLI, simulate, live status, configure/save commands). Drivers for
other families can live in a local package `avswitch/local/` with a
`register(registry)` function; it's loaded if present and ignored otherwise.
