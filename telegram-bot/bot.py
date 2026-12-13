"""Telegram bot for the media stack: sends notifications and answers status commands.

The only changes it makes are creating, approving and declining Seerr requests, and only
for admins. Standard library only.
"""

import json
import os
import shutil
import threading
import time
import traceback
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote, urlencode

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
CHAT_IDS = {c.strip() for c in os.environ.get("TELEGRAM_CHAT_ID", "").split(",") if c.strip()}
# Who may approve and request. By default, the people whose private chat is allowed above.
ADMIN_IDS = {
    i.strip() for i in os.environ.get("TELEGRAM_ADMIN_IDS", "").split(",") if i.strip()
} or CHAT_IDS
LAN_IP = os.environ.get("LAN_IP", "localhost")
LOW_DISK_GB = float(os.environ.get("LOW_DISK_GB") or 50)
MEDIA_DIR = "/media"
STATE_FILE = "/state/state.json"

POLL_SECONDS = 30
BOOT_GRACE = 180  # how long services get to come up before the start message is sent
OFFLINE_AFTER = 300  # a gap this long between polls means the PC was off or asleep
GROUP_QUIET = 60  # wait for the rest of a season before announcing it
MAX_ROWS = 10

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


def log(*args):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *args, flush=True)


# --- HTTP ---------------------------------------------------------------------


