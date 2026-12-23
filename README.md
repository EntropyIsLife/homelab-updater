# Homelab Updater

Daily automated package updates for the Proxmox host and its VMs/LXC containers, plus a disk health check, with email reporting.

## Overview

A Python script (`homelab-updater.py`) runs on the Proxmox VE host. Each run:

1. Updates the Proxmox host itself (locally, no SSH)
2. SSHes into each configured host, one at a time, and runs its package updates
3. Retries failures that look temporary
4. Checks SMART health on the Proxmox host's physical disks, plus ZFS pool status
5. Emails a summary report

A systemd timer starts it daily at noon, with a random delay of up to 5 minutes.

> **Placeholder**: `youruser` stands for the non-root account the script logs in as on each remote host. Replace it with your own username everywhere it appears below, and in `HOSTS` in the script.

**Why it works without password prompts:**

- SSH keys from `root` on the Proxmox host to each host
- `NOPASSWD` sudo for `/usr/bin/apt-get` (Debian/Ubuntu/Mint) or `/sbin/apk` (Alpine), scoped to just the package manager
- Host aliases defined in `/root/.ssh/config`

> **Naming note**: The script is `homelab-updater.py` (with extension), but the config, log and state directories are `homelab-updater` (no extension). Don't try to "fix" one to match the other.

## What gets updated

Every host in the `HOSTS` list at the top of `homelab-updater.py`. Edit it to match your own machines. Each entry gives the SSH alias, the package family and the login user:

```python
HOSTS = [
    # The Proxmox host itself, updated locally (no SSH)
    {"name": "pve",          "family": "debian", "user": "root", "local": True},
    # Debian / Ubuntu / Mint VMs and containers
    {"name": "web-server",   "family": "debian", "user": "youruser"},
    {"name": "media-server", "family": "debian", "user": "youruser"},
    # Alpine containers
    {"name": "dns-server",   "family": "alpine", "user": "youruser"},
]
```

|Family|Package manager|Tested on|
|---|---|---|
|`debian`|`apt-get`|Proxmox VE 9, Debian 12/13, Ubuntu 20.04/24.04, Linux Mint 22|
|`alpine`|`apk`|Alpine 3.x|

**Not covered:** Windows machines and appliance VMs that don't use `apt` or `apk` (for example Home Assistant OS).

**Commands used:**

- **debian**: `apt-get update`, `upgrade`, then `autoremove`. Existing config files are kept, and apt waits up to 5 minutes for a lock.
- **alpine**: `apk update`, then `apk upgrade`

