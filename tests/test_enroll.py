import household_support  # noqa: F401
import base64
import contextlib
import datetime as dt
import io
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from stoptime import demo_source, enroll
from stoptime.credentials import read_password_file
from stoptime.errors import DataSourceError
from stoptime.trips import choose_student

ORIGIN = "https://bus-arrival.example.workers.dev"
CONFIG = {"endpoint": ORIGIN + "/api/publish", "publisherSecret": "s" * 40}
NOW = dt.datetime(2026, 11, 25, 12, 0, tzinfo=dt.timezone.utc)
EXPIRES = "2026-11-26T12:00:00.000Z"
PASSWORD = "Sup3r-secret-pw"
EMAIL = "parent@example.com"
STUDENT = {"access": "granted", "display_name": "Pat Example", "student_id": "sid-1",
           "school_label": "Example School"}
SECOND = {"access": "granted", "display_name": "Sam Example", "student_id": "sid-2",
          "school_label": "Example School"}


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += dt.timedelta(seconds=max(seconds, 1))


class FakeWorker:
    """Scripted Worker: claims is a list of claim responses; records every call."""

    def __init__(self, claims):
        self.claims, self.calls = list(claims), []

    def __call__(self, url, body, bearer):
        path = url[len(ORIGIN):]
        self.calls.append((url, body, bearer))
        if path == "/api/setup/claim":
            return 200, self.claims.pop(0) if self.claims else {"ciphertext": None, "status": "waiting", "expiresAt": EXPIRES}
        if path == "/api/setup/result":
            return 200, {"ok": True}
        raise AssertionError(path)

    def results(self):
        return [b["status"] for u, b, _ in self.calls if u.endswith("/result")]


class FakeSource:
    """A BusDataSource that signs in or fails as scripted."""

    students = [STUDENT]
    sign_in_error = None

    def __init__(self, email, password, *, debug=False):
        self.email, self.password = email, password

    def sign_in(self):
        if self.sign_in_error:
            raise self.sign_in_error

    def get_students(self):
        return self.students


def factory(**attrs):
    cls = type("Source", (FakeSource,), attrs)
    return lambda email, password: cls(email, password)


def demo_factory(email, password):
    return demo_source.DemoSource(email, password)


def plaintext(**overrides):
    data = {"v": 1, "email": EMAIL, "password": PASSWORD, "student": ""}
    data.update(overrides)
    return json.dumps(data).encode()


class EnrollTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="enroll-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.dir = enroll.prepare_state_dir(self.root / "state")
        self.out = self.root / "secrets" / "pw"
        self.clock = Clock()
        (self.dir / enroll.KEY_FILE).write_bytes(b"fake key")
        os.chmod(self.dir / enroll.KEY_FILE, 0o600)
        enroll.save_state(self.dir, "waiting", EXPIRES)
        self.decrypted = plaintext()
        patcher = patch.object(enroll, "decrypt", lambda *a: self.decrypted)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reset(self):
        self.clock.now = NOW
        (self.dir / enroll.KEY_FILE).write_bytes(b"k")
        enroll.save_state(self.dir, "waiting", EXPIRES)

    def run_watch(self, claims, source=None):
        worker = FakeWorker(claims)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = enroll.watch(CONFIG, self.dir, self.out, 15, http=worker, clock=self.clock,
                                sleep=self.clock.sleep, source_factory=source or factory())
        self.output = out.getvalue() + err.getvalue()
        return code, worker

    def claim(self):
        return {"ciphertext": base64.b64encode(b"x" * 512).decode(), "expiresAt": EXPIRES}

    def all_files_text(self):
        return b"".join(p.read_bytes() for p in self.root.rglob("*") if p.is_file()).decode("utf-8", "replace")

    # A good login must produce a file the collectors accept and retire the key.
    def test_success_writes_usable_password_file_and_posts_connected(self):
        code, worker = self.run_watch([self.claim()])
        self.assertEqual(code, 0)
        self.assertEqual(read_password_file(self.out), PASSWORD)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.out.parent.stat().st_mode), 0o700)
        self.assertFalse((self.dir / enroll.KEY_FILE).exists())
        self.assertEqual(worker.results(), ["connected"])
        result = json.loads((self.dir / enroll.RESULT_FILE).read_text())
        self.assertEqual(result["student"], "sid-1")
        self.assertEqual(stat.S_IMODE((self.dir / enroll.RESULT_FILE).stat().st_mode), 0o600)

    # A wrong password must never leave a credential file behind, and the parent must be told.
    def test_wrong_login_creates_no_password_file_and_keeps_waiting(self):
        bad = factory(sign_in_error=DataSourceError("Sign-in refused.", status=401))
        code, worker = self.run_watch([self.claim()], source=bad)
        self.assertEqual(code, 3)  # then the link expires with no retry
        self.assertEqual(worker.results(), ["wrong_login"])
        self.assertFalse(self.out.exists())
        self.assertFalse((self.dir / enroll.KEY_FILE).exists())

    def test_wrong_login_then_retry_connects(self):
        bad = factory(sign_in_error=DataSourceError("nope", status=403))
        calls = iter([bad, factory()])
        code, worker = self.run_watch([self.claim(), self.claim()], source=lambda *a: next(calls)(*a))
        self.assertEqual(code, 0)
        self.assertEqual(worker.results(), ["wrong_login", "connected"])

    # A service outage must not be reported to the parent as a bad password.
    def test_service_outage_reports_try_later(self):
        for error in (DataSourceError("down", status=503), DataSourceError("network", status=None),
                      DataSourceError("slow down", status=429)):
            with self.subTest(status=error.status):
                code, worker = self.run_watch([self.claim()], source=factory(sign_in_error=error))
                self.assertEqual(worker.results(), ["try_later"])
                self.assertFalse(self.out.exists())
                self.reset()

    # The proof goes through the real BusDataSource contract: the simulated source's
    # fake sign-in accepts one login and refuses every other.
    def test_end_to_end_with_the_simulated_source(self):
        self.decrypted = plaintext(email=demo_source.DEMO_EMAIL, password=demo_source.DEMO_PASSWORD)
        code, worker = self.run_watch([self.claim()], source=demo_factory)
        self.assertEqual((code, worker.results()), (0, ["connected"]))
        self.assertEqual(read_password_file(self.out), demo_source.DEMO_PASSWORD)

    def test_simulated_source_refuses_a_wrong_password(self):
        self.decrypted = plaintext(email=demo_source.DEMO_EMAIL, password="not-the-password")
        code, worker = self.run_watch([self.claim()], source=demo_factory)
        self.assertEqual(worker.results(), ["wrong_login"])
        self.assertFalse(self.out.exists())

    def test_student_outcomes(self):
        cases = [
            ([], "no_approved_student", ""),
            ([dict(STUDENT, access="pending")], "no_approved_student", ""),
            ([STUDENT, SECOND], "student_not_matched", ""),          # several, no selector
            ([STUDENT], "student_not_matched", "Nobody"),            # selector matches none
            ([STUDENT, SECOND], "student_not_matched", "Example"),   # selector matches several
        ]
        for students, expected, selector in cases:
            with self.subTest(expected=expected, selector=selector):
                self.decrypted = plaintext(student=selector)
                code, worker = self.run_watch([self.claim()], source=factory(students=students))
                self.assertEqual(worker.results(), [expected])
                self.assertFalse(self.out.exists())
                self.reset()

    # With two students, the stored selector must resolve to the right one later.
    def test_stored_selector_resolves_to_chosen_student(self):
        self.decrypted = plaintext(student="Sam")
        self.run_watch([self.claim()], source=factory(students=[STUDENT, SECOND]))
        selector = json.loads((self.dir / enroll.RESULT_FILE).read_text())["student"]
        self.assertIs(choose_student([STUDENT, SECOND], selector), SECOND)

    # A second claim with nothing new must not touch anything or post a result.
    def test_empty_claims_do_nothing_until_expiry(self):
        code, worker = self.run_watch([])
        self.assertEqual(code, 3)
        self.assertEqual(worker.results(), [])
        self.assertFalse(self.out.exists())

    # An expired link must not leave a usable private key on disk.
    def test_expired_link_removes_key_and_exits_nonzero(self):
        self.clock.now = NOW + dt.timedelta(days=2)
        code, worker = self.run_watch([])
        self.assertEqual(code, 3)
        self.assertEqual(worker.calls, [])
        self.assertFalse((self.dir / enroll.KEY_FILE).exists())

    def test_worker_reporting_expired_removes_key(self):
        code, _ = self.run_watch([{"ciphertext": None, "status": "expired", "expiresAt": None}])
        self.assertEqual(code, 3)
        self.assertFalse((self.dir / enroll.KEY_FILE).exists())

    def test_transient_worker_errors_do_not_crash(self):
        calls = {"n": 0}

        def flaky(url, body, bearer):
            calls["n"] += 1
            if calls["n"] < 3:
                raise enroll.WorkerUnavailable("down")
            return 200, {"ciphertext": None, "status": "none", "expiresAt": None}
        with contextlib.redirect_stderr(io.StringIO()):
            code = enroll.watch(CONFIG, self.dir, self.out, 15, http=flaky, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(code, 3)
        self.assertEqual(calls["n"], 3)

    # Malformed plaintext: bad JSON/version is try_later; an unusable password is wrong_login.
    def test_malformed_plaintext_never_creates_password_file(self):
        cases = [(b"not json", "try_later"), (plaintext(v=2), "try_later"),
                 (plaintext(password=7), "try_later"),
                 (plaintext(password="line1\nline2"), "wrong_login"), (plaintext(password=""), "wrong_login")]
        for raw, expected in cases:
            with self.subTest(expected=expected, raw=raw[:12]):
                self.decrypted = raw
                code, worker = self.run_watch([self.claim()])
                self.assertEqual(worker.results(), [expected])
                self.assertFalse(self.out.exists())
                self.reset()

    def test_decrypt_failure_reports_try_later(self):
        with patch.object(enroll, "decrypt", side_effect=enroll.EnrollError("decrypt_failed")):
            code, worker = self.run_watch([self.claim()])
        self.assertEqual(worker.results(), ["try_later"])

    # Secrets must not appear in output or any file we leave behind.
    def test_password_never_in_output_or_files(self):
        self.run_watch([self.claim()])
        self.assertNotIn(PASSWORD, self.output)
        files = self.all_files_text()
        self.assertEqual(files.count(PASSWORD), 1)  # only the password file itself
        self.assertEqual(self.out.read_text(), PASSWORD + "\n")
        for name in (enroll.STATE_FILE, enroll.RESULT_FILE):
            self.assertNotIn(PASSWORD, (self.dir / name).read_text())

    def test_failure_leaves_no_password_anywhere(self):
        self.run_watch([self.claim()], source=factory(sign_in_error=DataSourceError("x", status=401)))
        self.assertNotIn(PASSWORD, self.output + self.all_files_text())

    # A restart after the local work finished must still tell the Worker.
    def test_restart_after_local_success_reposts_connected(self):
        self.run_watch([self.claim()])
        worker = FakeWorker([])
        enroll.watch(CONFIG, self.dir, self.out, 15, http=worker, clock=self.clock, sleep=self.clock.sleep)
        self.assertEqual(worker.results(), ["connected"])


class WorkerTrustTests(unittest.TestCase):
    # A secret must never be offered to a host the household did not approve.
    def test_unlisted_host_refused_before_any_request(self):
        sent = []
        config = {"endpoint": "https://evil.example.net/api/publish", "publisherSecret": "s" * 40}
        with self.assertRaises(enroll.EnrollError):
            enroll.Worker(config, lambda *a: sent.append(a))
        self.assertEqual(sent, [])

    def test_non_https_or_port_refused(self):
        for endpoint in ("http://bus-arrival.example.workers.dev/api/publish",
                         ORIGIN + ":8443/api/publish", "https://u:p@bus-arrival.example.workers.dev/api/publish"):
            with self.subTest(endpoint=endpoint), self.assertRaises(enroll.EnrollError):
                enroll.Worker({"endpoint": endpoint, "publisherSecret": "s" * 40})

    # A redirect must not be followed (it would carry the bearer to another host).
    def test_redirect_is_not_followed(self):
        opened = []

        class Opener:
            def open(self, request, timeout=None):
                opened.append(request.full_url)
                raise urllib.error.HTTPError(request.full_url, 302, "Found",
                                             {"Location": "https://evil.example.net/"}, io.BytesIO(b""))
        with patch("urllib.request.build_opener", lambda *handlers: Opener()):
            status, body = enroll.default_http(ORIGIN + "/api/setup/claim", {}, "tok")
        self.assertEqual((status, body), (302, None))
        self.assertEqual(opened, [ORIGIN + "/api/setup/claim"])

    def test_default_transport_installs_no_redirect_handler(self):
        handlers = []

        class Opener:
            def open(self, request, timeout=None):
                raise OSError

        with patch("urllib.request.build_opener", lambda *h: handlers.extend(h) or Opener()):
            with self.assertRaises(enroll.WorkerUnavailable):
                enroll.default_http(ORIGIN + "/x", {}, "tok")
        self.assertIn(enroll.NoRedirect, handlers)


class IssueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="enroll-test-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.dir = enroll.prepare_state_dir(self.root / "state")
        self.calls = []
        patcher = patch.object(enroll, "generate_key", self.fake_key)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_key(self, path, bits=4096):
        Path(path).write_bytes(b"key")
        os.chmod(path, 0o600)
        return "PUB"

    def http(self, url, body, bearer):
        self.calls.append((url, body))
        return 200, {"url": ORIGIN + "/setup#TOKEN123", "expiresAt": EXPIRES}

    def issue(self, **kw):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = enroll.issue(CONFIG, self.dir, http=self.http, clock=Clock(), **kw)
        return code, out.getvalue()

    # The link is a bearer capability; it belongs in the 0600 file, not on stdout.
    def test_issue_prints_no_token_and_writes_private_files(self):
        code, out = self.issue()
        self.assertEqual(code, 0)
        self.assertNotIn("TOKEN123", out)
        self.assertIn("TOKEN123", (self.dir / enroll.LINK_FILE).read_text())
        for name in (enroll.LINK_FILE, enroll.STATE_FILE, enroll.KEY_FILE):
            self.assertEqual(stat.S_IMODE((self.dir / name).stat().st_mode), 0o600)
        self.assertEqual(self.calls[0][1], {"publicKey": "PUB"})
        self.assertEqual(enroll.load_state(self.dir), {"status": "waiting", "expiresAt": EXPIRES})

    # Re-issuing silently would invalidate a link the parent may already hold.
    def test_unexpired_enrollment_not_replaced_without_flag(self):
        self.issue()
        code, _ = self.issue()
        self.assertEqual(code, enroll.EXIT_PENDING)
        self.assertEqual(len(self.calls), 1)
        code, _ = self.issue(replace=True)
        self.assertEqual(code, 0)

    # A refused link request must not destroy the existing key.
    def test_refused_link_keeps_existing_key_and_cleans_temp(self):
        self.issue()
        self.http = lambda *a: (401, {})
        code, _ = self.issue(replace=True)
        self.assertEqual(code, enroll.EXIT_ERROR)
        self.assertEqual((self.dir / enroll.KEY_FILE).read_bytes(), b"key")
        self.assertFalse((self.dir / (enroll.KEY_FILE + ".new")).exists())

    def test_state_dir_must_be_owner_only_and_outside_code(self):
        os.chmod(self.dir, 0o755)
        with self.assertRaises(enroll.EnrollError):
            enroll.prepare_state_dir(self.dir)
        with self.assertRaises(enroll.EnrollError):
            enroll.prepare_state_dir(enroll.CODE_ROOT / "tests" / "enroll-state-should-not-exist")
        self.assertFalse((enroll.CODE_ROOT / "tests" / "enroll-state-should-not-exist").exists())


@unittest.skipUnless(shutil.which("openssl") or os.path.exists("/usr/bin/openssl"), "openssl required")
class RealCryptoTests(unittest.TestCase):
    # Proves the module's key and decrypt command agree with a standard OAEP/SHA-256 encryption.
    def test_round_trip_with_openssl_encrypt(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            key = tmp / "key.pem"
            public_b64 = enroll.generate_key(key, bits=2048)
            self.assertEqual(stat.S_IMODE(key.stat().st_mode), 0o600)
            (tmp / "pub.der").write_bytes(base64.b64decode(public_b64))
            (tmp / "plain").write_bytes(plaintext())
            openssl = enroll.openssl_path()
            subprocess.run([openssl, "pkeyutl", "-encrypt", "-pubin", "-keyform", "DER", "-inkey", str(tmp / "pub.der"),
                            "-pkeyopt", "rsa_padding_mode:oaep", "-pkeyopt", "rsa_oaep_md:sha256",
                            "-pkeyopt", "rsa_mgf1_md:sha256", "-in", str(tmp / "plain"), "-out", str(tmp / "cipher")],
                           check=True, capture_output=True)
            result = enroll.decrypt(key, (tmp / "cipher").read_bytes(), tmp)
            self.assertEqual(result, plaintext())
            self.assertEqual([p.name for p in tmp.iterdir() if p.name.startswith(".tmp")], [])


if __name__ == "__main__":
    unittest.main()
