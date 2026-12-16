# Connect your portal

This repository does not include the connection to any real bus-tracking
service. This project is unaffiliated with any such service, and it does not
publish how to read from someone else's service.

What is included is everything else: the collector, the forecasting, the
journal and the family page, all working against one small interface. You add
one file that implements that interface for your own portal. A coding agent can
write that file for you, and this page tells you how to ask.

## Your responsibility

Use your own account, for your own student, read-only, and never poll faster
than every 30 seconds. Check your portal's terms of use before you start; they
may not allow automated access. You are responsible for how you use your own
account, and the author of this project is not responsible for what an adapter
you write or have written does. Keep your adapter in your own copy. This
repository does not accept adapters for real services.

Until you write an adapter, the built-in simulated route shows the whole app working:

```bash
python3 -m stoptime.demo_run
```

## The interface

The interface is `BusDataSource` in
[`stoptime/data_source.py`](../stoptime/data_source.py). The simulated route in
[`stoptime/demo_source.py`](../stoptime/demo_source.py) is a complete
implementation and the model to follow. Your adapter is a class with this
constructor and four methods:

```python
class PortalSource:
    requires_login = True   # False if your portal needs no account

    def __init__(self, email: str, password: str, *, debug: bool = False): ...
    def sign_in(self) -> None: ...
    def get_students(self) -> list[Student]: ...
    def get_trips(self, student: Student) -> list[Trip]: ...
    def get_live_bus(self, student: Student, trip: Trip) -> LivePosition | None: ...
```

| Method | Called | Must return |
| --- | --- | --- |
| `sign_in()` | Once per collector run, before anything else. | Nothing. Raise `DataSourceError` for bad credentials. Renewing an expiring session later is your job, inside the other methods. |
| `get_students()` | Once per run, after `sign_in`. | Every student the account can see, each with an `access` value. Only `"granted"` students are used. |
| `get_trips(student)` | At startup, then about every ten minutes while collecting, so a changed bus or stop is noticed. | Today's scheduled trips for that student. An empty list means "none right now"; the collector waits and asks again. |
| `get_live_bus(student, trip)` | Every 30 seconds or more while a trip is watched. | The bus's latest GPS fix, or `None` if there is no fix. |

The collector calls `get_live_bus` no more often than the `--interval` setting.
It defaults to 30 seconds, and the collector refuses anything lower for a real
data source (only the simulated route may go faster). **Never poll faster
than every 30 seconds in your own code, and do not start background polling or
caching threads.** If your portal publishes positions less often than that,
returning the same fix again is fine; the collector can tell from the fix's
timestamp that it is not new.

### Shapes

All of these are plain dicts. Extra keys are allowed and ignored.

- **Student**: `student_id` (required, stable), `display_name` (what you type
  to pick the student, for example `"Sam Demo"`), `school_label` (optional) and
  `access` (`"granted"` when the account may view this child).
- **Trip**: `trip_id`, `direction` (`"to_school"` or `"from_school"`),
  `route_label`, `run_label`, `bus`, `family_stop` and `school_stop`.
  - `bus`: `bus_id` (stable id of the bus) and `bus_label` (the number painted
    on it, if there is one).
  - `family_stop` and `school_stop` are stops: `latitude`, `longitude` (decimal
    degrees) and `scheduled_time` (local scheduled time as `"15:40"`,
    `"3:40 PM"` or `"3:40PM"`). The family's stop is where the bus is expected
    to arrive for the family, in both directions.
- **LivePosition**: `latitude`, `longitude`, `reported_at` (when the bus
  reported the fix: ISO 8601 with a time zone offset, or epoch milliseconds)
  and `bus_id` (which bus the portal says the fix belongs to).

Two details matter for correctness:

- `reported_at` must be the time the **bus** reported the fix, not the time
  you fetched it. The forecast refuses fixes that are old.
- `bus_id` in the fix is compared with `trip["bus"]["bus_id"]`. If
  the bus in the fix is not the assigned bus, or the fix has no bus id, the
  collector will not use it. The comparison is done for you; just return what
  the portal says.

