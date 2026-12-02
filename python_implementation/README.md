# Backend

```
pip install -r requirements.txt
python defense.py            # daemon and API on 127.0.0.1:5000
python attacker.py [--delay 0.8] [--profile standard|stealth] [--ext .locked]
python -m unittest discover -s tests -v
```

From the repository root, `npm install && npm run dev` serves the dashboard at http://localhost:5173.

- `attacker.py` encrypts `sandbox/` with AES-128-CBC and a random key and IV. The key is written to `.attacker_key.bin` (git-ignored), outside the sandbox.
- `defense.py` runs the roles ARGUS (canaries and baseline), PHINEAS (watchdog events and entropy detector) and HERMES (attribution and kill), and serves the HTTP API.
- `fanwatch.py` is the Linux fanotify sensor (blocks canary reads, reports the PID).
- `tests/` starts a real daemon and attacker on a free port in a temporary directory.
- `wazuh/` holds the manager configuration and local rule used by `docker compose --profile wazuh`.

Environment variables: `CANARY_PORT`, `CANARY_HOST`, `CANARY_WAZUH_ALERTS`, `CANARY_WAZUH_HOST`.

Measured results (active mode, seven user files plus three canaries): standard attack 0 files lost, stealth attack at most 2 of 7 lost before the entropy detector fires, passive mode 7 of 7 lost. See the project report for the full tables.
