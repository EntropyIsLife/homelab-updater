# Homelab Updater

Daily automated package updates across all VMs and LXC containers, with email reporting.

## Overview

A Python script (`homelab-updater.py`) runs on the Proxmox host (`pve`), SSHes into each configured host, runs the appropriate package update command, and emails a summary report. Triggered by a systemd timer at noon every day.

**Why it works without password prompts:**

- SSH keys from `root@pve` to each host
- `NOPASSWD` sudo for `/usr/bin/apt-get` (Debian/Ubuntu) or `/sbin/apk` (Alpine), scoped to just the package manager
- Host aliases defined in `/root/.ssh/config`

> **Naming note**: The script file is `homelab-updater.py` (with extension) but the log directory and config directory are `homelab-updater` (no extension). The systemd service references both paths and they must each be exact — don't try to "fix" one to match the other.

## File layout

|Path|Purpose|Permissions|
|---|---|---|
|`/usr/local/bin/homelab-updater.py`|Main Python script|`0755 root:root`|
|`/etc/systemd/system/homelab-updater.service`|Systemd service unit|`0644 root:root`|
|`/etc/systemd/system/homelab-updater.timer`|Systemd timer unit|`0644 root:root`|
|`/etc/homelab-updater/config.json`|SMTP credentials|`0600 root:root`|
|`/var/log/homelab-updater/update-YYYY-MM-DD.log`|Daily run logs|auto-created|
|`/etc/sudoers.d/homelab-updater`|NOPASSWD rule (on each remote host)|`0440 root:root`|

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

### Read today's log file

```bash
ls /var/log/homelab-updater/
cat /var/log/homelab-updater/update-$(date +%Y-%m-%d).log
```

### Run manually (without waiting for noon)

```bash
systemctl start homelab-updater.service
```

Or run the script directly to see live output:

```bash
/usr/local/bin/homelab-updater.py
```

### Watch a run live

```bash
journalctl -u homelab-updater.service -f
```

## Adding a new VM or container

Whenever you spin up a new host that should be in the daily update rotation, follow these steps in order. Roughly 5 minutes per host once you have the rhythm.

### 1. Set up the user and SSH access on the new host

If it's a fresh container/VM, create the `mumm` user with sudo:

**Debian/Ubuntu:**

```bash
adduser mumm
usermod -aG sudo mumm
apt install -y openssh-server
systemctl enable --now ssh
```

**Alpine:**

```bash
apk add sudo openssh
rc-update add sshd
rc-service sshd start
adduser mumm
adduser mumm wheel
sed -i 's/^# %wheel ALL=(ALL:ALL) ALL/%wheel ALL=(ALL:ALL) ALL/' /etc/sudoers
```

**Debian/Alpine — push SSH key from Proxmox:**

```bash
ssh-copy-id mumm@<new-host-ip>
```

### 2. Add the host to `/root/.ssh/config` on Proxmox

```bash
vi /root/.ssh/config
```

Add an entry. Include a comment about the OS so future-you knows what's running:

```
host new-hostname
        HostName 192.168.0.xxx
        User mumm
#PRETTY_NAME="Debian GNU/Linux 13 (trixie)"
```

Test:

```bash
ssh new-hostname
```

### 3. Set up NOPASSWD for the package manager

Run these from the Proxmox host. They'll prompt once for the new host's sudo password, then the rule will be in place and no further sudo prompts will be needed for updates.

**For Debian/Ubuntu hosts:**

```bash
ssh -t new-hostname '
    echo "mumm ALL=(ALL) NOPASSWD: /usr/bin/apt-get" | sudo tee /tmp/h &&
    sudo visudo -cf /tmp/h &&
    sudo install -m 0440 -o root -g root /tmp/h /etc/sudoers.d/homelab-updater &&
    sudo rm /tmp/h
'
```

**For Alpine hosts:**

```bash
ssh -t new-hostname '
    echo "mumm ALL=(ALL) NOPASSWD: $(which apk)" | sudo tee /tmp/h &&
    sudo visudo -cf /tmp/h &&
    sudo install -m 0440 -o root -g root /tmp/h /etc/sudoers.d/homelab-updater &&
    sudo rm /tmp/h
'
```

(Alpine sometimes has `apk` at `/sbin/apk` and sometimes elsewhere — using `$(which apk)` makes the rule match whatever the actual path is on that specific host.)

The `visudo -cf` line is critical — it validates the sudoers syntax before installing. A bad sudoers file can lock you out of sudo entirely on that host. The `&&` chain means installation only happens if validation passes.

Verify NOPASSWD works:

```bash
ssh new-hostname sudo -n apt-get update      # for Debian/Ubuntu
ssh new-hostname sudo -n apk update          # for Alpine
```

If it runs without prompting, you're good. If it says `password is required`, the path in `/etc/sudoers.d/homelab-updater` doesn't match the actual binary location. Check with `ssh new-hostname which apt-get` (or `which apk`) and adjust the rule on the host accordingly.

### 4. Add the host to the updater script

Edit `/usr/local/bin/homelab-updater.py` and add an entry to the `HOSTS` list:

```python
HOSTS = [
    # ... existing hosts ...
    {"name": "new-hostname", "family": "debian", "user": "mumm"},
]
```

Field reference:

- `name` — must match the SSH config alias exactly
- `family` — `"debian"` for apt, `"alpine"` for apk
- `user` — `"mumm"` normally, `"root"` if you log in directly as root (skips sudo)

### 5. Test it

Run the script manually:

```bash
/usr/local/bin/homelab-updater.py
```

You should see the new host appear in the live output and in the email summary. If it shows up as FAILED, the email body will tell you why.

## Removing a host