`get_live_bus` can be given a minimal trip (only `direction`, the bus's `bus_id`
and the family stop's coordinates), because recovery code rebuilds it from
saved facts. Look the bus up using only those fields.

### Errors

Raise `stoptime.errors.DataSourceError(message, status=None)`. Put no account
details, tokens or response bodies in the message. Use `status` for an
HTTP-style code when you have one and leave it `None` for network failures and
timeouts. The collector retries `None`, 408, 425, 429 and 5xx, and stops on
anything else, such as 401 or 403. If your portal fails intermittently in a way
that a retry fixes, raise it as retryable.

### Read-only rules

- Read only. Never create, change, approve or delete anything, and never
  touch another account.
- Use your own account and your own student.
- Keep passwords and tokens in memory. Do not write them to files, logs or
  error messages, and do not send them anywhere except the portal you sign in
  to.

## Load your adapter

Save the file next to `README.md`, for example `my_portal_adapter.py` (that
name is already in `.gitignore`, so it is not committed by accident). Then
choose it in any one of three ways, listed from strongest to weakest:

```bash
python3 -m stoptime --data-source my_portal_adapter:PortalSource ...   # one run
export STOPTIME_DATA_SOURCE=my_portal_adapter:PortalSource             # shell
```

or put it in `config.local.json` (copy `config.example.json`), which scheduled
runs also read:

```json
{ "dataSource": "my_portal_adapter:PortalSource" }
```

`demo` is the built-in simulated route. `config.local.json` is ignored by Git;
an adapter may read its own extra settings from it with
`stoptime.data_source.local_config()`. Keep it owner-only (`chmod 600`).

Check your adapter step by step:

```bash
python3 -m stoptime --data-source my_portal_adapter:PortalSource --list-trips
python3 -m stoptime --data-source my_portal_adapter:PortalSource --student 'First name' --trip from_school --watch --journal /tmp/check.sqlite3 --max-minutes 5
```

The first should list your student's trips with sensible times. The second
should print one sample every 30 seconds, with `telemetryState` fresh and
`identityEvidenceState` matched.

## Have a coding agent write the adapter

A coding agent such as Claude Code or Codex can write this file. It needs to
see how your own portal's web app reads the bus, and it can learn that from a
browser session you control:

1. In your own browser, sign in to your own parent portal's web app with your
   own account, and open the page that shows your student's bus.
2. Open the browser's developer tools, go to the Network tab, and reload the
   page. The requests the page makes for your account are the ones your
   adapter needs to repeat: one for who you are and which students you can
   see, one for the student's trips, and one for the bus's live position.
3. Give the agent what it needs about those requests (the request shapes and
   the response structure), but not your password, cookies or tokens. Anything
   you copy from the Network tab can contain them. Strip them first, or let the
   agent read the structure while you keep the secrets out of the chat.
4. Ask the agent to follow the prompt below. Have it test against your own
   account, one student, at most one read every 30 seconds.

Some portals sign in through a school or district single sign-on page or ask
for a one-time code. A plain email-and-password adapter may not fit those; tell
the agent, and expect to design the sign-in part together.

### Prompt to paste into your agent

```text
I want to track my own child's school bus with the Stop Time project in this
folder. The project is complete except for the connection to my school
district's parent portal. Write that connection as one new file,
my_portal_adapter.py, in the project root.

Read these first and follow them exactly:
- stoptime/data_source.py: the BusDataSource interface and the Student, Trip
  and LivePosition shapes. Return exactly those shapes.
- stoptime/demo_source.py: a complete working example. Model your file on it.
- docs/connect-your-portal.md: the rules and the meaning of each method.

Constraints:
- The class is PortalSource(email, password, *, debug=False) with sign_in,
  get_students, get_trips and get_live_bus.
- Read only. Never write, create, approve or change anything in the portal.
- Never read more often than every 30 seconds. No background threads.
- Raise stoptime.errors.DataSourceError for failures, never with passwords,
  tokens or response bodies in the message. Set status for HTTP-style codes and
  leave it None for network failures.
- Use only the Python standard library unless I say otherwise. You may use
  stoptime.http_json.http_json for requests.
- Keep passwords and tokens in memory only. Do not write them to disk or logs.
- reported_at must be when the bus reported the fix, not when we fetched it.
- Do not put any secret, student name, id or address in a file that is
  committed to Git, and do not commit my_portal_adapter.py.

I will show you how my portal's own web app reads the bus, using my own account
in my own browser. I will not paste my password, cookies or tokens. Ask me for
whatever you need, write the adapter, and then check it with:
  python3 -m stoptime --data-source my_portal_adapter:PortalSource --list-trips
  python3 -m unittest discover -s tests
Stop and tell me if something would require writing to the portal or reading
faster than every 30 seconds.
```
