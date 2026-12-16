# Notes for contributors and coding agents

Stop Time is a read-only, family-run tracker for a school bus. It reads one
approved student's bus position through a data source, learns how the route
really runs and publishes a small page with an arrival time and range. The code
is standard-library Python 3.9+ (`stoptime/`) plus a small Cloudflare Worker
(`parent_web/`). Terms are defined in [CONTEXT.md](CONTEXT.md).

## The data source

The only code that talks to a bus service is a data source implementing
`BusDataSource` in `stoptime/data_source.py`. This repository includes only the
simulated route (`stoptime/demo_source.py`). To connect a real portal, follow
[docs/connect-your-portal.md](docs/connect-your-portal.md); do not add a real
service's addresses, sign-in steps or field names to this repository.

## Rules

- Stay read-only: never change anything in a data source or touch another
  account.
- Poll no faster than every 30 seconds.
- Never commit credentials, tokens, API keys, household files (`*.local.*`,
  `household.local.json`, `config.local.json`), adapter files, student names or
  ids, stop addresses, route or vehicle identifiers, coordinates or trajectory
  logs (CSV, SQLite journals).
- Keep passwords out of config, environment variables, logs and command lines;
  use hidden prompts and the macOS Keychain (or `--password-file`).
- Use synthetic fixtures in tests. Never record live responses.
- Keep Google Routes traffic off unless the user configures it.
- Change behavior with a test that uses synthetic data.

## Checks

```bash
python3 -m unittest discover -s tests
npm --prefix parent_web ci
npm --prefix parent_web run lint
npm --prefix parent_web test
npm --prefix parent_web run demo     # the family page on made-up data
python3 -m stoptime.demo_run         # the collector on a simulated route: replays 9 invented days, then scores an estimate
```

Lint and type checks (Python 3.12, pinned in `requirements-dev.txt`):
`python -m ruff check .` and `python -m mypy`. Source must stay compatible with
Python 3.9.
