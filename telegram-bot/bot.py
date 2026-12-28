"""Telegram bot for the media stack: sends notifications and answers status commands.

Admins can also create, approve and decline Seerr requests, start searches in Radarr,
Sonarr and Bazarr, scan the Jellyfin library, pause or cancel downloads, limit the download
speed, copy titles from Google Drive, and delete titles with their files. By itself the bot only
starts that scan, after an import. Standard library only.

Two servers can work together: one that people watch and request on (DRIVE_ONLY), and a PC that
downloads for it (SERVER_URL). The PC then also fetches approved requests by itself, and deletes
what an admin deleted on the server.
"""

import hashlib
import json
import os
import re
import shutil
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlencode

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_IDS = {c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()}
# Who may approve and request. By default, the people whose private chat is allowed above.
ADMIN_IDS = {
    i.strip() for i in os.environ.get("TELEGRAM_ADMIN_IDS", "").split(",") if i.strip()
} or CHAT_IDS
LAN_IP = os.environ.get("LAN_IP", "localhost")
# Pinged while the bot runs, so that an outside service can tell when the server is off.
HEALTHCHECK_URL = os.environ.get("HEALTHCHECK_URL", "").strip()
LOW_DISK_GB = float(os.environ.get("LOW_DISK_GB") or 50)
MEDIA_DIR = "/media"
DRIVE_FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID", "").strip()  # empty: /sync is not set up
DRIVE_URL = "http://rclone:5572"
STATE_FILE = "/state/state.json"
# This server never downloads: another PC does, and titles arrive through Google Drive.
DRIVE_ONLY = os.environ.get("DRIVE_ONLY", "").strip().lower() in ("yes", "true", "1")
# Set on the PC that downloads: where the bot of a DRIVE_ONLY server can be reached.
SERVER_URL = os.environ.get("SERVER_URL", "").strip()
SERVER_PORT = 5060

POLL_SECONDS = 30
LIVE_SECONDS = 5  # how often the newest /sync list updates itself while something is copied
LIVE_DRIVE = 60  # how long it uses the same look at Drive, which is slow to list
BOOT_GRACE = 180  # how long services get to come up before the start message is sent
OFFLINE_AFTER = 300  # a gap this long between polls means the PC was off or asleep
SEARCH_WAIT = 1800  # how long an approved request may go without a download before the alert
RETRY_WAIT = 300  # the same, after someone presses "Search again"
SEARCH_CHECK = 120  # seconds between those checks
SCAN_WAIT = 600  # how long Jellyfin gets to list a new import before it is announced anyway
GROUP_QUIET = 60  # wait for the rest of a season before announcing it
MAX_ROWS = 10
MARKED_FAILED = "Manually marked as failed"  # Radarr's and Sonarr's reason for a replaced download
WATCH_GAP = 3600  # a title counts as started again after this long without being played
HEARTBEAT = 60  # seconds between pings to HEALTHCHECK_URL
CONFIRM_WAIT = 300  # how long a button that deletes something stays valid
DRIVE_CHECK = 180  # seconds between looks for requested titles on Drive
SERVER_CHECK = 60  # seconds between looks at what the server needs
FETCH_RETRY = 600  # how long to wait after a request could not be given to Radarr or Sonarr

# name: (base URL, health path)
SERVICES = {
    "Jellyfin": ("http://jellyfin:8096", "/health"),
    "Seerr": ("http://seerr:5055", "/api/v1/status"),
    "Radarr": ("http://radarr:7878", "/ping"),
    "Sonarr": ("http://sonarr:8989", "/ping"),
    "Prowlarr": ("http://prowlarr:9696", "/ping"),
    "Bazarr": ("http://bazarr:6767", "/api/system/ping"),
    "qBittorrent": ("http://qbittorrent:5080", "/"),
    "Homepage": ("http://homepage:3000", "/api/healthcheck"),
}
# Published on the home network. docker-compose.yml limits the others to the server PC.
LAN_SERVICES = ("Jellyfin", "Seerr")
if DRIVE_ONLY:
    del SERVICES["Prowlarr"], SERVICES["qBittorrent"]


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


# --- HTTP ---------------------------------------------------------------------


def fetch(url, headers=None, body=None, timeout=15, method=None, form=None):
    headers = dict(headers or {})
    data = None
    if form is not None:
        data = urlencode(form).encode()
    elif body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def api(service, path, body=None, method=None, form=None, **params):
    """GET, or POST when there is a body or form, unless a method is given."""
    key = os.environ.get(service.upper() + "_KEY", "")
    if service == "Jellyfin":
        headers = {"Authorization": f'MediaBrowser Token="{key}"'}
    elif service == "qBittorrent":
        headers = {"Authorization": f"Bearer {key}"}
    else:
        headers = {"X-Api-Key": key}
    # Seerr rejects "+" for spaces, so encode them as %20.
    query = "?" + urlencode(params, quote_via=quote) if params else ""
    try:
        # Deleting a long show takes a while.
        timeout = 60 if method == "DELETE" else 15
        raw = fetch(SERVICES[service][0] + path + query, headers, body, timeout, method, form)
        return json.loads(raw) if raw else None
    except Exception as error:
        raise ServiceError(f"{service}: {error}") from error


class ServiceError(Exception):
    pass


def telegram(method, http_timeout=15, **body):
    raw = fetch(f"https://api.telegram.org/bot{TOKEN}/{method}", body=body, timeout=http_timeout)
    return json.loads(raw)["result"]


def message_body(text, buttons, image=None):
    """buttons: rows of (label, callback data). image: address of a picture to show on top."""
    preview = {"is_disabled": True}
    if image:
        # Shown as a link preview, so the message stays a text message that can be edited.
        preview = {"url": image, "prefer_large_media": True, "show_above_text": True}
    return {
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": preview,
        "reply_markup": {
            "inline_keyboard": [
                [{"text": label, "callback_data": data} for label, data in row] for row in buttons
            ]
        },
    }


def send(chat_id, text, buttons=(), image=None):
    return telegram("sendMessage", chat_id=chat_id, **message_body(text, buttons, image))


# --- Formatting ---------------------------------------------------------------


def size(num):
    for unit in ("B", "KB", "MB"):
        if num < 1024:
            return f"{num:.0f} {unit}"
        num /= 1024
    return f"{num:.1f} GB" if num < 1024 else f"{num / 1024:.2f} TB"


def duration(seconds):
    minutes = int(seconds) // 60
    days, hours, minutes = minutes // 1440, minutes // 60 % 24, minutes % 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else "under 1m"


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def local(moment=None):
    """A timestamp, ISO string or nothing (now) as a datetime in the TZ from .env."""
    if isinstance(moment, str):
        return parse_time(moment).astimezone()
    return datetime.fromtimestamp(time.time() if moment is None else moment).astimezone()


def full_time(moment=None):
    moment = local(moment)
    offset = moment.utcoffset().total_seconds() / 3600
    return f"{moment:%d %b %Y, %H:%M:%S} (GMT{offset:+g})"


def short_time(moment):
    return f"{local(moment):%d %b %Y, %H:%M}"


def notice(header, title, user, moment, details=()):
    """The layout shared by every notification: action, title, who, when, details.

    details: (label, value) pairs. Pairs without a value are left out.
    """
    lines = [bold(header), bold(title), ""]
    for label, value in [("👤 User", user), ("🕒 Time", full_time(moment)), *details]:
        if value:
            lines.append(f"{label}: {escape(str(value))}")
    return "\n".join(lines)


def bold(text):
    return f"<b>{escape(str(text))}</b>"


def rows(items):
    """Join list entries, keeping the message well under Telegram's size limit."""
    text = "\n".join(items[:MAX_ROWS])
    if len(items) > MAX_ROWS:
        text += f"\n… and {len(items) - MAX_ROWS} more"
    return text


def titled(name, year):
    return f"{name} ({year})" if year else name


def season_label(seasons):
    return ("season " if len(seasons) == 1 else "seasons ") + ", ".join(map(str, seasons))


def media_name(records):
    first = records[0]
    if first.get("movie"):
        return titled(first["movie"]["title"], first["movie"].get("year"))
    if first.get("series"):
        return titled(first["series"]["title"], first["series"].get("year"))
    return first.get("sourceTitle") or first.get("title") or "?"


def episode_label(records):
    """The episodes covered by Sonarr records, or an empty string for movies."""
    if not records[0].get("series"):
        return ""
    seasons = {}
    for record in records:
        episode = record.get("episode") or {}
        seasons.setdefault(episode.get("seasonNumber", 0), set()).add(episode.get("episodeNumber", 0))
    parts = []
    for season, episodes in sorted(seasons.items()):
        if len(episodes) <= 3:
            parts.append(f"S{season:02} " + ", ".join(f"E{e:02}" for e in sorted(episodes)))
        else:
            parts.append(f"S{season:02} ({len(episodes)} episodes)")
    return "; ".join(parts)


def describe(records):
    """What the messages need to know about Radarr/Sonarr records of one download."""
    first = records[0]
    media = first.get("movie") or first.get("series") or {}
    return {
        "icon": "📺" if first.get("series") else "🎬",
        "name": media_name(records),
        "episodes": episode_label(records),
        "quality": ((first.get("quality") or {}).get("quality") or {}).get("name"),
        "source": first.get("indexer"),
        "type": "tv" if first.get("series") else "movie",
        "tmdb": media.get("tmdbId"),
        "seasons": sorted({(r.get("episode") or {}).get("seasonNumber", 0) for r in records}),
    }


def full_title(info):
    return f"{info['icon']} {info['name']}" + (f" – {info['episodes']}" if info["episodes"] else "")


# --- Reading the services -----------------------------------------------------


def check_services():
    def check(name):
        base, path = SERVICES[name]
        try:
            fetch(base + path, timeout=10)
            up[name] = True
        except urllib.error.HTTPError as error:
            # A refusal still proves it is running. Homepage rejects requests that do
            # not use one of its allowed host names.
            up[name] = error.code < 500
        except Exception:
            up[name] = False

    up = {}
    threads = [threading.Thread(target=check, args=(name,), daemon=True) for name in SERVICES]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(15)
    return {name: up.get(name, False) for name in SERVICES}


INCLUDES = {
    "Radarr": {"includeMovie": "true"},
    "Sonarr": {"includeSeries": "true", "includeEpisode": "true"},
}


def arr_queue(app):
    """Queue records grouped by torrent hash."""
    groups = {}
    for record in api(app, "/api/v3/queue", pageSize=500, **INCLUDES[app])["records"]:
        if record.get("downloadId"):
            groups.setdefault(record["downloadId"].lower(), []).append(record)
    return groups


def arr_history(app):
    """Latest history records, newest first."""
    return api(
        app,
        "/api/v3/history",
        page=1,
        pageSize=250,
        sortKey="date",
        sortDirection="descending",
        **INCLUDES[app],
    )["records"]


def downloads_info():
    """describe() by torrent hash. Best effort: callers fall back to the torrent name."""
    found = {}
    for app in INCLUDES:
        try:
            found.update({key: describe(group) for key, group in arr_queue(app).items()})
        except ServiceError as error:
            log(error)
    return found


def torrent_info(torrent):
    """Stand-in for describe() when Radarr and Sonarr do not know the torrent."""
    return {"icon": "📦", "name": torrent["name"], "episodes": "", "tmdb": None}


NO_REQUEST = "Not from a request"


def requested_by(info):
    """Who asked for a download, by matching its title and seasons with Seerr's requests."""
    if not info.get("tmdb"):
        return NO_REQUEST
    try:
        matches = [
            request
            for request in requests(100)
            if request["type"] == info["type"]
            and request["media"]["tmdbId"] == info["tmdb"]
            and request["status"] != 3
        ]
    except ServiceError as error:
        log(error)
        return "Unknown"
    matches += [as_request(w) for w in WANTED if (w["kind"], w["tmdb"]) == (info["type"], info["tmdb"])]
    if info["type"] == "tv":
        wanted = set(info["seasons"])
        matches = [m for m in matches if wanted & {s["seasonNumber"] for s in m["seasons"]}]
    return ", ".join(sorted({requester(m) for m in matches})) or NO_REQUEST


def torrents():
    if DRIVE_ONLY:
        return []
    return api("qBittorrent", "/api/v2/torrents/info")


def delete_torrents(hashes):
    form = {"hashes": "|".join(hashes), "deleteFiles": "true"}
    api("qBittorrent", "/api/v2/torrents/delete", form=form)


def managed(kind, tmdb_id):
    """The Radarr movie or Sonarr series with this TMDB ID, or None."""
    if kind == "movie":
        return next(iter(api("Radarr", "/api/v3/movie", tmdbId=tmdb_id)), None)
    return next((s for s in api("Sonarr", "/api/v3/series") if s.get("tmdbId") == int(tmdb_id)), None)


def disk_size(title):
    """Bytes used by a Radarr movie or Sonarr series."""
    return title.get("sizeOnDisk") or (title.get("statistics") or {}).get("sizeOnDisk") or 0


def title_torrents(kind, title):
    """Hashes in qBittorrent of everything ever downloaded for a Radarr or Sonarr title."""
    if kind == "movie":
        app, field, history = "Radarr", "movieId", "/api/v3/history/movie"
    else:
        app, field, history = "Sonarr", "seriesId", "/api/v3/history/series"
    used = {(r.get("downloadId") or "").lower() for r in api(app, history, **{field: title["id"]})}
    used |= {key for key, group in arr_queue(app).items() if group[0].get(field) == title["id"]}
    return [t["hash"] for t in torrents() if t["hash"].lower() in used]


def is_ready(torrent):
    """False while a magnet link has no metadata yet or files are being checked."""
    state = torrent["state"].lower()
    return "meta" not in state and "checking" not in state


def requests(count=20, status="all"):
    return api("Seerr", "/api/v1/request", take=count, sort="added", filter=status)["results"]


def request_line(request):
    media, kind = request["media"], request["type"]
    info = api("Seerr", f"/api/v1/{kind}/{media['tmdbId']}")
    name = info.get("title") or info.get("name") or "?"
    year = (info.get("releaseDate") or info.get("firstAirDate") or "")[:4]
    seasons = sorted(s["seasonNumber"] for s in request.get("seasons") or [])
    line = ("🎬 " if kind == "movie" else "📺 ") + bold(titled(name, year))
    if seasons:
        line += " – " + season_label(seasons)
    return line


def requester(request):
    return (request.get("requestedBy") or {}).get("displayName") or "Someone"


def poster(info):
    path = info.get("posterPath")
    return f"https://image.tmdb.org/t/p/w500{path}" if path else None


def facts(info):
    """Genres, rating and runtime from Seerr, as details for notice()."""
    return [
        ("🎭 Genres", ", ".join(g["name"] for g in info.get("genres") or [])),
        ("⭐ Rating", f"{info['voteAverage']:.1f}/10" if info.get("voteAverage") else None),
        ("🎞 Runtime", duration(info["runtime"] * 60) if info.get("runtime") else None),
    ]


def watch_link(jellyfin_id):
    return f"http://{LAN_IP}:8096/web/#/details?id={jellyfin_id}"


def jellyfin_titles():
    return api(
        "Jellyfin", "/Items", Recursive="true", IncludeItemTypes="Movie,Series", Fields="ProviderIds"
    )["Items"]


def find_in_jellyfin(kind, tmdb_id, name):
    """The Jellyfin ID of a title, or None. name is "Title (year)"."""
    for item in jellyfin_titles():
        if item["Type"] != ("Movie" if kind == "movie" else "Series"):
            continue
        if provider_ids(item).get("tmdb") == str(tmdb_id) or titled(item["Name"], item.get("ProductionYear")) == name:
            return item["Id"]
    return None


