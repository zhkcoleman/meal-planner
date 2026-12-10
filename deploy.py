#!/usr/bin/env python3
"""
deploy.py - put the latest version of the meal planner on your server.

HOW TO USE  (run from this folder, on your own computer)
    python3 deploy.py                 Upload your current files and restart the app on the server.
    python3 deploy.py rollback        Switch back to the version that was running before the last deploy.
    python3 deploy.py adduser NAME    Create a login for NAME (or reset their password).
    python3 deploy.py logs            Show the app's most recent log messages from the server.

BEFORE THE FIRST USE
    Change HOST below to  your-server-username@your-droplet-ip  (the SSH login you already use).
    You only need Python and the 'ssh' command (built into Windows 10+, macOS and Linux).

WHAT A DEPLOY DOES, STEP BY STEP
    1. PACKAGE   Zips up the files in this folder (app.py, index.html, sw.js, manifest.json) in memory.
                 Your local test database and development tools are left out (see SKIP), so test data
                 never reaches the server.
    2. UPLOAD    Sends the zip over SSH into a holding folder (~/mealplanner-upload) on the server.
                 No administrator rights are needed for this step.
    3. INSTALL   Runs a short script on the server with sudo (it may ask for your server password).
                 The script is shown in full below as INSTALL_SCRIPT. In short it:
                   a. makes sure the locked-down 'meals' service account exists,
                   b. moves the new files into /opt/mealplanner/app (the old version is kept as app.old),
                   c. rewrites the service definition so the server always matches SERVICE_UNIT below,
                   d. removes the old nightly backup job, if you set one up earlier,
                   e. restarts the app.
    4. CHECK     Asks the app, from inside the server, whether it is running, and tells you the result.

WHAT A DEPLOY NEVER TOUCHES
    Your data (recipes, plans, shopping lists, logins) lives in /var/lib/meals/meals.db, outside the app
    folder, so deploying and rolling back never change it. This tool creates no backups: your VPS provider
    does that. Your Cloudflare tunnel and Access settings are also left alone.
"""

import base64, io, os, re, subprocess, sys, tarfile, time

# ----------------------------------------------------------------------------------------------
# SETTINGS
# ----------------------------------------------------------------------------------------------
HOST = "zach@170.64.147.68"
PORT = 8000  # the port the app listens on (inside the server only; see SERVICE_UNIT)

# Files and folders in this folder that must NOT be uploaded to the server.
SKIP = {
    "deploy.py",
    "server-setup.sh",
    "mp",
    "tests",
    ".deploy-host",
    "__pycache__",
    ".git",
    ".gitignore",
    ".DS_Store",
    "meals.db",
    "todo.txt",
    ".env",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache"
}

# ----------------------------------------------------------------------------------------------
# THE SERVICE DEFINITION
# systemd is the part of Linux that starts programs at boot and restarts them if they crash.
# This text is written to /etc/systemd/system/meals.service on every deploy. Lines starting with
# '#' are comments explaining each setting.
# ----------------------------------------------------------------------------------------------
SERVICE_UNIT = f"""\
[Unit]
Description=Meal planner
After=network.target

[Service]
# Run as the unprivileged 'meals' account, never as root.
User=meals
# Creates /var/lib/meals, owned by 'meals'. This is where the database lives.
StateDirectory=meals
# MEAL_SECURE=1: the browser is always on HTTPS (Cloudflare), so mark cookies Secure and send HSTS.
# MEAL_DB: where the database file is kept.
Environment=MEAL_SECURE=1 MEAL_DB=/var/lib/meals/meals.db
# The app listens on 127.0.0.1 only (the default), so only the Cloudflare tunnel on this server can reach it.
ExecStart=/usr/bin/python3 /opt/mealplanner/app/app.py {PORT}
# If the app crashes, start it again.
Restart=on-failure
# Hardening: the app may not gain extra privileges, see other users' files, change the system,
# use devices, or open unusual kinds of network connection.
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
PrivateDevices=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
CapabilityBoundingSet=

[Install]
# Start automatically when the server boots.
WantedBy=multi-user.target
"""

# ----------------------------------------------------------------------------------------------
# THE INSTALL SCRIPT (runs on the server, as root via sudo, once per deploy)
# '$1' is the folder holding the freshly uploaded files. '@@UNIT@@' is replaced by SERVICE_UNIT.
# ----------------------------------------------------------------------------------------------
INSTALL_SCRIPT = """\
set -euo pipefail                  # stop immediately if any command fails
UPLOAD="$1"                        # the holding folder from the upload step
APP=/opt/mealplanner/app           # where the running app lives

# a. Make sure the 'meals' service account exists (does nothing if it already does).
id meals >/dev/null 2>&1 || useradd --system --shell /usr/sbin/nologin meals

# b. Install the new files. They are copied next to the live folder first, then swapped in,
#    so the previous version is always kept as app.old (this is what 'rollback' uses).
install -d -m 755 /opt/mealplanner
rm -rf "$APP.new" "$APP.old"
cp -r "$UPLOAD" "$APP.new"
chown -R root:root "$APP.new"      # the app cannot modify its own code
chmod -R u=rwX,go=rX "$APP.new"    # everyone may read; only root may write
if [ -d "$APP" ]; then mv "$APP" "$APP.old"; fi
mv "$APP.new" "$APP"
rm -rf "$UPLOAD"

# c. Write the service definition, then tell systemd to re-read it and to start the app at boot.
cat > /etc/systemd/system/meals.service <<'UNIT'
@@UNIT@@UNIT
systemctl daemon-reload
systemctl enable meals >/dev/null 2>&1

# e. Restart the app so it runs the new code.
systemctl restart meals
"""

