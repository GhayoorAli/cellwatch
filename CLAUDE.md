# CellWatch Edge Agent

Specification: `docs/spec/specs.pdf`. Deviations and open points: `docs/decisions.md`.

## Commands

- `make check`: lint, types, all tests. Needs Docker for TimescaleDB and Mosquitto.
- `make demo`, `make drop-test DROPS=5`, `make evidence`, `make help`
- `make vcan` creates `vcan0` on Linux. Docker Desktop's kernel has no CAN support.

## Working rules

1. Work one phase at a time, in order. Stop at the end of each phase, show the acceptance results, and wait for my go-ahead.
2. Before coding a phase, write a short plan listing the files to create and the tests to write.
3. Write the tests with the code. A phase is done only when `make check` passes (ruff, mypy, pytest).
4. Never fake a result. No hardcoded benchmark numbers, no mocked output presented as real, no test weakened just to pass. If a target is missed, report the real number.
5. Everything simulated or seeded is labelled as such in code, README and reports.
6. Do not add services, frameworks or features outside this document. Items under "Out of scope" stay out.
7. If a library or tool behaves differently from what this document says, stop and explain, with a proposed fix. Record accepted changes in `docs/decisions.md`.
8. Pin all dependency versions in `uv.lock`, and pin Docker images by tag. Check that each tag exists before using it.
9. No secrets in Git. Use `.env`, with a committed `.env.example`.
10. Type hints everywhere, small functions, structured JSON logs in services. Comments explain why, not what.
11. Make small commits with conventional messages (`feat:`, `fix:`, `test:`, `docs:`). Commit at least once per numbered task.
12. I must be able to explain this code in an interview. After each phase, append a plain-language summary of the hardest part to `docs/learning-notes.md`.

## Invariants that are easy to break

- Ingest publishes an ACK only after the commit. The agent deletes only after a matching ACK.
- `ts_us` never changes after it was written: it is part of the server's unique key.
- The agent never sends on the CAN bus.
- `cw_api` gets no rights on telemetry tables. New tables go into the lists in `tests/isolation`.
- The alert engine uses frame time only. Server time is for A6 and the future-clock check.
