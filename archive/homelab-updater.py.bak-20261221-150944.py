#!/usr/bin/env python3
"""
homelab-updater
---------------
SSH into each configured host, run package updates, and email a daily report.
Also updates the local PVE host directly (no SSH).
Run by the homelab-updater.timer systemd unit.

Requires:
  - SSH key auth from root@pve to each host
  - NOPASSWD sudo for /usr/bin/apt-get (Debian/Ubuntu) or /sbin/apk (Alpine)
  - Host aliases defined in /root/.ssh/config
  - SMTP config file at /etc/homelab-updater/config.json (mode 0600, root)
"""

from __future__ import annotations

import json
import logging
import smtplib
import socket
import ssl
import subprocess
import sys
import time
from email.message import EmailMessage
from pathlib import Path

# ---------------------------------------------------------------------------
# Host inventory. Windows machines are not covered.
# ---------------------------------------------------------------------------
HOSTS = [
    # Proxmox VE host — updated locally (no SSH)
    {"name": "pve",               "family": "debian", "user": "root", "local": True},
    # Ubuntu 20.04
    {"name": "fluxer-vm",         "family": "debian", "user": "youruser"},
    # Ubuntu 24.04 LTS
    {"name": "livesync-obsidian", "family": "debian", "user": "youruser"},
    {"name": "opencode-chamber",  "family": "debian", "user": "youruser"},
    {"name": "linkwarden",        "family": "debian", "user": "youruser"},
    # Debian 12
    {"name": "docker-apps",       "family": "debian", "user": "youruser"},
    {"name": "tailscale-gateway", "family": "debian", "user": "youruser"},
    {"name": "degoog",            "family": "debian", "user": "youruser"},
    # Debian 13
    {"name": "proton-tunnel",     "family": "debian", "user": "youruser"},
    {"name": "audiobookshelf",    "family": "debian", "user": "youruser"},
    {"name": "gpu-llm-copyparty", "family": "debian", "user": "youruser"},
    {"name": "immich",            "family": "debian", "user": "youruser"},
    {"name": "bambuddy",          "family": "debian", "user": "youruser"},
    {"name": "netboot-xyz",       "family": "debian", "user": "youruser"},
    {"name": "discopanel-dmz",    "family": "debian", "user": "youruser"},
    {"name": "manyfold",          "family": "debian", "user": "youruser"},
    {"name": "uptimekuma",        "family": "debian", "user": "youruser"},
    # Alpine 3.23
    {"name": "rustdesk-server",   "family": "alpine", "user": "youruser"},
]

# Wait up to 5 min for the dpkg/apt lock (e.g. unattended-upgrades, mintupdate)
# instead of failing immediately with rc=100.
APT_LOCK  = "-o DPkg::Lock::Timeout=300"
APT_OPTS  = f"-y {APT_LOCK} -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold"

COMMANDS = {
    ("debian", False): (
        f"sudo apt-get {APT_LOCK} update && "
        f"sudo apt-get {APT_OPTS} upgrade && "
        f"sudo apt-get {APT_OPTS} autoremove"
    ),
    ("debian", True): (
        f"apt-get {APT_LOCK} update && "
        f"apt-get {APT_OPTS} upgrade && "
        f"apt-get {APT_OPTS} autoremove"
    ),
    ("alpine", False): "sudo apk update && sudo apk upgrade",
    ("alpine", True):  "apk update && apk upgrade",
}

LOG_DIR     = Path("/var/log/homelab-updater")
CONFIG_FILE = Path("/etc/homelab-updater/config.json")
TIMEOUT     = 1800
SSH_OPTS    = ["-o", "BatchMode=yes",
               "-o", "ConnectTimeout=15",
               "-o", "ServerAliveInterval=30"]

# How many lines of output to include in the email when a host fails
ERROR_SNIPPET_LINES = 25

# Retry hosts whose failure looks transient (DNS blips, VPN reconnects, mirror
# hiccups, lock contention). Delays in seconds between attempts.
RETRY_DELAYS = [60, 180]
TRANSIENT_MARKERS = (
    "Could not resolve",
    "Temporary failure resolving",
    "Temporary failure in name resolution",
    "Could not connect to",
    "Connection timed out",
    "Connection failed",
    "Unable to connect to",
    "Unable to fetch some archives",
    "Could not get lock",
    "Unable to lock directory",
    "Network is unreachable",
    "DNS lookup failed",
)


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"update-{time.strftime('%Y-%m-%d')}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.FileHandler(log_file), logging.StreamHandler(sys.stdout)],
    )


def is_transient(result: dict) -> bool:
    """True if a failed result looks like a temporary network/lock problem."""
    if result["ok"]:
        return False
    if result["error"] and result["error"].startswith("TIMEOUT"):
        return False  # a 30-min hang is not worth repeating
    if not result["error"] and result["returncode"] == 255:
        return True   # ssh itself failed to connect
    output = result["stdout"] + result["stderr"]
    return any(m in output for m in TRANSIENT_MARKERS)