Edit `/usr/local/bin/homelab-updater.py` and delete the line in `HOSTS`. No restart needed — the script reads its host list at runtime.

Optionally, remove the NOPASSWD rule from the host:

```bash
ssh hostname-to-remove
sudo rm /etc/sudoers.d/homelab-updater
```

## Changing the schedule

Edit `/etc/systemd/system/homelab-updater.timer`. The `OnCalendar=` line uses systemd calendar syntax:

|Schedule|OnCalendar value|
|---|---|
|Daily at noon|`*-*-* 12:00:00`|
|Daily at 3 AM|`*-*-* 03:00:00`|
|Sundays at noon|`Sun *-*-* 12:00:00`|
|Twice a day (6 and 18)|`*-*-* 06,18:00:00`|
|Every 6 hours|`*-*-* 00,06,12,18:00:00`|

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

Edit `/etc/homelab-updater/config.json`. No service restart needed — the file is read fresh on each run. Verify permissions afterward:

```bash
chmod 600 /etc/homelab-updater/config.json
ls -l /etc/homelab-updater/config.json    # should be -rw-------
```

Test the new credentials with a manual run:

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

**Pause for one cycle** without disabling — there's no native "skip next run". Either disable the timer until after the scheduled time, or comment out hosts in `HOSTS` if you just want to skip specific machines.

## Full uninstall

```bash
systemctl disable --now homelab-updater.timer
rm /etc/systemd/system/homelab-updater.{service,timer}
rm /usr/local/bin/homelab-updater.py
rm -rf /etc/homelab-updater
rm -rf /var/log/homelab-updater     # optional, removes log history
systemctl daemon-reload
```

To remove NOPASSWD from all the remote hosts, loop through them:

```bash
for h in stoat-vm fluxer-vm docker-apps tailscale-gateway proton-tunnel \
         photoprism audiobookshelf degoog rustdesk-server; do
    ssh "$h" sudo rm /etc/sudoers.d/homelab-updater
done
ssh 4get rm /etc/sudoers.d/homelab-updater    # 4get logs in as root
```

## Troubleshooting

### A host is reported as FAILED in the email

The email includes the last 25 lines of output for failed hosts. Common causes:

- **`E: Could not get lock /var/lib/dpkg/lock-frontend`** — another apt process was running (unattended-upgrades, manual session). Usually clears by next run.
- **`Connection timed out` / `Connection refused`** — host was down or rebooting. Check with `ping` and `ssh hostname`.
- **`sudo: a password is required`** — NOPASSWD rule is missing or pointing to the wrong path. Check with `ssh hostname which apt-get` (or `which apk`) and verify `/etc/sudoers.d/homelab-updater` on that host matches.
- **Held packages / partial upgrades** — log into the host and run `sudo apt-get dist-upgrade` manually to see what apt is unhappy about.

### Email isn't arriving but the script seems to run

Check the log:

```bash
grep -i email /var/log/homelab-updater/update-$(date +%Y-%m-%d).log
```

- **`SMTPAuthenticationError`** — wrong username or password. For Gmail this means you need an App Password, not your real password.
- **`SMTPServerDisconnected` / `Connection unexpectedly closed`** — wrong port or encryption setting. Try switching `encryption` between `starttls` (port 587) and `ssl` (port 465).
- **No email-related log line at all** — the script crashed before reaching the email step. Check the rest of the log for a Python traceback.
- **Email log says success but nothing arrives** — check spam folder. Daily automated emails from a self-hosted IP often get filtered, especially the first few from a new sender.

### Service fails immediately with `status=226/NAMESPACE`

This is a path mismatch — either `ExecStart=` points to a script that doesn't exist, or `ReadWritePaths=` points to a directory that doesn't exist. The `journalctl` output will show the bad path:

```bash
journalctl -u homelab-updater.service -n 30 --no-pager
```

Fix by either creating the missing path or editing `/etc/systemd/system/homelab-updater.service` so the paths match what's actually on disk. Don't forget `systemctl daemon-reload` after editing.

Verify what's on disk:

```bash
ls -la /usr/local/bin/homelab-updater*
ls -la /var/log/ | grep homelab
cat /etc/systemd/system/homelab-updater.service
```

### The timer didn't fire at the scheduled time

```bash
systemctl status homelab-updater.timer       # is it active (waiting)?
systemctl list-timers homelab-updater.timer  # what does NEXT say?
journalctl -u homelab-updater.timer          # any errors?
```

If `NEXT` shows the right time but nothing happened, check that the Proxmox box wasn't suspended/asleep at that moment. With `Persistent=true` set, a missed run will fire at next boot — but only if the host was off, not if the timer itself was disabled.

If `NEXT` is blank or wrong:

```bash
systemctl daemon-reload
systemctl restart homelab-updater.timer
```

### Need to skip a specific host temporarily

Comment out its line in the `HOSTS` list in `/usr/local/bin/homelab-updater.py`. No service restart needed.

## Architecture quick-reference

```
┌────────────────────────────────────────┐
│  Proxmox host (pve)                    │
│                                        │
│  systemd timer (12:00 daily)           │
│         │                              │
│         ▼                              │
│  homelab-updater.service               │
│         │                              │
│         ▼                              │
│  /usr/local/bin/homelab-updater.py     │
│    │                                   │
│    ├─ for each host in HOSTS:          │
│    │     ssh <host> <update cmd>       │
│    │     capture stdout/stderr/rc      │
│    │                                   │
│    ├─ build summary email              │
│    │                                   │
│    └─ smtplib → SMTP provider          │
│                                        │
│  Logs: /var/log/homelab-updater/       │
│  Config: /etc/homelab-updater/         │
└────────────────────────────────────────┘
```