def forget_in_jellyfin(kind, tmdb_id, name):
    """Remove a title whose files are gone.

    A scan skips library folders that are empty, so the last title would stay listed.
    Jellyfin also deletes the files of what it removes, so anything still on disk, such as
    another copy of the title, is left to the scan.
    """
    jellyfin_id = find_in_jellyfin(kind, tmdb_id, name)
    if jellyfin_id:
        item = api("Jellyfin", "/Items", Ids=jellyfin_id, Fields="Path")["Items"][0]
        path = item.get("Path") or ""
        if path.startswith("/data/") and not os.path.exists(MEDIA_DIR + path.removeprefix("/data")):
            api("Jellyfin", f"/Items/{jellyfin_id}", method="DELETE")
    api("Jellyfin", "/Library/Refresh", body={})


def jellyfin_episodes(series_id):
    """{(season, episode): Jellyfin ID} for the episodes that have a file."""
    found = api(
        "Jellyfin", "/Items", ParentId=series_id, Recursive="true", IncludeItemTypes="Episode", IsMissing="false"
    )["Items"]
    return {(e.get("ParentIndexNumber"), e.get("IndexNumber")): e["Id"] for e in found}


def title_links(kind, tmdb_id, info, jellyfin_id=None):
    links = [("Seerr", f"http://{LAN_IP}:5055/{kind}/{tmdb_id}")]
    if not jellyfin_id and info.get("mediaInfo"):
        name = info.get("title") or info.get("name") or "?"
        year = (info.get("releaseDate") or info.get("firstAirDate") or "")[:4]
        try:
            jellyfin_id = find_in_jellyfin(kind, tmdb_id, titled(name, year))
        except ServiceError as error:
            log(error)
    if jellyfin_id:
        links.insert(0, ("▶️ Watch", watch_link(jellyfin_id)))
    links.append(("TMDB", f"https://www.themoviedb.org/{kind}/{tmdb_id}"))
    trailer = next((v for v in info.get("relatedVideos") or [] if v.get("type") == "Trailer" and v.get("url")), None)
    if trailer:
        links.append(("Trailer", trailer["url"]))
    return "🔗 " + " · ".join(f'<a href="{escape(url)}">{label}</a>' for label, url in links)


def request_notice(request, handled_by=None):
    """Message, buttons and poster for one request, matching its current status.

    handled_by: who just approved or declined it from Telegram.
    """
    status = request["status"]
    info = api("Seerr", f"/api/v1/{request['type']}/{request['media']['tmdbId']}")
    is_movie = request["type"] == "movie"
    name = info.get("title") or info.get("name") or "?"
    year = (info.get("releaseDate") or info.get("firstAirDate") or "")[:4]
    seasons = sorted(s["seasonNumber"] for s in request.get("seasons") or [])
    episodes = sum(s["episodeCount"] for s in info.get("seasons") or [] if s["seasonNumber"] in seasons)
    header = "🔔 NEW REQUEST"
    if handled_by:
        header = "❌ REQUEST DECLINED" if status == 3 else "✅ REQUEST APPROVED"
    text = notice(
        header,
        f"{'🎬' if is_movie else '📺'} {titled(name, year)}",
        requester(request),
        request["createdAt"],
        [
            ("📌 Seasons", f"{', '.join(map(str, seasons))} ({episodes} episodes)" if seasons else None),
            *facts(info),
            ("📊 Status", "Waiting for approval" if status == 1 else REQUEST_STATUS.get(status, "?").capitalize()),
            ("🛡 Handled by", f"{handled_by}, {full_time()}" if handled_by else None),
        ],
    )
    text += "\n" + title_links(request["type"], request["media"]["tmdbId"], info)
    return text, [decision_buttons(request["id"])] if status == 1 else [], poster(info)


def decision_buttons(request_id, suffix=""):
    return [
        (f"✅ Approve{suffix}", f"approve:{request_id}"),
        (f"❌ Decline{suffix}", f"decline:{request_id}"),
    ]


def chunks(items, count):
    return [items[i : i + count] for i in range(0, len(items), count)]


def open_seasons(info):
    """Seasons that can still be requested, by the same rules Seerr applies."""
    media = info.get("mediaInfo") or {}
    taken = {s["seasonNumber"] for s in media.get("seasons") or [] if s["status"] not in (1, 7)}
    for request in media.get("requests") or []:
        if not request["is4k"] and request["status"] not in (3, 5):
            taken |= {s["seasonNumber"] for s in request["seasons"]}
    return [
        s["seasonNumber"]
        for s in info["seasons"]
        if s["seasonNumber"] > 0 and s["episodeCount"] and s["seasonNumber"] not in taken
    ]


def title_card(kind, tmdb_id):
    """Message, buttons and poster for one title."""
    info = api("Seerr", f"/api/v1/{kind}/{tmdb_id}")
    name = info.get("title") or info.get("name") or "?"
    year = (info.get("releaseDate") or info.get("firstAirDate") or "")[:4]
    status = (info.get("mediaInfo") or {}).get("status")
    overview = info.get("overview") or ""
    if len(overview) > 300:
        overview = overview[:300] + "…"
    icon = "🎬" if kind == "movie" else "📺"
    text = f"{icon} {bold(titled(name, year))}\n{MEDIA_STATUS.get(status, '➕ not in library')}"
    details = [f"{label}: {escape(value)}" for label, value in facts(info) if value]
    delete = []
    if info.get("mediaInfo"):
        try:
            title = managed(kind, tmdb_id)
            if title:
                details.append(f"💾 On disk: {size(disk_size(title))}")
                delete = [[("🗑 Delete", f"delete:{kind}:{tmdb_id}")]]
        except ServiceError as error:
            log(error)
    if details:
        text += "\n\n" + "\n".join(details)
    if overview:
        text += f"\n\n{escape(overview)}"
    text += "\n\n" + title_links(kind, tmdb_id, info)
    image = poster(info)
    if status == 6:
        return text, delete, image
    if kind == "movie":
        can_request = status in (None, 1, 7)
        request = [[("➕ Request this movie", f"request:movie:{tmdb_id}")]] if can_request else []
        return text, request + delete, image
    seasons = open_seasons(info)
    if not seasons:
        return text, delete, image
    # Telegram allows 100 buttons per message, so very long shows list the latest seasons.
    buttons = chunks([(f"Season {n}", f"request:tv:{tmdb_id}:{n}") for n in seasons[-90:]], 3)
    if len(seasons) > 1:
        buttons.append([(f"➕ All {len(seasons)} seasons", f"request:tv:{tmdb_id}:all")])
    return text + "\n\nChoose a season to request:", buttons + delete, image


def service_links(up):
    """Every service with its state and address, grouped by where the address works."""

    def lines(names, host):
        return [
            f"{'🟢' if up[name] else '🔴'} {name}: http://{host}:{SERVICES[name][0].rsplit(':', 1)[1]}"
            for name in names
        ]

    local_only = [name for name in SERVICES if name not in LAN_SERVICES]
    return "\n".join(
        ["🔗 " + bold("Links – home network"), *lines(LAN_SERVICES, LAN_IP), ""]
        # Telegram does not turn "localhost" into a link, but it does for an IP address.
        + ["🔒 " + bold("Links – server PC only"), *lines(local_only, "127.0.0.1")]
    )


def uptime():
    with open("/proc/uptime") as file:
        return float(file.read().split()[0])


def boot_id():
    """Changes every time the server starts."""
    with open("/proc/sys/kernel/random/boot_id") as file:
        return file.read().strip()


def disk_line():
    disk = shutil.disk_usage(MEDIA_DIR)
    return f"{size(disk.free)} free of {size(disk.total)} ({disk.used / disk.total:.0%} used)"


# --- Commands -----------------------------------------------------------------


def cmd_status(_):
    up = check_services()
    down = [name for name, ok in up.items() if not ok]
    lines = ["🖥 " + bold("Server status")]
    if down:
        lines.append(f"🔴 Not responding: {', '.join(down)}")
    else:
        lines.append(f"🟢 {len(up)}/{len(up)} services running")
    lines.append(f"⏱ Uptime: {duration(uptime())}")
    lines.append(f"💾 Disk: {disk_line()}")

    def downloads():
        active = [t for t in torrents() if t["progress"] < 1]
        return f"⬇️ Downloading: {len(active)} ({size(sum(t['dlspeed'] for t in active))}/s)"

    def pending():
        return f"📝 Pending requests: {api('Seerr', '/api/v1/request/count')['pending']}"

    def watching():
        return f"▶️ Watching now: {len(now_playing())}"

    for part in (pending, watching) if DRIVE_ONLY else (downloads, pending, watching):
        try:
            lines.append(part())
        except ServiceError as error:
            log(error)
    return "\n".join(lines) + "\n\n" + service_links(up) + checked()


def checked():
    return f"\n\n🕒 {full_time()}"


SPEED_LIMITS = (2, 5, 10, 0)  # MB/s, 0 for none


def cmd_downloading(_):
    active = sorted((t for t in torrents() if t["progress"] < 1), key=lambda t: -t["progress"])
    if not active:
        return "Nothing is downloading."
    known = downloads_info()
    items, buttons = [], []
    for number, torrent in enumerate(active, 1):
        paused = False
        filled = int(torrent["progress"] * 10)
        state = torrent["state"].lower()
        if "meta" in state:
            detail = "fetching torrent info"
        elif "stopped" in state or "paused" in state:
            detail, paused = "paused", True
        elif "queued" in state:
            detail = "queued"
        elif "stalled" in state:
            detail = "stalled (no sources)"
        else:
            detail = f"{size(torrent['dlspeed'])}/s"
            if 0 < torrent["eta"] < 8640000:  # qBittorrent uses 8640000 for "unknown"
                detail += f" · {duration(torrent['eta'])} left"
        info = known.get(torrent["hash"].lower()) or torrent_info(torrent)
        quality = f" · {escape(info['quality'])}" if info.get("quality") else ""
        items.append(
            f"{number}. {bold(full_title(info))}\n"
            f"{'▓' * filled}{'░' * (10 - filled)} {torrent['progress']:.0%} "
            f"of {size(torrent['size'])}{quality}\n🚀 {detail}\n"
            f"👤 {escape(requested_by(info))} · 🕒 {short_time(torrent['added_on'])}\n"
        )
        if number <= MAX_ROWS:
            toggle = ("▶️ Resume", "start") if paused else ("⏸ Pause", "stop")
            buttons.append(
                [
                    (f"{toggle[0]} {number}", f"{toggle[1]}:{torrent['hash']}"),
                    (f"❌ Cancel {number}", f"cancel:{torrent['hash']}"),
                ]
            )
    limit = api("qBittorrent", "/api/v2/transfer/info")["dl_rate_limit"]
    text = f"⬇️ {bold(f'Downloading ({len(active)})')}\n\n" + rows(items)
    text += f"\n🚦 Speed limit: {size(limit) + '/s' if limit else 'none'}" + checked()
    speeds = [
        (("✓ " if limit == speed * 1024**2 else "") + (f"{speed} MB/s" if speed else "No limit"), f"limit:{speed}")
        for speed in SPEED_LIMITS
    ]
    return text, [*buttons, speeds, [("🔄 Refresh", "refresh")]]


def cancel_card(torrent):
    """Ask what to do with an unfinished download."""
    known = None
    for app in INCLUDES:
        known = known or arr_queue(app).get(torrent["hash"].lower())
    info = describe(known) if known else torrent_info(torrent)
    stamp = f"{torrent['hash']}:{int(time.time())}"
    text = (
        f"❌ {bold('Cancel this download?')}\n\n{bold(full_title(info))}\n"
        f"📈 {torrent['progress']:.0%} of {size(torrent['size'])}\n👤 {escape(requested_by(info))}\n\n"
        "What has been downloaded so far is deleted."
    )
    buttons = [[("❌ Cancel the download", f"drop:{stamp}")]]
    if known:
        text += (
            "\n\n• <b>Cancel the download</b>: stop looking for it.\n"
            "• <b>Try another release</b>: never use this one again and search for a different one."
        )
        buttons.append([("🔄 Try another release", f"swap:{stamp}")])
    return text, [*buttons, [("‹ Back", "refresh")]]


def cancel_download(torrent, search_again):
    """Delete an unfinished download. Returns describe() of it."""
    key = torrent["hash"].lower()
    for app in INCLUDES:
        records = arr_queue(app).get(key)
        if not records:
            continue
        if not search_again:
            # Otherwise the next release that appears would be downloaded again.
            if app == "Radarr":
                set_monitored("movie", [records[0]["movieId"]], False)
            else:
                set_monitored("tv", sorted({r["episodeId"] for r in records if r.get("episodeId")}), False)
        api(
            app,
            "/api/v3/queue/bulk",
            method="DELETE",
            body={"ids": [r["id"] for r in records]},
            removeFromClient="true",
            blocklist="true" if search_again else "false",
            skipRedownload="false" if search_again else "true",
        )
        return describe(records)
    delete_torrents([torrent["hash"]])
    return torrent_info(torrent)


def set_monitored(kind, ids, monitored):
    """ids: Radarr movies or Sonarr episodes."""
    if kind == "movie":
        api("Radarr", "/api/v3/movie/editor", method="PUT", body={"movieIds": ids, "monitored": monitored})
    else:
        api("Sonarr", "/api/v3/episode/monitor", method="PUT", body={"episodeIds": ids, "monitored": monitored})


MEDIA_STATUS = {
    2: "📝 waiting for approval",
    3: "⏳ requested, not available yet",
    4: "🟡 partly available",
    5: "✅ available",
    6: "🚫 blocked",
}


GENRES = {}


def genre_names(kind, ids):
    """Search results only carry genre IDs. The names never change, so load them once."""
    if kind not in GENRES:
        try:
            GENRES[kind] = {g["id"]: g["name"] for g in api("Seerr", f"/api/v1/genres/{kind}")}
        except ServiceError as error:
            log(error)
            return []
    return [GENRES[kind][i] for i in ids if i in GENRES[kind]]


def cmd_search(query):
    if not query:
        return "Add a title, for example: <code>/search dune</code>"
    found = api("Seerr", "/api/v1/search", query=query)["results"]
    found = [item for item in found if item["mediaType"] in ("movie", "tv")]
    if not found:
        return f"No results for “{escape(query[:100])}”."
    items, buttons = [], []
    for number, item in enumerate(found[:8], 1):
        name = item.get("title") or item.get("name") or "?"
        year = (item.get("releaseDate") or item.get("firstAirDate") or "")[:4]
        status = MEDIA_STATUS.get((item.get("mediaInfo") or {}).get("status"), "➕ not in library")
        icon = "🎬" if item["mediaType"] == "movie" else "📺"
        link = f"http://{LAN_IP}:5055/{item['mediaType']}/{item['id']}"
        buttons.append((str(number), f"pick:{item['mediaType']}:{item['id']}"))
        facts_line = " · ".join(
            ([f"⭐ {item['voteAverage']:.1f}"] if item.get("voteAverage") else [])
            + genre_names(item["mediaType"], item.get("genreIds") or [])[:3]
        )
        lines = [f'{number}. {icon} <a href="{escape(link)}">{escape(titled(name, year))}</a>']
        if facts_line:
            lines.append(escape(facts_line))
        overview = item.get("overview") or ""
        if overview:
            lines.append(f"<i>{escape(overview[:100].rstrip() + '…' if len(overview) > 100 else overview)}</i>")
        items.append("\n".join([*lines, status]))
    text = "\n\n".join(items) + "\n\nTap a number for details and to request."
    return text, chunks(buttons, 4), poster(found[0])


