"""
Check the running Docker stack, including the real Wazuh manager.

    docker compose --profile wazuh up -d --build
    python tests/wazuh_live_check.py          (on the host; it uses the API and docker exec)

Allow a minute after "up" for Wazuh to finish its first scan.
"""
import json
import subprocess
import sys
import time
import urllib.request

BASE = "http://127.0.0.1:5000"
CANARY = "sandbox/000_urgent_salary_audit.xlsx"
failures = []


def call(path, body=None):
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(BASE + path, data, {"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def inside(*command):
    return subprocess.run(["docker", "exec", "canary-defence", *command], capture_output=True, text=True)


def check(label, condition, detail=""):
    print(("PASS " if condition else "FAIL ") + label + (f"  [{detail}]" if detail else ""))
    if not condition:
        failures.append(label)


def fresh(mode="active"):
    call("/api/reset", {})
    call("/api/config", {"mode": mode, "policy": "canary+behaviour"})
    time.sleep(4)


def wait_for_wazuh(seconds=20):
    end = time.time() + seconds
    while time.time() < end:
        state = call("/api/state")
        if state["wazuh"]["alerts"]:
            break
        time.sleep(0.5)
    time.sleep(2)
    return call("/api/state")


state = call("/api/state")
check("Wazuh manager reachable", state["wazuh"]["connected"])
check("kernel sensor active", state["readDetection"])

fresh()
time.sleep(8)
state = call("/api/state")
check("quiet system: no alerts, Wazuh scanner not blocked",
      state["alerts"] == 0 and state["wazuh"]["alerts"] == 0,
      f"daemon={state['alerts']} wazuh={state['wazuh']['alerts']}")

fresh("passive")
inside("python", "attacker.py", "--delay", "0.3")
state = wait_for_wazuh()
check("passive attack: Wazuh raises level 15 canary alerts", state["wazuh"]["alerts"] >= 3,
      f"{state['wazuh']['alerts']} alerts")
check("passive attack: logged with Wazuh rule 100100",
      any(l["source"] == "Wazuh" and "100100" in l["message"] for l in state["logs"]))

fresh()
inside("python", "attacker.py", "--delay", "0.3")
time.sleep(6)
state = call("/api/state")
check("active-mode attack: killed, nothing lost", state["status"] == "MITIGATED" and state["locked"] == 0,
      f"{state['status']} locked={state['locked']} latency={state['latencyMs']}ms")

fresh()
result = inside("cat", CANARY)
time.sleep(2)
state = call("/api/state")
check("canary read: reader killed, got nothing", result.returncode == 137 and result.stdout == "",
      f"exit {result.returncode}")
check("canary read: reported by kernel sensor", state["detectSource"] == "canary-access")

fresh()
inside("mv", CANARY, CANARY + ".stolen")
state = wait_for_wazuh()
check("canary renamed: daemon alerts", state["alerts"] == 1)
check("canary renamed: Wazuh confirms", state["wazuh"]["alerts"] >= 1, f"{state['wazuh']['alerts']} alerts")

fresh()
print("FAILURES:", failures or "none")
sys.exit(1 if failures else 0)