def fetch(url, headers=None, body=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(headers or {})
    if data:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def api(service, path, body=None, **params):
    """GET, or POST when there is a body."""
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
        return json.loads(fetch(SERVICES[service][0] + path + query, headers, body))
    except Exception as error:
        raise ServiceError(f"{service}: {error}") from error


class ServiceError(Exception):
    pass


def telegram(method, http_timeout=15, **body):
    raw = fetch(f"https://api.telegram.org/bot{TOKEN}/{method}", body=body, timeout=http_timeout)
    return json.loads(raw)["result"]


def message_body(text, buttons):
    """buttons: rows of (label, callback data)."""
    return {
        "text": text,
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
        "reply_markup": {
            "inline_keyboard": [
                [{"text": label, "callback_data": data} for label, data in row] for row in buttons
            ]
        },
    }


def send(chat_id, text, buttons=()):
    telegram("sendMessage", chat_id=chat_id, **message_body(text, buttons))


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


def requested_by(info):
    """Who asked for a download, by matching its title and seasons with Seerr's requests."""
    if not info.get("tmdb"):
        return "Not from a request"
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
    if info["type"] == "tv":
        wanted = set(info["seasons"])
        matches = [m for m in matches if wanted & {s["seasonNumber"] for s in m["seasons"]}]
    return ", ".join(sorted({requester(m) for m in matches})) or "Not from a request"


def torrents():
    return api("qBittorrent", "/api/v2/torrents/info")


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


def request_notice(request, handled_by=None):
    """Message and buttons for one request, matching its current status.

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
            ("🎭 Genres", ", ".join(g["name"] for g in info.get("genres") or [])),
            ("⭐ Rating", f"{info['voteAverage']:.1f}/10" if info.get("voteAverage") else None),
            ("🎞 Runtime", duration(info["runtime"] * 60) if info.get("runtime") else None),
            ("📊 Status", "Waiting for approval" if status == 1 else REQUEST_STATUS.get(status, "?").capitalize()),
            ("🛡 Handled by", f"{handled_by}, {full_time()}" if handled_by else None),
        ],
    )
    return text, [decision_buttons(request["id"])] if status == 1 else []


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
    """Details of one search result, with buttons for whatever can be requested."""
    info = api("Seerr", f"/api/v1/{kind}/{tmdb_id}")
    name = info.get("title") or info.get("name") or "?"
    year = (info.get("releaseDate") or info.get("firstAirDate") or "")[:4]
    status = (info.get("mediaInfo") or {}).get("status")
    overview = info.get("overview") or ""
    if len(overview) > 300:
        overview = overview[:300] + "…"
    icon = "🎬" if kind == "movie" else "📺"
    text = f"{icon} {bold(titled(name, year))}\n{MEDIA_STATUS.get(status, '➕ not in library')}"
    if overview:
        text += f"\n\n{escape(overview)}"
    if status == 6:
        return text, []
    if kind == "movie":
        can_request = status in (None, 1, 7)
        return text, [[("➕ Request this movie", f"request:movie:{tmdb_id}")]] if can_request else []
    seasons = open_seasons(info)
    if not seasons:
        return text, []
    # Telegram allows 100 buttons per message, so very long shows list the latest seasons.
    buttons = chunks([(f"Season {n}", f"request:tv:{tmdb_id}:{n}") for n in seasons[-90:]], 3)
    if len(seasons) > 1:
        buttons.append([(f"➕ All {len(seasons)} seasons", f"request:tv:{tmdb_id}:all")])
    return text + "\n\nChoose a season to request:", buttons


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
    with open("/proc/uptime") as file:
        lines.append(f"⏱ Uptime: {duration(float(file.read().split()[0]))}")
    lines.append(f"💾 Disk: {disk_line()}")

    def downloads():
        active = [t for t in torrents() if t["progress"] < 1]
        return f"⬇️ Downloading: {len(active)} ({size(sum(t['dlspeed'] for t in active))}/s)"

    def pending():
        return f"📝 Pending requests: {api('Seerr', '/api/v1/request/count')['pending']}"

    def watching():
        return f"▶️ Watching now: {len(now_playing())}"

    for part in (downloads, pending, watching):
        try:
            lines.append(part())
        except ServiceError as error:
            log(error)
    return "\n".join(lines) + checked()


def checked():
    return f"\n\n🕒 {full_time()}"


def cmd_downloading(_):
    active = sorted((t for t in torrents() if t["progress"] < 1), key=lambda t: -t["progress"])
    if not active:
        return "Nothing is downloading."
    known = downloads_info()
    items = []
    for torrent in active:
        filled = int(torrent["progress"] * 10)
        state = torrent["state"].lower()
        if "meta" in state:
            detail = "fetching torrent info"
        elif "stopped" in state or "paused" in state:
            detail = "paused"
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
            f"{bold(full_title(info))}\n"
            f"{'▓' * filled}{'░' * (10 - filled)} {torrent['progress']:.0%} "
            f"of {size(torrent['size'])}{quality}\n🚀 {detail}\n"
            f"👤 {escape(requested_by(info))} · 🕒 {short_time(torrent['added_on'])}\n"
        )
    return f"⬇️ {bold(f'Downloading ({len(active)})')}\n\n" + rows(items)


MEDIA_STATUS = {
    2: "📝 waiting for approval",
    3: "⏳ requested, not available yet",
    4: "🟡 partly available",
    5: "✅ available",
    6: "🚫 blocked",
}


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
        items.append(f'{number}. {icon} <a href="{escape(link)}">{escape(titled(name, year))}</a> – {status}')
    return "\n".join(items) + "\n\nTap a number for details and to request.", chunks(buttons, 4)


REQUEST_STATUS = {1: "pending", 2: "approved", 3: "declined", 4: "failed", 5: "completed"}


def cmd_requests(_):
    latest = requests(8)
    if not latest:
        return "No requests yet."
    items, buttons = [], []
    for number, request in enumerate(latest, 1):
        if request["status"] == 1:
            buttons.append(decision_buttons(request["id"], f" {number}"))
        status = REQUEST_STATUS.get(request["status"], "?")
        items.append(
            f"{number}. {request_line(request)}\n👤 {escape(requester(request))} · "
            f"🕒 {short_time(request['createdAt'])}\n📊 {status.capitalize()}"
        )
    return "📝 " + bold("Recent requests") + "\n\n" + "\n\n".join(items), buttons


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
    items = []
    for group in latest[:MAX_ROWS]:
        info = describe(group)
        items.append(
            f"{bold(full_title(info))}\n👤 {escape(requested_by(info))} · "
            f"🕒 {short_time(group[0]['date'])} · {escape(info['quality'] or '?')}"
        )
    return "🍿 " + bold("Recently added") + "\n\n" + "\n\n".join(items)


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
    items, total = [], 0

    def add(icon, media, lines):
        if media.get("profileId") not in profiles:
            lines.append("⚠️ Bazarr is not searching: no language profile with Vietnamese")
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
    return f"💬 {bold(f'Missing Vietnamese subtitles ({total})')}\n\n" + rows(items) + checked()


def cmd_disk(_):
    return f"💾 {disk_line()}" + checked()


def cmd_health(_):
    lines = [f"{'🟢' if ok else '🔴'} {name}" for name, ok in check_services().items()]
    warnings = []
    for app, path in (("Radarr", "/api/v3"), ("Sonarr", "/api/v3"), ("Prowlarr", "/api/v1")):
        try:
            warnings += [f"⚠️ {app}: {escape(w['message'][:200])}" for w in api(app, path + "/health")]
        except ServiceError as error:
            warnings.append("⚠️ " + escape(str(error)))
    return "\n".join(lines) + ("\n\n" + rows(warnings) if warnings else "") + checked()


def cmd_help(_):
    return "\n".join(f"/{name} – {text}" for name, (_, text) in COMMANDS.items())


COMMANDS = {
    "status": (cmd_status, "Server overview"),
    "downloading": (cmd_downloading, "Active downloads, progress and time left"),
    "search": (cmd_search, "Find and request a title: /search dune"),
    "requests": (cmd_requests, "Recent requests and their status"),
    "recent": (cmd_recent, "Recently added, ready to watch"),
    "upcoming": (cmd_upcoming, "Releases in the next 14 days"),
    "watching": (cmd_watching, "Who is watching what on Jellyfin"),
    "subtitles": (cmd_subtitles, "Titles missing Vietnamese subtitles"),
    "disk": (cmd_disk, "Free disk space"),
    "health": (cmd_health, "Each service and its warnings"),
    "help": (cmd_help, "List of commands"),
}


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
    send(chat_id, *reply)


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

    def edit(text, buttons):
        try:
            telegram(
                "editMessageText",
                chat_id=chat_id,
                message_id=message["message_id"],
                **message_body(text, buttons),
            )
        except urllib.error.HTTPError as error:
            # Telegram answers 400 when the message already looks like this.
            if error.code != 400:
                raise
            log("message not edited:", error)

    if action == "pick":
        send(chat_id, *title_card(*args))
        return None
    if str(user["id"]) not in ADMIN_IDS:
        return f"You do not have permission to do this. Your user ID: {user['id']}"
    who = user.get("first_name") or str(user["id"])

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
        elif not title_card(kind, tmdb_id)[1]:
            edit(*title_card(kind, tmdb_id))
            return "Already requested."
        api("Seerr", "/api/v1/request", body=body)
        log("request", kind, tmdb_id, body.get("seasons", ""), "by user", user["id"])
        text, buttons = title_card(kind, tmdb_id)
        edit(f"{text}\n\n✅ Requested: {label}\n👤 {escape(who)}\n🕒 {full_time()}", buttons)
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

    def save(self):
        with open(STATE_FILE + ".tmp", "w") as file:
            json.dump(self.state, file)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

    def notify(self, text, buttons=()):
        self.state["outbox"] += [[chat, text, buttons] for chat in sorted(CHAT_IDS)]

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
        everything wrong now.
        """
        alerts, now = self.state["alerts"], time.time()
        for key, (header, title, user, details, recovery) in active.items():
            entry = alerts.setdefault(f"{prefix}:{key}", {"since": now, "sent": False})
            if not entry["sent"] and now - entry["since"] >= after:
                self.notify(notice(header, title, user, entry["since"], details))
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
            self.check_disk,
        ):
            try:
                step()
            except ServiceError as error:
                log(error)
            except Exception:
                log(traceback.format_exc())

    def check_power(self):
        state, now = self.state, time.time()
        with open("/proc/sys/kernel/random/boot_id") as file:
            boot_id = file.read().strip()
        gap = now - state.get("last_seen", now)
        rebooted = state.get("boot_id") != boot_id
        if rebooted or gap > OFFLINE_AFTER:
            state["starting"] = {"since": now, "gap": gap, "rebooted": rebooted}
            # Time spent switched off must not count towards unsent alerts.
            state["alerts"] = {k: v for k, v in state["alerts"].items() if v["sent"]}
        state.update(boot_id=boot_id, last_seen=now)

        up = check_services()
        down = [name for name, ok in up.items() if not ok]
        starting = state.get("starting")
        if starting:
            if down and now - starting["since"] < BOOT_GRACE:
                return
            moment = starting["since"]
            if starting["rebooted"]:
                with open("/proc/uptime") as file:
                    moment = now - float(file.read().split()[0])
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
                key = f"{event}:{record.get('downloadId') or app + str(record['id'])}"
                group = groups.setdefault(key, {"event": event, "records": []})
                group["updated"] = now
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
                    }
                )
        for key in [k for k, g in groups.items() if now - g["updated"] >= GROUP_QUIET]:
            group = groups.pop(key)
            records = group["records"]
            info, last = describe(records), records[-1]
            details = [("🎞 Quality", info["quality"]), ("📄 Release", last["sourceTitle"])]
            if group["event"] == "downloadFailed":
                header = "❌ DOWNLOAD FAILED"
                details.insert(0, ("⚠️ Reason", last["reason"]))
            else:
                header = "🍿 READY TO WATCH"
                details.append(("▶️ Watch", f"http://{LAN_IP}:8096"))
            self.notify(notice(header, full_title(info), requested_by(info), last["date"], details))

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

    def check_disk(self):
        free = shutil.disk_usage(MEDIA_DIR).free / 1024**3
        alerted = "disk:low" in self.state["alerts"]
        # Clear only once there is 10% more room, so it does not flip back and forth.
        low = free < LOW_DISK_GB * (1.1 if alerted else 1)
        details = [("📊 Free space", disk_line()), ("⚠️ Warning below", f"{LOW_DISK_GB:g} GB")]
        problem = ("💾 DISK ALMOST FULL", "🖥 Media drive", "System", details, None)
        self.alert("disk", {"low": problem} if low else {}, after=0)

    def run(self):
        while True:
            self.poll()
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
    else:
        log("TELEGRAM_CHAT_ID is empty: send /start to the bot to get your chat ID")
    listen()