REQUEST_STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}


CANCELLED = "Cancelled, not searching"
RETRIED = set()  # IDs of requests searched again from Telegram, for the monitor to re-arm


def is_open(request):
    """Whether a request is approved and its title is not here yet."""
    # 4: Seerr could not pass it on. That does not matter when another PC downloads it.
    return request["status"] in ((2, 4) if DRIVE_ONLY else (2,)) and request["media"]["status"] != 5


def search_problem(request, queued):
    """Why an approved request is not downloading, or None if nothing is wrong.

    queued: describe() results for everything in the Radarr and Sonarr queues.
    Returns kind ("unsent", "unreleased", "missing" or "cancelled"), text, and for the last
    two the Radarr or Sonarr commands that search again. "cancelled" also has monitor: the
    set_monitored() arguments needed first.
    """
    if not is_open(request):
        return None
    tmdb_id = request["media"]["tmdbId"]
    if DRIVE_ONLY:
        if request["type"] == "movie" and (managed("movie", tmdb_id) or {}).get("hasFile"):
            return None
        return {"kind": "waiting", "text": "Waiting to be copied from Google Drive", "commands": []}
    mine = [i for i in queued if i["type"] == request["type"] and i["tmdb"] == tmdb_id]
    if request["type"] == "movie":
        if mine:
            return None
        movie = managed("movie", tmdb_id)
        if not movie:
            return {"kind": "unsent", "text": "Not in Radarr. Check Default Server in Seerr", "commands": []}
        if movie.get("hasFile"):
            return None
        command = {"name": "MoviesSearch", "movieIds": [movie["id"]]}
        if not movie.get("monitored"):
            monitor = ("movie", [movie["id"]])
            return {"kind": "cancelled", "text": CANCELLED, "commands": [("Radarr", command)], "monitor": monitor}
        if not movie.get("isAvailable"):
            now = datetime.now(timezone.utc)
            dates = [parse_time(movie[f]) for f in ("digitalRelease", "physicalRelease") if movie.get(f)]
            soon = min((d for d in dates if d > now), default=None)
            text = "Not released yet" + (f", expected {soon:%d %b %Y}" if soon else "")
            return {"kind": "unreleased", "text": text, "commands": []}
        return {"kind": "missing", "text": "No download found", "commands": [("Radarr", command)]}

    series = managed("tv", tmdb_id)
    if not series:
        return {"kind": "unsent", "text": "Not in Sonarr. Check Default Server in Seerr", "commands": []}
    wanted = {s["seasonNumber"] for s in request.get("seasons") or []}
    wanted -= {number for info in mine for number in info["seasons"]}
    missing, unaired = [], []
    for season in series["seasons"]:
        # episodeCount only counts monitored episodes that have aired.
        stats = season.get("statistics") or {}
        if season["seasonNumber"] in wanted and not stats.get("episodeFileCount"):
            (missing if stats.get("episodeCount") else unaired).append(season["seasonNumber"])

    def searches(numbers):
        return [("Sonarr", {"name": "SeasonSearch", "seriesId": series["id"], "seasonNumber": n}) for n in numbers]

    if missing:
        text = f"No download found for {season_label(missing)}"
        return {"kind": "missing", "text": text, "commands": searches(missing)}
    if unaired:
        now = datetime.now(timezone.utc)
        stopped = [
            e
            for e in api("Sonarr", "/api/v3/episode", seriesId=series["id"])
            if e["seasonNumber"] in unaired
            and not e["monitored"]
            and e.get("airDateUtc")
            and parse_time(e["airDateUtc"]) <= now
        ]
        if stopped:
            seasons = sorted({e["seasonNumber"] for e in stopped})
            return {
                "kind": "cancelled",
                "text": f"{CANCELLED}: {season_label(seasons)}",
                "commands": searches(seasons),
                "monitor": ("tv", [e["id"] for e in stopped]),
            }
    if unaired:
        return {"kind": "unreleased", "text": f"Not aired yet: {season_label(unaired)}", "commands": []}
    return None


def request_progress(request, active, problem):
    """Where a request stands. active: (describe() result, torrent) for unfinished downloads."""
    if request["status"] != 2 and not is_open(request):
        return REQUEST_STATUS.get(request["status"], "?").capitalize()
    seasons = {s["seasonNumber"] for s in request.get("seasons") or []}
    parts = []
    for info, torrent in active:
        if info["type"] != request["type"] or info["tmdb"] != request["media"]["tmdbId"]:
            continue
        if request["type"] == "movie":
            parts.append(f"{torrent['progress']:.0%}")
        elif seasons & set(info["seasons"]):
            label = ", ".join(f"S{n:02}" for n in info["seasons"])
            parts.append(f"{label} {torrent['progress']:.0%}")
    parts = ["Downloading: " + ", ".join(sorted(parts))] if parts else []
    if problem:
        parts.append({"missing": "🔍 ", "cancelled": "❌ "}.get(problem["kind"], "⏳ ") + problem["text"])
    if parts:
        return "\n".join(parts)
    return {4: "Partly available", 5: "Available"}.get(request["media"]["status"], "Approved")


def cmd_requests(_):
    latest = requests(8)
    if not latest:
        return "No requests yet."
    items, buttons = [], []
    known, active = downloads_info(), []
    try:
        active = [
            (known[t["hash"].lower()], t)
            for t in torrents()
            if t["progress"] < 1 and t["hash"].lower() in known
        ]
    except ServiceError as error:
        log(error)
    for number, request in enumerate(latest, 1):
        if request["status"] == 1:
            buttons.append(decision_buttons(request["id"], f" {number}"))
        problem = None
        try:
            problem = search_problem(request, known.values())
        except ServiceError as error:
            log(error)
        # The first search takes a moment, so a fresh request is not a failure yet.
        asked = parse_time(request.get("updatedAt") or request["createdAt"]).timestamp()
        if problem and problem["kind"] in ("missing", "unsent") and time.time() - asked < RETRY_WAIT:
            problem = {"kind": "searching", "text": "Searching for a download", "commands": []}
        if problem and problem["commands"]:
            buttons.append([(f"🔄 Search again {number}", f"retry:{request['id']}")])
        items.append(
            f"{number}. {request_line(request)}\n👤 {escape(requester(request))} · "
            f"🕒 {short_time(request['createdAt'])}\n📊 {escape(request_progress(request, active, problem))}"
        )
    details = [(str(n), f"pick:{r['type']}:{r['media']['tmdbId']}") for n, r in enumerate(latest, 1)]
    text = "📝 " + bold("Recent requests") + "\n\n" + "\n\n".join(items) + "\n\nTap a number for details."
    return text, chunks(details, 4) + buttons


def cmd_recent(_):
    groups = {}
    for app in INCLUDES:
        for record in arr_history(app):
            if record["eventType"] == "downloadFolderImported":
                key = record.get("downloadId") or f"{app}{record['id']}"
                groups.setdefault(key, []).append(record)
    latest = sorted(groups.values(), key=lambda g: g[0]["date"], reverse=True)
    if not latest:
        return "Nothing has been added yet."
    items, buttons = [], []
    for number, group in enumerate(latest[:MAX_ROWS], 1):
        info = describe(group)
        if info["tmdb"]:
            buttons.append((str(number), f"pick:{info['type']}:{info['tmdb']}"))
        items.append(
            f"{number}. {bold(full_title(info))}\n👤 {escape(requested_by(info))} · "
            f"🕒 {short_time(group[0]['date'])} · {escape(info['quality'] or '?')}"
        )
    text = "🍿 " + bold("Recently added") + "\n\n" + "\n\n".join(items)
    return text + "\n\nTap a number for details and the link to watch.", chunks(buttons, 5)


LIBRARY_PAGE = 10
LANGUAGES = {"vie": "Vietnamese", "eng": "English"}


def library_history():
    """Who requested each title and when its newest file was imported, by (type, TMDB ID).

    The first is None when Seerr cannot be read.
    """
    people, added = {}, {}
    try:
        for request in requests(500):
            if request["status"] != 3:
                key = (request["type"], str(request["media"]["tmdbId"]))
                people.setdefault(key, set()).add(requester(request))
    except ServiceError as error:
        log(error)
        people = None
    for app, kind, field in (("Radarr", "movie", "movie"), ("Sonarr", "tv", "series")):
        try:
            for record in arr_history(app):  # newest first
                if record["eventType"] == "downloadFolderImported" and record.get(field):
                    added.setdefault((kind, str(record[field].get("tmdbId"))), record["date"])
        except ServiceError as error:
            log(error)
    return people, added


def subtitle_summary(files):
    """Languages Jellyfin offers: "Vietnamese 9/9, English 8/9", or just names for one file."""
    counts = {}
    for file in files:
        streams = file.get("MediaStreams") or []
        for code in {s.get("Language") or "unknown" for s in streams if s["Type"] == "Subtitle"}:
            counts[code] = counts.get(code, 0) + 1
    if not counts:
        return "No subtitles"
    order = sorted(counts, key=lambda code: (code != "vie", code != "eng", code))
    names = {code: LANGUAGES.get(code, code.capitalize()) for code in order}
    if len(files) == 1:
        return ", ".join(names.values())
    return ", ".join(f"{names[code]} {counts[code]}/{len(files)}" for code in order)


def provider_ids(item):
    """A Jellyfin item's IDs on other sites, by lowercase site name."""
    return {key.lower(): str(value) for key, value in (item.get("ProviderIds") or {}).items()}


def library_entry(item, people, added):
    title = escape(titled(item["Name"], item.get("ProductionYear")))
    lines = [f'<a href="{escape(watch_link(item["Id"]))}">{title}</a>']
    files, kind = [item], "movie"
    if item["Type"] == "Series":
        kind = "tv"
        files = api(
            "Jellyfin",
            "/Items",
            ParentId=item["Id"],
            Recursive="true",
            IncludeItemTypes="Episode",
            IsMissing="false",
            Fields="MediaStreams,DateCreated",
        )["Items"]
        seasons = {}
        for file in files:
            number = file.get("ParentIndexNumber")
            seasons[number] = seasons.get(number, 0) + 1
        known = sorted(n for n in seasons if n is not None)
        lines.append("🎞 " + (", ".join(f"S{n:02} ({seasons[n]} episode{'' if seasons[n] == 1 else 's'})" for n in known) or "No episodes"))
    key = (kind, provider_ids(item).get("tmdb"))
    # Files copied in by hand have no import, so use the date Jellyfin has for them.
    when = added.get(key) or max((f["DateCreated"] for f in files if f.get("DateCreated")), default=None)
    who = "Unknown"
    if people is not None:
        who = ", ".join(sorted(people.get(key, []))) or NO_REQUEST
    lines.append(f"👤 {escape(who)}" + (f" · 🕒 {short_time(when)}" if when else ""))
    if files:
        lines.append(f"💬 {escape(subtitle_summary(files))}")
    return ("🎬 " if kind == "movie" else "📺 ") + "\n".join(lines)


def cmd_library(query, page=0):
    # The query travels in the page buttons, which Telegram limits to 64 bytes.
    query = query.encode()[:40].decode(errors="ignore")
    params = {"Recursive": "true", "IncludeItemTypes": "Movie,Series", "SortBy": "SortName"}
    params["Fields"] = "ProviderIds,DateCreated,MediaStreams"
    if query:
        params["SearchTerm"] = query
    found = api("Jellyfin", "/Items", StartIndex=page * LIBRARY_PAGE, Limit=LIBRARY_PAGE, **params)
    total = found["TotalRecordCount"]
    people, added = library_history()
    items, numbers = [], []
    for number, item in enumerate(found["Items"], page * LIBRARY_PAGE + 1):
        items.append(f"{number}. {library_entry(item, people, added)}")
        tmdb_id = provider_ids(item).get("tmdb")
        if tmdb_id:
            numbers.append((str(number), f"pick:{'movie' if item['Type'] == 'Movie' else 'tv'}:{tmdb_id}"))
    parts = [f"📚 {bold(f'Library ({total})')}"]
    if items:
        parts.append("\n\n".join(items))
    elif query:
        parts.append(f"Nothing in Jellyfin matches “{escape(query)}”.")
    else:
        parts.append("Jellyfin has no movies or shows yet.")
    waiting = not_in_jellyfin(query) if page == 0 else []
    if waiting:
        parts.append(
            f"⏳ {bold('Downloaded, but not in Jellyfin yet')}\n{rows(waiting)}"
        )
    buttons = []
    if page:
        buttons.append(("‹ Previous", f"library:{page - 1}:{query}"))
    if (page + 1) * LIBRARY_PAGE < total:
        buttons.append(("Next ›", f"library:{page + 1}:{query}"))
    if numbers:
        parts.append("Tap a number for details or to delete.")
    keyboard = chunks(numbers, 5) + ([buttons] if buttons else [])
    if items:
        keyboard.append([LARGEST_BUTTON])
    if waiting:
        keyboard.append([("🔄 Scan Jellyfin now", "scan")])
    return "\n\n".join(parts), keyboard


LARGEST_BUTTON = ("💾 Largest titles", "largest")


def largest():
    """The titles that use the most space, to choose what to delete."""
    found = []
    for app, path, kind in (("Radarr", "movie", "movie"), ("Sonarr", "series", "tv")):
        found += [(disk_size(title), kind, title) for title in api(app, f"/api/v3/{path}")]
    found = sorted((f for f in found if f[0]), key=lambda f: -f[0])
    if not found:
        return "Radarr and Sonarr have no files yet.", []
    items, buttons = [], []
    for number, (used, kind, title) in enumerate(found[:MAX_ROWS], 1):
        icon = "🎬" if kind == "movie" else "📺"
        items.append(f"{number}. {icon} {bold(titled(title['title'], title.get('year')))} – {size(used)}")
        if title.get("tmdbId"):
            buttons.append((str(number), f"pick:{kind}:{title['tmdbId']}"))
    text = f"💾 {bold('Largest titles')}\n{disk_line()}\n\n" + "\n".join(items)
    return text + "\n\nTap a number for details or to delete.", chunks(buttons, 5)


def media_files(title):
    """{path below the media folder: size} of everything in the folder of a Radarr or Sonarr title."""
    folder = "/".join(title.get("path", "").rstrip("/").split("/")[-2:])
    found = {}
    if folder.count("/") == 1:
        for place, _, names in os.walk(os.path.join(MEDIA_DIR, folder)):
            for name in names:
                path = os.path.join(place, name)
                try:
                    found[os.path.relpath(path, MEDIA_DIR).replace(os.sep, "/")] = os.path.getsize(path)
                except OSError:
                    pass  # it was just moved or deleted
    return found


def other_files(title):
    """Names of files that do not belong to a movie or show, such as someone's own notes."""
    usual = VIDEOS + SUBTITLES + (".nfo", ".jpg", ".jpeg", ".png", ".webp", ".ini", ".db")
    return sorted(path.split("/")[-1] for path in media_files(title) if not path.lower().endswith(usual))


def on_server(title, files):
    """Whether every video of a title here is on the server too. files: from server_state()."""
    videos = {path: num for path, num in media_files(title).items() if path.lower().endswith(VIDEOS)}
    return bool(videos) and all(files.get(path) == num for path, num in videos.items())


def server_copy(title):
    try:
        if on_server(title, server_state()["files"]):
            return "☁️ The server has every video and keeps it"
        return "⚠️ <b>The server does not have every video.</b> This may be the only copy"
    except ServiceError as error:
        log(error)
        return "⚠️ <b>The server did not answer.</b> This may be the only copy"


