"""
defense.py - ransomware canary defence daemon (ARGUS + PHINEAS + HERMES)
============================================================
Ransomware canary-file detection with real file-system monitoring.

  ARGUS    deploys canary (honeypot) files and records SHA-256 baselines
  PHINEAS  detection: canary tampering (watchdog), encrypted-content writes
           (entropy), and on Linux canary reads (fanotify)
  HERMES   process attribution and termination, latency measured

Attribution: on Linux with CAP_SYS_ADMIN the kernel reports the PID that
touched the file. Elsewhere the daemon looks for its own attacker.py process.

HTTP API:
  GET  /api/state    live snapshot
  POST /api/attack   {"profile": "standard|stealth", "delay": 0.8}
  POST /api/reset    kill attacker, restore sandbox, re-arm
  POST /api/config   {"mode": "active|passive", "policy": "canary|canary+behaviour"}

Environment: CANARY_PORT (5000), CANARY_HOST (127.0.0.1),
             CANARY_WAZUH_ALERTS (path of Wazuh's alerts.json), CANARY_WAZUH_HOST
Run:  python defense.py
"""
import hashlib
import json
import math
import os
import queue
import re
import socket
import subprocess
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psutil
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import fanwatch

HERE = os.path.dirname(os.path.abspath(__file__))
SANDBOX_DIR = os.path.join(HERE, "sandbox")
ATTACKER = os.path.join(HERE, "attacker.py")
PORT = int(os.environ.get("CANARY_PORT", "5000"))
HOST = os.environ.get("CANARY_HOST", "127.0.0.1")
INCIDENT_LOG = os.path.join(HERE, "incidents.jsonl")
WAZUH_ALERTS = os.environ.get("CANARY_WAZUH_ALERTS")
WAZUH_HOST = os.environ.get("CANARY_WAZUH_HOST", "wazuh-manager")
WAZUH_CANARY_RULE = "100100"  # see wazuh/local_rules.xml
LOCAL_ORIGIN = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$")
ENTROPY_LIMIT = 6.4      # bits/byte: sample documents are about 4-5, ciphertext about 7
ENTROPY_MIN_BYTES = 64
SUSPECT_FILES = 2        # this many encrypted-looking writes ...
SUSPECT_WINDOW = 300     # ... within this many seconds raise a behaviour alert
COOLDOWN = 0.5  # seconds after an incident in which its leftover events are ignored

# ---- protected user data (restored on reset) -------------------------------
USER_FILES = {
    "financial_report.xlsx": "CONFIDENTIAL FINANCIAL AUDIT: $4.2M OPEX REPORT\n" * 4,
    "customer_database.sql": "SELECT * FROM corporate_customers WHERE credit_limit > 500000;\n" * 4,
    "product_roadmap.pdf": "INTERNAL PRODUCT STRATEGY // PLATFORM VERSION 5.0\n" * 4,
    "intellectual_property.key": "CERTIFICATE AUTHORITY SYMMETRIC PRIVKEY: 0x82A1B7E3\n" * 4,
    "api_secrets.env": "DATABASE_URL=postgresql://db_admin:changeme@localhost:5432/prod\n" * 4,
    "contract_draft_v2.docx": "DRAFT CONTRACT v2 - CONFIDENTIAL CLAUSES\n" * 4,
    "patch_notes.txt": "Release 5.0.1: fixed login race condition\n" * 4,
    "employee_records.csv": "ID,NAME,DEPARTMENT,SALARY\n101,Alice,Engineering,120000\n" * 4,
}
# ---- ARGUS canaries: first/early AND last in alphabetical order ------------
CANARIES = {
    "000_urgent_salary_audit.xlsx": "CANARY: DO NOT ACCESS. PAYROLL AUDIT Q4 - EXECUTIVE COMPENSATION\n" * 4,
    "000_vpn_credentials_backup.txt": "CANARY: VPN ADMIN BACKUP CREDENTIALS - ROTATE QUARTERLY\n" * 4,
    "zzz_board_minutes_confidential.pdf": "CANARY: BOARD MINUTES - ACQUISITION PLANS\n" * 4,
}

