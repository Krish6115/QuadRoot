"""
End-to-end tests: a real daemon, a real attacker, real files, real processes.

Each run copies the scripts to a temporary directory and starts a daemon on a
free port, so your own sandbox and a running daemon are left alone.

    python -m unittest discover -s tests -v          (from python_implementation)

Tests that need the Linux kernel sensor are skipped where it is unavailable.
"""
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

SOURCE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, SOURCE)
import defense  # noqa: E402  (only for the canary content)

CANARY = "000_urgent_salary_audit.xlsx"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Daemon:
    def __init__(self, extra_env=None):
        self.dir = tempfile.mkdtemp(prefix="canary-test-")
        for name in ("attacker.py", "defense.py", "fanwatch.py"):
            shutil.copy(os.path.join(SOURCE, name), self.dir)
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.log = open(os.path.join(self.dir, "daemon.log"), "w")
        env = {**os.environ, "CANARY_PORT": str(self.port), "CANARY_HOST": "127.0.0.1",
               "PYTHONDONTWRITEBYTECODE": "1", "CANARY_WAZUH_ALERTS": ""}
        if extra_env:
            env.update({k: v.replace("{dir}", self.dir) for k, v in extra_env.items()})
        self.proc = subprocess.Popen([sys.executable, "-u", "defense.py"], cwd=self.dir, env=env,
                                     stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.time() + 20
        while True:
            try:
                self.state()
                break
            except OSError:
                if time.time() > deadline or self.proc.poll() is not None:
                    raise RuntimeError("daemon did not start: " + self.output())
                time.sleep(0.2)
        time.sleep(0.5)

    def output(self):
        with open(os.path.join(self.dir, "daemon.log")) as f:
            return f.read()

    def request(self, path, body=None, headers=None, raw=None):
        data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
        hdrs = {} if data is None else {"Content-Type": "application/json"}
        hdrs.update(headers or {})
        req = urllib.request.Request(self.base + path, data, hdrs)
        with urllib.request.urlopen(req, timeout=20) as res:
            return json.load(res)

    def state(self):
        return self.request("/api/state")

    def attack(self, *args, delay=0.3):
        """Run the simulator from a 'terminal' and wait for it to end."""
        subprocess.run([sys.executable, "attacker.py", "--delay", str(delay), *args], cwd=self.dir,
                       capture_output=True, timeout=90)
        time.sleep(1.0)
        return self.state()

    def path(self, name):
        return os.path.join(self.dir, "sandbox", name)

    def stop(self):
        self.proc.kill()
        self.proc.wait()
        self.log.close()
        shutil.rmtree(self.dir, ignore_errors=True)


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.d = Daemon()
        cls.kernel = cls.d.state()["readDetection"]

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def setUp(self):
        self.d.request("/api/reset", {})
        self.d.request("/api/config", {"mode": "active", "policy": "canary+behaviour"})
        time.sleep(0.6)

    def assertStopped(self, s, max_lost=0):
        self.assertEqual(s["status"], "MITIGATED", self.d.output()[-2000:])
        self.assertLessEqual(s["locked"], max_lost, self.d.output()[-2000:])
        self.assertFalse(s["attackerRunning"])
        self.assertLess(s["latencyMs"], 2000)  # requirement: under 2 seconds


class Detection(Base):
    def test_standard_attack_loses_nothing(self):
        s = self.d.attack()
        self.assertStopped(s)
        self.assertEqual(s["preserved"], s["totalUser"])

    def test_canary_only_policy(self):
        self.d.request("/api/config", {"policy": "canary"})
        self.assertStopped(self.d.attack())

    def test_repeated_attacks_without_restore(self):
        for n in range(1, 5):
            s = self.d.attack()
            self.assertStopped(s)
            self.assertEqual(s["kills"], n)

    def test_stealth_attack(self):
        s = self.d.attack("--profile", "stealth")
        self.assertStopped(s, max_lost=2)
        self.assertEqual(s["detectSource"], "behaviour")

    def test_slow_stealth_attack(self):
        self.assertStopped(self.d.attack("--profile", "stealth", delay=2.5), max_lost=2)

    def test_stealth_with_other_extension(self):
        self.assertStopped(self.d.attack("--profile", "stealth", "--ext", ".enc"), max_lost=2)

    def test_stealth_in_place_encryption(self):
        self.assertStopped(self.d.attack("--profile", "stealth", "--ext", ""), max_lost=2)

    def test_passive_mode_only_logs(self):
        self.d.request("/api/config", {"mode": "passive"})
        s = self.d.attack()
        self.assertEqual(s["status"], "BREACHED")
        self.assertEqual(s["locked"], s["totalUser"])
        self.assertEqual((s["alerts"], s["kills"]), (1, 0))

    def test_canary_only_misses_stealth(self):
        """Documents why the behaviour detector exists."""
        self.d.request("/api/config", {"policy": "canary"})
        s = self.d.attack("--profile", "stealth")
        self.assertEqual(s["status"], "BREACHED")

    def test_ordinary_edit_of_user_file_is_not_an_alert(self):
        for name in ("patch_notes.txt", "contract_draft_v2.docx", "api_secrets.env"):
            with open(self.d.path(name), "a") as f:
                f.write("a perfectly normal line of text added by a person\n")
        time.sleep(1.2)
        self.assertEqual(self.d.state()["alerts"], 0)

    def test_dashboard_launch(self):
        self.assertTrue(self.d.request("/api/attack", {"profile": "standard", "delay": 0.3})["ok"])
        deadline = time.time() + 20
        while self.d.state()["status"] not in ("MITIGATED", "BREACHED") and time.time() < deadline:
            time.sleep(0.2)
        self.assertStopped(self.d.state())

    def test_restore_during_attack(self):
        self.d.request("/api/config", {"mode": "passive"})
        self.d.request("/api/attack", {"delay": 0.5})
        time.sleep(2.0)
        self.d.request("/api/reset", {})
        time.sleep(1.5)
        s = self.d.state()
        self.assertEqual((s["status"], s["locked"], s["attackerRunning"]), ("MONITORING", 0, False))

    def test_incident_log_is_written(self):
        self.d.attack()
        with open(os.path.join(self.d.dir, "incidents.jsonl")) as f:
            events = [json.loads(line)["event"] for line in f]
        self.assertIn("alert", events)
        self.assertIn("process_killed", events)


class CanaryTampering(Base):
    def tamper_then_attack(self, tamper):
        tamper(self.d.path(CANARY))
        time.sleep(1.2)
        s = self.d.state()
        self.assertEqual(s["alerts"], 1, self.d.output()[-2000:])
        # redeployed with its original hash. Ask the daemon: on Linux, reading the
        # canary from here would (correctly) be blocked and raise another alert.
        entry = next(f for f in s["files"] if f["name"] == CANARY)
        # "preserved" when the kernel sensor killed the tampering process
        self.assertIn(entry["status"], ("clean", "preserved"))
        time.sleep(0.8)
        self.d.request("/api/config", {"mode": "active"})
        self.assertStopped(self.d.attack())

    def test_delete(self):
        self.tamper_then_attack(os.remove)

    def test_rename(self):
        self.tamper_then_attack(lambda p: os.rename(p, p + ".bak"))

    def test_edit_by_another_process(self):
        code = "import sys; open(sys.argv[1], 'a').write('tampered')"
        self.tamper_then_attack(lambda p: subprocess.run([sys.executable, "-c", code, p]))


class Api(Base):
    def status(self, *args, **kwargs):
        try:
            self.d.request(*args, **kwargs)
            return 200
        except urllib.error.HTTPError as e:
            return e.code

    def test_foreign_web_page_is_refused(self):
        evil = {"Origin": "http://evil.example"}
        self.assertEqual(self.status("/api/state", headers=evil), 403)
        self.assertEqual(self.status("/api/config", {"mode": "passive"}, headers=evil), 403)
        self.assertEqual(self.d.state()["mode"], "active")

    def test_dns_rebinding_host_is_refused(self):
        self.assertEqual(self.status("/api/state", headers={"Host": "evil.example:5000"}), 403)

    def test_local_dashboard_is_allowed(self):
        self.assertEqual(self.status("/api/state", headers={"Origin": "http://localhost:5173"}), 200)

    def test_form_post_is_refused(self):
        self.assertEqual(self.status("/api/reset", raw=b"x=1", headers={"Content-Type": "text/plain"}), 415)

    def test_bad_body_is_refused(self):
        self.assertEqual(self.status("/api/attack", raw=b'{"delay": "soon"}'), 400)
        self.assertEqual(self.status("/api/attack", raw=b"[1,2]"), 400)

    def test_unknown_route(self):
        self.assertEqual(self.status("/api/nope"), 404)


class WazuhFeed(unittest.TestCase):
    """The daemon's reading of alerts.json (the live manager is checked by wazuh_live_check.py)."""

    @classmethod
    def setUpClass(cls):
        cls.d = Daemon({"CANARY_WAZUH_ALERTS": "{dir}/alerts.json"})
        cls.feed = os.path.join(cls.d.dir, "alerts.json")
        with open(cls.feed, "w") as f:
            f.write("")
        time.sleep(1.0)

    @classmethod
    def tearDownClass(cls):
        cls.d.stop()

    def write(self, rule, event, name, sha="0" * 64):
        with open(self.feed, "a") as f:
            f.write(json.dumps({"rule": {"id": rule, "level": 15},
                                "syscheck": {"path": "/monitored/" + name, "event": event,
                                             "sha256_after": sha}}) + "\n")

    def test_only_real_canary_alerts_are_counted(self):
        self.d.request("/api/reset", {})
        time.sleep(2.5)
        # hash of the deployed canary, computed without opening it (Linux would block that)
        text = defense.CANARIES[CANARY].replace(chr(10), os.linesep)  # text mode on disk
        pristine = hashlib.sha256(text.encode())
        self.write("100100", "added", CANARY + ".locked")            # counted
        self.write("100100", "modified", CANARY)                     # counted
        self.write("100100", "added", CANARY, pristine.hexdigest())  # our own redeploy
        self.write("100100", "deleted", CANARY + ".locked")          # clean-up
        self.write("550", "modified", "patch_notes.txt")             # not a canary rule
        with open(self.feed, "a") as f:
            f.write("not json\n")
        time.sleep(1.5)
        s = self.d.state()
        self.assertEqual(s["wazuh"]["alerts"], 2, self.d.output()[-2000:])
        self.assertEqual((s["status"], s["kills"]), ("MONITORING", 0))  # informs, never kills


class KernelSensor(Base):
    """Linux + CAP_SYS_ADMIN only."""

    def setUp(self):
        if not self.kernel:
            self.skipTest("fanotify not available on this platform")
        super().setUp()

    def read_canary(self):
        code = "import sys; sys.stdout.write(open(sys.argv[1]).read())"
        return subprocess.run([sys.executable, "-c", code, self.d.path(CANARY)],
                              capture_output=True, text=True, timeout=20)

    def test_reading_a_canary_kills_the_reader(self):
        result = self.read_canary()
        time.sleep(1.0)
        s = self.d.state()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "", "canary content must never reach the reader")
        self.assertEqual((s["status"], s["detectSource"], s["kills"]), ("MITIGATED", "canary-access", 1))
        self.assertLess(s["latencyMs"], 2000)

    def test_passive_mode_reports_read_without_blocking(self):
        self.d.request("/api/config", {"mode": "passive"})
        result = self.read_canary()
        time.sleep(1.0)
        s = self.d.state()
        self.assertTrue(result.stdout.startswith("CANARY:"))
        self.assertEqual((s["alerts"], s["kills"], s["detectSource"]), (1, 0, "canary-access"))

    def test_renamed_attacker_is_still_caught(self):
        """Attribution comes from the kernel, not from the script name."""
        for extra in ([], ["--profile", "stealth"]):
            self.d.request("/api/reset", {})
            time.sleep(0.6)
            disguised = os.path.join(self.d.dir, "totally_normal_updater.py")
            shutil.copy(os.path.join(self.d.dir, "attacker.py"), disguised)
            result = subprocess.run([sys.executable, disguised, "--delay", "0.3", *extra],
                                    cwd=self.d.dir, capture_output=True, timeout=60)
            time.sleep(1.0)
            s = self.d.state()
            self.assertEqual(result.returncode, -9, self.d.output()[-2000:])
            self.assertEqual(s["kills"], 1)
            self.assertLessEqual(s["locked"], 2)

    def test_standard_attack_does_not_even_encrypt_the_canary(self):
        s = self.d.attack()
        self.assertStopped(s)
        self.assertFalse(os.path.exists(self.d.path(CANARY + ".locked")))


if __name__ == "__main__":
    unittest.main()
