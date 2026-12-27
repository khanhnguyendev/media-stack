#!/usr/bin/env python3
"""Configures the running apps so they work together, using the login in .env.

- Jellyfin: admin account, Movies and Shows libraries, and an API key
- qBittorrent: login, save path and API key
- Radarr, Sonarr, Prowlarr: login, root folders, qBittorrent, and Prowlarr's link to Radarr and Sonarr
- Seerr: Jellyfin sign-in, libraries, Radarr and Sonarr
- API keys of every app are written to .env where they are empty

Safe to run again: it only adds what is missing, and resets the logins to the ones in .env.
Run it on the machine that runs Docker, after `docker compose up -d`:

    sudo python3 scripts/configure-apps.py
"""
import http.cookiejar
import json
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
JELLYFIN_AUTH = 'MediaBrowser Client="media-stack", Device="setup script", DeviceId="media-stack-setup", Version="1.0"'


class SetupError(Exception):
    pass


def log(message):
    print(f"\033[1;32m  ✓\033[0m {message}", flush=True)


def warn(message):
    print(f"\033[1;33m  !\033[0m {message}", file=sys.stderr, flush=True)


# --- .env --------------------------------------------------------------------
def read_env():
    values = {}
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line)
        if match:
            value = match.group(2).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[match.group(1)] = value
    return values


def set_env(key, value):
    """Replace KEY=..., or a commented-out "# KEY=...", or add the line at the end."""
    text = ENV_PATH.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    pattern = re.compile(rf"^#? *{re.escape(key)}=")
    for i, line in enumerate(lines):
        if pattern.match(line):
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    # Write in place, so the file keeps its owner and permissions.
    with open(ENV_PATH, "w", encoding="utf-8", newline="") as file:
        file.write(newline.join(lines) + newline)
    ENV[key] = value


# --- HTTP and Docker ---------------------------------------------------------
class Client:
    def __init__(self, base, headers=None):
        self.base = base
        self.headers = dict(headers or {})
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def call(self, method, path, body=None, form=None, raw=False):
        headers = dict(self.headers)
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        elif form is not None:
            data = urllib.parse.urlencode(form).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif method in ("POST", "PUT"):
            data = b""
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with self.opener.open(request, timeout=60) as response:
                text = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            detail = error.read().decode("utf-8", "replace").strip()[:300]
            raise SetupError(f"{method} {path} failed with {error.code}: {detail}") from None
        except (urllib.error.URLError, OSError) as error:
            raise SetupError(f"{method} {path} failed: {error}") from None
        if raw:
            return text
        return json.loads(text) if text.strip() else None

    def get(self, path, **kwargs):
        return self.call("GET", path, **kwargs)

    def post(self, path, body=None, **kwargs):
        return self.call("POST", path, body=body, **kwargs)

    def put(self, path, body=None, **kwargs):
        return self.call("PUT", path, body=body, **kwargs)


def wait_for(what, check, timeout=300):
    """Call check() until it returns something truthy without raising."""
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            result = check()
            if result:
                return result
        except Exception as error:  # the app is still starting
            last = error
        time.sleep(3)
    raise SetupError(f"{what} isn't ready after {timeout} seconds" + (f" ({last})" if last else ""))


def docker_output(*args):
    result = subprocess.run(["docker", *args], capture_output=True, text=True)
    if result.returncode != 0:
        raise SetupError(f"docker {' '.join(args)} failed: {result.stderr.strip()[:200]}")
    return result.stdout + result.stderr


# --- API keys from the apps' own config files --------------------------------
def arr_key(container):
    def read():
        match = re.search(r"<ApiKey>([^<]+)</ApiKey>", docker_output("exec", container, "cat", "/config/config.xml"))
        return match and match.group(1)
    return read


def bazarr_key():
    text = docker_output("exec", "bazarr", "cat", "/config/config/config.yaml")
    section = re.search(r"^auth:[ \t]*\n((?:[ \t]+.*\n?)*)", text, re.M)
    match = section and re.search(r"^\s+apikey:\s*['\"]?([^'\"\s]+)", section.group(1), re.M)
    return match and match.group(1)


def ensure_key(name, read):
    if not ENV.get(name):
        set_env(name, wait_for(f"The {name} in its config file", read))
        log(f"Saved {name} to .env")
    return ENV[name]