> **`upgrade` is not `dist-upgrade`**: Updates that need new packages installed or old ones removed (often kernels and Proxmox packages) are kept back, and the host still reports OK. See [[#Packages are being kept back]].

The script never reboots anything.

## File layout

|Path|Purpose|Permissions|
|---|---|---|
|`/usr/local/bin/homelab-updater.py`|Main Python script|`0755 root:root`|
|`/etc/systemd/system/homelab-updater.service`|Systemd service unit|`0644 root:root`|
|`/etc/systemd/system/homelab-updater.timer`|Systemd timer unit|`0644 root:root`|
|`/etc/homelab-updater/config.json`|SMTP credentials and email addresses|`0600 root:root`|
|`/var/log/homelab-updater/update-YYYY-MM-DD.log`|Daily run logs|auto-created|
|`/var/lib/homelab-updater/disk-state.json`|Disk error counters from the last run|auto-created|
|`/etc/sudoers.d/homelab-updater`|NOPASSWD rule (on each remote host)|`0440 root:root`|

Logs are not rotated or cleaned up automatically.

## Daily operations

### Check timer status

```bash
systemctl list-timers homelab-updater.timer
systemctl status homelab-updater.timer
```

### Check the last run

```bash
systemctl status homelab-updater.service
journalctl -u homelab-updater.service -n 200 --no-pager
```

`inactive (dead)` with `status=0/SUCCESS` is normal between runs. The service shows as `failed` if any host failed. Disk warnings alone don't cause that.

### Read today's log file

```bash
ls /var/log/homelab-updater/
cat /var/log/homelab-updater/update-$(date +%Y-%m-%d).log
```

### Run manually (without waiting for noon)

```bash
systemctl start homelab-updater.service
```

Or run the script directly to see its output:

```bash
/usr/local/bin/homelab-updater.py
```

Both run real updates on every host and send the email. Each host's output appears once that host finishes.

### Watch a run live

```bash
journalctl -u homelab-updater.service -f
```

## Retries and timeouts

- Temporary failures (DNS, connection problems, apt locks) are retried after 60 seconds, then again after 180 seconds.
- The email shows how many attempts a host needed.
- Each attempt has a 30-minute limit. A host that hits it is marked FAILED and not retried.

## Disk health report

The end of the email covers the Proxmox host's physical disks and the output of `zpool status -x`. It needs `smartmontools` installed.

|Status|Meaning|
|---|---|
|OK|No problems found|
|WARN|Something to look at (see below)|
|FAIL|SMART health failed, an attribute is below its failure threshold, or an NVMe critical warning is set|
|N/A|SMART data isn't available for that device|

**What triggers a WARN:**

- Any reallocated, pending or uncorrectable sectors, NVMe media errors, or SAS grown defects/uncorrected errors
- UDMA CRC errors that increased since the last run (usually a cable or enclosure problem)
- An attribute that was below its failure threshold in the past
- Temperature of 55C or more for HDDs, 70C or more for SSDs
- SSD endurance used at 90% or more, or spare blocks at or below the drive's threshold
- SMART data that couldn't be read, or a check that timed out

Most of these counters never reset, so a disk can stay on WARN permanently. Watch for `+N since last run`, which means it is getting worse.

Look at a disk in detail:

```bash
smartctl -a /dev/sdX
zpool status
```

## Adding a new VM or container

Follow these steps in order. Roughly 5 minutes per host once you have the rhythm.

### 1. Set up the user and SSH access on the new host

If it's a fresh container/VM, create the `youruser` user with sudo (run as root):

**Debian/Ubuntu:**

```bash
apt update
apt install -y sudo openssh-server
adduser youruser
usermod -aG sudo youruser
systemctl enable --now ssh
```

**Alpine:**

```bash
apk add sudo openssh
rc-update add sshd
rc-service sshd start
adduser youruser
adduser youruser wheel
sed -i 's/^# %wheel ALL=(ALL:ALL) ALL/%wheel ALL=(ALL:ALL) ALL/' /etc/sudoers
```

**All — push the SSH key from Proxmox:**

```bash
ssh-copy-id youruser@<new-host-ip>
```

### 2. Add the host to `/root/.ssh/config` on Proxmox

```bash
vi /root/.ssh/config
```

Add an entry, with a comment above it noting the OS:

```
#PRETTY_NAME="Debian GNU/Linux 13 (trixie)"
host new-hostname
        HostName <host-ip>
        User youruser
```

Test it. This must log in without a password, because the script can't answer prompts:

```bash
ssh new-hostname
```

### 3. Set up NOPASSWD for the package manager

Run these from the Proxmox host. They ask for the new host's sudo password once.

**For Debian/Ubuntu hosts:**

```bash
ssh -t new-hostname '
    echo "youruser ALL=(ALL) NOPASSWD: /usr/bin/apt-get" | sudo tee /tmp/h &&
    sudo visudo -cf /tmp/h &&
    sudo install -m 0440 -o root -g root /tmp/h /etc/sudoers.d/homelab-updater &&
    sudo rm /tmp/h
'
```

**For Alpine hosts:**

```bash
ssh -t new-hostname '
    echo "youruser ALL=(ALL) NOPASSWD: $(which apk)" | sudo tee /tmp/h &&
    sudo visudo -cf /tmp/h &&
    sudo install -m 0440 -o root -g root /tmp/h /etc/sudoers.d/homelab-updater &&
    sudo rm /tmp/h
'
```

(`$(which apk)` makes the rule match wherever `apk` is on that specific host.)

The `visudo -cf` line is critical: a bad sudoers file can lock you out of sudo on that host. The `&&` chain means the rule is only installed if validation passes.

Verify NOPASSWD works:

```bash
ssh new-hostname sudo -n apt-get update      # for Debian/Ubuntu
ssh new-hostname sudo -n apk update          # for Alpine
```

If it says `password is required`, the path in the rule doesn't match the actual binary. Check with `ssh new-hostname which apt-get` (or `which apk`) and adjust the rule.

### 4. Add the host to the updater script

Edit `/usr/local/bin/homelab-updater.py` and add an entry to the `HOSTS` list:

```python
HOSTS = [
    # ... existing hosts ...
    {"name": "new-hostname", "family": "debian", "user": "youruser"},
]
```

Field reference:

- `name` — must match the SSH config alias exactly
- `family` — `"debian"` for apt, `"alpine"` for apk
- `user` — `"youruser"` normally, `"root"` if the SSH config logs in as root (skips sudo)
- `local` — `True` only for the Proxmox host itself; runs the update directly instead of over SSH

### 5. Test it

```bash
/usr/local/bin/homelab-updater.py
```

The new host should appear in the output and the email. If it shows as FAILED, the email will tell you why.

## Removing a host

Delete its line from `HOSTS` in `/usr/local/bin/homelab-updater.py`. No restart needed, since the script is read fresh on each run.

Optionally, remove the NOPASSWD rule and then its entry in `/root/.ssh/config`:

```bash
ssh -t hostname-to-remove sudo rm /etc/sudoers.d/homelab-updater
```

### Skip a host temporarily

Comment out its line in `HOSTS`.

## Changing the schedule

Edit `/etc/systemd/system/homelab-updater.timer`. The `OnCalendar=` line uses systemd calendar syntax:

|Schedule|OnCalendar value|
|---|---|
|Daily at noon (default)|`*-*-* 12:00:00`|
|Daily at 3 AM|`*-*-* 03:00:00`|
|Sundays at noon|`Sun *-*-* 12:00:00`|
|Twice a day (6 and 18)|`*-*-* 06,18:00:00`|
|Every 6 hours|`*-*-* 00,06,12,18:00:00`|

`RandomizedDelaySec=5min` adds the random delay. Remove it if you want an exact start time.

After editing, reload:

```bash
systemctl daemon-reload
systemctl restart homelab-updater.timer
systemctl list-timers homelab-updater.timer    # verify NEXT run time
```

Validate any expression with:

```bash
systemd-analyze calendar "*-*-* 12:00:00"
```

## Updating SMTP credentials

The example config uses Gmail (`smtp.gmail.com`, port 587, `starttls`), which needs an App Password, not your real password. `config.example.json` also lists settings for Proton Mail Bridge, Fastmail and Outlook.

Edit `/etc/homelab-updater/config.json`. No restart needed. Verify permissions afterward:

```bash
chmod 600 /etc/homelab-updater/config.json
ls -l /etc/homelab-updater/config.json    # should be -rw-------
```

Test with a manual run:

```bash
/usr/local/bin/homelab-updater.py
```

Email failures show up in the log as `failed to send email: ...`.

## Disabling / re-enabling

**Stop and disable** (won't run again until re-enabled):

```bash
systemctl disable --now homelab-updater.timer
```

**Re-enable:**

```bash
systemctl enable --now homelab-updater.timer
```

> Because of `Persistent=true`, re-enabling after a missed noon triggers a catch-up run almost immediately.

**Pause for one cycle**: there's no native "skip next run". Disable the timer before noon and re-enable it when you're ready for that catch-up run.

## Full uninstall

```bash
systemctl disable --now homelab-updater.timer
rm /etc/systemd/system/homelab-updater.{service,timer}
rm /usr/local/bin/homelab-updater.py
rm -rf /etc/homelab-updater
rm -rf /var/lib/homelab-updater     # disk counter history
rm -rf /var/log/homelab-updater     # optional, removes log history
systemctl daemon-reload
```

Old `.bak` copies may also be left next to the script and service file:

```bash
ls /usr/local/bin/homelab-updater.py.bak* /etc/systemd/system/homelab-updater.service.bak
```

To remove NOPASSWD from all the remote hosts (asks for each host's sudo password):

```bash
# List every remote host from HOSTS
for h in web-server media-server dns-server; do
    ssh -t "$h" sudo rm /etc/sudoers.d/homelab-updater
done
```

## Troubleshooting

### A host is reported as FAILED in the email

The email includes the last 25 lines of output for failed hosts. Common causes:

- **`Could not get lock /var/lib/dpkg/lock-frontend`** — another apt process held the lock through the 5-minute wait and the retries. Look for a stuck apt process on that host.
- **`Connection timed out` / `Connection refused` / `No route to host`** — host was down or rebooting. Check with `ping` and `ssh hostname`.
- **`Could not resolve` / `Temporary failure resolving`** — DNS problem on that host.
- **`sudo: a password is required`** — NOPASSWD rule is missing or has the wrong path. Check with `ssh hostname which apt-get` (or `which apk`).
- **`TIMEOUT after 1800s`** — the update hung. Log in and run it manually to see where it stops.
- **`dpkg was interrupted` / unconfigured packages** — log in and run `sudo dpkg --configure -a`, then `sudo apt-get -f install`.

### Packages are being kept back

These hosts still report OK, so check the log:

```bash
grep -A5 "kept back" /var/log/homelab-updater/update-$(date +%Y-%m-%d).log
```

To install them, log into the host and review what will change before confirming:

```bash
sudo apt-get update
sudo apt-get dist-upgrade
```

Reboot afterward if a new kernel was installed. Rebooting the Proxmox host takes down every VM and container.

### Email isn't arriving but the script seems to run

```bash
grep -i email /var/log/homelab-updater/update-$(date +%Y-%m-%d).log
```

- **`SMTPAuthenticationError`** — wrong username or password. For Gmail, check the App Password.
- **`SMTPServerDisconnected` / `Connection unexpectedly closed`** — wrong port or encryption. Use `starttls` with port 587 or `ssl` with port 465.
- **`no config at ... skipping email`** — `config.json` is missing.
- **`failed to parse`** — `config.json` isn't valid JSON.
- **No email-related line at all** — the script crashed first or is still running. Check `journalctl -u homelab-updater.service` for a Python traceback.
- **`email sent to ...` but nothing arrives** — check the spam folder.

### Service fails immediately

```bash
journalctl -u homelab-updater.service -n 30 --no-pager
```

- **`status=203/EXEC`** — the script is missing, not executable, or has a broken first line. Check that `ExecStart=` matches the file on disk.
- **`status=226/NAMESPACE`** — a sandboxing option in the service file points to a missing path. The current service doesn't use any path options, so this means one was added back.
- **`status=1/FAILURE`** — the script ran, but at least one host failed or the script crashed.

After editing the service file, run `systemctl daemon-reload`.

> **Don't re-add `ProtectSystem=strict` or `ProtectHome`** to the service. The Proxmox host updates itself through it, and a read-only filesystem can leave packages half-configured.

### The timer didn't fire at the scheduled time

```bash
systemctl status homelab-updater.timer       # is it active (waiting)?
systemctl list-timers homelab-updater.timer  # what does NEXT say?
journalctl -u homelab-updater.timer          # any errors?
```

A start time up to 5 minutes after noon is normal. If the Proxmox host was off at noon, the missed run starts after the next boot.

If `NEXT` is blank or wrong:

```bash
systemctl daemon-reload
systemctl restart homelab-updater.timer
```

## Architecture quick-reference

```
┌────────────────────────────────────────┐
│  Proxmox VE host                       │
│                                        │
│  systemd timer (12:00 daily, +0-5 min) │
│         │                              │
│         ▼                              │
│  homelab-updater.service               │
│         │                              │
│         ▼                              │
│  /usr/local/bin/homelab-updater.py     │
│    │                                   │
│    ├─ update the Proxmox host locally  │
│    │                                   │
│    ├─ for each remote host in HOSTS:   │
│    │     ssh <host> <update cmd>       │
│    │     capture stdout/stderr/rc      │
│    │     retry temporary failures      │
│    │                                   │
│    ├─ check SMART disks + ZFS pools    │
│    │                                   │
│    ├─ build summary email              │
│    │                                   │
│    └─ smtplib → SMTP server            │
│                                        │
│  Logs:   /var/log/homelab-updater/     │
│  Config: /etc/homelab-updater/         │
│  State:  /var/lib/homelab-updater/     │
└────────────────────────────────────────┘
```

## This repository

How the files here map to an installed system. Real secrets and runtime data are not in the repo (see `.gitignore`).

|Repo file|Installs to|Notes|
|---|---|---|
|`bin/homelab-updater.py`|`/usr/local/bin/homelab-updater.py`|`0755`|
|`systemd/homelab-updater.service`|`/etc/systemd/system/`|`0644`|
|`systemd/homelab-updater.timer`|`/etc/systemd/system/`|`0644`|
|`config/config.example.json`|`/etc/homelab-updater/config.json`|Fill in your SMTP server, address and password, then `chmod 600`|
|`ssh/config.example`|`/root/.ssh/config`|Example host aliases; replace `<host-ip>` and `youruser` with your own|
|`sudoers/homelab-updater.debian`|`/etc/sudoers.d/homelab-updater` on Debian/Ubuntu hosts|`0440`, validate with `visudo -cf` first|
|`sudoers/homelab-updater.alpine`|`/etc/sudoers.d/homelab-updater` on Alpine hosts|`0440`, validate with `visudo -cf` first|
|`archive/`|—|Earlier versions of the script and service file, for reference|

**Not included:** logs (`/var/log/homelab-updater/`), disk state (`/var/lib/homelab-updater/disk-state.json`, holds disk serial numbers), and the SSH private key (`/root/.ssh/id_rsa`).

### Dependencies

On the Proxmox host:

- `python3` (3.9+, standard library only, no pip packages)
- `openssh-client`
- `smartmontools` (for the disk report)
- `zfsutils-linux` (optional, for the ZFS check)
- `util-linux` (`lsblk`) and `bash`, present on any Debian system

On each remote host: `openssh-server`, `sudo`, a `youruser` user with root's SSH key from the Proxmox host, and the sudoers rule above.

### Install from this repo

```bash
install -m 0755 bin/homelab-updater.py /usr/local/bin/
install -m 0644 systemd/homelab-updater.{service,timer} /etc/systemd/system/
install -d -m 0755 /etc/homelab-updater
install -m 0600 config/config.example.json /etc/homelab-updater/config.json
vi /etc/homelab-updater/config.json    # add your SMTP details
vi /usr/local/bin/homelab-updater.py   # edit HOSTS to match your machines
apt-get install -y smartmontools
systemctl daemon-reload
systemctl enable --now homelab-updater.timer
```