def update_host(host: dict) -> dict:
    """Run the update on one host, retrying transient failures."""
    log = logging.getLogger(host["name"])
    attempts = len(RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        result = run_update(host)
        result["attempts"] = attempt
        if result["ok"] or attempt == attempts or not is_transient(result):
            return result
        delay = RETRY_DELAYS[attempt - 1]
        log.warning("=== %s: transient failure (attempt %d/%d), retrying in %ds ===",
                    host["name"], attempt, attempts, delay)
        time.sleep(delay)
    return result


def run_update(host: dict) -> dict:
    """Run the update on one host once and return a result dict."""
    name    = host["name"]
    is_root = host["user"] == "root"
    key     = (host["family"], is_root)

    log = logging.getLogger(name)
    log.info("=== %s: starting (%s, user=%s) ===", name, host["family"], host["user"])

    result = {
        "name":       name,
        "family":     host["family"],
        "ok":         False,
        "returncode": -1,
        "stdout":     "",
        "stderr":     "",
        "error":      None,
        "duration":   0.0,
    }

    if key not in COMMANDS:
        result["error"] = f"no command for {key}"
        log.error(result["error"])
        return result

    cmd = COMMANDS[key]
    if host.get("local"):
        run_args = ["bash", "-c", cmd]
    else:
        run_args = ["ssh", *SSH_OPTS, name, cmd]

    started = time.monotonic()

    try:
        proc = subprocess.run(
            run_args, capture_output=True, text=True, timeout=TIMEOUT,
        )
        result["returncode"] = proc.returncode
        result["stdout"]     = proc.stdout
        result["stderr"]     = proc.stderr
        result["ok"]         = (proc.returncode == 0)
    except subprocess.TimeoutExpired:
        result["error"] = f"TIMEOUT after {TIMEOUT}s"
        log.error("=== %s: %s ===", name, result["error"])
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {e}"
        log.error("=== %s: %s ===", name, result["error"])

    result["duration"] = time.monotonic() - started

    # Mirror output to logs
    for line in result["stdout"].splitlines():
        log.info("  %s", line)
    for line in result["stderr"].splitlines():
        log.warning("  %s", line)

    status = "OK" if result["ok"] else "FAILED"
    log.info("=== %s: %s (rc=%d, %.1fs) ===",
             name, status, result["returncode"], result["duration"])
    return result


def build_email_body(results: list[dict]) -> tuple[str, str]:
    """Returns (subject, body) for the report email."""
    total      = len(results)
    successful = [r for r in results if r["ok"]]
    failed     = [r for r in results if not r["ok"]]

    hostname  = socket.gethostname()
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S %Z")

    if failed:
        subject = f"[{hostname}] Homelab updates: {len(failed)} of {total} FAILED"
    else:
        subject = f"[{hostname}] Homelab updates: all {total} hosts OK"

    lines = [
        f"Homelab update report from {hostname}",
        f"Run completed: {timestamp}",
        "",
        f"Summary: {len(successful)} of {total} hosts succeeded.",
        "",
    ]

    # Width for nicely aligned columns
    width = max(len(r["name"]) for r in results)

    if successful:
        lines.append("Online and up to date:")
        for r in successful:
            retried = f", after {r['attempts']} attempts" if r.get("attempts", 1) > 1 else ""
            lines.append(f"  [OK]    {r['name']:<{width}}  ({r['duration']:.0f}s{retried})")
        lines.append("")

    if failed:
        lines.append("FAILED:")
        for r in failed:
            lines.append(f"  [FAIL]  {r['name']:<{width}}  rc={r['returncode']}"
                         f"  ({r.get('attempts', 1)} attempt(s))")
        lines.append("")
        lines.append("=" * 70)
        lines.append("Error details")
        lines.append("=" * 70)

        for r in failed:
            lines.append("")
            lines.append(f"--- {r['name']} ({r['family']}) ---")
            if r["error"]:
                lines.append(f"  {r['error']}")
            # Pull the last N lines of combined output for context
            combined = (r["stdout"] + r["stderr"]).splitlines()
            snippet  = combined[-ERROR_SNIPPET_LINES:] if combined else []
            if snippet:
                lines.append("Last output:")
                lines.extend("    " + ln for ln in snippet)
            else:
                lines.append("  (no output captured)")

    return subject, "\n".join(lines)


def send_email(subject: str, body: str) -> bool:
    """Send the report. Returns True on success, False on any error."""
    log = logging.getLogger("email")

    if not CONFIG_FILE.exists():
        log.warning("no config at %s, skipping email", CONFIG_FILE)
        return False

    try:
        cfg = json.loads(CONFIG_FILE.read_text())
    except Exception as e:
        log.error("failed to parse %s: %s", CONFIG_FILE, e)
        return False

    smtp_cfg   = cfg["smtp"]
    encryption = smtp_cfg.get("encryption", "starttls").lower()

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"]    = cfg["from_addr"]
    msg["To"]      = ", ".join(cfg["to_addrs"])
    msg.set_content(body)

    try:
        if encryption == "ssl":
            ctx = ssl.create_default_context()
            with smtplib.SMTP_SSL(smtp_cfg["host"], smtp_cfg["port"], context=ctx, timeout=30) as s:
                if smtp_cfg.get("user"):
                    s.login(smtp_cfg["user"], smtp_cfg["password"])
                s.send_message(msg)
        elif encryption == "starttls":
            with smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=30) as s:
                s.starttls(context=ssl.create_default_context())
                if smtp_cfg.get("user"):
                    s.login(smtp_cfg["user"], smtp_cfg["password"])
                s.send_message(msg)
        else:  # "none"
            with smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"], timeout=30) as s:
                if smtp_cfg.get("user"):
                    s.login(smtp_cfg["user"], smtp_cfg["password"])
                s.send_message(msg)
        log.info("email sent to %s", msg["To"])
        return True
    except Exception as e:
        log.error("failed to send email: %s: %s", type(e).__name__, e)
        return False


def main() -> None:
    setup_logging()
    log = logging.getLogger("main")
    log.info("======== homelab-updater run started ========")

    results = [update_host(h) for h in HOSTS]

    log.info("======== Summary ========")
    for r in results:
        log.info("  %-22s  %s", r["name"], "OK" if r["ok"] else "FAILED")

    failed = [r for r in results if not r["ok"]]
    log.info("Total: %d hosts, %d failed", len(results), len(failed))

    subject, body = build_email_body(results)
    send_email(subject, body)

    sys.exit(0 if not failed else 1)


if __name__ == "__main__":
    main()
