"""One-time household enrollment on the collector host.

Creates an RSA key pair, asks the hosted Worker for a setup link, waits for
the parent's browser-encrypted login, proves it by signing in through the
configured data source (``BusDataSource.sign_in``), and writes an owner-only
password file. Nothing secret is ever printed or logged; output is bounded
status codes only.

    python -m stoptime.enroll --publish-config PATH --state-dir DIR --issue
    python -m stoptime.enroll --publish-config PATH --state-dir DIR --watch --password-file OUT [--data-source NAME]
    python -m stoptime.enroll --publish-config PATH --state-dir DIR --status

Exit codes: 0 done, 1 error, 2 usage, 3 link expired or gone, 4 an unexpired
enrollment already exists (use --replace).
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from stoptime.credentials import read_password_file
from stoptime.data_source import configured_data_source_name, load_data_source
from stoptime.data_source import source_factory as resolve_data_source
from stoptime.errors import StopTimeError, is_retryable_source_error
from stoptime.parent import NoRedirect, load_publish_config
from stoptime.trips import approved_students, choose_student, display_name

CODE_ROOT = Path(__file__).resolve().parent.parent
OPENSSL_DEFAULT = "/usr/bin/openssl"
KEY_BITS = 4096
KEY_FILE = "enrollment-key.pem"
LINK_FILE = "enrollment-link.txt"
STATE_FILE = "enrollment-state.json"
RESULT_FILE = "enrollment-result.json"
FAILURE_CODES = ("wrong_login", "no_approved_student", "student_not_matched", "try_later")
STATUSES = ("waiting", "submitted", "checking", "connected") + FAILURE_CODES
MAX_RESPONSE_BYTES = 65536
MAX_FIELD = 320
EXIT_OK, EXIT_ERROR, EXIT_EXPIRED, EXIT_PENDING = 0, 1, 3, 4


class EnrollError(Exception):
    """A bounded failure; the message is safe to print."""


class WorkerUnavailable(EnrollError):
    """Transport failure talking to the Worker (retryable)."""


# ---------------------------------------------------------------- Worker HTTP

def worker_origin(config):
    """Origin of the Worker, re-validated to be HTTPS with no credentials or port."""
    parsed = urlsplit(config["endpoint"])
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.port not in {None, 443} or parsed.path != "/api/publish"):
        raise EnrollError("untrusted_worker")
    return "https://" + parsed.netloc


def _check_allowed_origin(origin):
    from stoptime.household import household
    if origin in household().publish_origins:
        return
    raise EnrollError("untrusted_worker")


def default_http(url, body, bearer, timeout=12):
    """POST JSON; returns (status, parsed JSON or None). Never follows redirects."""
    request = urllib.request.Request(
        url, json.dumps(body, separators=(",", ":")).encode(),
        {"Content-Type": "application/json", "User-Agent": "ArrivalEnrollment/1.0",
         "Authorization": "Bearer " + bearer}, method="POST")
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=timeout) as response:
            status, raw = response.status, response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        with error:
            status, raw = error.code, error.read(MAX_RESPONSE_BYTES + 1)
    except (OSError, ValueError):
        raise WorkerUnavailable("worker_unreachable") from None
    if len(raw) > MAX_RESPONSE_BYTES:
        raise WorkerUnavailable("worker_response_too_large")
    try:
        return status, json.loads(raw) if raw.strip() else None
    except ValueError:
        return status, None


class Worker:
    def __init__(self, config, http=default_http):
        self.origin = worker_origin(config)
        _check_allowed_origin(self.origin)
        self._bearer = config["publisherSecret"]
        self._http = http

    def post(self, path, body):
        """Returns (status, dict); a redirect or any non-JSON body yields an empty dict."""
        status, payload = self._http(self.origin + path, body, self._bearer)
        return status, payload if isinstance(payload, dict) else {}


# ------------------------------------------------------------------- helpers

def parse_time(value):
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError
    text = value.strip()
    text = text[:-1] + "+00:00" if text.endswith("Z") else text
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text, count=1)
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise ValueError
    return parsed


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def stamp(moment):
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_private_file(path, data):
    """Atomically write bytes at mode 0600; never group/world readable at any moment."""
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tmp-enroll-")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def remove(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def prepare_state_dir(path):
    directory = Path(path).expanduser()
    if not directory.is_absolute():
        directory = Path.cwd() / directory
    prospective = directory.resolve()
    if prospective == CODE_ROOT or CODE_ROOT in prospective.parents:
        raise EnrollError("state_dir_inside_code")
    if not directory.exists():
        directory.mkdir(mode=0o700, parents=True)
    info = os.lstat(directory)
    resolved = directory.resolve(strict=True)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise EnrollError("state_dir_not_owner_only")
    return resolved


def read_json_file(path):
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd) as handle:
            value = json.loads(handle.read(65537))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError):
        return None


def load_state(directory):
    state = read_json_file(directory / STATE_FILE)
    if not state or state.get("status") not in STATUSES:
        return None
    try:
        parse_time(state.get("expiresAt"))
    except ValueError:
        return None
    return {"status": state["status"], "expiresAt": state["expiresAt"]}


def save_state(directory, status, expires_at):
    write_private_file(directory / STATE_FILE, json.dumps({"status": status, "expiresAt": expires_at}).encode())


def openssl_path():
    if os.path.exists(OPENSSL_DEFAULT):
        return OPENSSL_DEFAULT
    found = shutil.which("openssl")
    if not found:
        raise EnrollError("openssl_missing")
    return found


# ------------------------------------------------------------- key and crypto

def generate_key(key_path, bits=KEY_BITS):
    """Create an RSA private key at key_path (0600 from creation); returns base64 SPKI DER."""
    openssl = openssl_path()
    key_path = Path(key_path)
    pem = subprocess.run([openssl, "genpkey", "-algorithm", "RSA", "-pkeyopt", "rsa_keygen_bits:%d" % bits],
                         capture_output=True, timeout=300)
    if pem.returncode != 0 or b"PRIVATE KEY" not in pem.stdout:
        raise EnrollError("key_generation_failed")
    descriptor = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(pem.stdout)
    except BaseException:
        remove(key_path)
        raise
    public = subprocess.run([openssl, "pkey", "-pubout", "-outform", "DER", "-in", str(key_path)],
                            capture_output=True, timeout=60)
    if public.returncode != 0 or not public.stdout:
        remove(key_path)
        raise EnrollError("key_generation_failed")
    return base64.b64encode(public.stdout).decode("ascii")


def decrypt(key_path, ciphertext, scratch_dir):
    """Decrypt OAEP/SHA-256 ciphertext bytes with the contract's openssl command."""
    openssl = openssl_path()
    descriptor, temporary = tempfile.mkstemp(dir=scratch_dir, prefix=".tmp-cipher-")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(ciphertext)
        result = subprocess.run(
            [openssl, "pkeyutl", "-decrypt", "-inkey", str(key_path),
             "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256",
             "-pkeyopt", "rsa_mgf1_md:sha256", "-in", temporary],
            capture_output=True, timeout=60)
    finally:
        remove(temporary)
    if result.returncode != 0 or not result.stdout:
        raise EnrollError("decrypt_failed")
    return result.stdout