def delete_card(kind, tmdb_id):
    """Ask before deleting a title, or None when Radarr and Sonarr do not have it."""
    title = managed(kind, tmdb_id)
    if not title:
        return None
    count = len(title_torrents(kind, title))
    lines = [
        f"🗑 {bold('Delete this title?')}",
        "",
        bold(f"{'🎬' if kind == 'movie' else '📺'} {titled(title['title'], title.get('year'))}"),
        f"💾 {size(disk_size(title))} on disk" + ("" if kind == "movie" else ", every season"),
    ]
    if DRIVE_ONLY:
        lines += ["🏠 The home PC deletes its copy too, when it is on"]
    else:
        lines += [f"🧲 {count} torrent{'' if count == 1 else 's'} in qBittorrent"]
    if SERVER_URL:
        lines.append(server_copy(title))
    others = other_files(title)
    if others:
        lines.append(f"⚠️ {len(others)} other files in the folder are deleted too, such as {escape(others[0])}")
    lines += ["", "The files, their torrents and the request are deleted for everyone. This cannot be undone."]
    if SERVER_URL:
        lines[-1] = "The files and their torrents are deleted on this PC only. This cannot be undone."
    target = f"{kind}:{tmdb_id}"
    buttons = [[("🗑 Yes, delete", f"erase:{target}:{int(time.time())}"), ("‹ Keep it", f"card:{target}")]]
    return "\n".join(lines), buttons


def delete_title(kind, tmdb_id, who):
    """Delete a title everywhere. Returns the message about it, or None when it is gone.

    Raises before anything is deleted, or when Radarr or Sonarr refuses. Later steps that
    fail are listed in the message.
    """
    title = managed(kind, tmdb_id)
    if not title:
        return None
    # The library files are hard links to the torrents, so the space is only freed once both
    # are gone. The history that connects them disappears with the title, so read it first.
    hashes = title_torrents(kind, title)
    app, path = ("Radarr", "movie") if kind == "movie" else ("Sonarr", "series")
    api(app, f"/api/v3/{path}/{title['id']}", method="DELETE", deleteFiles="true")
    failed = []

    def forget_request():
        media = api("Seerr", f"/api/v1/{kind}/{tmdb_id}").get("mediaInfo")
        if media:
            api("Seerr", f"/api/v1/media/{media['id']}", method="DELETE")

    for label, step in (
        ("torrents (the space is not free yet)", lambda: hashes and delete_torrents(hashes)),
        ("request in Seerr", forget_request),
        ("Jellyfin entry", lambda: forget_in_jellyfin(kind, tmdb_id, titled(title["title"], title.get("year")))),
    ):
        try:
            step()
        except ServiceError as error:
            log(error)
            failed.append(label)
    name = f"{'🎬' if kind == 'movie' else '📺'} {titled(title['title'], title.get('year'))}"
    if DRIVE_ONLY:
        order = {"id": int(time.time() * 1000), "kind": kind, "tmdb": int(tmdb_id), "name": name, "who": who}
        DELETED[:] = [*DELETED[-199:], order]
    details = [
        ("💾 Size", size(disk_size(title))),
        ("🧲 Torrents", len(hashes)),
        ("🏠 Home PC", "Deletes its copy too, when it is on" if DRIVE_ONLY else None),
        ("☁️ Server", "Not changed" if SERVER_URL else None),
        ("⚠️ Failed", ", ".join(failed)),
    ]
    return notice("🗑 TITLE DELETED", name, who, None, details)


def not_in_jellyfin(query):
    """Titles with files in Radarr or Sonarr that Jellyfin has not picked up."""
    known = set()
    for item in jellyfin_titles():
        known.add(item["Name"].lower())
        known |= set(provider_ids(item).items())
    waiting = []
    for app, path, icon in (("Radarr", "movie", "🎬"), ("Sonarr", "series", "📺")):
        try:
            titles = api(app, f"/api/v3/{path}")
        except ServiceError as error:
            log(error)
            continue
        for title in titles:
            files = title.get("hasFile") or (title.get("statistics") or {}).get("episodeFileCount")
            ids = {("tmdb", str(title.get("tmdbId"))), ("tvdb", str(title.get("tvdbId"))), title["title"].lower()}
            if files and not ids & known and query.lower() in title["title"].lower():
                waiting.append(f"{icon} {escape(titled(title['title'], title.get('year')))}")
    return waiting


def cmd_upcoming(_):
    now = datetime.now(timezone.utc)
    end = now + timedelta(days=14)
    window = {"start": now.isoformat(), "end": end.isoformat()}
    found = []
    for episode in api("Sonarr", "/api/v3/calendar", includeSeries="true", **window):
        title = full_title(describe([{"series": episode["series"], "episode": episode}]))
        found.append((episode["airDateUtc"], title, short_time(episode["airDateUtc"])))
    releases = {"inCinemas": "in cinemas", "digitalRelease": "digital release", "physicalRelease": "disc release"}
    for movie in api("Radarr", "/api/v3/calendar", **window):
        for field, label in releases.items():
            if movie.get(field) and now <= parse_time(movie[field]) <= end:
                # Movie releases have a date but no real time of day.
                day = f"{parse_time(movie[field]):%d %b %Y}"
                found.append((movie[field], f"🎬 {movie['title']} ({label})", day))
    if not found:
        return "Nothing is coming out in the next 14 days."
    return "📅 " + bold("Next 14 days") + "\n\n" + rows(
        [f"{bold(title)}\n🕒 {when}" for _, title, when in sorted(found)]
    )


def now_playing():
    return [s for s in api("Jellyfin", "/Sessions") if s.get("NowPlayingItem")]


def cmd_watching(_):
    sessions = now_playing()
    if not sessions:
        return "Nobody is watching."
    items = []
    for session in sessions:
        item, play = session["NowPlayingItem"], session.get("PlayState") or {}
        name = item["Name"]
        if item.get("SeriesName"):
            name = f"{item['SeriesName']} – {name}"
        line = f"{bold(name)}\n👤 {escape(session.get('UserName') or '?')}"
        if item.get("RunTimeTicks"):
            line += f" · {(play.get('PositionTicks') or 0) / item['RunTimeTicks']:.0%}"
        if play.get("IsPaused"):
            line += " · paused"
        if play.get("PlayMethod") == "Transcode":
            line += " · transcoding"
        items.append(f"{line}\n📱 {escape(session.get('DeviceName') or '?')}\n")
    return "▶️ " + bold("Watching now") + "\n\n" + rows(items) + checked()


def number_ranges(numbers):
    """[1, 2, 3, 7] -> "E01–E03, E07"."""
    runs = []
    for number in sorted(numbers):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(f"E{a:02}" if a == b else f"E{a:02}–E{b:02}" for a, b in runs)


def lacks_vietnamese(item):
    """True when a Bazarr movie or episode has neither Vietnamese subtitles nor audio."""
    tracks = (item.get("subtitles") or []) + (item.get("audio_language") or [])
    return not any(track.get("code2") == "vi" for track in tracks)


def cmd_subtitles(_):
    # Bazarr's own "wanted" list skips titles without a language profile, so check every file.
    profiles = {
        profile["profileId"]
        for profile in api("Bazarr", "/api/system/languages/profiles")
        if any(item["language"] == "vi" for item in profile["items"])
    }
    items, buttons, total = [], [], 0

    def add(icon, media, lines):
        if media.get("profileId") not in profiles:
            lines.append("⚠️ Bazarr is not searching: no language profile with Vietnamese")
        elif len(items) < MAX_ROWS:
            target = f"movies:{media['radarrId']}" if icon == "🎬" else f"series:{media['sonarrSeriesId']}"
            buttons.append([(f"🔍 Search now: {media['title'][:40]}", f"subtitles:{target}")])
        items.append("\n".join([bold(f"{icon} {titled(media['title'], media.get('year'))}"), *lines]) + "\n")

    for movie in api("Bazarr", "/api/movies", start=0, length=-1)["data"]:
        # Bazarr lists movies only once they have a file.
        if lacks_vietnamese(movie):
            total += 1
            add("🎬", movie, [])
    for series in api("Bazarr", "/api/series", start=0, length=-1)["data"]:
        seasons = {}
        for episode in api("Bazarr", "/api/episodes", **{"seriesid[]": series["sonarrSeriesId"]})["data"]:
            season = seasons.setdefault(episode["season"], {"all": 0, "missing": []})
            season["all"] += 1
            if lacks_vietnamese(episode):
                season["missing"].append(episode["episode"])
        lines = [
            f"S{number:02}: {number_ranges(s['missing'])} ({len(s['missing'])} of {s['all']} episodes)"
            for number, s in sorted(seasons.items())
            if s["missing"]
        ]
        if lines:
            total += sum(len(s["missing"]) for s in seasons.values())
            add("📺", series, lines)
    if not items:
        return "✅ Everything in the library has Vietnamese subtitles." + checked()
    return f"💬 {bold(f'Missing Vietnamese subtitles ({total})')}\n\n" + rows(items) + checked(), buttons


def cmd_disk(_):
    return f"💾 {disk_line()}" + checked(), [[LARGEST_BUTTON]]


# --- Google Drive -------------------------------------------------------------

DRIVE_KINDS = {"movies": "🎬", "tvshows": "📺"}
VIDEOS = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".webm", ".ts", ".m2ts")
SUBTITLES = (".srt", ".ass", ".ssa", ".sub", ".idx", ".sup", ".vtt")
DISK_RESERVE = 5 * 1024**3  # space a copy must leave free
HEAVY_FILE = 25 * 1024**3
COPIES = {}  # Drive folder ID -> running copy. The monitor saves it and reports the result.
QUEUE = []  # titles from "Copy all" that wait for their turn. The monitor saves it and starts them.


def drive(command, **body):
    """Call rclone, which reads Google Drive and writes the media folder."""
    try:
        return json.loads(fetch(f"{DRIVE_URL}/{command}", body=body, timeout=60))
    except urllib.error.HTTPError as error:
        try:
            reason = json.loads(error.read())["error"]
        except (ValueError, KeyError):
            reason = error
        raise ServiceError(f"Google Drive: {reason}") from error
    except Exception as error:
        raise ServiceError(f"Google Drive: {error}") from error


def drive_folders():
    """Every title and season folder on Drive by ID, with its videos and subtitles."""
    folders = {}
    present = {item["Name"] for item in drive("operations/list", fs="gdrive:", remote="")["list"]}
    for kind in DRIVE_KINDS:
        if kind not in present:
            continue
        # Title, season and file: looking deeper takes minutes when other folders are mixed in.
        items = drive(
            "operations/list",
            fs="gdrive:",
            remote=kind,
            opt={"recurse": True, "noModTime": True},
            _config={"MaxDepth": 3},
        )["list"]
        files = {
            i["Path"]: i["Size"] for i in items if not i["IsDir"] and i["Path"].lower().endswith(VIDEOS + SUBTITLES)
        }
        for item in items:
            path = item["Path"]
            if item["IsDir"] and path.count("/") <= 2:
                inside = {p: s for p, s in files.items() if p.startswith(path + "/")}
                folders[item["ID"]] = {"id": item["ID"], "path": path, "files": inside}
    return folders


def drive_title(path):
    kind, _, name = path.partition("/")
    return f"{DRIVE_KINDS[kind]} {name.replace('/', ' – ')}"


def has_video(files):
    return any(path.lower().endswith(VIDEOS) for path in files)


def not_copied(files):
    """The files that are not on the server yet, or only with another size."""

    def here(path):
        try:
            return os.path.getsize(os.path.join(MEDIA_DIR, path))
        except OSError:
            return -1

    return {path: num for path, num in files.items() if here(path) != num}


def copy_progress(copy):
    stats = drive("core/stats", group=copy["group"])
    done, total, speed, eta = (stats.get(k) or 0 for k in ("bytes", "totalBytes", "speed", "eta"))
    line = f"{done / total:.0%} of {size(total)} · {size(speed)}/s" if total else "Starting"
    if total and done >= total:
        line = f"{size(total)} received · 🔍 Checking"
        eta = 0
    lines = [line + (f" · {duration(eta)} left" if eta else "")]
    if stats.get("totalTransfers"):
        lines.append(f"📄 {stats.get('transfers', 0)} of {stats['totalTransfers']} files done")
    for file in stats.get("transferring") or []:
        name = escape(file["name"].split("/")[-1])
        if file["size"] > 0 and (file.get("bytes") or 0) >= file["size"]:
            # rclone compares it with the file on Drive before it gives it its real name.
            lines.append(f"▸ {name}\n   🔍 Checking {size(file['size'])}")
            continue
        speed = file.get("speedAvg") or file.get("speed") or 0
        lines.append(f"▸ {name}\n   {file.get('percentage') or 0}% of {size(file['size'])} · {size(speed)}/s")
    return "\n".join(lines)


def start_copy(path, group):
    patterns = ",".join(ending[1:] for ending in VIDEOS + SUBTITLES)
    return drive(
        "sync/copy",
        srcFs=f"gdrive:{path}",
        dstFs=f"/media/{path}",
        _async=True,
        _group=group,
        # In several streams, rclone has to read a large file again to check it, which can take an hour
        # on a slow disk. In one stream it checks the file while it arrives.
        _config={"Transfers": 4, "MultiThreadStreams": 0, "MaxDepth": 3 - path.count("/")},
        _filter={"IncludeRule": ["*.{" + patterns + "}"], "IgnoreCase": True},
    )["jobid"]


SYNC_REFRESH = ("🔄 Refresh", "synclist")


def ready_to_copy(folders, query=""):
    """The titles on Drive that are not on the server, copying or waiting, and how many have no video yet."""
    ready, no_video = [], 0
    queued = {item["id"] for item in list(QUEUE)}
    for folder in sorted(folders.values(), key=lambda f: f["path"].lower()):
        if folder["path"].count("/") != 1 or query.lower() not in folder["path"].partition("/")[2].lower():
            continue
        if not has_video(folder["files"]):
            no_video += 1
        elif folder["id"] not in COPIES and folder["id"] not in queued and not_copied(folder["files"]):
            ready.append(folder)
    return ready, no_video


def is_heavy(folder):
    return "remux" in folder["path"].lower() or any(
        num > HEAVY_FILE or path.lower().endswith(".m2ts") or "remux" in path.lower()
        for path, num in not_copied(folder["files"]).items()
    )


def cmd_sync(query, folders=None):
    """folders: an earlier result of drive_folders(), to not list Drive again."""
    if not DRIVE_FOLDER_ID:
        return "Google Drive is not set up. See <b>Copy titles from Google Drive</b> in the setup guide."
    folders = folders or drive_folders()
    if "://" in query:
        link = re.search(r"(?:folders/|[?&]id=)([\w-]{10,})", query)
        folder = folders.get(link[1]) if link else None
        if not folder:
            return "This is not the link of a folder inside <b>movies</b> or <b>tvshows</b> on Drive."
        return drive_card(folder)

    parts = []
    if COPIES:
        lines = [f"{escape(drive_title(c['path']))}\n{copy_progress(c)}" for c in list(COPIES.values())]
        parts.append(bold("☁️ Copying now") + "\n" + rows(lines))
    if QUEUE:
        lines = [f"{n}. {escape(drive_title(item['path']))}" for n, item in enumerate(list(QUEUE), 1)]
        parts.append(bold("🕒 Waiting for their turn") + "\n" + rows(lines))
    ready, waiting = ready_to_copy(folders, query)
    if ready:
        lines = [
            f"{n}. {escape(drive_title(f['path']))} · {size(sum(not_copied(f['files']).values()))}"
            for n, f in enumerate(ready, 1)
        ]
        parts.append(bold("☁️ On Drive, not on the server") + "\n" + rows(lines))
    elif not COPIES and not QUEUE:
        parts.append("✅ Nothing new to copy from Drive.")
    if waiting:
        parts.append(f"⏳ {waiting} without a video on Drive yet. The upload may still be running.")
    buttons = [(str(n), f"drive:{f['id']}") for n, f in enumerate(ready[:MAX_ROWS], 1)]
    more = []
    if len(ready) > 1 and not query:
        more.append([("☁️ Copy all", "copyall")])
    if QUEUE:
        more.append([("✖️ Cancel the waiting ones", "copyclear")])
    return "\n\n".join(parts) + checked(), chunks(buttons, 5) + more + [[SYNC_REFRESH]]


