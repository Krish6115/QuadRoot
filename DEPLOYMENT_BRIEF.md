# Deployment Brief

This describes how the approach would be used in a company. The current code is a prototype confined to a sandbox and is not ready for production.

**Where it sits:** the host layer, on file servers and on workstations that hold or map shared data, in an on-premises or hybrid network.

**How it would be deployed:** a service installed through the existing management tool (Intune, Group Policy or Ansible), running under its own privileged account. Canary files are placed in each protected share and user directory, with varied names, excluded from backup indexing and search so that legitimate software does not touch them.

**Integration:** the prototype already runs a Wazuh manager with a canary rule alongside the daemon. In production, events would come from a Wazuh agent's syscheck on each host, with canary paths mapped to a high-severity rule and an active response that stops the offending process or isolates the host. Alerts go to the SIEM and open an incident for the SOC.

**What must be built first:** process attribution from Windows kernel telemetry, tamper-resistant central logs, an authenticated management interface, tamper protection for the service, and tuning against false positives before automatic kill is enabled.

**Operations:** begin in alert-only mode, review false positives, then enable response per server group. Detection reduces the damage and does not replace tested, offline backups.
