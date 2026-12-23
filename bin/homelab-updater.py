#!/usr/bin/env python3
"""
homelab-updater
---------------
SSH into each configured host, run package updates, and email a daily report.
Also updates the local PVE host directly (no SSH), and appends a SMART disk
health report for the PVE host's physical disks plus a ZFS pool check.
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
import shutil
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
    {"name": "pve",                    "family": "debian", "user": "root", "local": True},
    # Ubuntu 20.04
    {"name": "fluxer-vm",              "family": "debian", "user": "youruser"},
    # Ubuntu 24.04 LTS
    {"name": "livesync-obsidian",      "family": "debian", "user": "youruser"},
    {"name": "opencode-chamber",       "family": "debian", "user": "youruser"},
    {"name": "linkwarden",             "family": "debian", "user": "youruser"},
    # Debian 12
    {"name": "docker-apps",            "family": "debian", "user": "youruser"},
    {"name": "tailscale-gateway",      "family": "debian", "user": "youruser"},
    {"name": "degoog",                 "family": "debian", "user": "youruser"},
    # Debian 13
    {"name": "proton-tunnel",          "family": "debian", "user": "youruser"},
    {"name": "audiobookshelf",         "family": "debian", "user": "youruser"},
    {"name": "gpu-llm-copyparty",      "family": "debian", "user": "youruser"},
    {"name": "immich",                 "family": "debian", "user": "youruser"},
    {"name": "bambuddy",               "family": "debian", "user": "youruser"},
    {"name": "netboot-xyz",            "family": "debian", "user": "youruser"},
    {"name": "discopanel-dmz",         "family": "debian", "user": "youruser"},
    {"name": "manyfold",               "family": "debian", "user": "youruser"},
    {"name": "uptimekuma",             "family": "debian", "user": "youruser"},
    {"name": "frigate",                "family": "debian", "user": "youruser"},
    {"name": "proxmox-backup-server",  "family": "debian", "user": "youruser"},
    # Alpine 3.23
    {"name": "rustdesk-server",        "family": "alpine", "user": "youruser"},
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

# ---------------------------------------------------------------------------
# Disk health (local PVE host only, read from smartctl's JSON output)
# ---------------------------------------------------------------------------
# Counter values from the previous run, keyed by disk serial, so the report
# can show "+N since last run" and flag counters that are growing.
DISK_STATE_FILE    = Path("/var/lib/homelab-updater/disk-state.json")
# Block devices that lsblk calls "disk" but that have no SMART data
# (zd* are ZFS zvols backing VM disks).
DISK_SKIP_PREFIXES = ("loop", "zram", "dm-", "zd", "rbd", "nbd")
SMART_TIMEOUT      = 60
TEMP_WARN_C        = {"hdd": 55, "ssd": 70}
ENDURANCE_WARN_PCT = 90

# ATA attributes that mean media damage: warn whenever the raw value is above 0.
# Matched by ID because vendors name them differently.
ATA_BAD_IF_NONZERO = {
    5:   "Reallocated sectors",
    187: "Reported uncorrectable",
    197: "Pending sectors",
    198: "Offline uncorrectable",
}
# ATA attributes that usually mean a cable or enclosure problem. They never
# reset, so warn only when they have grown since the last run.
ATA_BAD_IF_GROWING = {
    199: "UDMA CRC errors",
}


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


def list_disks() -> list[dict]:
    """Physical disks on this host, as lsblk dicts (name, size, model, serial)."""
    out = subprocess.run(
        ["lsblk", "-J", "-d", "-o", "NAME,TYPE,SIZE,MODEL,SERIAL"],
        capture_output=True, text=True, timeout=30, check=True,
    ).stdout
    disks = [d for d in json.loads(out)["blockdevices"]
             if d.get("type") == "disk" and not d["name"].startswith(DISK_SKIP_PREFIXES)]
    return sorted(disks, key=lambda d: (len(d["name"]), d["name"]))


def check_disk(disk: dict, previous: dict) -> dict:
    """Read SMART data for one disk and grade it OK / WARN / FAIL / N/A."""
    r = {
        "dev":      disk["name"],
        "model":    (disk.get("model") or "").strip() or "?",
        "size":     disk.get("size") or "?",
        "serial":   (disk.get("serial") or "").strip(),
        "temp":     None,
        "hours":    None,
        "wear":     None,
        "status":   "OK",
        "problems": [],
        "counters": {},
    }

    def flag(level: str, text: str) -> None:
        r["problems"].append(text)
        if level == "FAIL" or r["status"] == "OK":
            r["status"] = level

    try:
        proc = subprocess.run(["smartctl", "-j", "-a", f"/dev/{r['dev']}"],
                              capture_output=True, text=True, timeout=SMART_TIMEOUT)
        j = json.loads(proc.stdout)
    except subprocess.TimeoutExpired:
        flag("WARN", f"smartctl timed out after {SMART_TIMEOUT}s")
        return r
    except (json.JSONDecodeError, OSError) as e:
        flag("WARN", f"could not read SMART data: {type(e).__name__}: {e}")
        return r

    # smartctl's exit status is a bitmask; bits 0-1 mean it could not talk to
    # the device at all. Other bits (e.g. "error log has entries") still come
    # with usable data.
    if proc.returncode & 0b11 or "smart_status" not in j:
        msgs = [m.get("string", "") for m in j.get("smartctl", {}).get("messages", [])]
        r["status"] = "N/A"
        r["problems"].append("; ".join(m for m in msgs if m) or "SMART not available")
        return r

    r["serial"] = j.get("serial_number") or r["serial"]
    r["model"]  = j.get("model_name") or r["model"]
    r["temp"]   = j.get("temperature", {}).get("current")
    r["hours"]  = j.get("power_on_time", {}).get("hours")
    r["wear"]   = j.get("endurance_used", {}).get("current_percent")
    kind        = "hdd" if j.get("rotation_rate", 0) > 0 else "ssd"
    prev        = previous.get(r["serial"], {})

    if not j["smart_status"].get("passed", True):
        flag("FAIL", "SMART overall health: FAILED")

    # (label, value, mode): mode "nonzero" warns on any value above 0,
    # "growing" warns only if the value rose since the last run.
    counters: list[tuple[str, int | None, str]] = []
    proto = j.get("device", {}).get("protocol")

    if proto == "ATA":
        for a in j.get("ata_smart_attributes", {}).get("table", []):
            if a.get("when_failed") == "now":
                flag("FAIL", f"attribute {a['id']} {a['name']} is below its failure threshold "
                             f"(value {a['value']}, threshold {a['thresh']})")
            elif a.get("when_failed") == "past":
                flag("WARN", f"attribute {a['id']} {a['name']} was below its failure threshold in the past")
            raw = a.get("raw", {}).get("value")
            if a["id"] in ATA_BAD_IF_NONZERO:
                counters.append((ATA_BAD_IF_NONZERO[a["id"]], raw, "nonzero"))
            elif a["id"] in ATA_BAD_IF_GROWING:
                counters.append((ATA_BAD_IF_GROWING[a["id"]], raw, "growing"))
    elif proto == "NVMe":
        nv = j.get("nvme_smart_health_information_log", {})
        if nv.get("critical_warning"):
            flag("FAIL", f"NVMe critical warning flags: 0x{nv['critical_warning']:02x}")
        counters.append(("Media/data integrity errors", nv.get("media_errors"), "nonzero"))
    elif proto == "SCSI":
        counters.append(("Grown defects", j.get("scsi_grown_defect_list"), "nonzero"))
        errlog = j.get("scsi_error_counter_log", {})
        for op in ("read", "write", "verify"):
            counters.append((f"Uncorrected {op} errors",
                             errlog.get(op, {}).get("total_uncorrected_errors"), "nonzero"))

    for label, value, mode in counters:
        if not isinstance(value, int):
            continue
        r["counters"][label] = value
        before = prev.get(label)
        grown  = value - before if isinstance(before, int) and value > before else 0
        note   = f" (+{grown} since last run)" if grown else ""
        if (mode == "nonzero" and value > 0) or grown:
            flag("WARN", f"{label}: {value}{note}")

    spare = j.get("spare_available", {})
    if "threshold_percent" in spare and spare.get("current_percent", 100) <= spare["threshold_percent"]:
        flag("WARN", f"spare blocks at {spare['current_percent']}% "
                     f"(threshold {spare['threshold_percent']}%)")
    if r["temp"] is not None and r["temp"] >= TEMP_WARN_C[kind]:
        flag("WARN", f"temperature {r['temp']}C (warning level {TEMP_WARN_C[kind]}C for {kind.upper()})")
    if r["wear"] is not None and r["wear"] >= ENDURANCE_WARN_PCT:
        flag("WARN", f"endurance used: {r['wear']}%")

    return r


def check_zfs() -> str | None:
    """Output of `zpool status -x`, or None if ZFS is not available."""
    if not shutil.which("zpool"):
        return None
    try:
        proc = subprocess.run(["zpool", "status", "-x"],
                              capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"zpool status failed: {type(e).__name__}: {e}"
    return (proc.stdout + proc.stderr).strip()


def check_disks() -> dict:
    """Check every physical disk plus ZFS pools. Never raises."""
    log = logging.getLogger("disks")
    report: dict = {"disks": [], "zfs": None, "error": None}

    try:
        report["zfs"] = check_zfs()
        if not shutil.which("smartctl"):
            raise RuntimeError("smartctl not found (apt-get install smartmontools)")

        try:
            previous = json.loads(DISK_STATE_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            previous = {}

        for disk in list_disks():
            r = check_disk(disk, previous)
            report["disks"].append(r)
            log.info("  %-8s %-4s %s", r["dev"], r["status"], "; ".join(r["problems"]))

        # Remember counters; keep entries for disks not seen this run
        # (e.g. an unplugged USB drive) so their history survives.
        for r in report["disks"]:
            if r["serial"] and r["counters"]:
                previous[r["serial"]] = r["counters"]
        DISK_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        DISK_STATE_FILE.write_text(json.dumps(previous, indent=2, sort_keys=True))
    except Exception as e:
        report["error"] = f"{type(e).__name__}: {e}"
        log.error("disk check failed: %s", report["error"])

    return report


def zfs_healthy(report: dict) -> bool:
    return report["zfs"] is None or report["zfs"] == "all pools are healthy"


def disk_summary(report: dict) -> str:
    """Short status, e.g. 'OK' or '1 FAIL, 2 WARN'."""
    if report["error"]:
        return "check ERROR"
    counts = {s: sum(1 for d in report["disks"] if d["status"] == s) for s in ("FAIL", "WARN")}
    parts = [f"{n} {s}" for s, n in counts.items() if n]
    if not zfs_healthy(report):
        parts.append("ZFS degraded")
    return ", ".join(parts) if parts else "OK"


def build_disk_section(report: dict) -> list[str]:
    lines = ["", "=" * 70, "Disk health", "=" * 70]

    if report["zfs"] is not None:
        if zfs_healthy(report):
            lines.append(f"ZFS: {report['zfs']}")
        else:
            lines.append("ZFS: PROBLEM")
            lines.extend("    " + ln for ln in report["zfs"].splitlines())
    if report["error"]:
        lines.append(f"Disk check failed: {report['error']}")
    disks = report["disks"]
    if not disks:
        return lines

    counts = {s: sum(1 for d in disks if d["status"] == s) for s in ("OK", "WARN", "FAIL", "N/A")}
    lines.append(f"SMART: {len(disks)} disks checked: "
                 + ", ".join(f"{n} {s}" for s, n in counts.items() if n))
    lines.append("")

    dev_w = max(len(d["dev"]) for d in disks)
    lines.append(f"  {'Device':<{dev_w}}  {'Status':<6}  {'Model':<30}  {'Size':>7}  "
                 f"{'Temp':>5}  {'Power-on':>9}  {'Wear':>4}")
    for d in disks:
        temp  = f"{d['temp']}C" if d["temp"] is not None else "-"
        hours = f"{d['hours']}h" if d["hours"] is not None else "-"
        wear  = f"{d['wear']}%" if d["wear"] is not None else "-"
        lines.append(f"  {d['dev']:<{dev_w}}  {d['status']:<6}  {d['model'][:30]:<30}  "
                     f"{d['size']:>7}  {temp:>5}  {hours:>9}  {wear:>4}")

    flagged = [d for d in disks if d["status"] != "OK"]
    if flagged:
        lines.append("")
        lines.append("Details:")
        for d in flagged:
            serial = f", serial {d['serial']}" if d["serial"] else ""
            lines.append(f"  --- /dev/{d['dev']}  [{d['status']}]  {d['model']}{serial}")
            lines.extend(f"      {p}" for p in d["problems"])
    return lines


def build_email_body(results: list[dict], disk_report: dict | None = None) -> tuple[str, str]:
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
    if disk_report is not None:
        subject += f" | disks {disk_summary(disk_report)}"

    lines = [
        f"Homelab update report from {hostname}",
        f"Run completed: {timestamp}",
        "",
        f"Summary: {len(successful)} of {total} hosts succeeded.",
    ]
    if disk_report is not None:
        lines.append(f"Disk health: {disk_summary(disk_report)} (details at the end)")
    lines.append("")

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

    if disk_report is not None:
        lines.extend(build_disk_section(disk_report))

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

    log.info("======== Disk health ========")
    disk_report = check_disks()
    log.info("Disk health: %s", disk_summary(disk_report))

    subject, body = build_email_body(results, disk_report)
    send_email(subject, body)

    sys.exit(0 if not failed else 1)


if __name__ == "__main__":
    main()