# Rollback: swap app and app.old, so the previous version runs again (running it twice swaps back).
ROLLBACK_SCRIPT = """\
set -euo pipefail
APP=/opt/mealplanner/app
[ -d "$APP.old" ] || { echo "There is no previous version on the server to go back to." >&2; exit 1; }
mv "$APP" "$APP.swap"; mv "$APP.old" "$APP"; mv "$APP.swap" "$APP.old"
systemctl restart meals
"""


# ----------------------------------------------------------------------------------------------
# HELPERS
# ----------------------------------------------------------------------------------------------
def ssh(command, tty=False, data=None):
    """Run one command on the server over SSH. tty=True lets sudo ask for your password.
    'data' (bytes) is sent to the command's standard input."""
    return subprocess.run(
        ["ssh", *(["-t"] if tty else []), HOST, command], input=data
    ).returncode


def package():
    """Zip up this folder in memory, leaving out everything listed in SKIP. Returns the zip as bytes."""

    def keep(info):
        if any(
            p in SKIP or p.endswith((".db", ".db-wal", ".db-shm", ".pyc"))
            for p in info.name.split("/")
        ):
            return None  # skip this file
        info.uid = info.gid = 0
        info.uname = info.gname = ""  # don't carry over local file owners
        info.mode = 0o755 if info.isdir() else 0o644  # same permissions on any computer
        return info

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        tar.add(".", arcname=".", filter=keep)
    return buf.getvalue()


def run_as_admin(script, argument=""):
    """Run a shell script on the server with sudo. The script is sent as base64 text so quotes and
    line breaks survive the trip, saved to a temporary file, run, then the file is deleted.
    """
    b64 = base64.b64encode(script.encode()).decode()
    remote = (
        f'f=$(mktemp) && echo {b64} | base64 -d > "$f" && sudo bash "$f" {argument}; '
        f'rc=$?; rm -f "$f"; exit $rc'
    )
    return ssh(remote, tty=True)


def app_is_up():
    """Ask the app (from inside the server) for /api/me. HTTP 401 means 'running, and asking for a
    login', which is the healthy answer. Tries for ~10 seconds to allow for start-up time.
    """
    probe = f"curl -s -o /dev/null -w '%{{http_code}}' -H 'Content-Type: application/json' http://127.0.0.1:{PORT}/api/me"
    for _ in range(8):
        time.sleep(1)
        code = subprocess.run(
            ["ssh", HOST, probe], capture_output=True, text=True
        ).stdout.strip()
        if code == "401":
            return True
    return False


def report():
    if app_is_up():
        print("Done. The app is running.")
    else:
        sys.exit(
            "The app did not start properly. Run  python3 deploy.py logs  to see why, "
            "or  python3 deploy.py rollback  to go back to the previous version."
        )


# ----------------------------------------------------------------------------------------------
# COMMANDS
# ----------------------------------------------------------------------------------------------
def deploy():
    data = package()  # 1. package
    print(f"Uploading {len(data) // 1024} KB to {HOST} ...")
    upload = (
        'rm -rf "$HOME/mealplanner-upload" && mkdir "$HOME/mealplanner-upload" '
        '&& tar -xzf - -C "$HOME/mealplanner-upload"'
    )
    if ssh(upload, data=data):
        sys.exit("Upload failed - see the message above.")  # 2. upload
    print("Installing (you may be asked for your server password) ...")
    if run_as_admin(
        INSTALL_SCRIPT.replace("@@UNIT@@", SERVICE_UNIT), '"$HOME/mealplanner-upload"'
    ):
        sys.exit("Install failed - see the message above.")  # 3. install
    report()  # 4. check


def rollback():
    if run_as_admin(ROLLBACK_SCRIPT):
        sys.exit("Rollback failed - see the message above.")
    report()


if __name__ == "__main__":
    os.chdir(
        os.path.dirname(os.path.abspath(__file__))
    )  # always package the folder this file is in
    args = sys.argv[1:]
    if not args:
        deploy()
    elif args == ["rollback"]:
        rollback()
    elif args == ["logs"]:
        ssh("sudo journalctl -u meals -u cloudflared -n 60 --no-pager", tty=True)
    elif (
        len(args) == 2
        and args[0] == "adduser"
        and re.fullmatch(r"[A-Za-z0-9_.-]+", args[1])
    ):
        # Runs the app's own 'adduser' command as the 'meals' account, so it writes to the live database.
        ssh(
            f"sudo -u meals MEAL_DB=/var/lib/meals/meals.db python3 /opt/mealplanner/app/app.py adduser {args[1]}",
            tty=True,
        )
    else:
        sys.exit(__doc__)