# --- Jellyfin ----------------------------------------------------------------
def setup_jellyfin():
    jellyfin = Client("http://127.0.0.1:8096", {"Authorization": JELLYFIN_AUTH})
    info = wait_for("Jellyfin", lambda: jellyfin.get("/System/Info/Public"))
    if not info.get("StartupWizardCompleted"):
        # On the first start, the rest of the API comes up later than the address above.
        wait_for("Jellyfin's setup", lambda: jellyfin.get("/Startup/User") is not None)
        jellyfin.post("/Startup/Configuration", {"UICulture": "en-US", "MetadataCountryCode": "US", "PreferredMetadataLanguage": "en"})
        jellyfin.post("/Startup/User", {"Name": USER, "Password": PASSWORD})
        jellyfin.post("/Startup/RemoteAccess", {"EnableRemoteAccess": True, "EnableAutomaticPortMapping": False})
        jellyfin.post("/Startup/Complete")
        log(f"Jellyfin: created the admin account '{USER}'")

    for attempt in range(5):
        try:
            token = jellyfin.post("/Users/AuthenticateByName", {"Username": USER, "Pw": PASSWORD})["AccessToken"]
            break
        except SetupError:
            if attempt == 4:
                raise SetupError("Jellyfin refused ADMIN_USERNAME and ADMIN_PASSWORD from .env. "
                                 "If the admin account already existed, put its login in .env.")
            time.sleep(3)
    jellyfin.headers["Authorization"] = f'{JELLYFIN_AUTH}, Token="{token}"'

    folders = jellyfin.get("/Library/VirtualFolders") or []
    locations = {path.rstrip("/") for folder in folders for path in folder.get("Locations", [])}
    names = {folder.get("Name") for folder in folders}
    for name, kind, path in (("Movies", "movies", "/data/movies"), ("Shows", "tvshows", "/data/tvshows")):
        if path in locations or name in names:
            continue
        query = urllib.parse.urlencode({"name": name, "collectionType": kind, "paths": path, "refreshLibrary": "true"})
        jellyfin.post(f"/Library/VirtualFolders?{query}", {"LibraryOptions": {}})
        log(f"Jellyfin: added the {name} library ({path})")

    if not ENV.get("JELLYFIN_KEY"):
        def find_key():
            items = (jellyfin.get("/Auth/Keys") or {}).get("Items", [])
            return next((item["AccessToken"] for item in items if item.get("AppName") == "media-stack"), None)
        key = find_key()
        if not key:
            jellyfin.post("/Auth/Keys?app=media-stack")
            key = find_key()
        if not key:
            raise SetupError("Jellyfin didn't return the new API key")
        set_env("JELLYFIN_KEY", key)
        log("Saved JELLYFIN_KEY to .env")


# --- qBittorrent -------------------------------------------------------------
def qbittorrent_temporary_password():
    logs = docker_output("logs", "qbittorrent")
    found = re.findall(r"temporary password[^:]*:\s*(\S+)", logs, re.I)
    return found[-1] if found else None


def setup_qbittorrent():
    qbit = Client("http://127.0.0.1:5080")
    wait_for("qBittorrent", lambda: qbit.get("/", raw=True) is not None)

    def login(username, password):
        return qbit.post("/api/v2/auth/login", form={"username": username, "password": password}, raw=True).strip() == "Ok."

    first_time = False
    if not login(USER, PASSWORD):
        temporary = wait_for("qBittorrent's temporary password", qbittorrent_temporary_password, timeout=60)
        if not login("admin", temporary):
            raise SetupError("qBittorrent refused both ADMIN_USERNAME/ADMIN_PASSWORD and its temporary password")
        first_time = True

    preferences = {"web_ui_username": USER, "web_ui_password": PASSWORD}
    if first_time:
        preferences["save_path"] = "/downloads/torrents"
    if "docker-compose.vpn.yml" in ENV.get("COMPOSE_FILE", ""):
        # Lets gluetun/qbittorrent-port.sh set the VPN's port. Only the two of them share localhost.
        preferences["bypass_local_auth"] = True
    qbit.post("/api/v2/app/setPreferences", form={"json": json.dumps(preferences)}, raw=True)
    log(f"qBittorrent: login set to '{USER}'" + (", saving to /downloads/torrents" if first_time else ""))

    key = (qbit.get("/api/v2/app/preferences") or {}).get("web_ui_api_key")
    if not key:
        try:
            key = qbit.post("/api/v2/app/rotateAPIKey")["apiKey"]
        except (SetupError, KeyError, TypeError):
            warn("qBittorrent: this version can't create an API key. Radarr and Sonarr will use the login instead.")
    if key and ENV.get("QBITTORRENT_KEY") != key:
        set_env("QBITTORRENT_KEY", key)
        log("Saved QBITTORRENT_KEY to .env")