def parse_plaintext(raw):
    """Returns (email, password, student) or raises ValueError with a result code as its message.

    Bad JSON or version is `try_later` (a page or transport fault; the parent
    can simply resubmit). Unusable field values are `wrong_login`, the only
    code that asks the parent to re-check what they typed.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError):
        raise ValueError("try_later") from None
    if not isinstance(data, dict) or data.get("v") != 1:
        raise ValueError("try_later")
    email, password, student = data.get("email"), data.get("password"), data.get("student", "")
    if not all(isinstance(item, str) for item in (email, password, student)):
        raise ValueError("try_later")
    email = email.strip()
    if (not email or not password or len(email) > MAX_FIELD or len(password) > 256 or len(student) > MAX_FIELD
            or any(c in password for c in "\r\n\x00") or any(ord(c) < 32 for c in email + student)):
        raise ValueError("wrong_login")
    return email, password, student.strip()


# ------------------------------------------------------------------ verifying

def verify_login(email, password, selector, source_factory):
    """Prove the login by signing in through the data source.

    ``source_factory(email, password)`` returns a ``BusDataSource``. Returns
    ``(code, selector_for_student)``. A refused sign-in is ``wrong_login``; a
    failure that is worth retrying (no response, 408, 425, 429, 5xx) is
    ``try_later``, so a service outage is never reported as a bad password.
    """
    try:
        source = source_factory(email, password)
        try:
            source.sign_in()
        except StopTimeError as exc:
            return ("try_later" if is_retryable_source_error(exc) else "wrong_login"), None
        approved = approved_students(source.get_students())
        if not approved:
            return "no_approved_student", None
        chosen = _choose(approved, selector)
        if chosen is None:
            return "student_not_matched", None
        stable = _stable_selector(approved, chosen)
        if stable is None:
            return "student_not_matched", None
        return "connected", stable
    except Exception:
        return "try_later", None


def _choose(approved, selector):
    """choose_student without ever prompting; None when it cannot resolve one student."""
    saved = sys.stdin
    sys.stdin = io.StringIO("")  # not a tty, so ambiguity raises instead of prompting
    try:
        return choose_student(approved, selector or None)
    except StopTimeError:
        return None
    finally:
        sys.stdin = saved


def _stable_selector(approved, chosen):
    """A --student value that later resolves to exactly this student.

    Prefer the student id (unique, and it does not change with a name
    correction), then the full display name. Each candidate is proven by
    running the real choose_student.
    """
    candidate = str(chosen.get("student_id") or "").strip()
    if candidate and _choose(approved, candidate) is chosen:
        return candidate
    candidate = display_name(chosen)
    if _choose(approved, candidate) is chosen:
        return candidate
    return None


# ------------------------------------------------------------------- commands

def issue(config, directory, replace=False, *, http=default_http, clock=utc_now, key_bits=KEY_BITS):
    worker = Worker(config, http)
    state = load_state(directory)
    if state and state["status"] != "connected" and not replace:
        if parse_time(state["expiresAt"]) > clock():
            print("An unexpired enrollment already exists; use --replace to start over.", file=sys.stderr)
            return EXIT_PENDING
    new_key = directory / (KEY_FILE + ".new")
    public = generate_key(new_key, key_bits)
    try:
        status, body = worker.post("/api/setup-link", {"publicKey": public})
        url, expires = body.get("url"), body.get("expiresAt")
        if status != 200 or not isinstance(url, str) or len(url) > 512 or not url.startswith(worker.origin + "/setup#"):
            raise EnrollError("setup_link_refused")
        parse_time(expires)
    except (EnrollError, ValueError):
        remove(new_key)
        print("Setup link could not be created.", file=sys.stderr)
        return EXIT_ERROR
    os.replace(new_key, directory / KEY_FILE)
    remove(directory / RESULT_FILE)
    write_private_file(directory / LINK_FILE, (url + "\nexpires " + expires + "\n").encode())
    save_state(directory, "waiting", expires)
    print("Setup link written to " + str(directory / LINK_FILE) + "; it expires " + expires + ".")
    return EXIT_OK


def _write_password(path, password):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_private_file(path, (password + "\n").encode())
    if read_password_file(path) != password:
        remove(path)
        raise EnrollError("password_file_unusable")


def process_ciphertext(worker, directory, password_file, encoded, *, source_factory, clock=utc_now):
    """Handle one claimed ciphertext. Returns the result code posted to the Worker."""
    code = "try_later"
    plaintext = None
    try:
        ciphertext = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        plaintext = decrypt(directory / KEY_FILE, ciphertext, directory)
        email, password, student = parse_plaintext(plaintext)
        plaintext = None
        code, selector = verify_login(email, password, student, source_factory)
        if code == "connected":
            _write_password(password_file, password)
            write_private_file(directory / RESULT_FILE, json.dumps(
                {"email": email, "student": selector, "connectedAt": stamp(clock())}).encode())
            remove(directory / KEY_FILE)
    except ValueError as exc:
        code = str(exc) if str(exc) in FAILURE_CODES else "try_later"
    except Exception:
        code = "try_later"
    finally:
        plaintext = None
    return code


def post_result(worker, code, attempts=3, sleep=time.sleep):
    for attempt in range(attempts):
        try:
            status, _ = worker.post("/api/setup/result", {"status": code})
            if status in (200, 409):
                return True
        except WorkerUnavailable:
            pass
        if attempt + 1 < attempts:
            sleep(2)
    return False


def watch(config, directory, password_file, poll_seconds=15, *, source_factory=None, http=default_http,
          clock=utc_now, sleep=time.sleep):
    worker = Worker(config, http)
    password_file = Path(password_file)
    resolved = password_file.expanduser()
    if not resolved.is_absolute() or CODE_ROOT in resolved.resolve().parents:
        print("The password file must be an absolute path outside the code directory.", file=sys.stderr)
        return EXIT_ERROR
    state = load_state(directory)
    result = read_json_file(directory / RESULT_FILE)
    if result and not (directory / KEY_FILE).exists():
        # A previous run finished locally; make sure the Worker was told.
        post_result(worker, "connected", sleep=sleep)
        save_state(directory, "connected", state["expiresAt"] if state else stamp(clock()))
        return EXIT_OK
    if not state or not (directory / KEY_FILE).exists():
        print("No enrollment in progress; run --issue first.", file=sys.stderr)
        return EXIT_EXPIRED
    expires = parse_time(state["expiresAt"])
    while True:
        if clock() >= expires:
            return _give_up(directory, "expired", state["expiresAt"])
        try:
            status, body = worker.post("/api/setup/claim", {})
        except WorkerUnavailable:
            status, body = None, {}
        if status == 200 and body.get("ciphertext"):
            save_state(directory, "checking", state["expiresAt"])
            code = process_ciphertext(worker, directory, password_file, body["ciphertext"],
                                      source_factory=source_factory, clock=clock)
            save_state(directory, code, state["expiresAt"])
            # A success is final locally, so keep trying to tell the page.
            post_result(worker, code, attempts=30 if code == "connected" else 3, sleep=sleep)
            if code == "connected":
                return EXIT_OK
        elif status == 200 and body.get("status") in ("expired", "none"):
            return _give_up(directory, body["status"], state["expiresAt"])
        elif status == 200 and body.get("status") == "connected":
            return _give_up(directory, "none", state["expiresAt"])
        sleep(poll_seconds)


def _give_up(directory, status, expires_at):
    remove(directory / KEY_FILE)
    save_state(directory, "expired", expires_at)
    print("The setup link has expired or is gone.", file=sys.stderr)
    return EXIT_EXPIRED


def show_status(directory):
    state = load_state(directory)
    if state is None:
        print("status none")
        return EXIT_OK
    print("status %s expires %s" % (state["status"], state["expiresAt"]))
    return EXIT_OK


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--publish-config", type=Path, required=True)
    parser.add_argument("--state-dir", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--issue", action="store_true")
    mode.add_argument("--watch", action="store_true")
    mode.add_argument("--status", action="store_true")
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--password-file", type=Path)
    parser.add_argument("--poll-seconds", type=int, default=15)
    parser.add_argument("--data-source", help="With --watch: the data source that proves the login "
                        "(default: the configured one; see docs/connect-your-portal.md).")
    args = parser.parse_args(argv)
    if args.watch and args.password_file is None:
        parser.error("--watch requires --password-file")
    if args.poll_seconds < 5:
        parser.error("--poll-seconds must be at least 5")
    try:
        directory = prepare_state_dir(args.state_dir)
        if args.status:
            return show_status(directory)
        config = load_publish_config(args.publish_config)
        if args.issue:
            return issue(config, directory, args.replace)
        name = configured_data_source_name(args.data_source)
        resolve_data_source(name)  # fail now, not after the parent has typed a password
        return watch(config, directory, args.password_file, args.poll_seconds,
                     source_factory=lambda email, password: load_data_source(name, email, password))
    except EnrollError as exc:
        print("Enrollment stopped: %s." % exc, file=sys.stderr)
    except StopTimeError as exc:
        print("Enrollment stopped: %s" % exc, file=sys.stderr)
    except (OSError, ValueError):
        print("Enrollment stopped: configuration or file error.", file=sys.stderr)
    return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