LIVE = {}  # chat ID -> the newest /sync list there: its message ID and search text
LIVE_LOCK = threading.Lock()  # held while a list is edited, so that it can't overwrite what a button shows


def follow(chat_id, message_id, query=""):
    """Keep this /sync list up to date while something is copied or waiting."""
    with LIVE_LOCK:
        if (COPIES or QUEUE) and "://" not in query:
            LIVE[str(chat_id)] = {"message": message_id, "query": query}
        else:
            LIVE.pop(str(chat_id), None)


def unfollow(chat_id, message_id):
    with LIVE_LOCK:
        if LIVE.get(str(chat_id), {}).get("message") == message_id:
            del LIVE[str(chat_id)]


def update_lists(folders=None):
    """Update every followed list once. When nothing is left to copy, this is the last time."""
    for chat_id, entry in list(LIVE.items()):
        done = not COPIES and not QUEUE
        text, buttons = cmd_sync(entry["query"], None if done else folders)
        with LIVE_LOCK:
            if LIVE.get(chat_id) is not entry:
                continue  # a button or a newer list took over
            try:
                telegram(
                    "editMessageText", chat_id=chat_id, message_id=entry["message"], **message_body(text, buttons)
                )
            except urllib.error.HTTPError as error:
                if error.code not in (400, 403):
                    raise
                log("list not updated any more:", error)  # for example because it was deleted
                done = True
            if done:
                del LIVE[chat_id]


def keep_lists_live():
    folders, listed = None, 0
    while True:
        time.sleep(LIVE_SECONDS)
        if not LIVE:
            folders = None
            continue
        try:
            if not folders or time.time() - listed > LIVE_DRIVE:
                folders, listed = drive_folders(), time.time()
            update_lists(folders)
        except Exception as error:
            log("updating the /sync list:", error)
            time.sleep(POLL_SECONDS)  # Telegram also refuses edits that come too fast


def copy_all_card():
    """Everything that can be copied, to confirm before it starts."""
    ready, _ = ready_to_copy(drive_folders())
    back = [("☁️ Drive", "synclist")]
    if not ready:
        return "✅ Nothing new to copy from Drive." + checked(), [back]
    needs = [sum(not_copied(f["files"]).values()) for f in ready]
    heavy = [is_heavy(f) for f in ready]
    lines = [
        f"{'⚠️ ' if big else ''}{escape(drive_title(f['path']))} · {size(need)}"
        for f, need, big in zip(ready, needs, heavy)
    ]
    text = bold("☁️ Copy all") + "\n" + rows(lines) + f"\n\n📦 {size(sum(needs))} in total\n💾 {disk_line()}"
    text += "\n\nThey are copied one after another."
    if sum(needs) > shutil.disk_usage(MEDIA_DIR).free - DISK_RESERVE:
        text += "\n\n⚠️ Not everything fits. You get a message for each title that doesn't."
    buttons = [[(f"☁️ Copy all {len(ready)}", "copyall:yes")]]
    if any(heavy):
        text += "\n\n⚠️ Very large or raw disc files may not play smoothly."
        if not all(heavy):
            buttons.append([(f"☁️ Only the {heavy.count(False)} without ⚠️", "copyall:light")])
    return text, buttons + [back]


def start_next():
    """Start the first waiting title that still needs copying. Returns [(path, who, problem)] for the others."""
    problems = []
    while QUEUE and not COPIES:
        item = QUEUE[0]
        problem = begin_copy(item["id"], item["who"])  # when Drive can't be reached, it stays in the queue
        if item in QUEUE:
            QUEUE.remove(item)
        if problem and problem != ON_SERVER:
            problems.append((item["path"], item["who"], problem))
    return problems


def drive_card(folder):
    """One folder on Drive, with a button that copies it."""
    head = bold(drive_title(folder["path"])) + "\n\n"
    back = [("☁️ Drive", "synclist")]
    if folder["id"] in COPIES:
        return head + "☁️ Copying: " + copy_progress(COPIES[folder["id"]]) + checked(), [[SYNC_REFRESH]]
    if not has_video(folder["files"]):
        return head + "⏳ No video on Drive yet. The upload may still be running.", [back]
    missing = not_copied(folder["files"])
    if not missing:
        return head + "✅ Already on the server.", [back]
    videos = sum(path.lower().endswith(VIDEOS) for path in missing)
    text = head + f"📦 {size(sum(missing.values()))}, {videos} videos, {len(missing) - videos} subtitles\n💾 {disk_line()}"
    if is_heavy(folder):
        text += "\n\n⚠️ This is a very large or raw disc file. It may not play smoothly."
    return text, [[("☁️ Copy to the server", f"copy:{folder['id']}")], back]


ON_SERVER = "This is already on the server."


def begin_copy(folder_id, who):
    """Start a copy. Returns text for a pop-up when it can't."""
    folder = drive_folders().get(folder_id)
    if not folder:
        return "This folder is not on Drive any more."
    path = folder["path"]
    for copy in list(COPIES.values()):
        if (path + "/").startswith(copy["path"] + "/") or (copy["path"] + "/").startswith(path + "/"):
            return "This is already being copied."
    if not has_video(folder["files"]):
        return "There is no video on Drive yet."
    need = sum(not_copied(folder["files"]).values())
    if not need:
        return ON_SERVER
    if need > shutil.disk_usage(MEDIA_DIR).free - DISK_RESERVE:
        return f"Not enough space: this needs {size(need)}."
    group = f"copy-{folder_id}"
    job = start_copy(path, group)
    COPIES[folder_id] = {"path": path, "group": group, "job": job, "who": who, "size": need, "since": time.time()}
    return None


def identify(kind, name):
    """The Radarr or Sonarr lookup result for a folder name, or None unless it is certain."""
    app, path = ("Radarr", "movie") if kind == "movie" else ("Sonarr", "series")
    tag = re.search(r"[\[{]tmdb(?:id)?[-=](\d+)[\]}]", name, re.I)
    year = re.search(r"^(.+?) \((\d{4})\)", name)
    if not tag and not year:
        return None
    term = f"tmdb:{tag[1]}" if tag else year[0]
    found = api(app, f"/api/v3/{path}/lookup", term=term)
    if tag:
        found = [f for f in found if f.get("tmdbId") == int(tag[1])]
    else:

        def plain(title):
            # Sonarr adds the year to some titles.
            return re.sub(r"[\W_]", "", re.sub(r" \(\d{4}\)$", "", title)).lower()

        found = [f for f in found if f.get("year") == int(year[2]) and plain(f["title"]) == plain(year[1])]
    return found[0] if len(found) == 1 and found[0].get("tmdbId") else None


def add_to_library(path):
    """Tell Radarr or Sonarr about a copied title, so it can be deleted and gets subtitles.

    It is added unmonitored: nothing is downloaded for it. Returns what went wrong, or None.
    """
    folder, name = path.split("/")[:2]
    kind = "movie" if folder == "movies" else "tv"
    app, route = ("Radarr", "movie") if kind == "movie" else ("Sonarr", "series")
    match = identify(kind, name)
    if not match:
        return f"{app} is not sure which title this is. Name the folder like “Title (2020)”"
    place = api(app, "/api/v3/rootfolder")[0]["path"].rstrip("/") + "/" + name
    known = managed(kind, match["tmdbId"])
    if known and known["path"].rstrip("/") != place:
        if disk_size(known):
            return f"{app} already has this title in another folder: {known['path']}"
        api(app, f"/api/v3/{route}/{known['id']}", body=known | {"path": place}, method="PUT")
    if known:
        command = {"name": "RescanMovie", "movieId": known["id"]}
        if kind == "tv":
            command = {"name": "RescanSeries", "seriesId": known["id"]}
        api(app, "/api/v3/command", body=command)
        return None
    profiles = api(app, "/api/v3/qualityprofile")
    profile = next((p for p in profiles if p["name"] == "HD-1080p"), profiles[0])
    title = match | {"path": place, "qualityProfileId": profile["id"], "monitored": False}
    if kind == "movie":
        title["addOptions"] = {"searchForMovie": False}
    else:
        title["seasons"] = [s | {"monitored": False} for s in match.get("seasons", [])]
        title["seasonFolder"] = True
        title["addOptions"] = {"monitor": "none", "searchForMissingEpisodes": False}
    api(app, f"/api/v3/{route}", body=title)
    return None


# --- A server and the PC that downloads for it --------------------------------

DELETED = []  # on the server: what admins deleted, for the PC to delete too. Saved by the monitor.
WANTED = []  # on the PC: the open requests on the server


def server_needs():
    """What the PC that downloads has to know about this server. Nothing secret."""
    wanted = [
        {
            "id": request["id"],
            "kind": request["type"],
            "tmdb": request["media"]["tmdbId"],
            "seasons": sorted(s["seasonNumber"] for s in request.get("seasons") or []),
            "who": requester(request),
        }
        for request in requests(100)
        if is_open(request)
    ]
    files = {}
    for kind in DRIVE_KINDS:
        for place, _, names in os.walk(os.path.join(MEDIA_DIR, kind)):
            for name in names:
                if name.lower().endswith(VIDEOS):
                    path = os.path.join(place, name)
                    files[os.path.relpath(path, MEDIA_DIR).replace(os.sep, "/")] = os.path.getsize(path)
    return {"wanted": wanted, "files": files, "deleted": DELETED}


class ServerHandler(BaseHTTPRequestHandler):
    """Answers the PC that downloads. It can only read. docker-compose.yml keeps the port private."""

    timeout = 30

    def do_GET(self):
        if self.path != "/state":
            self.send_error(404)
            return
        try:
            body = json.dumps(server_needs()).encode()
        except Exception as error:
            log("could not answer the home PC:", error)
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def server_state():
    try:
        return json.loads(fetch(SERVER_URL + "/state", timeout=30))
    except Exception as error:
        raise ServiceError(f"Server: {error}") from error


def request_key(wanted):
    """Names a request. The number alone is not enough: a reinstalled server counts from 1 again."""
    return f"{wanted['id']}:{wanted['kind']}:{wanted['tmdb']}"


def as_request(wanted):
    """A request on the server in the form Seerr uses, for the functions that expect one."""
    return {
        "id": wanted["id"],
        "type": wanted["kind"],
        "status": 2,
        "media": {"tmdbId": wanted["tmdb"], "status": 3},
        "seasons": [{"seasonNumber": n} for n in wanted["seasons"]],
        "requestedBy": {"displayName": wanted["who"]},
    }


def fetch_title(wanted):
    """Have Radarr or Sonarr download a request. Returns its name, or raises ServiceError."""
    kind, tmdb_id = wanted["kind"], wanted["tmdb"]
    app, route = ("Radarr", "movie") if kind == "movie" else ("Sonarr", "series")
    title = managed(kind, tmdb_id)
    known = bool(title)
    if not known:
        found = [t for t in api(app, f"/api/v3/{route}/lookup", term=f"tmdb:{tmdb_id}") if t.get("tmdbId") == tmdb_id]
        if len(found) != 1:
            raise ServiceError(f"{app} does not know this title")
        profiles = api(app, "/api/v3/qualityprofile")
        # A profile named "Server" can leave out what is too heavy to stream, such as Remux.
        ranked = [p for name in ("Server", "HD-1080p") for p in profiles if p["name"] == name]
        profile = (ranked or profiles)[0]
        root = api(app, "/api/v3/rootfolder")[0]["path"]
        title = found[0] | {"qualityProfileId": profile["id"], "rootFolderPath": root}
    name = titled(title["title"], title.get("year"))
    if known and kind == "movie" and title.get("hasFile"):
        return name
    title["monitored"] = True
    seasons = []
    if kind == "tv":
        for season in title["seasons"]:
            stats = season.get("statistics") or {}
            complete = stats.get("episodeFileCount") and stats["episodeFileCount"] >= stats["totalEpisodeCount"]
            if season["seasonNumber"] in wanted["seasons"]:
                season["monitored"] = True
                if not complete:
                    seasons.append(season["seasonNumber"])
            elif not known:
                season["monitored"] = False
    if known:
        api(app, f"/api/v3/{route}/{title['id']}", body=title, method="PUT")
        commands = [{"name": "SeasonSearch", "seriesId": title["id"], "seasonNumber": n} for n in seasons]
        if kind == "movie":
            commands = [{"name": "MoviesSearch", "movieIds": [title["id"]]}]
        for command in commands:
            api(app, "/api/v3/command", body=command)
        return name
    if kind == "movie":
        title |= {"minimumAvailability": "released", "addOptions": {"searchForMovie": True}}
    else:
        title |= {"seasonFolder": True, "monitorNewItems": "none", "addOptions": {"searchForMissingEpisodes": True}}
    api(app, f"/api/v3/{route}", body=title)
    return name


def compare_titles():
    """Titles on this PC and on the server, by where their videos are. Raises when either can't be read.

    "both": the server has every video. "here": it has none of them. "part": something in between.
    "busy": downloading, or still wanted by the server. "other": on this PC, unknown to Radarr and Sonarr.
    "server": folders that only the server has.
    """
    state = server_state()
    files = state["files"]
    wanted = {(w["kind"], w["tmdb"]) for w in state["wanted"]}
    active = {t["hash"] for t in torrents() if t["progress"] < 1}
    remote = {}
    for path, num in files.items():
        folder = "/".join(path.split("/")[:2])
        remote[folder] = remote.get(folder, 0) + num
    groups = {name: [] for name in ("both", "here", "part", "busy", "other", "server")}
    known = set()
    for app, route, kind in (("Radarr", "movie", "movie"), ("Sonarr", "series", "tv")):
        for title in api(app, f"/api/v3/{route}"):
            folder = "/".join(title.get("path", "").rstrip("/").split("/")[-2:])
            known.add(folder)
            videos = {p: n for p, n in media_files(title).items() if p.lower().endswith(VIDEOS)}
            if not videos or not title.get("tmdbId"):
                continue
            entry = {
                "key": f"{kind}:{title['tmdbId']}",
                "name": f"{'🎬' if kind == 'movie' else '📺'} {titled(title['title'], title.get('year'))}",
                "size": sum(videos.values()),
                "own": len(other_files(title)),
            }
            if (kind, title["tmdbId"]) in wanted or active and active & set(title_torrents(kind, title)):
                group = "busy"
            elif on_server(title, files):
                group = "both"
            else:
                group = "part" if folder in remote else "here"
            groups[group].append(entry)
    for kind, icon in DRIVE_KINDS.items():
        place = os.path.join(MEDIA_DIR, kind)
        for name in os.listdir(place) if os.path.isdir(place) else ():
            folder = f"{kind}/{name}"
            videos = [n for p, n in media_files({"path": folder}).items() if p.lower().endswith(VIDEOS)]
            if videos and folder not in known:
                groups["other"].append({"name": f"{icon} {name}", "size": sum(videos)})
            if videos:
                remote.pop(folder, None)
    groups["server"] = [{"name": drive_title(folder), "size": num} for folder, num in remote.items()]
    for entries in groups.values():
        entries.sort(key=lambda e: e["name"].lower())
    return groups, bool(files)


