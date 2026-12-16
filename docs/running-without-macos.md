# Running without macOS

On a Mac, `python3 -m stoptime --install-collectors` writes LaunchAgents and
stores the password in the Keychain. Elsewhere (Linux, a Raspberry Pi), run
the same commands from your own scheduler and give the password as a file.
CI already runs the test suite on Linux.

## Secrets as files

The Keychain is used only on macOS, for the portal password and the
optional Google Routes key. Without it, keep each in its own file:

```bash
mkdir -m 700 ~/.config/stoptime
printf '%s\n' 'your-portal-password' > ~/.config/stoptime/password    # one line
chmod 600 ~/.config/stoptime/password
```

`--password-file` accepts only an absolute path outside the project folder,
owned by you, mode `0600` or `0400`. Otherwise it refuses without falling back.
Pass the Google key the same way with `--google-api-key-file` (with
`--traffic-eta`). Add `--no-keychain` so nothing tries to reach a Keychain.

## Scheduled collectors (cron)

The collectors start at your household's `collectionStart` times on weekdays
and stop on their own after arrival. The equivalent crontab entries for a
06:30 morning and 15:00 afternoon start, with `S=~/stoptime` (the checkout)
and `D=~/.local/share/stop-time` (the data folder):

```cron
S=/home/you/stoptime
D=/home/you/.local/share/stop-time
COMMON=--email you@example.com --student First --watch --until-arrival --post-arrival-minutes 5 --json --journal /home/you/.local/share/stop-time/observations.sqlite3 --password-file /home/you/.config/stoptime/password --no-keychain

30 6 * * 1-5  cd $S && python3 -m stoptime.tracker $COMMON --trip to_school --observe-through-school --max-minutes 160 --log $D/morning.csv --post-arrival-log $D/morning-post-arrival.csv --state-file $D/morning-state.json --error-log $D/morning-errors.log
0 15 * * 1-5  cd $S && python3 -m stoptime.tracker $COMMON --trip from_school --max-minutes 120 --log $D/afternoon.csv --post-arrival-log $D/afternoon-post-arrival.csv --state-file $D/afternoon-state.json --error-log $D/afternoon-errors.log
30 2 * * *    cd $S && python3 -m stoptime.tracker --calibration-catch-up --journal $D/observations.sqlite3 --calibration-store $D/calibration --json
```

Scheduled runs find your adapter through `"dataSource"` in `config.local.json`
(or the `STOPTIME_DATA_SOURCE` environment variable, or `--data-source`); see
[connect-your-portal.md](connect-your-portal.md).

Add `--service-calendar`, `--route-plan`, and `--traffic-eta` the same way if
you use them. A LaunchAgent also starts on extra calendar dates from the
service calendar; with cron, add those dates by hand. The computer must be
awake for the whole run.

## Always-on services (systemd user units)

The dashboard, the planning forecast service, and the family-page publisher
run continuously. One unit each, for example the publisher:

```ini
# ~/.config/systemd/user/stoptime-publisher.service
[Unit]
Description=Stop Time family-page publisher

[Service]
WorkingDirectory=%h/stoptime
ExecStart=/usr/bin/python3 -m stoptime.parent --data-dir %h/.local/share/stop-time --publish-config %h/stoptime/parent-publish.local.json --watch
Restart=always

[Install]
WantedBy=default.target
```

The other two use `python3 -m stoptime.predeparture_service --data-dir DATA --watch`
and `python3 -m stoptime.dashboard --data-dir DATA`. Enable each with
`systemctl --user enable --now stoptime-publisher.service`, and run
`loginctl enable-linger` so they keep running after you log out.

`python3 -m stoptime --doctor` looks for LaunchAgents, so on Linux it reports
the scheduled collectors as not loaded; its run-state, journal, and publisher
checks still apply.
