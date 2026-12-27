#!/usr/bin/env python3
"""Saves the settings of every app, .env and the Drive key into one file. Media is not included.

    sudo python3 scripts/backup-config.py             make a backup now
    sudo python3 scripts/backup-config.py --install   make one every night at 04:30

Backups go to /root/media-stack-backups, where the last 7 are kept. They contain passwords and keys.
The apps keep running: databases are copied with SQLite's own backup, so that they are complete.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

STACK = Path(__file__).resolve().parent.parent
TARGET = Path("/root/media-stack-backups")
KEEP = 7
# Can be made again by the apps, and large.
SKIP_DIRS = {"cache", "log", "logs", "transcodes", "MediaCover", "Backups", "Sentry", "asp"}
SKIP_VOLUMES = {"gluetun-data"}
EXTRA = (".env", "docker-compose.override.yml", "local", "rclone", "caddy", "link")


def install():
    units = Path("/etc/systemd/system")
    (units / "media-stack-backup.service").write_text(
        "[Unit]\nDescription=Back up media-stack settings\n\n"
        f"[Service]\nType=oneshot\nExecStart=/usr/bin/python3 {Path(__file__).resolve()}\n"
    )
    (units / "media-stack-backup.timer").write_text(
        "[Unit]\nDescription=Back up media-stack settings every night\n\n"
        "[Timer]\nOnCalendar=*-*-* 04:30\nPersistent=true\n\n[Install]\nWantedBy=timers.target\n"
    )
    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "--now", "media-stack-backup.timer"], check=True)
    print("A backup will be made every night at 04:30.")


def is_sqlite(path):
    with open(path, "rb") as file:
        return file.read(16) == b"SQLite format 3\0"


def add_volume(tar, name, root, work):
    for folder, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for file in files:
            path = Path(folder, file)
            if path.is_symlink() or not path.is_file() or file.endswith(("-wal", "-shm", "-journal", ".pid")):
                continue
            inside = f"volumes/{name}/{path.relative_to(root)}"
            if not is_sqlite(path):
                tar.add(path, inside)
                continue
            copy = Path(work, "copy.db")
            copy.unlink(missing_ok=True)
            source, target = sqlite3.connect(path, timeout=60), sqlite3.connect(copy)
            with target:
                source.backup(target)
            source.close()
            target.close()
            info = tar.gettarinfo(copy, inside)
            real = path.stat()
            info.uid, info.gid, info.mode, info.uname, info.gname = real.st_uid, real.st_gid, real.st_mode & 0o7777, "", ""
            with open(copy, "rb") as data:
                tar.addfile(info, data)


def backup():
    os.umask(0o077)
    TARGET.mkdir(exist_ok=True)
    names = subprocess.run(
        ["docker", "volume", "ls", "-q", "--filter", "label=com.docker.compose.project=media-stack"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    if not names:
        sys.exit("No volumes of media-stack found.")
    volumes = json.loads(subprocess.run(["docker", "volume", "inspect", *names], capture_output=True, text=True, check=True).stdout)
    final = TARGET / time.strftime("media-stack-%Y%m%d-%H%M%S.tar.gz")
    partial = final.with_suffix(".partial")
    work = tempfile.mkdtemp()
    try:
        with tarfile.open(partial, "w:gz") as tar:
            for item in EXTRA:
                if (STACK / item).exists():
                    tar.add(STACK / item, f"stack/{item}")
            for volume in volumes:
                name = volume["Labels"]["com.docker.compose.volume"]
                if name not in SKIP_VOLUMES:
                    add_volume(tar, name, volume["Mountpoint"], work)
        partial.rename(final)
    finally:
        partial.unlink(missing_ok=True)
        shutil.rmtree(work)
    for old in sorted(TARGET.glob("media-stack-*.tar.gz"))[:-KEEP]:
        old.unlink()
    print(f"Saved {final} ({final.stat().st_size / 1e6:.0f} MB)")


if os.geteuid() != 0:
    sys.exit("Run this with sudo.")
install() if "--install" in sys.argv[1:] else backup()