def compare_lines(entries, first=None):
    lines = []
    for number, entry in enumerate(entries, first or 0):
        own = " · 📁 has files of your own" if entry.get("own") else ""
        lines.append((f"{number}. " if first else "• ") + f"{escape(entry['name'])} · {size(entry['size'])}{own}")
    return rows(lines)


COMPARE_REFRESH = ("🔄 Refresh", "compare")


def cmd_compare(_):
    if not SERVER_URL:
        return "This PC is not connected to a server. See <b>Download at home for a server</b> in the setup guide."
    groups, server_has_files = compare_titles()
    parts, buttons, number = [bold("🏠 This PC and ☁️ the server")], [], 1
    for group, heading in (
        ("here", "🏠 Only on this PC"),
        ("both", "✅ On both, can be deleted here"),
        ("part", "⚠️ Different on the server"),
        ("busy", "⏳ Downloading or requested"),
        ("other", "❔ On this PC, but not in Radarr or Sonarr"),
        ("server", "☁️ Only on the server"),
    ):
        entries = groups[group]
        if not entries:
            continue
        head = bold(f"{heading} ({len(entries)}, {size(sum(e['size'] for e in entries))})")
        choose = group in ("here", "both", "part")
        parts.append(head + "\n" + compare_lines(entries, number if choose else None))
        if choose:
            shown = entries[:MAX_ROWS]
            buttons += [(str(n), f"delete:{e['key']}") for n, e in enumerate(shown, number)]
            number += len(shown)
    if len(parts) == 1:
        parts.append("There are no videos on either side.")
    more = []
    if not server_has_files:
        parts.append("⚠️ The server has no videos at all, so deleting many titles at once is off.")
    else:
        for group, label in (("both", "🗑 Delete what is on both"), ("here", "🗑 Delete what is only here")):
            if any(not e["own"] for e in groups[group]):
                more.append([(label, f"cmpask:{group}")])
    if buttons:
        parts.append("Tap a number to delete one title on this PC. The server is never changed.")
    return "\n\n".join(parts) + checked(), chunks(buttons, 5) + more + [[COMPARE_REFRESH]]


def compare_batch(group):
    """What one press may delete: as many titles as a message can show, without those that hold own files."""
    groups, server_has_files = compare_titles()
    if not server_has_files:
        raise ServiceError("Server: it has no videos, so nothing is deleted")
    batch = [e for e in groups[group] if not e["own"]][:MAX_ROWS]
    # Changes when any title does, so that only what was shown is deleted.
    listed = hashlib.sha256(json.dumps([[e["key"], e["size"]] for e in batch]).encode()).hexdigest()[:12]
    return batch, listed


def compare_ask(group):
    batch, listed = compare_batch(group)
    if not batch:
        return None
    text = f"🗑 {bold(f'Delete these {len(batch)} on this PC?')}\n\n{compare_lines(batch, 1)}\n\n"
    text += f"💾 {size(sum(e['size'] for e in batch))}\n"
    if group == "both":
        text += "☁️ The server has every video and keeps it"
    else:
        text += "⚠️ <b>The server has none of these. This may be the only copy.</b>"
    text += "\n\nTheir torrents are deleted too, and Google Drive for desktop also deletes its copies. This cannot be undone."
    yes = (f"🗑 Yes, delete {len(batch)}", f"cmpdo:{group}:{listed}:{int(time.time())}")
    return text, [[yes, ("‹ Keep them", "compare")]]


def cmd_health(_):
    lines = [f"{'🟢' if ok else '🔴'} {name}" for name, ok in check_services().items()]
    warnings = []
    for app, path in (("Radarr", "/api/v3"), ("Sonarr", "/api/v3"), ("Prowlarr", "/api/v1")):
        if app not in SERVICES:
            continue
        try:
            found = [w["message"] for w in api(app, path + "/health")]
            if DRIVE_ONLY:
                # Normal on a server that does not download.
                found = [m for m in found if "download client" not in m.lower() and "indexer" not in m.lower()]
            warnings += [f"⚠️ {app}: {escape(message[:200])}" for message in found]
        except ServiceError as error:
            warnings.append("⚠️ " + escape(str(error)))
    return "\n".join(lines) + ("\n\n" + rows(warnings) if warnings else "") + checked()


def cmd_help(_):
    return "\n".join(f"/{name} – {text}" for name, (_, text) in COMMANDS.items())


COMMANDS = {
    "status": (cmd_status, "Server overview"),
    "downloading": (cmd_downloading, "Active downloads: progress, pause, cancel, speed limit"),
    "search": (cmd_search, "Find and request a title: /search dune"),
    "requests": (cmd_requests, "Recent requests and their status"),
    "library": (cmd_library, "Everything on the server, details and delete: /library dune"),
    "recent": (cmd_recent, "Recently added, ready to watch"),
    "upcoming": (cmd_upcoming, "Releases in the next 14 days"),
    "watching": (cmd_watching, "Who is watching what on Jellyfin"),
    "subtitles": (cmd_subtitles, "Titles missing Vietnamese subtitles"),
    "sync": (cmd_sync, "Copy titles from Google Drive: /sync, or /sync and a folder link"),
    "compare": (cmd_compare, "What is on this PC and on the server, and delete here"),
    "disk": (cmd_disk, "Free disk space and the largest titles"),
    "health": (cmd_health, "Each service and its warnings"),
    "help": (cmd_help, "List of commands"),
}
if DRIVE_ONLY:
    del COMMANDS["downloading"]
if not SERVER_URL:
    del COMMANDS["compare"]


def handle(message):
    chat_id = str(message["chat"]["id"])
    words = message.get("text", "").split(maxsplit=1)
    if not words or not words[0].startswith("/"):
        return
    command = words[0][1:].split("@")[0].lower()
    if not CHAT_IDS:
        # First-time setup: tell the sender their chat ID and nothing else.
        if command == "start":
            send(chat_id, f"Chat ID: <code>{chat_id}</code>\nAdd it to TELEGRAM_CHAT_ID in .env.")
        return
    if chat_id not in CHAT_IDS:
        log("ignored message from chat", chat_id)
        return
    function = COMMANDS.get("help" if command == "start" else command, (None,))[0]
    if not function:
        reply = "Unknown command. Send /help for the list."
    else:
        try:
            reply = function(words[1].strip() if len(words) > 1 else "")
        except ServiceError as error:
            log(error)
            reply = "⚠️ Could not get data from " + escape(str(error))
        except Exception:
            log(traceback.format_exc())
            reply = "⚠️ The command failed. See <code>docker logs telegram-bot</code>."
    if isinstance(reply, str):
        reply = (reply, [])
    sent = send(chat_id, *reply)
    if function is cmd_sync and SYNC_REFRESH in sum(reply[1], []):
        follow(chat_id, sent["message_id"], words[1].strip() if len(words) > 1 else "")


def handle_button(query):
    """Answer a button press. Telegram shows a spinner until the press is answered."""
    message, user = query.get("message"), query["from"]
    notice = ""
    try:
        if not message or str(message["chat"]["id"]) not in CHAT_IDS:
            log("ignored button from user", user["id"])
        else:
            notice = press(query.get("data", ""), message, user) or ""
    except ServiceError as error:
        log(error)
        notice = f"⚠️ Could not do that: {error}"
    except Exception:
        log(traceback.format_exc())
        notice = "⚠️ Something failed. See docker logs telegram-bot."
    telegram("answerCallbackQuery", callback_query_id=query["id"], text=notice[:200], show_alert=bool(notice))


def press(data, message, user):
    """Run one button. Returns text for a pop-up when something needs explaining."""
    action, *args = data.split(":")
    chat_id = message["chat"]["id"]
    unfollow(chat_id, message["message_id"])  # it may show something else now

    def edit(text, buttons, image=None):
        try:
            telegram(
                "editMessageText",
                chat_id=chat_id,
                message_id=message["message_id"],
                **message_body(text, buttons, image),
            )
        except urllib.error.HTTPError as error:
            # Telegram answers 400 when the message already looks like this.
            if error.code != 400:
                raise
            log("message not edited:", error)

    def show_downloads():
        reply = cmd_downloading("")
        edit(*((reply, []) if isinstance(reply, str) else reply))

    def show_drive():
        reply = cmd_sync("")
        edit(*((reply, []) if isinstance(reply, str) else reply))
        follow(chat_id, message["message_id"])

    def announce(text, buttons=()):
        """Show the result here and tell the other chats."""
        edit(text, buttons)
        for other in CHAT_IDS - {str(chat_id)}:
            try:
                send(other, text)
            except Exception as error:
                log("could not tell the other chats:", error)

    if action == "pick":
        send(chat_id, *title_card(*args))
        return None
    if action == "card":
        edit(*title_card(*args))
        return None
    if action == "largest":
        send(chat_id, *largest())
        return None
    if action == "refresh":
        show_downloads()
        return None
    if action == "synclist":
        show_drive()
        return None
    if action == "drive":
        folder = drive_folders().get(args[0])
        if not folder:
            return "This folder is not on Drive any more."
        edit(*drive_card(folder))
        return None
    if action == "library":
        edit(*cmd_library(":".join(args[1:]), int(args[0])))
        return None
    if str(user["id"]) not in ADMIN_IDS:
        return f"You do not have permission to do this. Your user ID: {user['id']}"
    who = user.get("first_name") or str(user["id"])

    if action in ("drop", "swap", "erase", "cmpdo") and time.time() - int(args[-1]) > CONFIRM_WAIT:
        edit("⌛ This confirmation has expired. Nothing was changed.", [])
        return None

    if action in ("stop", "start", "cancel", "drop", "swap"):
        torrent = next((t for t in torrents() if t["hash"] == args[0] and t["progress"] < 1), None)
        if not torrent:
            show_downloads()
            return "This download has finished or is gone."
        if action == "cancel":
            edit(*cancel_card(torrent))
            return None
        if action in ("stop", "start"):
            api("qBittorrent", f"/api/v2/torrents/{action}", form={"hashes": torrent["hash"]})
            log(action, "torrent", torrent["hash"], "by user", user["id"])
            time.sleep(1)  # qBittorrent takes a moment to show the new state
            show_downloads()
            return None
        info = cancel_download(torrent, search_again=action == "swap")
        log("cancel" if action == "drop" else "replace", "torrent", torrent["hash"], "by user", user["id"])
        if action == "swap":
            outcome = "Searching for another release"
        else:
            outcome = "Not searching any more" if info.get("tmdb") else None
            if requested_by(info) not in (NO_REQUEST, "Unknown"):
                outcome += ". /requests can search again"
        details = [("📈 Progress", f"{torrent['progress']:.0%} of {size(torrent['size'])}"), ("🔎 Next", outcome)]
        announce(
            notice("❌ DOWNLOAD CANCELLED", full_title(info), who, None, details), [[("⬇️ Downloads", "refresh")]]
        )
        return None
    if action == "limit":
        speed = int(args[0])
        api("qBittorrent", "/api/v2/transfer/setDownloadLimit", form={"limit": speed * 1024**2})
        log("speed limit", speed, "MB/s by user", user["id"])
        show_downloads()
        return None
    if action == "compare":
        reply = cmd_compare("")
        edit(*((reply, []) if isinstance(reply, str) else reply))
        return None
    if action == "cmpask":
        card = compare_ask(args[0])
        if not card:
            return "There is nothing to delete here any more."
        edit(*card)
        return None
    if action == "cmpdo":
        batch, listed = compare_batch(args[0])
        if listed != args[1]:
            reply = cmd_compare("")
            edit(*((reply, []) if isinstance(reply, str) else reply))
            return "Something changed since you were asked. Nothing was deleted."
        deleted, failed = [], []
        for entry in batch:
            try:
                if delete_title(*entry["key"].split(":"), who):
                    deleted.append(entry)
            except ServiceError as error:
                log(error)
                failed.append(entry["name"])
        log("delete on this PC:", [e["key"] for e in deleted], "by user", user["id"])
        details = [
            ("💾 Size", size(sum(e["size"] for e in deleted))),
            ("📋 Titles", ", ".join(e["name"] for e in deleted)),
            ("☁️ Server", "Not changed"),
            ("⚠️ Failed", ", ".join(failed)),
        ]
        announce(notice("🗑 DELETED ON THIS PC", f"{len(deleted)} titles", who, None, details), [[COMPARE_REFRESH]])
        return None
    if action == "delete":
        card = delete_card(*args)
        if not card:
            return "This title is not in Radarr or Sonarr any more."
        edit(*card)
        return None
    if action == "erase":
        kind, tmdb_id = args[:2]
        text = delete_title(kind, tmdb_id, who)
        if not text:
            return "This title is already deleted."
        log("delete", kind, tmdb_id, "by user", user["id"])
        announce(text)
        return None

    if action == "retry":
        request = api("Seerr", f"/api/v1/request/{args[0]}")
        queued = [describe(group) for app in INCLUDES for group in arr_queue(app).values()]
        problem = search_problem(request, queued)
        if not problem:
            return "Nothing to search for: it is downloading or already here."
        if not problem["commands"]:
            return problem["text"]
        if "monitor" in problem:
            set_monitored(*problem["monitor"], True)
        for app, command in problem["commands"]:
            api(app, "/api/v3/command", body=command)
        RETRIED.add(request["id"])
        log("search again", request["id"], "by user", user["id"])
        return "Searching again. You get a message when a download starts, or in a few minutes if nothing is found."
    if action == "copy":
        problem = begin_copy(args[0], who)
        if problem:
            return problem
        copy = COPIES[args[0]]
        log("copy from Drive", args[0], "by user", user["id"])
        details = [("📦 Size", size(copy["size"]))]
        announce(notice("☁️ COPY STARTED", drive_title(copy["path"]), who, None, details), [[SYNC_REFRESH]])
        return None
    if action == "copyall":
        if not args:
            edit(*copy_all_card())
            return None
        ready, _ = ready_to_copy(drive_folders())
        if args[0] == "light":
            ready = [f for f in ready if not is_heavy(f)]
        if not ready:
            return "There is nothing left to copy."
        QUEUE.extend({"id": f["id"], "path": f["path"], "who": who} for f in ready)
        log("copy all from Drive:", len(ready), "titles by user", user["id"])
        need = sum(sum(not_copied(f["files"]).values()) for f in ready)
        details = [("📦 Size", size(need)), ("ℹ️ Order", "One after another")]
        announce(notice("☁️ COPY STARTED", f"{len(ready)} titles", who, None, details), [[SYNC_REFRESH]])
        return None  # the monitor starts the first one
    if action == "copyclear":
        QUEUE.clear()
        log("waiting copies cancelled by user", user["id"])
        show_drive()
        return "Cancelled. A copy that is already running goes on."
    if action == "adopt":
        folder = drive_folders().get(args[0])
        if not folder:
            return "This folder is not on Drive any more."
        return add_to_library(folder["path"]) or "✅ Added to Radarr or Sonarr."
    if action == "scan":
        api("Jellyfin", "/Library/Refresh", body={})
        log("Jellyfin scan by user", user["id"])
        return "Jellyfin is scanning. Send /library again in a minute."
    if action == "subtitles":
        kind, media_id = args
        id_name = "radarrid" if kind == "movies" else "seriesid"
        api("Bazarr", f"/api/{kind}", method="PATCH", action="search-missing", **{id_name: media_id})
        log("subtitle search", kind, media_id, "by user", user["id"])
        return "Bazarr is searching. Send /subtitles again in a few minutes."

    if action in ("approve", "decline"):
        path = f"/api/v1/request/{args[0]}"
        changed = api("Seerr", path)["status"] == 1
        if changed:
            api("Seerr", f"{path}/{action}", body={})
            log(action, "request", args[0], "by user", user["id"])
        request = api("Seerr", path)
        edit(*request_notice(request, handled_by=who if changed else None))
        if changed:
            return None
        return f"This request was already handled: {REQUEST_STATUS.get(request['status'], '?')}"

    if action == "request":
        kind, tmdb_id = args[0], int(args[1])
        body = {"mediaType": kind, "mediaId": tmdb_id}
        label = "this movie"
        if kind == "tv":
            # Check again, because the message may be old.
            seasons = open_seasons(api("Seerr", f"/api/v1/tv/{tmdb_id}"))
            if args[2] != "all":
                seasons = [n for n in seasons if n == int(args[2])]
            if not seasons:
                edit(*title_card(kind, tmdb_id))
                return "Already requested."
            body["seasons"] = seasons
            label = season_label(seasons)
        else:
            card = title_card(kind, tmdb_id)
            if not any(button.startswith("request:") for row in card[1] for _, button in row):
                edit(*card)
                return "Already requested."
        api("Seerr", "/api/v1/request", body=body)
        log("request", kind, tmdb_id, body.get("seasons", ""), "by user", user["id"])
        text, buttons, image = title_card(kind, tmdb_id)
        edit(f"{text}\n\n✅ Requested: {label}\n👤 {escape(who)}\n🕒 {full_time()}", buttons, image)
    return None