# --- Radarr, Sonarr, Prowlarr ------------------------------------------------
def arr_client(port, version, key):
    client = Client(f"http://127.0.0.1:{port}/api/{version}", {"X-Api-Key": key})
    wait_for(f"The app on port {port}", lambda: client.get("/system/status"))
    return client


def set_fields(item, values):
    """Fill in a schema's fields by name, ignoring case."""
    for field in item.get("fields", []):
        name = field.get("name", "").lower()
        for wanted, value in values.items():
            if name == wanted.lower():
                field["value"] = value


def set_login(client, app, service):
    host = client.get("/config/host")
    host.update(authenticationMethod="forms", authenticationRequired="enabled",
                username=USER, password=PASSWORD, passwordConfirmation=PASSWORD)
    for name, value in list(host.items()):
        if "allowedhost" in name.lower():
            allowed = ["localhost", "127.0.0.1", service]
            host[name] = ",".join(allowed) if isinstance(value, str) or value is None else allowed
    client.put(f"/config/host/{host.get('id', 1)}", host)
    log(f"{app}: login set to '{USER}'")


def setup_arr(app, service, port, key, folder, category_field):
    client = arr_client(port, "v3", key)
    set_login(client, app, service)

    if not any(item.get("path", "").rstrip("/") == folder for item in client.get("/rootfolder")):
        client.post("/rootfolder", {"path": folder})
        log(f"{app}: added the root folder {folder}")

    if not DRIVE_ONLY and not any(item.get("implementation") == "QBittorrent" for item in client.get("/downloadclient")):
        schema = next(item for item in client.get("/downloadclient/schema") if item.get("implementation") == "QBittorrent")
        schema.update(name="qBittorrent", enable=True)
        values = {"host": "qbittorrent", "port": 5080, "username": USER, "password": PASSWORD, category_field: service}
        if ENV.get("QBITTORRENT_KEY"):
            values["apiKey"] = ENV["QBITTORRENT_KEY"]
        set_fields(schema, values)
        client.post("/downloadclient?forceSave=true", schema)
        log(f"{app}: connected qBittorrent")


def setup_prowlarr():
    client = arr_client(9696, "v1", ENV["PROWLARR_KEY"])
    set_login(client, "Prowlarr", "prowlarr")
    existing = {item.get("implementation") for item in client.get("/applications")}
    schemas = None
    for app, port, key in (("Radarr", 7878, ENV["RADARR_KEY"]), ("Sonarr", 8989, ENV["SONARR_KEY"])):
        if app in existing:
            continue
        schemas = schemas or client.get("/applications/schema")
        schema = next(item for item in schemas if item.get("implementation") == app)
        schema.update(name=app, syncLevel="fullSync")
        set_fields(schema, {"prowlarrUrl": "http://prowlarr:9696", "baseUrl": f"http://{app.lower()}:{port}", "apiKey": key})
        client.post("/applications?forceSave=true", schema)
        log(f"Prowlarr: connected {app}")


