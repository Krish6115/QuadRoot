# Ransomware Canary Detection and Containment

Course project for 23CSE332 Information Security.

A working ransomware simulator and a defence daemon that detects it using canary (decoy) files and event-driven file integrity monitoring, then kills the encrypting process. The dashboard shows what the daemon actually observes: file states are read from disk, process IDs come from the operating system, and latencies are measured.

MITRE ATT&CK: T1486 Data Encrypted for Impact (also T1083, T1005, T1485).

## How it works

| Part | File | What it does |
|------|------|--------------|
| Attacker | `python_implementation/attacker.py` | Encrypts the files in `sandbox/` with AES-128-CBC (random key and IV per run). Profile `standard` walks the files in order, `stealth` skips the canary names. |
| ARGUS | `defense.py` | Deploys three canary files among the user files and records a SHA-256 baseline of every file. Re-arms the canaries after an incident. |
| PHINEAS | `defense.py`, `fanwatch.py` | Watches the sandbox through `watchdog` (ReadDirectoryChangesW / inotify). A change to a canary is an alert. Independently, content with high Shannon entropy (6.4 bits/byte or more) in two or more files within 300 s is a behaviour alert. On Linux, `fanotify` permission events also catch a *read* of a canary and give the real PID. |
| HERMES | `defense.py` | Finds the process, kills it and its children with `psutil`, verifies it exited, and records the detection-to-kill time. |
| Dashboard | `src/App.jsx` | Polls `/api/state` every 300 ms. Controls: launch attack, reset, response mode (active or passive), attack profile, detection policy. |
| Wazuh (optional) | `python_implementation/wazuh/` | A real Wazuh manager monitors the same volume and raises rule 100100 (level 15) on canary changes. It reports only; the daemon does the killing. |

In **active** mode the daemon kills the attacker. In **passive** mode it only raises alerts, so the attack completes; this is the baseline for comparison.

## Run it

Requirements: Python 3.11+, Node.js 18+.

```powershell
# dashboard
npm install
npm run dev                       # http://localhost:5173

# backend (second terminal)
cd python_implementation
pip install -r requirements.txt
python defense.py                 # daemon and API on 127.0.0.1:5000
python attacker.py                # or use LAUNCH ATTACK in the dashboard
```

### Docker

```powershell
cd python_implementation
docker compose up -d --build                     # defence daemon only
docker compose --profile wazuh up -d --build     # with the Wazuh manager (allow a minute to start)
docker exec canary-defence python attacker.py
```

The Docker image runs on Linux, so the kernel sensor (fanotify) is active there: a process that merely *reads* a canary is killed and receives no data. The files live in a named volume, not on the host.

### Tests

```powershell
cd python_implementation
python -m unittest discover -s tests -v          # 27 tests (4 need Linux and are skipped on Windows)
python tests/wazuh_live_check.py                 # against the running Docker stack with Wazuh
```

## API

`GET /api/state`, `POST /api/attack`, `POST /api/reset`, `POST /api/config`. The server listens on loopback only, rejects foreign `Origin` and `Host` headers and accepts JSON bodies only, so another web page cannot drive it.

## Limitations

- Prototype confined to one sandbox directory; not an endpoint product.
- On Windows the daemon cannot see which process touched a file until after the fact (no fanotify equivalent), so it identifies the attacker by command line.
- Entropy detection will miss ransomware that encrypts slowly or pads files with low-entropy data.
- Detection reduces damage; it does not replace offline backups.

`DEPLOYMENT_BRIEF.md` describes how the approach would be deployed in an organisation.

The simulator is for education. Do not run it against data you care about.