def listen():
    offset = 0
    registered = False
    while True:
        try:
            if not registered:
                commands = [{"command": k, "description": text} for k, (_, text) in COMMANDS.items()]
                telegram("setMyCommands", commands=commands)
                registered = True
            updates = telegram(
                "getUpdates",
                http_timeout=65,
                offset=offset,
                timeout=50,
                allowed_updates=["message", "callback_query"],
            )
        except Exception as error:
            log("Telegram:", error)
            time.sleep(15)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                if "message" in update:
                    handle(update["message"])
                elif "callback_query" in update:
                    handle_button(update["callback_query"])
            except Exception as error:
                log("reply failed:", error)


# --- Notifications ------------------------------------------------------------


class Monitor:
    """Compares the services with the saved state and queues a message for each change.

    State survives restarts, so nothing is announced twice and anything that happened
    while the bot was off is still reported. Each source records a silent baseline the
    first time it is read.
    """

    def __init__(self):
        try:
            with open(STATE_FILE) as file:
                self.state = json.load(file)
        except (OSError, ValueError):
            self.state = {}
        self.state.setdefault("outbox", [])
        self.state.setdefault("alerts", {})
        self.state.setdefault("groups", {})
        # The same object, so that a copy started from a button is saved with the state.
        COPIES.update(self.state.get("copies", {}))
        self.state["copies"] = COPIES
        QUEUE[:] = self.state.get("copy_queue", [])
        self.state["copy_queue"] = QUEUE
        DELETED[:] = self.state.get("deleted", [])
        self.state["deleted"] = DELETED
        self.identified = {}  # folder on Drive -> TMDB ID
        self.fetch_after = {}  # request on the server -> when to try again
        self.next_drive_check = 0
        self.next_server_check = 0
        self.next_search_check = 0
        self.next_heartbeat = 0

    def save(self):
        with open(STATE_FILE + ".tmp", "w") as file:
            json.dump(self.state, file)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

    def notify(self, text, buttons=(), image=None):
        self.state["outbox"] += [[chat, text, buttons, image] for chat in sorted(CHAT_IDS)]

    def flush(self):
        """Send queued messages. They stay queued while Telegram is unreachable."""
        outbox = self.state["outbox"]
        while outbox:
            try:
                send(*outbox[0])
            except urllib.error.HTTPError as error:
                if error.code not in (400, 403):
                    raise
                log("dropped a message Telegram refused:", error)
            outbox.pop(0)
            self.save()

    def alert(self, prefix, active, after):
        """Alert once when a problem lasts `after` seconds, and again when it clears.

        active: {key: (header, title, user, details, recovery header or None)} for
        everything wrong now. Buttons and an image may follow.
        """
        alerts, now = self.state["alerts"], time.time()
        for key, (header, title, user, details, recovery, *extra) in active.items():
            entry = alerts.setdefault(f"{prefix}:{key}", {"since": now, "sent": False})
            if not entry["sent"] and now >= entry.get("due", entry["since"] + after):
                self.notify(notice(header, title, user, entry["since"], details), *extra)
                entry.update(sent=True, recovery=[recovery, title, user] if recovery else None)
        for full_key in [k for k in alerts if k.startswith(prefix + ":")]:
            if full_key[len(prefix) + 1 :] not in active:
                entry = alerts.pop(full_key)
                if entry["sent"] and entry["recovery"]:
                    outage = [("⏱ Down for", duration(now - entry["since"]))]
                    self.notify(notice(*entry["recovery"], now, outage))

    def poll(self):
        for step in (
            self.check_power,
            self.check_requests,
            self.check_torrents,
            self.check_history,
            self.check_imports,
            self.check_searches,
            self.check_watching,
            self.check_disk,
            self.check_copies,
            self.check_drive,
            self.check_server,
        ):
            try:
                step()
            except ServiceError as error:
                log(error)
            except Exception:
                log(traceback.format_exc())

    def check_power(self):
        state, now = self.state, time.time()
        boot = boot_id()
        gap = now - state.get("last_seen", now)
        rebooted = state.get("boot_id") != boot
        if rebooted or gap > OFFLINE_AFTER:
            state["starting"] = {"since": now, "gap": gap, "rebooted": rebooted}
            # Time spent switched off must not count towards unsent alerts.
            state["alerts"] = {k: v for k, v in state["alerts"].items() if v["sent"]}
        state.update(boot_id=boot, last_seen=now)

        up = check_services()
        down = [name for name, ok in up.items() if not ok]
        starting = state.get("starting")
        if starting:
            if down and now - starting["since"] < BOOT_GRACE:
                return
            moment = starting["since"]
            if starting["rebooted"]:
                moment = now - uptime()
            was_off = starting["gap"] > OFFLINE_AFTER
            self.notify(
                notice(
                    "🚀 SERVER STARTED" if starting["rebooted"] else "🚀 SERVER BACK ONLINE",
                    "🖥 Media server",
                    "System",
                    moment,
                    [
                        ("💤 Offline since", full_time(starting["since"] - starting["gap"]) if was_off else None),
                        ("⏱ Offline for", duration(starting["gap"]) if was_off else None),
                        ("🟢 Services", f"{len(up) - len(down)}/{len(up)} running"),
                        ("🔴 Not responding", ", ".join(down)),
                        ("💾 Disk", disk_line()),
                    ],
                )
                + "\n\n"
                + service_links(up)
            )
            del state["starting"]
            # The message above already lists these as running, so skip a recovery message for each.
            for name in up.keys() - set(down):
                state["alerts"].pop(f"service:{name}", None)
        self.alert(
            "service",
            {
                name: (
                    "🔴 SERVICE DOWN",
                    f"⚙️ {name}",
                    "System",
                    [("📊 Status", "Not responding"), ("🟢 Services", f"{len(up) - len(down)}/{len(up)} running")],
                    "🟢 SERVICE RECOVERED",
                )
                for name in down
            },
            after=90,
        )

    def check_requests(self):
        latest = requests()
        last = self.state.get("last_request")
        if last is not None:
            for request in sorted(latest, key=lambda r: r["id"]):
                if request["id"] <= last:
                    continue
                self.notify(*request_notice(request))
                self.state["last_request"] = request["id"]
        self.state["last_request"] = max([last or 0] + [r["id"] for r in latest])

    def check_torrents(self):
        current = {t["hash"].lower(): t for t in torrents()}
        first_run = "torrents" not in self.state
        known = self.state.setdefault("torrents", {})
        queue = None
        stalled = {}
        for key, torrent in current.items():
            if key not in known and not is_ready(torrent):
                continue
            done = torrent["progress"] >= 1
            entry = known.setdefault(key, {"started": first_run, "done": first_run and done})
            entry["missing"] = 0
            if not entry.get("info"):
                if queue is None:
                    queue = downloads_info()
                entry["info"] = queue.get(key)
            # Radarr and Sonarr can take a minute to list a torrent they just added.
            if not entry["info"] and not done and torrent["category"] and time.time() - torrent["added_on"] < 120:
                continue
            info = entry["info"] or torrent_info(torrent)
            title = full_title(info)
            details = [
                ("📦 Size", size(torrent["size"])),
                ("🎞 Quality", info.get("quality")),
                ("🔎 Source", info.get("source")),
                ("📄 Release", torrent["name"] if info["name"] != torrent["name"] else None),
            ]
            if done and not entry["done"]:
                entry.update(done=True, started=True)
                finished = torrent["completion_on"] if torrent["completion_on"] > 0 else time.time()
                took = max(finished - torrent["added_on"], 1)
                details[1:1] = [
                    ("⏱ Took", duration(took)),
                    ("🚀 Average speed", f"{size(torrent['size'] / took)}/s"),
                ]
                self.notify(notice("✅ DOWNLOAD FINISHED", title, requested_by(info), finished, details))
            elif not entry["started"]:
                entry["started"] = True
                self.notify(
                    notice("⬇️ DOWNLOAD STARTED", title, requested_by(info), torrent["added_on"], details)
                )
            if torrent["state"] == "stalledDL":
                details[:0] = [
                    ("📊 Status", "No data received for 30 minutes"),
                    ("📈 Progress", f"{torrent['progress']:.0%}"),
                ]
                stalled[key] = ("🐌 DOWNLOAD STALLED", title, requested_by(info), details, None)
        # qBittorrent lists torrents gradually while starting, so do not forget them at once.
        for key in [k for k in known if k not in current]:
            known[key]["missing"] = known[key].get("missing", 0) + 1
            if known[key]["missing"] > 20:
                del known[key]
        self.alert("stalled", stalled, after=1800)

    def check_history(self):
        groups, now = self.state["groups"], time.time()
        for app in INCLUDES:
            try:
                history = arr_history(app)
            except ServiceError as error:
                log(error)
                continue
            last = self.state.get(f"history_{app}")
            newest = max([last or 0] + [r["id"] for r in history])
            self.state[f"history_{app}"] = newest
            if last is None:
                continue
            for record in reversed(history):
                event = record["eventType"]
                if record["id"] <= last or event not in ("downloadFolderImported", "downloadFailed"):
                    continue
                if (record.get("data") or {}).get("message") == MARKED_FAILED:
                    continue  # "Try another release" already told everyone
                key = f"{event}:{record.get('downloadId') or app + str(record['id'])}"
                group = groups.setdefault(key, {"event": event, "records": []})
                group["updated"] = now
                group.pop("scanned", None)
                # Keep only what the message needs, so the state file stays small.
                group["records"].append(
                    {
                        "sourceTitle": record.get("sourceTitle"),
                        "date": record["date"],
                        "quality": record.get("quality"),
                        "reason": (record.get("data") or {}).get("message"),
                        "movie": pick(record.get("movie"), "title", "year", "tmdbId"),
                        "series": pick(record.get("series"), "title", "year", "tmdbId"),
                        "episode": pick(record.get("episode"), "seasonNumber", "episodeNumber"),
                        "path": (record.get("data") or {}).get("importedPath"),
                    }
                )
        for key in [k for k, g in groups.items() if now - g["updated"] >= GROUP_QUIET]:
            group = groups[key]
            records = group["records"]
            info, last = describe(records), records[-1]
            if group["event"] == "downloadFolderImported":
                try:
                    if self.announce_import(group, info, last):
                        del groups[key]
                except ServiceError as error:
                    log(error)
                    if now - group["updated"] > SCAN_WAIT:
                        self.send_import(info, last, None)
                        del groups[key]
                continue
            del groups[key]
            details = [
                ("⚠️ Reason", last["reason"]),
                ("🎞 Quality", info["quality"]),
                ("📄 Release", last["sourceTitle"]),
            ]
            self.notify(
                notice("❌ DOWNLOAD FAILED", full_title(info), requested_by(info), last["date"], details)
            )

    def announce_import(self, group, info, last):
        """Have Jellyfin scan, and announce the import once it can be played there.

        Returns False while still waiting. Jellyfin does not notice new files in Windows
        folders by itself.
        """
        now = time.time()
        if SERVER_URL:
            # People watch on the server: check_server announces it once the videos are there.
            self.state.setdefault("not_on_server", []).append(
                {
                    "info": info,
                    "last": last,
                    "who": requested_by(info),  # the request is closed by the time it is copied
                    "paths": [r["path"].partition("/downloads/")[2] for r in group["records"] if r.get("path")],
                }
            )
            try:
                api("Jellyfin", "/Library/Refresh", body={})
            except ServiceError as error:
                log(error)
            return True
        if "scanned" not in group:
            api("Jellyfin", "/Library/Refresh", body={})
            group["scanned"] = now
            return False
        jellyfin_id = find_in_jellyfin(info["type"], info["tmdb"], info["name"])
        if jellyfin_id and info["type"] == "tv":
            listed = jellyfin_episodes(jellyfin_id)
            wanted = {
                (r["episode"]["seasonNumber"], r["episode"]["episodeNumber"])
                for r in group["records"]
                if r["episode"]
            }
            if not wanted <= set(listed):
                jellyfin_id = None
            elif len(wanted) == 1:
                jellyfin_id = listed[wanted.pop()]
        if not jellyfin_id and now - group["scanned"] < SCAN_WAIT:
            return False
        self.send_import(info, last, jellyfin_id)
        return True

    def announce_on_server(self, files):
        """Say that an import can be watched once the server has every video of it."""
        waiting = []
        for entry in self.state.get("not_on_server", []):
            info, title = entry["info"], None
            here = {path: os.path.join(MEDIA_DIR, path) for path in entry["paths"]}
            if here and all(
                path in files and (not os.path.exists(place) or os.path.getsize(place) == files[path])
                for path, place in here.items()
            ):
                ready = True
            else:
                title = managed(info["type"], info["tmdb"]) if info["tmdb"] else None
                if not title:
                    continue  # deleted here before it was copied
                # Files can be renamed or replaced after the import, so then look at the whole title.
                changed = not here or not all(os.path.exists(place) for place in here.values())
                ready = changed and on_server(title, files)
            if ready:
                self.send_import(info, entry["last"], None, entry["who"])
            else:
                waiting.append(entry)
        self.state["not_on_server"] = waiting

    def send_import(self, info, last, jellyfin_id, server_for=None):
        """server_for: who asked for it, when it is the server that has it."""
        details = [("🎞 Quality", info["quality"]), ("📄 Release", last["sourceTitle"])]
        header, image, links = "🍿 READY TO WATCH", None, ""
        if server_for:
            details.append(("☁️ Server", "Has every video of this"))
        elif not jellyfin_id:
            header = "📥 ADDED TO THE LIBRARY"
            details.append(("⚠️ Status", "Jellyfin does not list it yet. See /library."))
        if info["tmdb"]:
            try:
                seerr = api("Seerr", f"/api/v1/{info['type']}/{info['tmdb']}")
                image = poster(seerr)
                if server_for:
                    seerr = seerr | {"mediaInfo": None}  # no link to Jellyfin on this PC
                links = "\n" + title_links(info["type"], info["tmdb"], seerr, jellyfin_id)
            except ServiceError as error:
                log(error)
        if jellyfin_id and not links:
            links = f'\n🔗 <a href="{escape(watch_link(jellyfin_id))}">▶️ Watch</a>'
        who, moment = (server_for, None) if server_for else (requested_by(info), last["date"])
        self.notify(notice(header, full_title(info), who, moment, details) + links, [], image)

    def check_imports(self):
        stuck = {}
        for app in INCLUDES:
            for key, group in arr_queue(app).items():
                record = group[0]
                state = record.get("trackedDownloadState")
                if state in ("importBlocked", "importFailed") or (
                    state == "importPending" and record.get("trackedDownloadStatus") != "ok"
                ):
                    info = describe(group)
                    reasons = {m for s in record.get("statusMessages") or [] for m in s["messages"]}
                    details = [
                        ("📊 Status", "Downloaded, but could not be added to the library"),
                        ("⚠️ Reason", "; ".join(sorted(reasons))[:300]),
                        ("📄 Release", record.get("title")),
                        ("🔧 Fix", f"{app} > Activity > Queue"),
                    ]
                    stuck[key] = ("⚠️ IMPORT FAILED", full_title(info), requested_by(info), details, None)
        self.alert("import", stuck, after=300)

    def check_searches(self):
        """Report approved requests that Radarr or Sonarr found no download for."""
        now = time.time()
        if DRIVE_ONLY or not RETRIED and now < self.next_search_check:
            return
        queued = [describe(group) for app in INCLUDES for group in arr_queue(app).values()]
        problems = {}
        for request in requests(100):
            problem = search_problem(request, queued)
            if not problem or problem["kind"] == "cancelled":
                continue
            info = api("Seerr", f"/api/v1/{request['type']}/{request['media']['tmdbId']}")
            name = info.get("title") or info.get("name") or "?"
            year = (info.get("releaseDate") or info.get("firstAirDate") or "")[:4]
            app = "Radarr" if request["type"] == "movie" else "Sonarr"
            details = [("📝 Requested", full_time(request["createdAt"])), ("📊 Status", problem["text"])]
            header, buttons = "⏳ NOT RELEASED YET", []
            if problem["kind"] == "unreleased":
                details.append(("🔎 Next", f"{app} downloads it once a release appears"))
            elif problem["kind"] == "unsent":
                header = "⚠️ REQUEST NOT SENT"
            else:
                header = "🔍 NO DOWNLOAD FOUND"
                details.append(("🔧 Fix", f"{app} > open the title > Interactive Search shows why"))
                buttons = [[("🔄 Search again", f"retry:{request['id']}")]]
            icon = "🎬" if request["type"] == "movie" else "📺"
            # A different kind of problem is a new alert, for example once a film is released.
            problems[f"{request['id']}:{problem['kind']}"] = (
                header, f"{icon} {titled(name, year)}", requester(request), details, None, buttons, poster(info)
            )
        for request_id in list(RETRIED):
            RETRIED.discard(request_id)
            self.state["alerts"][f"search:{request_id}:missing"] = {
                "since": now, "sent": False, "due": now + RETRY_WAIT
            }
        self.alert("search", problems, after=SEARCH_WAIT)
        self.next_search_check = now + SEARCH_CHECK

    def check_watching(self):
        """Tell when someone starts a movie or show. The next episodes are not announced."""
        now, first_run = time.time(), "watching" not in self.state
        seen = self.state.setdefault("watching", {})
        for session in now_playing():
            item, play = session["NowPlayingItem"], session.get("PlayState") or {}
            if item.get("Type") not in ("Movie", "Episode"):
                continue
            title_id = item.get("SeriesId") or item["Id"]
            key = f"{session.get('UserId')}:{title_id}"
            new = key not in seen
            seen[key] = now
            if not new or first_run:
                continue
            name = f"🎬 {titled(item['Name'], item.get('ProductionYear'))}"
            episode = None
            if item["Type"] == "Episode":
                name = f"📺 {item.get('SeriesName') or item['Name']}"
                numbers = (item.get("ParentIndexNumber"), item.get("IndexNumber"))
                episode = item["Name"]
                if None not in numbers:
                    episode = "S{:02}E{:02} – {}".format(*numbers, episode)
            position = play.get("PositionTicks") or 0
            part = position / item["RunTimeTicks"] if item.get("RunTimeTicks") else 0
            details = [
                ("🎞 Episode", episode),
                ("📱 Device", session.get("DeviceName")),
                ("📈 Continues from", f"{part:.0%}" if part >= 0.05 else None),
            ]
            text = notice("▶️ STARTED WATCHING", name, session.get("UserName") or "Unknown", now, details)
            text += f'\n🔗 <a href="{escape(watch_link(item["Id"]))}">Open in Jellyfin</a>'
            self.notify(text, [], self.watching_poster(item["Type"], title_id))
        for key in [k for k, last in seen.items() if now - last > WATCH_GAP]:
            del seen[key]

    def watching_poster(self, item_type, title_id):
        try:
            found = api("Jellyfin", "/Items", Ids=title_id, Fields="ProviderIds")["Items"]
            tmdb_id = provider_ids(found[0]).get("tmdb") if found else None
            if tmdb_id:
                return poster(api("Seerr", f"/api/v1/{'movie' if item_type == 'Movie' else 'tv'}/{tmdb_id}"))
        except ServiceError as error:
            log(error)
        return None

    def check_disk(self):
        free = shutil.disk_usage(MEDIA_DIR).free / 1024**3
        alerted = "disk:low" in self.state["alerts"]
        # Clear only once there is 10% more room, so it does not flip back and forth.
        low = free < LOW_DISK_GB * (1.1 if alerted else 1)
        details = [("📊 Free space", disk_line()), ("⚠️ Warning below", f"{LOW_DISK_GB:g} GB")]
        problem = ("💾 DISK ALMOST FULL", "🖥 Media drive", "System", details, None, [[LARGEST_BUTTON]])
        self.alert("disk", {"low": problem} if low else {}, after=0)

    def check_copies(self):
        for folder_id, copy in list(COPIES.items()):
            try:
                job = drive("job/status", jobid=copy["job"])
            except ServiceError as error:
                if "job not found" not in str(error):
                    raise
                job = {}
            if job.get("group") != copy["group"]:
                # rclone restarted and forgot the job. Files that are complete are skipped.
                copy["job"] = start_copy(copy["path"], copy["group"])
                continue
            if not job["finished"]:
                continue
            del COPIES[folder_id]
            title = drive_title(copy["path"])
            if not job["success"]:
                details = [("⚠️ Problem", (job.get("error") or "Unknown")[:300])]
                again = [[("🔁 Try again", f"copy:{folder_id}")]]
                self.notify(notice("❌ COPY FAILED", title, copy["who"], None, details), again)
                continue
            details = [("📦 Size", size(copy["size"])), ("⏱ Took", duration(time.time() - copy["since"]))]
            try:
                problem = add_to_library(copy["path"])
            except ServiceError as error:
                log(error)
                problem = str(error)
            buttons = []
            if problem:
                details.append(("⚠️ Not in Radarr or Sonarr", problem))
                buttons = [[("🔁 Try to add it again", f"adopt:{folder_id}")]]
            self.notify(notice("✅ COPIED FROM DRIVE", title, copy["who"], None, details), buttons)
            api("Jellyfin", "/Library/Refresh", body={})
        for path, who, problem in start_next():
            self.notify(notice("❌ NOT COPIED", drive_title(path), who, None, [("⚠️ Problem", problem)]))

    def check_drive(self):
        """On a server that does not download: offer to copy a requested title once it is on Drive."""
        now = time.time()
        if not DRIVE_ONLY or not DRIVE_FOLDER_ID or now < self.next_drive_check:
            return
        self.next_drive_check = now + DRIVE_CHECK
        wanted = {(r["type"], r["media"]["tmdbId"]): requester(r) for r in requests(100) if is_open(r)}
        seen, before = {}, self.state.get("drive", {})
        for folder_id, folder in (drive_folders() if wanted else {}).items():
            path, missing = folder["path"], not_copied(folder["files"])
            waiting = any(item["id"] == folder_id for item in QUEUE)
            if path.count("/") != 1 or folder_id in COPIES or waiting or not has_video(missing):
                continue
            place, name = path.split("/")
            kind = "movie" if place == "movies" else "tv"
            if path not in self.identified:
                self.identified[path] = (identify(kind, name) or {}).get("tmdbId")
            who = wanted.get((kind, self.identified[path]))
            if not who:
                continue
            # Wait until two looks in a row find the same files, so that a season is offered as a whole.
            entry = {"files": missing, "told": False}
            if (before.get(folder_id) or {}).get("files") == missing:
                entry = before[folder_id]
                if not entry["told"]:
                    entry["told"] = True
                    videos = sum(p.lower().endswith(VIDEOS) for p in missing)
                    details = [("📦 Size", f"{size(sum(missing.values()))}, {videos} video{'' if videos == 1 else 's'}")]
                    if any(num > HEAVY_FILE for num in missing.values()):
                        details.append(("⚠️ Warning", "Very large file. It may not play smoothly"))
                    buttons = [[("☁️ Copy to the server", f"copy:{folder_id}")]]
                    self.notify(notice("☁️ READY TO COPY", drive_title(path), who, None, details), buttons)
            seen[folder_id] = entry
        self.state["drive"] = seen

    def check_server(self):
        """On the PC that downloads: do what the server needs."""
        now = time.time()
        if not SERVER_URL or now < self.next_server_check:
            return
        self.next_server_check = now + SERVER_CHECK
        try:
            needs = server_state()
        except ServiceError as error:
            log(error)
            details = [("📊 Status", "Requests from the server are not fetched"), ("⚠️ Problem", str(error)[:200])]
            down = ("🔌 SERVER NOT REACHABLE", "☁️ Server", "System", details, "🔌 SERVER REACHABLE AGAIN")
            self.alert("link", {"server": down}, after=900)
            return
        self.alert("link", {}, after=900)
        # Before the requests, because a deleted title may have been requested again.
        self.follow_deletions(needs["deleted"])
        WANTED[:] = needs["wanted"]
        self.fetch_wanted(now)
        self.announce_on_server(needs["files"])
        self.offer_cleanup(needs["files"])

    def follow_deletions(self, orders):
        last = self.state.get("last_deletion")
        if last is None:
            # Whatever was deleted before this PC was connected is not its business.
            self.state["last_deletion"] = max([o["id"] for o in orders], default=0)
            return
        for order in sorted(orders, key=lambda o: o["id"]):
            if order["id"] <= last:
                continue
            title = managed(order["kind"], order["tmdb"])
            others = other_files(title) if title else []
            if others:
                details = [
                    ("📁 Other files in the folder", f"{len(others)}, such as {others[0]}"),
                    ("🔎 Next", "Move them away if you need them, then delete the title here"),
                ]
                buttons = [[("🗑 Delete on this PC", f"delete:{order['kind']}:{order['tmdb']}")]]
                text = notice("🏠 NOT DELETED ON THIS PC YET", order["name"], order["who"], None, details)
                self.notify(text, buttons)
            elif title:
                log("delete", order["kind"], order["tmdb"], "because the server did")
                self.notify(delete_title(order["kind"], order["tmdb"], order["who"]))
            else:
                self.notify(notice("🏠 NOTHING TO DELETE ON THIS PC", order["name"], order["who"], None))
            self.state["last_deletion"] = order["id"]

    def fetch_wanted(self, now):
        """Start a download for each new request, once: a title deleted here later stays deleted."""
        fetched = self.state.setdefault("fetched", [])
        failed = self.state.setdefault("not_fetched", {})
        for wanted in WANTED:
            key = request_key(wanted)
            if key in fetched or now < self.fetch_after.get(key, 0):
                continue
            icon = "🎬" if wanted["kind"] == "movie" else "📺"
            try:
                name = fetch_title(wanted)
            except ServiceError as error:
                log(error)
                self.fetch_after[key] = now + FETCH_RETRY
                failed[key] = [f"{icon} TMDB {wanted['tmdb']}", wanted["who"], str(error)[:300]]
                continue
            fetched.append(key)
            seasons = ", ".join(map(str, wanted["seasons"])) or None
            details = [("📌 Seasons", seasons), ("🔎 Next", "Radarr or Sonarr looks for a download")]
            self.notify(notice("🏠 REQUEST FROM THE SERVER", f"{icon} {name}", wanted["who"], None, details))
        still = {request_key(w) for w in WANTED} - set(fetched)
        self.state["not_fetched"] = failed = {k: v for k, v in failed.items() if k in still}
        problems = {
            key: ("⚠️ REQUEST NOT FETCHED", title, who, [("⚠️ Problem", text), ("🔎 Next", "Trying again")], None)
            for key, (title, who, text) in failed.items()
        }
        self.alert("fetch", problems, after=0)

        queued = [describe(group) for app in INCLUDES for group in arr_queue(app).values()]
        missing = {}
        for wanted in WANTED:
            if request_key(wanted) not in fetched:
                continue
            problem = search_problem(as_request(wanted), queued)
            if problem and problem["kind"] == "missing":
                title = managed(wanted["kind"], wanted["tmdb"])
                name = f"{'🎬' if wanted['kind'] == 'movie' else '📺'} {titled(title['title'], title.get('year'))}"
                app = "Radarr" if wanted["kind"] == "movie" else "Sonarr"
                details = [
                    ("📊 Status", problem["text"]),
                    ("🔧 Fix", f"{app} on this PC > open the title > Interactive Search shows why"),
                ]
                missing[request_key(wanted)] = ("🔍 NO DOWNLOAD FOUND", name, wanted["who"], details, None)
        self.alert("wanted", missing, after=SEARCH_WAIT)

    def offer_cleanup(self, files):
        """Say once when the server has everything of a title, so it can be deleted here."""
        offered = self.state.setdefault("offered", {})
        present = {}
        for app, route, kind in (("Radarr", "movie", "movie"), ("Sonarr", "series", "tv")):
            for title in api(app, f"/api/v3/{route}"):
                if not title.get("tmdbId") or not on_server(title, files):
                    continue
                key = f"{kind}:{title['tmdbId']}"
                present[key] = len([p for p in media_files(title) if p.lower().endswith(VIDEOS)])
                if offered.get(key) == present[key]:
                    continue
                hashes = set(title_torrents(kind, title))
                if any(t["progress"] < 1 for t in torrents() if t["hash"] in hashes):
                    del present[key]
                    continue
                name = f"{'🎬' if kind == 'movie' else '📺'} {titled(title['title'], title.get('year'))}"
                details = [("📦 Size here", size(disk_size(title))), ("☁️ Server", "Has every video and keeps it")]
                buttons = [[("🗑 Delete on this PC", f"delete:{key}")]]
                self.notify(notice("✅ THE SERVER HAS THIS", name, "System", None, details), buttons)
        self.state["offered"] = present

    def heartbeat(self):
        if not HEALTHCHECK_URL or time.time() < self.next_heartbeat:
            return
        self.next_heartbeat = time.time() + HEARTBEAT
        try:
            fetch(HEALTHCHECK_URL, timeout=10)
        except Exception as error:
            # The address is a secret and some errors repeat it, so log only the kind.
            log("heartbeat failed:", getattr(error, "code", type(error).__name__))

    def run(self):
        while True:
            self.poll()
            self.heartbeat()
            try:
                self.save()
                self.flush()
            except Exception as error:
                log("sending notifications:", error)
            time.sleep(POLL_SECONDS)


def pick(source, *keys):
    return {k: source.get(k) for k in keys} if source else None


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("Set TELEGRAM_TOKEN in .env")
    if CHAT_IDS:
        threading.Thread(target=Monitor().run, daemon=True).start()
        threading.Thread(target=keep_lists_live, daemon=True).start()
        if DRIVE_ONLY:
            server = ThreadingHTTPServer(("", SERVER_PORT), ServerHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()
    else:
        log("TELEGRAM_CHAT_ID is empty: send /start to the bot to get your chat ID")
    listen()