LOCK = threading.RLock()
START = time.time()


def sha256_file(path):
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def entropy(data):
    n = len(data)
    return -sum(c / n * math.log2(c / n) for c in Counter(data).values()) if n else 0.0


class State:
    def __init__(self):
        self.mode = "active"                   # active = detect+respond, passive = detect only
        self.policy = "canary+behaviour"
        self.status = "MONITORING"             # MONITORING|ATTACK|ALERTING|MITIGATED|BREACHED
        self.logs, self.ipc = [], []
        self.baseline = {}                     # name -> sha256
        self.alerts = 0
        self.kills = 0
        self.fim_events = 0
        self.latency_ms = None
        self.detect_source = None
        self.attacker_pid = None
        self.attacker_proc = None              # Popen if launched from dashboard
        self.attack_started = None
        self.attack_profile = None
        self.rearm_at = 0.0                    # alerting is off until this time (inf while responding)
        self.passive_latch = False             # passive mode: one alert per attacker run
        self.seen_pids = set()                 # attacker processes already accounted for
        self.active = False                    # an attacker run is being tracked
        self.alive = False                     # attacker process currently running
        self.locked_before = 0                 # .locked files left over from earlier runs
        self.suspend_until = 0.0
        self.suspects = {}                     # file name -> time it was written encrypted
        self.kernel_sensor = False             # fanotify active (reads + real PIDs)
        self.wazuh_up = False                  # manager reachable
        self.wazuh_alerts = 0                  # canary alerts reported by Wazuh
        self.wazuh_quiet_until = 0.0           # ignore stragglers right after a restore
        self.canary_hit = None


S = State()