# --- Seerr -------------------------------------------------------------------
def setup_seerr():
    seerr = Client("http://127.0.0.1:5055/api/v1")
    status = wait_for("Seerr", lambda: seerr.get("/settings/public"))
    initialized = status.get("initialized")

    if not initialized:
        try:
            seerr.post("/auth/jellyfin", {
                "username": USER, "password": PASSWORD, "hostname": "jellyfin", "port": 8096,
                "useSsl": False, "urlBase": "", "email": EMAIL, "serverType": 2,
            })
        except SetupError:
            # An earlier run already connected Jellyfin but stopped before the end of the wizard.
            seerr.post("/auth/jellyfin", {"username": USER, "password": PASSWORD, "email": EMAIL})
        log("Seerr: signed in with Jellyfin")
        libraries = seerr.post("/settings/jellyfin/library/sync") or []
        for library in libraries:
            seerr.put(f"/settings/jellyfin/library/{urllib.parse.quote(str(library['id']), safe='')}", {"enabled": True})
        if libraries:
            log(f"Seerr: turned on {len(libraries)} libraries")
    elif ENV.get("SEERR_KEY"):
        seerr.headers["X-Api-Key"] = ENV["SEERR_KEY"]
    else:
        seerr.post("/auth/jellyfin", {"username": USER, "password": PASSWORD, "email": EMAIL})

    servers = (
        ("radarr", "Radarr", 7878, ENV["RADARR_KEY"], "/downloads/movies",
         {"minimumAvailability": "released"}),
        ("sonarr", "Sonarr", 8989, ENV["SONARR_KEY"], "/downloads/tvshows",
         {"enableSeasonFolders": True, "seriesType": "standard", "animeSeriesType": "anime", "animeTags": []}),
    )
    for kind, name, port, key, folder, extra in servers:
        if seerr.get(f"/settings/{kind}"):
            continue
        connection = {"hostname": kind, "port": port, "apiKey": key, "useSsl": False, "baseUrl": ""}
        test = seerr.post(f"/settings/{kind}/test", connection)
        profiles = test.get("profiles") or []
        if not profiles:
            raise SetupError(f"{name} has no quality profiles")
        profile = next((p for p in profiles if p.get("name") == "HD-1080p"), profiles[0])
        seerr.post(f"/settings/{kind}", {
            **connection, "name": name, "activeProfileId": profile["id"], "activeProfileName": profile["name"],
            "activeDirectory": folder, "is4k": False, "isDefault": True, "syncEnabled": True,
            "preventSearch": DRIVE_ONLY, "externalUrl": f"http://localhost:{port}", "tags": [], **extra,
        })
        log(f"Seerr: connected {name} ({profile['name']}, {folder})")

    if not initialized:
        seerr.post("/settings/initialize", {})
        log("Seerr: finished the setup wizard")

    key = (seerr.get("/settings/main") or {}).get("apiKey")
    if key and ENV.get("SEERR_KEY") != key:
        set_env("SEERR_KEY", key)
        log("Saved SEERR_KEY to .env")

    # Seerr warns about /app/config when it finds this file, but the config is in a Docker volume.
    subprocess.run(["docker", "exec", "seerr", "rm", "-f", "/app/config/DOCKER"], capture_output=True)


# --- Main --------------------------------------------------------------------
def main():
    global ENV, USER, PASSWORD, EMAIL, DRIVE_ONLY
    if not ENV_PATH.exists():
        sys.exit(f"No .env at {ENV_PATH}. Run scripts/setup-vps.sh first.")
    ENV = read_env()
    DRIVE_ONLY = ENV.get("DRIVE_ONLY", "").strip().lower() in ("yes", "true", "1")

    if not ENV.get("ADMIN_USERNAME"):
        set_env("ADMIN_USERNAME", "admin")
    if not ENV.get("ADMIN_PASSWORD"):
        set_env("ADMIN_PASSWORD", secrets.token_urlsafe(12))
        log("Generated ADMIN_PASSWORD in .env")
    USER, PASSWORD = ENV["ADMIN_USERNAME"], ENV["ADMIN_PASSWORD"]
    EMAIL = ENV.get("ADMIN_EMAIL") or f"{USER}@example.com"

    profiles = {name.strip() for name in ENV.get("COMPOSE_PROFILES", "").split(",")}
    steps = [("Jellyfin", setup_jellyfin)]
    if "downloads" in profiles:
        def keys():
            ensure_key("RADARR_KEY", arr_key("radarr"))
            ensure_key("SONARR_KEY", arr_key("sonarr"))
            if not DRIVE_ONLY:
                ensure_key("PROWLARR_KEY", arr_key("prowlarr"))
            ensure_key("BAZARR_KEY", bazarr_key)
        steps += [
            ("API keys", keys),
            ("qBittorrent", setup_qbittorrent),
            ("Radarr", lambda: setup_arr("Radarr", "radarr", 7878, ENV["RADARR_KEY"], "/downloads/movies", "movieCategory")),
            ("Sonarr", lambda: setup_arr("Sonarr", "sonarr", 8989, ENV["SONARR_KEY"], "/downloads/tvshows", "tvCategory")),
            ("Prowlarr", setup_prowlarr),
            ("Seerr", setup_seerr),
        ]
        if DRIVE_ONLY:  # no torrents here
            steps = [step for step in steps if step[0] not in ("qBittorrent", "Prowlarr")]

    failed = []
    for name, step in steps:
        print(f"\033[1;34m==>\033[0m Configuring {name}", flush=True)
        try:
            step()
        except Exception as error:
            warn(f"{name}: {error}")
            failed.append(name)
    if failed:
        warn(f"Not finished: {', '.join(failed)}. Fix the problem above and run this again, or follow the setup guide by hand.")
        return 1
    return 0


ENV, USER, PASSWORD, EMAIL, DRIVE_ONLY = {}, "", "", "", False

if __name__ == "__main__":
    sys.exit(main())