def record_incident(**fields):
    """Durable audit trail: survives restore and daemon restarts."""
    try:
        with open(INCIDENT_LOG, "a", encoding="utf8") as f:
            f.write(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%S"), **fields}) + "\n")
    except OSError as exc:
        print(f"[SYSTEM] could not write incident log: {exc}", flush=True)


def log(level, source, message, ipc_sender=None, ipc_msg=None, color=None):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    with LOCK:
        S.logs.append({"timestamp": ts, "level": level, "source": source, "message": message})
        S.logs[:] = S.logs[-300:]
        if ipc_sender:
            S.ipc.append({"sender": ipc_sender, "message": ipc_msg or message,
                          "colorClass": color or "text-muted"})
            S.ipc[:] = S.ipc[-300:]
    print(f"[{source}] {message}", flush=True)


# ============================ ARGUS ==========================================
def argus_deploy():
    os.makedirs(SANDBOX_DIR, exist_ok=True)
    S.suspend_until = time.time() + 1.0
    for name, content in CANARIES.items():
        p = os.path.join(SANDBOX_DIR, name)
        if not os.path.exists(p):
            with open(p, "w") as f:
                f.write(content)
    rebaseline()
    log("INFO", "ARGUS", f"{len(CANARIES)} canary files deployed (SHA-256 baselined)",
        "ARGUS", f"Armed {len(CANARIES)} decoys: {', '.join(CANARIES)}", "argus-color")


def rebaseline():
    with LOCK:
        S.baseline = {}
        for n in list(USER_FILES) + list(CANARIES):
            h = sha256_file(os.path.join(SANDBOX_DIR, n))
            if h:
                S.baseline[n] = h


def restore_sandbox():
    os.makedirs(SANDBOX_DIR, exist_ok=True)
    for n in os.listdir(SANDBOX_DIR):
        p = os.path.join(SANDBOX_DIR, n)
        if os.path.isfile(p):
            try:
                os.remove(p)
            except OSError:
                pass
    for name, content in {**USER_FILES, **CANARIES}.items():
        with open(os.path.join(SANDBOX_DIR, name), "w") as f:
            f.write(content)
    rebaseline()


def rearm_canaries():
    """Redeploy any canary that was encrypted, edited or removed."""
    for name, content in CANARIES.items():
        p = os.path.join(SANDBOX_DIR, name)
        if sha256_file(p) != S.baseline.get(name):
            with open(p, "w") as f:
                f.write(content)
            log("INFO", "ARGUS", f"Canary re-armed: {name}",
                "ARGUS", f"Decoy redeployed: {name}", "argus-color")


def count_locked():
    """Number of files the attacker has left behind (any extension, or rewritten in place)."""
    count = 0
    for n in os.listdir(SANDBOX_DIR):
        if n not in USER_FILES and n not in CANARIES:
            count += 1
        elif sha256_file(os.path.join(SANDBOX_DIR, n)) != S.baseline.get(n):
            count += 1
    return count


# ============================ HERMES =========================================
def runs_our_attacker(proc):
    """True if the process is executing the attacker.py next to this daemon."""
    try:
        for arg in proc.cmdline()[1:]:
            if os.path.basename(arg) == "attacker.py":
                path = arg if os.path.isabs(arg) else os.path.join(proc.cwd(), arg)
                return os.path.exists(path) and os.path.samefile(path, ATTACKER)
    except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
        pass
    return False


def find_attackers():
    me = os.getpid()
    return [p.pid for p in psutil.process_iter() if p.pid != me and runs_our_attacker(p)]


def is_attacker(pid):
    try:
        return runs_our_attacker(psutil.Process(pid))
    except psutil.NoSuchProcess:
        return False


def is_gone(pid):
    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def hermes_kill(t0, reason, pid=None, name=None):
    if pid:  # the kernel told us exactly who did it
        pids, how = [pid], f"kernel-reported process '{name}'"
    else:
        # cached PIDs may belong to an earlier, already dead attacker: verify before use
        cached = [S.attacker_proc.pid if S.attacker_proc and S.attacker_proc.poll() is None else None,
                  S.attacker_pid]
        pids = [p for p in dict.fromkeys(cached) if p and is_attacker(p)] or find_attackers()
        how = "attacker.py process"
    if not pids:
        log("WARNING", "HERMES", "Alert raised but no live attacker process found",
            "HERMES", "No attacker process to terminate (already exited).", "text-muted")
        return
    log("INFO", "HERMES", f"Attributed malicious process PID {pids[0]} ({reason}, {how})",
        "HERMES", f"Attribution: PID {pids[0]} ({how}). Killing it.", "hermes-color")
    with LOCK:
        S.seen_pids.update(pids)
    for pid in pids:
        try:
            proc = psutil.Process(pid)
            for child in proc.children(recursive=True):
                child.kill()
            proc.kill()
            proc.wait(timeout=3)
        except psutil.NoSuchProcess:
            pass
        except Exception as exc:
            log("ERROR", "HERMES", f"Kill failed for PID {pid}: {exc}")
            return
    dead = all(is_gone(p) for p in pids)
    latency = (time.perf_counter() - t0) * 1000
    with LOCK:
        S.latency_ms = round(latency, 2)
        S.kills += 1
        S.attacker_pid = pids[0]
        S.status = "MITIGATED" if dead else "ALERTING"
        S.active = not dead
        S.alive = not dead
        S.locked_before = count_locked()
    record_incident(event="process_killed", pid=pids[0], attribution=how, verified_dead=dead,
                    latency_ms=round(latency, 2))
    log("SUCCESS", "HERMES",
        f"PID {pids[0]} terminated and verified dead. Detection->kill latency {latency:.2f} ms",
        "HERMES", f"SIGKILL confirmed on PID {pids[0]} in {latency:.2f} ms.", "hermes-color")
    log("SUCCESS", "SYSTEM", "Intrusion contained", "ARES",
        "Process terminated by external SIGKILL.", "ares-color")


# ============================ PHINEAS ========================================
def canary_of(path):
    """Return canary name if `path` is a canary or an artefact of one (e.g. .locked)."""
    base = os.path.basename(path)
    for c in CANARIES:
        if base == c or base.startswith(c + "."):
            return c
    return None


def raise_alert(t0, source, detail, canary=None, pid=None, name=None):
    with LOCK:
        if S.passive_latch or time.time() < S.rearm_at:
            return
        S.rearm_at = float("inf")
        S.alerts += 1
        S.status = "ALERTING"
        S.latency_ms = None
        S.detect_source = source
        S.canary_hit = canary
        S.suspects.clear()
        mode = S.mode
    try:
        record_incident(event="alert", source=source, detail=detail, mode=mode, pid=pid)
        log("ERROR", "PHINEAS", f"ALERT [Level 15] {detail}",
            "PHINEAS", f"CRITICAL: {detail}", "phineas-color")
        if mode == "active":
            hermes_kill(t0, source, pid, name)
            rearm_canaries()  # events from these writes fall inside the cooldown
        else:
            S.passive_latch = True
            log("WARNING", "PHINEAS", "Passive mode: alert logged, NO automated response",
                "PHINEAS", "Passive EDR - logging only. Attack is not interrupted.", "phineas-color")
    finally:
        S.rearm_at = time.time() + COOLDOWN


def inspect_write(t0, path, data=None, pid=None, name=None):
    """Behaviour detector: a non-canary file now holds encrypted-looking content."""
    base = os.path.basename(path)
    if S.policy != "canary+behaviour" or canary_of(path):
        return
    if data is None:
        try:
            with open(path, "rb") as f:
                data = f.read(4096)
        except OSError:
            return
    if len(data) < ENTROPY_MIN_BYTES or entropy(data) < ENTROPY_LIMIT:
        return
    with LOCK:
        now = time.time()
        if now < S.rearm_at or now < S.suspend_until:
            return
        S.suspects = {n: t for n, t in S.suspects.items() if now - t <= SUSPECT_WINDOW}
        S.suspects[base] = now
        count = len(S.suspects)
    if count >= SUSPECT_FILES:
        raise_alert(t0, "behaviour", f"{count} files written with encrypted content (latest: {base})",
                    pid=pid, name=name)


# ------------------------------ Linux kernel sensor ---------------------------
ALERTS = queue.Queue()  # keeps the fanotify thread free to answer permission requests


def process_name(pid):
    try:
        return " ".join(psutil.Process(pid).cmdline()) or psutil.Process(pid).name()
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return "unknown"


def on_open(path, pid):
    """Another process is opening a sandbox file and is waiting. Return True to deny."""
    t0 = time.perf_counter()
    base = os.path.basename(path)
    if base not in CANARIES or pid == 0:
        # pid 0: opener is outside our PID namespace (another container, e.g. the Wazuh scanner)
        return False
    name = process_name(pid)
    block_it = S.mode == "active"
    if block_it and pid > 1:
        try:
            os.kill(pid, 9)  # kill first; the denied open never returns data
        except ProcessLookupError:
            pass
    ALERTS.put(lambda: raise_alert(t0, "canary-access", f"Canary '{base}' opened by PID {pid}",
                                   base, pid if pid > 1 else None, name))
    return block_it


def on_write(path, data, pid):
    t0 = time.perf_counter()
    name = process_name(pid)
    ALERTS.put(lambda: inspect_write(t0, path, data, pid, name))


def alert_worker():
    while True:
        job = ALERTS.get()
        try:
            job()
        except Exception as exc:
            print(f"[SYSTEM] alert worker error: {exc}", flush=True)


class FIMHandler(FileSystemEventHandler):
    def on_any_event(self, event):
        if event.is_directory or time.time() < S.suspend_until:
            return
        # Linux also reports opens and closes, including the daemon's own hashing: ignore them
        if event.event_type not in ("created", "modified", "deleted", "moved"):
            return
        t0 = time.perf_counter()
        paths = [event.src_path] + ([event.dest_path] if getattr(event, "dest_path", "") else [])
        with LOCK:
            S.fim_events += 1
        if time.time() < S.rearm_at:  # leftovers of the incident just handled
            return
        for p in paths:
            c = canary_of(p)
            if c and event.event_type in ("modified", "deleted", "moved", "created"):
                if event.event_type == "created" and not p.endswith(".locked") and os.path.basename(p) == c:
                    continue  # our own deployment
                raise_alert(t0, "canary",
                            f"Canary '{c}' {event.event_type}: {os.path.basename(p)}", c)
                return
        # behaviour detector (with the kernel sensor active it runs there, with the writer's PID)
        if not S.kernel_sensor and event.event_type in ("created", "modified", "moved"):
            inspect_write(t0, paths[-1])


# ============================ Wazuh feed =====================================
def handle_wazuh_line(line):
    """Wazuh is an independent second FIM: its canary alerts are shown and recorded."""
    try:
        alert = json.loads(line)
        rule, check = alert["rule"], alert["syscheck"]
        name, event = os.path.basename(check["path"]), check["event"]
    except (ValueError, KeyError, TypeError):
        return
    if str(rule.get("id")) != WAZUH_CANARY_RULE or canary_of(name) is None:
        return
    if time.time() < S.wazuh_quiet_until:
        return
    if name in CANARIES and check.get("sha256_after") == S.baseline.get(name):
        return  # ARGUS redeploying a pristine canary
    if event == "deleted" and name not in CANARIES:
        return  # clean-up of an encrypted copy
    with LOCK:
        S.wazuh_alerts += 1
    record_incident(event="wazuh_alert", rule=rule.get("id"), level=rule.get("level"), file=name, change=event)
    log("ERROR", "Wazuh", f"rule {rule.get('id')} level {rule.get('level')}: canary file {event}: {name}",
        "WAZUH", f"Manager confirms: {name} {event}", "phineas-color")


def wazuh_probe():
    """Is the manager reachable? Own thread: a slow DNS lookup must never delay reading alerts."""
    while True:
        try:
            with socket.create_connection((WAZUH_HOST, 1514), timeout=0.5):
                S.wazuh_up = True
        except OSError:
            S.wazuh_up = False
        time.sleep(3)


def wazuh_loop():
    """Follow alerts.json (like tail -F)."""
    stream, buffer, first = None, "", True
    while True:
        try:
            if stream and (not os.path.exists(WAZUH_ALERTS) or
                           os.stat(WAZUH_ALERTS).st_ino != os.fstat(stream.fileno()).st_ino or
                           os.path.getsize(WAZUH_ALERTS) < stream.tell()):
                stream.close()  # rotated
                stream = None
            if not stream and os.path.exists(WAZUH_ALERTS):
                stream = open(WAZUH_ALERTS, encoding="utf8", errors="replace")
                if first:
                    stream.seek(0, os.SEEK_END)  # history is not news
                buffer = ""
            first = False
            chunk = stream.readline() if stream else ""
            if not chunk:
                time.sleep(0.3)
                continue
            buffer += chunk
            if buffer.endswith("\n"):
                handle_wazuh_line(buffer)
                buffer = ""
        except Exception as exc:
            print(f"[SYSTEM] wazuh feed error: {exc}", flush=True)
            time.sleep(1)


# ============================ monitor / metrics ==============================
def monitor_loop():
    """Tracks attacker processes, marks breaches and re-arms after passive incidents."""
    while True:
        time.sleep(0.25)
        try:
            if S.attacker_proc and S.attacker_proc.poll() is None:
                pids = [S.attacker_proc.pid]
            else:
                pids = find_attackers()
            with LOCK:
                S.alive = bool(pids)
                if S.rearm_at == float("inf"):  # a response is in progress
                    continue
                new = [p for p in pids if p not in S.seen_pids]
                if new:
                    S.seen_pids.update(new)
                    S.attacker_pid, S.active = new[0], True
                    if not S.passive_latch:
                        S.status = "ATTACK"
                        S.latency_ms = S.detect_source = S.canary_hit = None
                    log("WARNING", "SYSTEM", f"Process attacker.py (PID {new[0]}) running",
                        "ARES", f"Encryption sweep started, PID {new[0]}.", "ares-color")
                elif not pids:
                    if S.active:
                        S.active = False
                        locked = count_locked()
                        unblocked = locked > S.locked_before or (S.passive_latch and locked)
                        if S.status in ("ATTACK", "ALERTING") and unblocked:
                            S.status = "BREACHED"
                            log("ERROR", "SYSTEM", f"Attack finished undetected/unblocked: {locked} files encrypted in sandbox",
                                "ARES", f"Sweep complete. {locked} files locked.", "ares-color")
                        elif S.status == "ATTACK":
                            S.status = "MONITORING"
                        S.locked_before = locked
                    if S.passive_latch:
                        S.passive_latch = False
                        S.rearm_at = time.time() + COOLDOWN
                        rearm_canaries()
        except Exception as exc:
            print(f"[SYSTEM] monitor error: {exc}", flush=True)


def snapshot():
    files = []
    try:
        names = set(os.listdir(SANDBOX_DIR))
    except OSError:
        names = set()
    for n in sorted(set(USER_FILES) | set(CANARIES)):
        is_c = n in CANARIES
        p = os.path.join(SANDBOX_DIR, n)
        if n in names:
            h = sha256_file(p)
            st = "clean" if h == S.baseline.get(n) else "modified"
            if S.status == "MITIGATED" and st == "clean":
                st = "preserved"
        elif any(x.startswith(n + ".") for x in names):
            st = "locked"
        else:
            st = "missing"
        files.append({"id": len(files) + 1, "name": n, "path": p,
                      "type": "canary" if is_c else "user", "status": st})
    user = [f for f in files if f["type"] == "user"]
    locked = sum(1 for f in user if f["status"] in ("locked", "modified", "missing"))
    safe = sum(1 for f in user if f["status"] in ("clean", "preserved"))
    running = bool(S.alive or (S.attacker_proc and S.attacker_proc.poll() is None))
    return {
        "status": S.status, "mode": S.mode, "policy": S.policy,
        "pid": S.attacker_pid if S.attacker_pid else "OFFLINE",
        "attackerRunning": running, "profile": S.attack_profile,
        "latencyMs": S.latency_ms, "detectSource": S.detect_source, "canaryHit": S.canary_hit,
        "alerts": S.alerts, "kills": S.kills, "fimEvents": S.fim_events,
        "totalUser": len(user), "locked": locked, "preserved": safe,
        "canaries": len(CANARIES), "uptime": round(time.time() - START),
        "readDetection": S.kernel_sensor,
        "wazuh": {"configured": bool(WAZUH_ALERTS), "connected": S.wazuh_up, "alerts": S.wazuh_alerts},
        "files": files, "logs": S.logs[-150:], "ipc": S.ipc[-150:],
    }


# ============================ actions ========================================
def sensor_text():
    if S.kernel_sensor:
        return "FIM active: inotify + fanotify (canary reads detected, kernel PID attribution)"
    return "FIM active: file change events (canary reads NOT detected on this platform)"


def do_reset():
    with LOCK:
        for pid in ([S.attacker_proc.pid] if S.attacker_proc else []) + find_attackers():
            try:
                psutil.Process(pid).kill()
            except Exception:
                pass
        S.suspend_until = time.time() + 1.5
    time.sleep(0.2)
    restore_sandbox()
    with LOCK:
        S.status, S.alerts, S.kills, S.fim_events = "MONITORING", 0, 0, 0
        S.latency_ms = S.detect_source = S.canary_hit = S.attack_started = None
        S.attacker_pid = S.attacker_proc = S.attack_profile = None
        S.rearm_at, S.passive_latch, S.active, S.alive = 0.0, False, False, False
        S.seen_pids.clear()
        S.locked_before = 0
        S.suspects.clear()
        S.logs, S.ipc = [], []
        S.wazuh_alerts, S.wazuh_quiet_until = 0, time.time() + 2.0
    log("INFO", "SYSTEM", "Sandbox restored, daemon re-armed", "SYSTEM", "Reset complete.", "text-muted")
    argus_deploy()
    log("INFO", "PHINEAS", sensor_text(),
        "PHINEAS", f"FIM watching {SANDBOX_DIR}", "phineas-color")
    time.sleep(0.3)        # let events from our own restore drain...
    S.suspend_until = 0.0  # ...then re-arm before returning, leaving no blind window


def do_attack(profile="standard", delay=0.8):
    with LOCK:
        if S.status in ("ATTACK", "ALERTING") and S.attacker_proc and S.attacker_proc.poll() is None:
            return {"ok": False, "error": "attack already running"}
    if S.status != "MONITORING":
        do_reset()
    profile = profile if profile in ("standard", "stealth") else "standard"
    delay = max(0.1, min(float(delay), 3.0))
    S.suspend_until = 0
    proc = subprocess.Popen([sys.executable, "-u", ATTACKER, "--profile", profile, "--delay", str(delay)],
                            cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with LOCK:
        S.attacker_proc, S.attacker_pid = proc, proc.pid
        S.seen_pids.add(proc.pid)
        S.active = True
        S.attack_started, S.attack_profile, S.status = time.time(), profile, "ATTACK"
    log("WARNING", "ARES", f"Ransomware simulator launched PID {proc.pid} profile={profile} (T1486)",
        "ARES", f"Launched attacker.py PID {proc.pid} ({profile}).", "ares-color")
    return {"ok": True, "pid": proc.pid}


class API(BaseHTTPRequestHandler):
    def _allowed(self):
        """Only local pages and local clients: blocks other web sites and DNS rebinding."""
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        origin = self.headers.get("Origin")
        return host in ("127.0.0.1", "localhost") and (origin is None or bool(LOCAL_ORIGIN.match(origin)))

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        origin = self.headers.get("Origin")
        if origin and LOCAL_ORIGIN.match(origin):
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self._send(200 if self._allowed() else 403, {})

    def do_GET(self):
        if not self._allowed():
            self._send(403, {"error": "forbidden"})
        elif self.path == "/api/state":
            with LOCK:
                self._send(200, snapshot())
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n)
        if not self._allowed():
            return self._send(403, {"error": "forbidden"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._send(415, {"error": "Content-Type must be application/json"})
        try:
            data = json.loads(raw or b"{}")
            delay = float(data.get("delay", 0.8))
        except (ValueError, TypeError, AttributeError):
            return self._send(400, {"error": "invalid body"})
        if self.path == "/api/attack":
            self._send(200, do_attack(data.get("profile", "standard"), delay))
        elif self.path == "/api/reset":
            do_reset()
            self._send(200, {"ok": True})
        elif self.path == "/api/config":
            with LOCK:
                if data.get("mode") in ("active", "passive"):
                    S.mode = data["mode"]
                    S.passive_latch = False
                if data.get("policy") in ("canary", "canary+behaviour"):
                    S.policy = data["policy"]
            log("INFO", "SYSTEM", f"Config: mode={S.mode} policy={S.policy}")
            self._send(200, {"ok": True, "mode": S.mode, "policy": S.policy})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, *a):
        pass


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR would let a second daemon share the port silently
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # browser closed the tab
            super().handle_error(request, client_address)


def main():
    print("=" * 60 + "\n RANSOMWARE CANARY DEFENCE DAEMON\n" + "=" * 60)
    srv = Server((HOST, PORT), API)  # bind first: fail before touching the sandbox
    restore_sandbox()
    log("INFO", "SYSTEM", "Defence daemon online", "SYSTEM", "Defence daemon standing by.", "text-muted")
    argus_deploy()
    threading.Thread(target=alert_worker, daemon=True).start()
    S.kernel_sensor = fanwatch.start(SANDBOX_DIR, on_open, on_write)
    obs = Observer()
    obs.schedule(FIMHandler(), SANDBOX_DIR, recursive=False)
    obs.start()
    log("INFO", "PHINEAS", sensor_text(), "PHINEAS", f"Watching {SANDBOX_DIR}", "phineas-color")
    threading.Thread(target=monitor_loop, daemon=True).start()
    if WAZUH_ALERTS:
        threading.Thread(target=wazuh_loop, daemon=True).start()
        threading.Thread(target=wazuh_probe, daemon=True).start()
    print(f"[SYSTEM] API on http://{HOST}:{PORT}/api/state", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        obs.stop()
        obs.join()


if __name__ == "__main__":
    main()
