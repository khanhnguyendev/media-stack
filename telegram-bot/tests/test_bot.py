"""Tests for the Telegram bot. They use made-up data and never contact a real service.

Run from the repository folder:
  docker run --rm -v "./telegram-bot:/app:ro" python:3.14-alpine python -B -m unittest discover -s /app/tests
"""

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot

ADMIN, GUEST = 1, 2
HASH = "a" * 40
MOVIE = {"title": "Example Movie", "year": 2020, "tmdbId": 100}
SERIES = {"title": "Example Show", "year": 2010, "tmdbId": 200}


class FakeServices:
    """Stands in for bot.api() and bot.telegram(), and records every change."""

    def __init__(self):
        self.calls = []  # (service, method, path, body or form, params)
        self.messages = []  # (Telegram method, arguments)
        self.broken = set()  # (service, method) pairs that fail
        self.torrents = []
        self.queue = {"Radarr": [], "Sonarr": []}
        self.history = {"Radarr": [], "Sonarr": []}
        self.movies, self.series, self.episodes = [], [], []
        self.requests = []
        self.media = {}  # (kind, TMDB ID) -> Seerr mediaInfo
        self.jellyfin = []
        self.sessions = []
        self.limit = 0
        self.drive_items = []
        self.jobs = {}
        self.copied = []  # source folders
        self.lookup = []

    def api(self, service, path, body=None, method=None, form=None, **params):
        method = method or ("GET" if body is None and form is None else "POST")
        if (service, method) in self.broken:
            raise bot.ServiceError(f"{service}: broken")
        if method != "GET":
            self.calls.append((service, method, path, form if body is None else body, params))
            return self.change(service, path, form, params, method)
        return self.read(service, path, params)

    def change(self, service, path, form, params, method):
        if path == "/api/v2/transfer/setDownloadLimit":
            self.limit = form["limit"]
        if path in ("/api/v2/torrents/stop", "/api/v2/torrents/start"):
            for torrent in self.torrents:
                if torrent["hash"] == form["hashes"]:
                    torrent["state"] = "stoppedDL" if path.endswith("stop") else "downloading"
        if method == "DELETE" and path.startswith("/api/v3/movie/") and path.split("/")[-1].isdigit():
            self.movies = []

    def read(self, service, path, params):
        if service in ("Radarr", "Sonarr"):
            if path.endswith("/lookup"):
                return self.lookup
            if path == "/api/v3/rootfolder":
                return [{"path": "/downloads/movies" if service == "Radarr" else "/downloads/tvshows"}]
            if path == "/api/v3/qualityprofile":
                return [{"id": 1, "name": "Any"}, {"id": 4, "name": "HD-1080p"}]
            if path == "/api/v3/queue":
                return {"records": self.queue[service]}
            if path == "/api/v3/history":
                return {"records": self.history[service]}
            if path in ("/api/v3/history/movie", "/api/v3/history/series"):
                return self.history[service]
            if path == "/api/v3/movie":
                return [m for m in self.movies if str(m["tmdbId"]) == str(params.get("tmdbId", m["tmdbId"]))]
            if path == "/api/v3/series":
                return self.series
            if path == "/api/v3/episode":
                return self.episodes
        if service == "qBittorrent":
            return {"dl_rate_limit": self.limit} if path.endswith("transfer/info") else self.torrents
        if service == "Jellyfin" and path == "/Items":
            items = self.jellyfin
            if "Ids" in params:
                items = [i for i in items if i["Id"] == params["Ids"]]
            return {"Items": items, "TotalRecordCount": len(items)}
        if service == "Jellyfin" and path == "/Sessions":
            return self.sessions
        if service == "Seerr":
            if path == "/api/v1/request":
                return {"results": self.requests}
            if path.startswith("/api/v1/request/"):
                return next(r for r in self.requests if r["id"] == int(path.split("/")[-1]))
            if path == "/api/v1/search":
                return {"results": [{"mediaType": "movie", "id": 100, "title": "Example <Movie>"}]}
            if path.startswith("/api/v1/genres/"):
                return []
            kind, tmdb_id = path.split("/")[-2:]
            info = {"title": "Example Movie", "releaseDate": "2020-01-01", "mediaInfo": self.media.get((kind, tmdb_id))}
            if kind == "tv":
                info = {"name": "Example Show", "firstAirDate": "2010-01-01", "mediaInfo": self.media.get((kind, tmdb_id))}
                info["seasons"] = [{"seasonNumber": n, "episodeCount": 10} for n in (0, 1, 2)]
            return info
        raise AssertionError(f"unexpected request: {service} {path}")

    def drive(self, command, **body):
        if command == "operations/list":
            depth = body["remote"].count("/") + 1 if body["remote"] else 0
            inside = [i for i in self.drive_items if i["Path"].startswith(body["remote"] + "/" if depth else "")]
            return {"list": [i for i in inside if depth or "/" not in i["Path"]]}
        if command == "sync/copy":
            self.copied.append(body["srcFs"])
            job = len(self.copied)
            self.jobs[job] = {"group": body["_group"], "finished": False, "success": False}
            return {"jobid": job}
        if command == "job/status":
            if body["jobid"] not in self.jobs:
                raise bot.ServiceError("Google Drive: job not found")
            return self.jobs[body["jobid"]]
        if command == "core/stats":
            file = {"name": "Season 01/<a>.mkv", "size": 80, "percentage": 63, "speedAvg": 7}
            return {
                "bytes": 50, "totalBytes": 100, "speed": 10, "eta": 60,
                "transfers": 1, "totalTransfers": 3, "transferring": [file, {"name": "b.mkv", "size": 5}],
            }  # fmt: skip
        raise AssertionError(f"unexpected Drive command: {command}")

    def telegram(self, method, http_timeout=15, **body):
        self.messages.append((method, body))
        return {"message_id": 9}

    def changes(self, service=None):
        return [(m, p) for s, m, p, _, _ in self.calls if service in (None, s)]


def drive_item(path, num=None):
    name = path.split("/")[-1]
    return {"Path": path, "Name": name, "IsDir": num is None, "Size": num or -1, "ID": "id-" + path.replace("/", "-").replace(" ", "")}


def torrent(**changes):
    base = {
        "hash": HASH, "name": "Example.Movie.2020", "progress": 0.5, "state": "downloading", "dlspeed": 1024**2,
        "eta": 60, "size": 1024**3, "added_on": 1000, "completion_on": -1, "category": "radarr",
    }  # fmt: skip
    return base | changes


def movie_record(**changes):
    quality = {"quality": {"name": "Bluray-1080p"}}
    return {"id": 7, "movieId": 5, "downloadId": HASH.upper(), "movie": MOVIE, "quality": quality} | changes


def show_record(episode, **changes):
    numbers = {"seasonNumber": 1, "episodeNumber": episode}
    base = {"id": episode, "seriesId": 6, "episodeId": 60 + episode, "downloadId": HASH.upper()}
    return base | {"series": SERIES, "episode": numbers} | changes


def seerr_request(**changes):
    base = {
        "id": 11, "type": "movie", "status": 2, "createdAt": "2020-01-01T00:00:00Z", "seasons": [],
        "media": {"tmdbId": 100, "status": 3}, "requestedBy": {"displayName": "Alex"},
    }  # fmt: skip
    return base | changes


class BotTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeServices()
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.patch(
            api=self.fake.api,
            telegram=self.fake.telegram,
            fetch=mock.Mock(side_effect=AssertionError("the tests must not use the network")),
            log=lambda *args: None,
            check_services=lambda: dict.fromkeys(bot.SERVICES, True),
            uptime=lambda: 3600.0,
            boot_id=lambda: "boot-1",
            CHAT_IDS={"1", "2"},
            ADMIN_IDS={"1"},
            LAN_IP="192.0.2.1",
            MEDIA_DIR=self.folder.name,
            STATE_FILE=os.path.join(self.folder.name, "state.json"),
            LOW_DISK_GB=0,
            HEALTHCHECK_URL="",
            GENRES={},
            RETRIED=set(),
            COPIES={},
            QUEUE=[],
            LIVE={},
            DELETED=[],
            WANTED=[],
            DRIVE_ONLY=False,
            SERVER_URL="",
            DRIVE_FOLDER_ID="root",
            drive=self.fake.drive,
        )
        sleep = mock.patch.object(bot.time, "sleep")
        sleep.start()
        self.addCleanup(sleep.stop)

    def patch(self, **values):
        for name, value in values.items():
            patcher = mock.patch.object(bot, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def press(self, data, user=ADMIN):
        """Press a button. Returns the text of the pop-up."""
        self.assertLessEqual(len(data.encode()), 64, "Telegram refuses longer button data")
        message = {"chat": {"id": 1}, "message_id": 9}
        bot.handle_button({"id": "q", "data": data, "from": {"id": user, "first_name": "Alex"}, "message": message})
        method, answer = self.fake.messages.pop()
        self.assertEqual(method, "answerCallbackQuery")
        return answer["text"]

    def last(self):
        return self.fake.messages[-1][1]

    def button(self, label):
        """The data of a button in the newest message that has one with this label."""
        for _, body in reversed(self.fake.messages):
            for row in body.get("reply_markup", {}).get("inline_keyboard", []):
                for button in row:
                    if label in button["text"]:
                        return button["callback_data"]
        self.fail(f"no button {label!r}")

    def command(self, text, chat=1):
        bot.handle({"chat": {"id": chat}, "text": text})


class FormattingTest(BotTest):
    def test_size(self):
        self.assertEqual(bot.size(512), "512 B")
        self.assertEqual(bot.size(1.5 * 1024**3), "1.5 GB")
        self.assertEqual(bot.size(2 * 1024**4), "2.00 TB")

    def test_duration(self):
        self.assertEqual(bot.duration(30), "under 1m")
        self.assertEqual(bot.duration(3660), "1h 1m")
        self.assertEqual(bot.duration(90000), "1d 1h")

    def test_episodes(self):
        self.assertEqual(bot.episode_label([show_record(2), show_record(1)]), "S01 E01, E02")
        self.assertEqual(bot.episode_label([show_record(n) for n in range(1, 10)]), "S01 (9 episodes)")
        self.assertEqual(bot.number_ranges([7, 1, 2, 3]), "E01–E03, E07")

    def test_notice_escapes_html_and_skips_empty_details(self):
        text = bot.notice("NEW", "<Title>", "A&B", 0, [("Quality", None), ("Size", "1 GB")])
        self.assertIn("&lt;Title&gt;", text)
        self.assertIn("A&amp;B", text)
        self.assertNotIn("Quality", text)


class AccessTest(BotTest):
    def test_unknown_chat_is_ignored(self):
        self.command("/status", chat=99)
        self.assertEqual(self.fake.messages, [])

    def test_setup_only_reveals_the_chat_id(self):
        self.patch(CHAT_IDS=set())
        self.command("/status", chat=99)
        self.assertEqual(self.fake.messages, [])
        self.command("/start", chat=99)
        self.assertIn("99", self.last()["text"])

    def test_guests_cannot_change_anything(self):
        self.fake.torrents, self.fake.requests = [torrent()], [seerr_request(status=1)]
        self.fake.movies = [{"id": 5, "sizeOnDisk": 1, **MOVIE}]
        now = int(time.time())
        for data in (
            "approve:11", "decline:11", "retry:11", "scan", "subtitles:movies:5", "request:movie:100",
            f"stop:{HASH}", f"start:{HASH}", f"cancel:{HASH}", f"drop:{HASH}:{now}", f"swap:{HASH}:{now}",
            "limit:2", "delete:movie:100", f"erase:movie:100:{now}",
        ):  # fmt: skip
            with self.subTest(data):
                self.assertIn("permission", self.press(data, GUEST))
        self.assertEqual(self.fake.calls, [])

    def test_broken_service_is_reported(self):
        self.fake.broken.add(("qBittorrent", "GET"))
        self.command("/downloading")
        self.assertIn("Could not get data", self.last()["text"])


class RequestTest(BotTest):
    def test_search_and_request(self):
        self.command("/search example")
        self.assertIn("Example &lt;Movie&gt;", self.last()["text"])
        self.press(self.button("1"))
        self.press(self.button("Request this movie"))
        self.assertEqual(self.fake.calls[0][:4], ("Seerr", "POST", "/api/v1/request", {"mediaType": "movie", "mediaId": 100}))

    def test_movie_is_not_requested_twice(self):
        # It is in Radarr, so the card still has a Delete button.
        self.fake.media["movie", "100"] = {"id": 3, "status": 3}
        self.fake.movies = [{"id": 5, **MOVIE}]
        self.assertEqual(self.press("request:movie:100"), "Already requested.")
        self.assertEqual(self.fake.calls, [])

    def test_only_open_seasons_are_requested(self):
        self.fake.media["tv", "200"] = {"id": 3, "status": 4, "seasons": [{"seasonNumber": 1, "status": 5}]}
        self.press("request:tv:200:all")
        self.assertEqual(self.fake.calls[0][3]["seasons"], [2])

    def test_approve(self):
        self.fake.requests = [seerr_request(status=1)]
        self.press("approve:11")
        self.assertEqual(self.fake.changes(), [("POST", "/api/v1/request/11/approve")])
        self.fake.requests[0]["status"] = 2
        self.assertIn("already handled", self.press("approve:11"))
        self.assertEqual(len(self.fake.calls), 1)


class SearchProblemTest(BotTest):
    def problem(self, request=None, queued=()):
        return bot.search_problem(request or seerr_request(), queued)

    def movie(self, **changes):
        self.fake.movies = [{"id": 5, "hasFile": False, "isAvailable": True, "monitored": True, **MOVIE, **changes}]

    def show(self, **stats):
        self.fake.series = [{"id": 6, "seasons": [{"seasonNumber": 1, "statistics": stats}], **SERIES}]
        return seerr_request(type="tv", media={"tmdbId": 200, "status": 3}, seasons=[{"seasonNumber": 1}])

    def test_movie(self):
        self.assertEqual(self.problem()["kind"], "unsent")
        self.movie()
        self.assertEqual(self.problem()["kind"], "missing")
        self.assertIsNone(self.problem(queued=[bot.describe([movie_record()])]))
        self.movie(hasFile=True)
        self.assertIsNone(self.problem())
        self.movie(isAvailable=False, digitalRelease="2999-01-01T00:00:00Z")
        self.assertIn("01 Jan 2999", self.problem()["text"])

    def test_season(self):
        self.assertEqual(self.problem(self.show(episodeCount=10, episodeFileCount=0))["kind"], "missing")
        self.assertIsNone(self.problem(self.show(episodeCount=10, episodeFileCount=3)))
        self.fake.episodes = [{"id": 61, "seasonNumber": 1, "monitored": True, "airDateUtc": "2999-01-01T00:00:00Z"}]
        self.assertEqual(self.problem(self.show(episodeCount=0))["kind"], "unreleased")

    def test_search_again_after_cancelling(self):
        self.movie(monitored=False)
        self.fake.requests = [seerr_request()]
        self.command("/requests")
        self.assertIn("Cancelled, not searching", self.last()["text"])
        self.press(self.button("Search again"))
        self.assertEqual(self.fake.changes(), [("PUT", "/api/v3/movie/editor"), ("POST", "/api/v3/command")])
        self.assertEqual(self.fake.calls[0][3], {"movieIds": [5], "monitored": True})

    def test_search_again_for_a_cancelled_season(self):
        self.fake.requests = [self.show(episodeCount=0)]
        self.fake.episodes = [{"id": 61, "seasonNumber": 1, "monitored": False, "airDateUtc": "2010-01-01T00:00:00Z"}]
        self.press("retry:11")
        self.assertEqual(self.fake.calls[0][3], {"episodeIds": [61], "monitored": True})
        self.assertEqual(self.fake.calls[1][3]["name"], "SeasonSearch")

    def test_fresh_request_is_still_searching(self):
        self.movie()
        self.fake.requests = [seerr_request(createdAt=bot.local().isoformat())]
        self.command("/requests")
        self.assertIn("Searching for a download", self.last()["text"])


class DownloadTest(BotTest):
    def setUp(self):
        super().setUp()
        self.fake.torrents = [torrent()]

    def test_pause_and_resume(self):
        self.command("/downloading")
        self.press(self.button("Pause 1"))
        self.assertIn("paused", self.last()["text"])
        self.press(self.button("Resume 1"))
        self.assertEqual(
            self.fake.changes(), [("POST", "/api/v2/torrents/stop"), ("POST", "/api/v2/torrents/start")]
        )

    def test_speed_limit(self):
        self.command("/downloading")
        self.press(self.button("5 MB/s"))
        self.assertEqual(self.fake.limit, 5 * 1024**2)
        self.assertIn("Speed limit: 5 MB/s", self.last()["text"])
        self.press(self.button("No limit"))
        self.assertEqual(self.fake.limit, 0)

    def test_asking_to_cancel_changes_nothing(self):
        self.press(f"cancel:{HASH}")
        self.assertIn("Cancel this download?", self.last()["text"])
        self.assertEqual(self.fake.calls, [])

    def test_cancel_stops_searching(self):
        self.fake.queue["Sonarr"] = [show_record(1), show_record(2)]
        self.press(f"cancel:{HASH}")
        self.press(self.button("Cancel the download"))
        (_, _, path, body, _), (_, method, queue, removed, params) = self.fake.calls
        self.assertEqual((path, body), ("/api/v3/episode/monitor", {"episodeIds": [61, 62], "monitored": False}))
        self.assertEqual((method, queue, removed), ("DELETE", "/api/v3/queue/bulk", {"ids": [1, 2]}))
        self.assertEqual(params, {"removeFromClient": "true", "blocklist": "false", "skipRedownload": "true"})

    def test_try_another_release(self):
        self.fake.queue["Radarr"] = [movie_record()]
        self.press(f"cancel:{HASH}")
        self.press(self.button("Try another release"))
        self.assertEqual(self.fake.changes(), [("DELETE", "/api/v3/queue/bulk")])
        self.assertEqual(
            self.fake.calls[0][4], {"removeFromClient": "true", "blocklist": "true", "skipRedownload": "false"}
        )

    def test_unknown_torrent_is_deleted_in_qbittorrent(self):
        self.press(f"cancel:{HASH}")
        self.assertNotIn("Try another", str(self.last()))
        self.press(self.button("Cancel the download"))
        self.assertEqual(self.fake.calls[0][3], {"hashes": HASH, "deleteFiles": "true"})

    def test_cancel_needs_radarr_and_sonarr(self):
        # Without them it is unknown who owns the torrent, so nothing may be deleted.
        self.fake.broken.add(("Sonarr", "GET"))
        self.assertIn("Could not do that", self.press(f"drop:{HASH}:{int(time.time())}"))
        self.assertEqual(self.fake.calls, [])

    def test_confirmation_expires(self):
        self.press(f"drop:{HASH}:{int(time.time()) - bot.CONFIRM_WAIT - 5}")
        self.assertIn("expired", self.last()["text"])
        self.assertEqual(self.fake.calls, [])

    def test_finished_download_is_not_cancelled(self):
        self.fake.torrents = [torrent(progress=1)]
        self.assertIn("finished", self.press(f"drop:{HASH}:{int(time.time())}"))
        self.assertEqual(self.fake.calls, [])


class DeleteTest(BotTest):
    def setUp(self):
        super().setUp()
        self.fake.movies = [{"id": 5, "sizeOnDisk": 2 * 1024**3, **MOVIE}]
        self.fake.media["movie", "100"] = {"id": 3, "status": 5}
        self.fake.history["Radarr"] = [movie_record(eventType="grabbed", date="2020-01-01T00:00:00Z")]
        self.fake.torrents = [torrent(progress=1), torrent(hash="b" * 40, name="Something else")]

    def confirm(self):
        self.press("delete:movie:100")
        return self.button("Yes, delete")

    def test_asks_first(self):
        self.confirm()
        self.assertIn("2.0 GB", self.last()["text"])
        self.assertIn("1 torrent ", self.last()["text"])
        self.assertEqual(self.fake.calls, [])

    def test_deletes_everywhere_and_tells_the_other_chats(self):
        self.press(self.confirm())
        radarr, qbittorrent, seerr, jellyfin = self.fake.calls
        self.assertEqual(radarr[1:3], ("DELETE", "/api/v3/movie/5"))
        self.assertEqual(radarr[4], {"deleteFiles": "true"})
        self.assertEqual(qbittorrent[3], {"hashes": HASH, "deleteFiles": "true"})
        self.assertEqual(seerr[1:3], ("DELETE", "/api/v1/media/3"))
        self.assertEqual(jellyfin[1:3], ("POST", "/Library/Refresh"))
        chats = [body["chat_id"] for _, body in self.fake.messages if "TITLE DELETED" in body["text"]]
        self.assertEqual([str(chat) for chat in chats], ["1", "2"])

    def test_second_press_does_nothing(self):
        yes = self.confirm()
        self.press(yes)
        done = len(self.fake.calls)
        self.assertIn("already deleted", self.press(yes))
        self.assertEqual(len(self.fake.calls), done)

    def test_confirmation_expires(self):
        self.press(f"erase:movie:100:{int(time.time()) - bot.CONFIRM_WAIT - 5}")
        self.assertEqual(self.fake.calls, [])

    def test_torrents_stay_when_radarr_refuses(self):
        yes = self.confirm()
        self.fake.broken.add(("Radarr", "DELETE"))
        self.assertIn("Could not do that", self.press(yes))
        self.assertEqual(self.fake.calls, [])

    def test_partial_failure_is_reported(self):
        yes = self.confirm()
        self.fake.broken.add(("qBittorrent", "POST"))
        self.press(yes)
        self.assertIn("the space is not free yet", self.last()["text"])
        self.assertIn(("DELETE", "/api/v1/media/3"), self.fake.changes("Seerr"))

    def test_jellyfin_entry_is_removed_only_without_files(self):
        # Jellyfin deletes the files of what it removes.
        folder = os.path.join(self.folder.name, "movies", "Example Movie")
        item = {"Id": "j1", "Type": "Movie", "Name": "Example Movie", "ProviderIds": {"Tmdb": "100"}}
        self.fake.jellyfin = [item | {"Path": "/data/movies/Example Movie"}]
        os.makedirs(folder)
        bot.forget_in_jellyfin("movie", "100", "Example Movie (2020)")
        self.assertEqual(self.fake.changes(), [("POST", "/Library/Refresh")])
        os.rmdir(folder)
        bot.forget_in_jellyfin("movie", "100", "Example Movie (2020)")
        self.assertIn(("DELETE", "/Items/j1"), self.fake.changes())

    def test_largest_first(self):
        self.fake.series = [{"id": 6, "statistics": {"sizeOnDisk": 5 * 1024**3}, **SERIES}]
        text, buttons = bot.largest()
        self.assertLess(text.index("Example Show"), text.index("Example Movie"))
        self.assertEqual(buttons, [[("1", "pick:tv:200"), ("2", "pick:movie:100")]])


class DriveTest(BotTest):
    FILM = "movies/Film <1> (2020)"
    FILM_ID = "id-movies-Film<1>(2020)"

    def setUp(self):
        super().setUp()
        self.fake.drive_items = [
            drive_item("movies"), drive_item(self.FILM), drive_item(self.FILM + "/film.MKV", 1000),
            drive_item(self.FILM + "/film.vi.srt", 10), drive_item(self.FILM + "/setup.dll", 5),
            drive_item("tvshows"), drive_item("tvshows/Show"), drive_item("tvshows/Show/Season 01"),
            drive_item("tvshows/Show/Season 01/subs.zip", 7),
            drive_item("torrents"), drive_item("torrents/Raw"), drive_item("torrents/Raw/raw.mkv", 99),
        ]  # fmt: skip
        self.monitor = bot.Monitor()

    def sent(self):
        self.monitor.state["outbox"].clear()
        self.monitor.check_copies()
        return [text for chat, text, *_ in self.monitor.state["outbox"] if chat == "1"]

    def on_server(self, name, num):
        os.makedirs(os.path.join(self.folder.name, "movies/Film"), exist_ok=True)
        with open(os.path.join(self.folder.name, "movies/Film", name), "wb") as file:
            file.write(b"x" * num)

    def test_not_set_up(self):
        self.patch(DRIVE_FOLDER_ID="")
        self.command("/sync")
        self.assertIn("not set up", self.last()["text"])

    def test_list_card_and_copy(self):
        self.command("/sync")
        text = self.last()["text"]
        self.assertIn("1. 🎬 Film &lt;1&gt; (2020) · 1010 B", text)
        self.assertIn("1 without a video", text)
        self.assertNotIn("Raw", text)
        self.press(self.button("1"), user=GUEST)
        self.assertIn("1 videos, 1 subtitles", self.last()["text"])
        copy = self.button("Copy to the server")
        self.assertIn("permission", self.press(copy, user=GUEST))
        self.assertEqual(self.fake.copied, [])
        self.assertEqual(self.press(copy), "")
        self.assertEqual(self.fake.copied, ["gdrive:" + self.FILM])
        self.assertIn("already being copied", self.press(copy))
        self.command("/sync")
        text = self.last()["text"]
        for part in ("50% of 100 B", "1 of 3 files done", "▸ &lt;a&gt;.mkv\n   63% of 80 B · 7 B/s", "▸ b.mkv\n   0%"):
            self.assertIn(part, text)

        self.assertEqual(self.sent(), [])
        self.fake.jobs[1].update(finished=True, success=True)
        (text,) = self.sent()
        self.assertIn("COPIED FROM DRIVE", text)
        self.assertIn("not sure which title", text)
        self.assertIn("not sure which title", self.press("adopt:" + self.FILM_ID))
        self.assertEqual(self.fake.changes("Jellyfin"), [("POST", "/Library/Refresh")])
        self.assertEqual(self.sent(), [])

    def test_copy_survives_restarts(self):
        self.press("copy:" + self.FILM_ID)
        self.monitor.save()
        bot.COPIES.clear()
        self.fake.jobs = {1: {"group": "another job", "finished": True, "success": True}}
        self.monitor = bot.Monitor()
        self.assertEqual(self.sent(), [])
        self.assertEqual(len(self.fake.copied), 2)
        self.fake.jobs[2].update(finished=True, error="quota")
        (text,) = self.sent()
        self.assertIn("COPY FAILED", text)
        self.assertIn("quota", text)

    def test_links(self):
        for link, answer in (
            ("https://drive.google.com/drive/u/0/folders/0123456789", "not the link"),
            ("https://example.com", "not the link"),
        ):
            self.command("/sync " + link)
            self.assertIn(answer, self.last()["text"])
        self.fake.drive_items[1]["ID"] = "1aB_-456789"
        self.command("/sync https://drive.google.com/drive/folders/1aB_-456789?usp=sharing")
        self.assertIn("Copy to the server", str(self.last()["reply_markup"]))

    def test_only_what_is_missing(self):
        self.fake.drive_items = [
            drive_item("movies"), drive_item("movies/Film"),
            drive_item("movies/Film/a.mkv", 100), drive_item("movies/Film/a.srt", 5),
        ]  # fmt: skip
        self.on_server("a.mkv", 100)
        self.command("/sync")
        self.assertIn("Film · 5 B", self.last()["text"])
        self.on_server("a.srt", 5)
        self.command("/sync")
        self.assertIn("Nothing new", self.last()["text"])
        self.assertIn("already on the server", self.press("copy:id-movies-Film"))

    def added(self):
        """The body and path of the last change in Radarr or Sonarr."""
        return next((m, p, body) for s, m, p, body, _ in reversed(self.fake.calls) if s in ("Radarr", "Sonarr"))

    def test_identify(self):
        self.fake.lookup = [
            {"title": "Ice Age", "year": 2002, "tmdbId": 425}, {"title": "The Ice Age Horse", "year": 2002, "tmdbId": 9},
            {"title": "Time Out (2009)", "year": 2009, "tmdbId": 7}, {"title": "Twin", "year": 2001, "tmdbId": 1},
            {"title": "Twin", "year": 2001, "tmdbId": 2}, {"title": "No ID", "year": 2003, "tmdbId": 0},
        ]  # fmt: skip
        for name, expected in (
            ("Ice Age (2002)", 425), ("ice.age (2002) 1080p", 425), ("Time Out (2009)", 7), ("Other [tmdbid-9]", 9),
            ("Ice Age (2003)", None), ("Ice Age", None), ("Twin (2001)", None), ("No ID (2003)", None),
        ):  # fmt: skip
            with self.subTest(name):
                self.assertEqual((bot.identify("movie", name) or {}).get("tmdbId"), expected)

    def test_adds_a_movie_without_downloading(self):
        self.fake.lookup = [{"title": "Film", "year": 2020, "tmdbId": 5}]
        self.assertIsNone(bot.add_to_library("movies/Film (2020)"))
        method, path, body = self.added()
        self.assertEqual((method, path, body["path"]), ("POST", "/api/v3/movie", "/downloads/movies/Film (2020)"))
        self.assertEqual((body["monitored"], body["qualityProfileId"]), (False, 4))
        self.assertEqual(body["addOptions"], {"searchForMovie": False})

    def test_adds_a_show_from_a_season_folder(self):
        seasons = [{"seasonNumber": 1, "monitored": True}]
        self.fake.lookup = [{"title": "Show", "year": 2009, "tmdbId": 6, "seasons": seasons}]
        self.assertIsNone(bot.add_to_library("tvshows/Show (2009)/Season 01"))
        _, path, body = self.added()
        self.assertEqual((path, body["path"]), ("/api/v3/series", "/downloads/tvshows/Show (2009)"))
        self.assertEqual((body["monitored"], body["seasons"][0]["monitored"]), (False, False))
        self.assertEqual(body["addOptions"], {"monitor": "none", "searchForMissingEpisodes": False})

    def test_known_titles(self):
        self.fake.lookup = [{"title": "Film", "year": 2020, "tmdbId": 5}]
        film = {"id": 3, "tmdbId": 5, "sizeOnDisk": 9, "path": "/downloads/movies/Film (2020)"}
        self.fake.movies = [film]
        self.assertIsNone(bot.add_to_library("movies/Film (2020)"))
        self.assertEqual(self.added()[1:], ("/api/v3/command", {"name": "RescanMovie", "movieId": 3}))
        film["path"] = "/downloads/movies/Other"
        self.assertIn("another folder", bot.add_to_library("movies/Film (2020)"))
        film["sizeOnDisk"] = 0
        self.fake.calls.clear()
        self.assertIsNone(bot.add_to_library("movies/Film (2020)"))
        self.assertEqual([m for m, _ in self.fake.changes("Radarr")], ["PUT", "POST"])

    def test_progress_says_when_a_file_is_being_checked(self):
        copy = {"group": "g"}
        self.assertNotIn("Checking", bot.copy_progress(copy))
        file = {"name": "Film/film.mkv", "size": 100, "bytes": 100, "percentage": 100, "speedAvg": 0}
        stats = {"bytes": 100, "totalBytes": 100, "speed": 0, "transfers": 1, "totalTransfers": 2, "transferring": [file]}
        self.patch(drive=lambda command, **body: stats)
        text = bot.copy_progress(copy)
        self.assertIn("100 B received · 🔍 Checking", text)
        self.assertIn("🔍 Checking 100 B", text)
        self.assertNotIn("0 B/s", text)

    def test_large_files_are_checked_while_they_arrive(self):
        started = []
        self.patch(drive=lambda command, **body: started.append(body) or {"jobid": 1})
        bot.start_copy(self.FILM, "g")
        self.assertEqual(started[0]["_config"]["MultiThreadStreams"], 0)

    def test_copy_all(self):
        big = "movies/Raw (2021)"
        self.fake.drive_items += [
            drive_item(big), drive_item(big + "/raw.m2ts", 50), drive_item("movies/Zed (2022)"),
            drive_item("movies/Zed (2022)/zed.mkv", 20),
        ]  # fmt: skip
        self.command("/sync")
        self.press(self.button("Copy all"))
        text = self.last()["text"]
        for part in ("⚠️ 🎬 Raw (2021) · 50 B", "Zed (2022) · 20 B", "1 KB in total"):
            self.assertIn(part, text)
        self.button("Copy all 3")
        light = self.button("Only the 2 without")
        self.assertIn("permission", self.press(light, user=GUEST))
        self.assertEqual(bot.QUEUE, [])
        self.press(light)
        self.assertIn("2 titles", self.last()["text"])
        self.sent()
        self.assertEqual(self.fake.copied, ["gdrive:" + self.FILM])
        self.command("/sync")
        self.assertIn("Waiting for their turn</b>", self.last()["text"])
        self.assertNotIn("Copy all", str(self.last()["reply_markup"]))  # only Raw is left

        self.monitor.save()  # the queue survives a restart
        bot.QUEUE.clear()
        self.monitor = bot.Monitor()
        self.sent()
        self.assertEqual(len(self.fake.copied), 1)
        self.fake.jobs[1].update(finished=True, success=True)
        self.sent()
        self.assertEqual(self.fake.copied[1:], ["gdrive:movies/Zed (2022)"])
        self.assertEqual(bot.QUEUE, [])

    def test_list_updates_itself_while_copying(self):
        self.command("/sync")
        self.assertEqual(bot.LIVE, {})  # nothing is copied, so nothing changes
        self.press("copyall:yes")
        self.sent()
        self.command("/sync")
        self.assertEqual(bot.LIVE["1"]["message"], 9)
        folders = bot.drive_folders()
        self.fake.messages.clear()
        with mock.patch.object(bot, "drive_folders", side_effect=AssertionError("Drive is listed too often")):
            bot.update_lists(folders)
        method, body = self.fake.messages[-1]
        self.assertEqual((method, body["message_id"]), ("editMessageText", 9))
        self.assertIn("Copying now", body["text"])
        self.press("copyall")  # the same message shows something else now
        self.fake.messages.clear()
        bot.update_lists(folders)
        self.assertEqual(self.fake.messages, [])
        self.press("synclist")
        self.fake.jobs[1].update(finished=True, success=True)
        self.sent()
        bot.update_lists(folders)
        self.assertNotIn("Copying now", self.last()["text"])
        self.assertEqual(bot.LIVE, {})

    def test_list_stops_updating_when_its_message_is_gone(self):
        self.press("copyall:yes")
        self.sent()
        self.command("/sync")
        gone = bot.urllib.error.HTTPError("", 400, "message to edit not found", {}, None)
        with mock.patch.object(bot, "telegram", side_effect=gone):
            bot.update_lists(bot.drive_folders())
        self.assertEqual(bot.LIVE, {})

    def test_copy_all_can_be_cancelled_and_reports_problems(self):
        self.fake.drive_items += [drive_item("movies/Zed (2022)"), drive_item("movies/Zed (2022)/zed.mkv", 20)]
        self.press("copyall:yes")
        self.sent()
        self.assertIn("permission", self.press("copyclear", user=GUEST))
        self.assertIn("Cancelled", self.press("copyclear"))
        self.fake.jobs[1].update(finished=True, success=True)
        self.sent()
        self.assertEqual(len(self.fake.copied), 1)
        self.patch(DISK_RESERVE=10**18)
        self.press("copyall:yes")
        texts = self.sent()
        self.assertTrue(texts)
        self.assertTrue(all("NOT COPIED" in text and "Not enough space" in text for text in texts))
        self.assertEqual(bot.QUEUE, [])

    def test_no_space(self):
        self.patch(DISK_RESERVE=10**18)
        self.assertIn("Not enough space", self.press("copy:" + self.FILM_ID))
        self.assertEqual(self.fake.copied, [])


class LinkHelpers(BotTest):

    FILM = "movies/Example Movie (2020)"

    def setUp(self):
        super().setUp()
        self.film = {"id": 5, "sizeOnDisk": 1000, "path": "/downloads/" + self.FILM, "hasFile": True, **MOVIE}
        self.needs = {"wanted": [], "files": {}, "deleted": []}
        self.monitor = bot.Monitor()

    def write(self, path, num):
        path = os.path.join(self.folder.name, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as file:
            file.write(b"x" * num)

    def sent(self):
        texts = [text for chat, text, *_ in self.monitor.state["outbox"] if chat == "1"]
        self.monitor.state["outbox"].clear()
        return texts

    def look(self):
        """What the PC says after it looked at the server once."""
        self.patch(SERVER_URL="http://link", server_state=lambda: json.loads(json.dumps(self.needs)))
        self.monitor.next_server_check = 0
        self.monitor.check_server()
        return self.sent()

    def want(self, **changes):
        self.needs["wanted"] = [{"id": 11, "kind": "movie", "tmdb": 100, "seasons": [], "who": "Alex"} | changes]

    def order(self, number=2):
        self.needs["deleted"].append(
            {"id": number, "kind": "movie", "tmdb": 100, "name": "🎬 Example Movie (2020)", "who": "Alex"}
        )


class LinkTest(LinkHelpers):
    """A server that does not download, and the PC that downloads for it."""

    def test_server_never_uses_qbittorrent(self):
        self.patch(DRIVE_ONLY=True)
        self.fake.broken = {("qBittorrent", "GET")}
        self.fake.requests = [seerr_request(status=4)]
        self.command("/requests")
        self.assertIn("Waiting to be copied from Google Drive", self.last()["text"])
        self.command("/status")
        self.assertNotIn("Downloading", self.last()["text"])
        self.monitor.poll()
        self.sent()  # the start message
        self.monitor.poll()
        self.assertEqual(self.sent(), [])

    def test_server_tells_what_it_needs(self):
        self.patch(DRIVE_ONLY=True)
        done = {"tmdbId": 101, "status": 5}
        self.fake.requests = [
            seerr_request(), seerr_request(id=12, status=1), seerr_request(id=13, status=3), seerr_request(id=14, media=done),
            seerr_request(id=15, status=4, type="tv", seasons=[{"seasonNumber": 2}]),
        ]  # fmt: skip
        self.write(self.FILM + "/film.mkv", 1000)
        self.write(self.FILM + "/film.srt", 10)
        needs = bot.server_needs()
        self.assertEqual([(w["id"], w["seasons"], w["who"]) for w in needs["wanted"]], [(11, [], "Alex"), (15, [2], "Alex")])
        self.assertEqual(needs["files"], {self.FILM + "/film.mkv": 1000})

    def test_server_only_answers_its_one_address(self):
        self.patch(server_needs=lambda: self.needs)
        server = bot.ThreadingHTTPServer(("127.0.0.1", 0), bot.ServerHandler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        bot.threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        address = f"http://127.0.0.1:{server.server_port}"
        with urllib.request.urlopen(address + "/state", timeout=5) as response:
            self.assertEqual(json.load(response), self.needs)
        for path, body in (("/", None), ("/../state.json", None), ("/state", b"{}")):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(address + path, data=body, timeout=5)
            caught.exception.close()

    def test_copy_is_offered_but_never_started(self):
        self.patch(DRIVE_ONLY=True)
        self.fake.drive_items = [drive_item("movies"), drive_item(self.FILM), drive_item(self.FILM + "/film.mkv", 1000)]
        self.fake.drive_items += [drive_item("movies/Other (2021)"), drive_item("movies/Other (2021)/other.mkv", 9)]
        self.fake.lookup = [MOVIE]

        def look():
            self.monitor.next_drive_check = 0
            self.monitor.check_drive()
            return self.sent()

        self.assertEqual(look() + look(), [])  # nobody asked for it
        self.fake.requests = [seerr_request()]
        self.assertEqual(look(), [])  # may still be uploading
        (text,) = look()
        self.assertIn("READY TO COPY", text)
        self.assertIn("Alex", text)
        self.assertEqual(look(), [])
        self.assertEqual(self.fake.copied, [])
        self.fake.drive_items.append(drive_item(self.FILM + "/extra.mkv", 5))
        self.assertEqual(look(), [])
        self.assertIn("2 videos", look()[0])

    def test_pc_fetches_a_request_once(self):
        self.want()
        self.fake.lookup = [MOVIE]
        (text,) = self.look()
        self.assertIn("REQUEST FROM THE SERVER", text)
        ((_, _, path, body, _),) = self.fake.calls
        self.assertEqual(path, "/api/v3/movie")
        self.assertTrue(body["monitored"] and body["addOptions"]["searchForMovie"])
        self.assertEqual((body["rootFolderPath"], body["qualityProfileId"]), ("/downloads/movies", 4))
        # Deleted on the PC while the request is still open: it is not downloaded again.
        self.monitor.save()
        self.monitor = bot.Monitor()
        self.assertEqual(self.look(), [])
        self.assertEqual(len(self.fake.calls), 1)
        self.assertEqual(bot.requested_by({"tmdb": 100, "type": "movie"}), "Alex")

    def test_pc_fetches_only_the_requested_season(self):
        self.want(kind="tv", tmdb=200, seasons=[2])
        seasons = [{"seasonNumber": n, "monitored": True} for n in (0, 1, 2)]
        self.fake.lookup = [SERIES | {"seasons": seasons}]
        self.look()
        body = self.fake.calls[0][3]
        self.assertEqual([s["monitored"] for s in body["seasons"]], [False, False, True])
        self.assertEqual(body["monitorNewItems"], "none")
        # A season of a show the PC already has.
        self.fake.calls.clear()
        have = {"episodeFileCount": 10, "totalEpisodeCount": 10}
        seasons = [{"seasonNumber": 1, "monitored": True, "statistics": have}, {"seasonNumber": 2, "monitored": False}]
        self.fake.series = [{"id": 6, "seasons": seasons, **SERIES}]
        self.want(id=12, kind="tv", tmdb=200, seasons=[1, 2])
        self.look()
        self.assertEqual([c[2] for c in self.fake.calls], ["/api/v3/series/6", "/api/v3/command"])
        self.assertEqual(self.fake.calls[1][3]["seasonNumber"], 2)

    def test_pc_reports_a_request_it_cannot_fetch_once(self):
        self.want()
        (text,) = self.look()
        self.assertIn("does not know this title", text)
        self.assertEqual(self.look(), [])
        self.fake.lookup = [MOVIE]
        self.monitor.fetch_after.clear()
        self.assertIn("REQUEST FROM THE SERVER", self.look()[0])

    def test_pc_fetches_from_a_reinstalled_server_that_counts_from_1_again(self):
        self.monitor.state["fetched"] = [1, "1:movie:999"]
        self.fake.lookup = [MOVIE]
        self.want(id=1)
        self.assertIn("REQUEST FROM THE SERVER", self.look()[0])
        self.assertEqual([t for t in self.look() if "REQUEST FROM" in t], [])

    def test_pc_reports_when_nothing_is_found(self):
        self.patch(SEARCH_WAIT=0)
        self.want()
        self.fake.movies = [self.film | {"hasFile": False, "monitored": True, "isAvailable": True}]
        self.assertIn("NO DOWNLOAD FOUND", self.look()[1])

    def test_pc_says_ready_only_when_the_server_has_the_import(self):
        self.want()
        self.monitor.state["fetched"] = ["11:movie:100"]
        bot.WANTED[:] = self.needs["wanted"]
        self.patch(GROUP_QUIET=0, SERVER_URL="http://link", SEARCH_WAIT=10**6)
        path = self.FILM + "/film.mkv"
        self.fake.movies = [self.film]
        self.write(path, 1000)
        imported = {"eventType": "downloadFolderImported", "date": "2020-01-01T00:00:00Z", "sourceTitle": "x"}
        self.monitor.state["history_Radarr"] = 0
        self.fake.history["Radarr"] = [movie_record(**imported, data={"importedPath": "/downloads/" + path})]
        self.fake.jellyfin = [{"Id": "j1", "Type": "Movie", "Name": "Example Movie", "ProviderIds": {"Tmdb": "100"}}]
        self.monitor.check_history()
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.look(), [])
        self.needs["files"] = {path: 999}  # not complete
        self.assertEqual(self.look(), [])
        self.monitor.save()  # waiting survives a restart
        self.monitor = bot.Monitor()
        self.needs = {"wanted": [], "files": {path: 1000}, "deleted": []}
        ready = [text for text in self.look() if "READY TO WATCH" in text]
        self.assertEqual(len(ready), 1)
        self.assertIn("Alex", ready[0])
        self.assertNotIn("▶️ Watch", ready[0])
        self.assertFalse([text for text in self.look() if "READY TO WATCH" in text])

    def test_pc_forgets_an_import_that_was_deleted_before_it_was_copied(self):
        entry = {"info": {"type": "movie", "tmdb": 100}, "last": {}, "who": "Alex", "paths": [self.FILM + "/film.mkv"]}
        self.monitor.state["not_on_server"] = [entry]
        self.assertEqual(self.look(), [])
        self.assertEqual(self.monitor.state["not_on_server"], [])

    def test_pc_offers_to_delete_what_the_server_has(self):
        self.fake.movies = [self.film]
        self.write(self.FILM + "/film.mkv", 1000)
        self.needs["files"] = {self.FILM + "/film.mkv": 999}
        self.assertEqual(self.look(), [])
        self.needs["files"] = {self.FILM + "/film.mkv": 1000}
        self.assertIn("THE SERVER HAS THIS", self.look()[0])
        self.assertEqual(self.look(), [])
        self.assertEqual(self.fake.calls, [])
        self.press("delete:movie:100")
        self.assertIn("has every video", self.last()["text"])
        self.assertIn("on this PC only", self.last()["text"])
        self.needs["files"] = {}
        self.press("delete:movie:100")
        self.assertIn("may be the only copy", self.last()["text"])

    def test_deleting_on_the_server_deletes_on_the_pc(self):
        self.patch(DRIVE_ONLY=True)
        self.fake.movies = [self.film]
        self.press("delete:movie:100")
        self.assertIn("home PC deletes its copy", self.last()["text"])
        self.assertEqual(bot.DELETED, [])
        self.press(self.button("Yes, delete"))
        self.monitor.save()
        bot.Monitor()
        ((kind, tmdb),) = [(o["kind"], o["tmdb"]) for o in bot.DELETED]

        self.patch(DRIVE_ONLY=False)
        self.fake.movies = [self.film]
        self.assertEqual(self.look(), [])  # the first look only remembers where it starts
        self.needs["deleted"] = [{"id": 1, "kind": kind, "tmdb": tmdb, "name": "x", "who": "Alex"}]
        self.assertIn("TITLE DELETED", self.look()[0])
        self.assertEqual(self.fake.movies, [])
        self.fake.movies = [self.film]
        self.assertEqual(self.look(), [])
        self.order()
        self.fake.movies = []
        self.assertIn("NOTHING TO DELETE", self.look()[0])

    def test_old_deletions_are_not_repeated(self):
        self.fake.movies = [self.film]
        self.order()
        self.assertEqual(self.look(), [])
        self.assertEqual(self.fake.calls, [])

    def test_failed_deletion_is_tried_again(self):
        self.look()
        self.order()
        self.fake.movies = [self.film]
        self.fake.broken = {("Radarr", "DELETE")}
        with self.assertRaises(bot.ServiceError):
            self.look()
        self.fake.broken = set()
        self.assertIn("TITLE DELETED", self.look()[0])

    def test_own_files_are_not_deleted_without_asking(self):
        self.look()
        self.fake.movies = [self.film]
        self.write(self.FILM + "/film.mkv", 1000)
        self.write(self.FILM + "/desktop.ini", 1)
        self.write(self.FILM + "/work/notes.md", 1)
        self.order()
        (text,) = self.look()
        self.assertIn("NOT DELETED", text)
        self.assertIn("notes.md", text)
        self.assertEqual(self.fake.calls, [])
        self.press("delete:movie:100")
        self.assertIn("1 other files", self.last()["text"])

    def test_nothing_is_deleted_when_the_server_is_empty_or_off(self):
        self.look()
        self.fake.movies = [self.film]
        self.assertEqual(self.look(), [])
        self.patch(SERVER_URL="http://link", server_state=mock.Mock(side_effect=bot.ServiceError("Server: off")))
        self.monitor.next_server_check = 0
        self.monitor.check_server()
        self.assertEqual(self.sent(), [])
        self.monitor.state["alerts"]["link:server"]["since"] -= 1000
        self.monitor.next_server_check = 0
        self.monitor.check_server()
        self.assertIn("SERVER NOT REACHABLE", self.sent()[0])
        self.assertEqual(self.fake.calls, [])


class CompareTest(LinkHelpers):
    """/compare on the PC that downloads."""

    def setUp(self):
        super().setUp()
        self.patch(SERVER_URL="http://link", server_state=lambda: json.loads(json.dumps(self.needs)))
        self.patch(COMMANDS=bot.COMMANDS | {"compare": (bot.cmd_compare, "")})
        self.fake.movies = [self.film]
        self.write(self.FILM + "/film.mkv", 1000)
        self.needs["files"] = {"movies/Server <1> (2001)/s.mkv": 7}

    def text(self):
        self.command("/compare")
        return self.last()["text"]

    def buttons(self):
        return str(self.last()["reply_markup"])

    def test_groups(self):
        self.write("movies/By hand (2002)/x.mkv", 5)
        text = self.text()
        for part in (
            "Only on this PC (1, 1000 B)</b>\n1. 🎬 Example Movie (2020)", "not in Radarr or Sonarr (1, 5 B)",
            "Only on the server (1, 7 B)</b>\n• 🎬 Server &lt;1&gt; (2001)",
        ):  # fmt: skip
            self.assertIn(part, text)
        self.needs["files"][self.FILM + "/film.mkv"] = 999
        self.assertIn("Different on the server (1", self.text())
        self.assertNotIn("cmpask", self.buttons())
        self.needs["files"][self.FILM + "/film.mkv"] = 1000
        self.assertIn("On both, can be deleted here (1", self.text())
        self.want()
        self.assertIn("Downloading or requested (1", self.text())
        self.assertNotIn("delete:", self.buttons())

    def test_a_download_is_busy(self):
        self.fake.torrents = [torrent()]
        self.fake.history["Radarr"] = [movie_record()]
        self.assertIn("Downloading or requested (1", self.text())

    def test_delete_many(self):
        self.text()
        ask = self.button("only here")
        self.assertIn("permission", self.press(ask, user=GUEST))
        self.press(ask)
        self.assertIn("may be the only copy", self.last()["text"])
        self.assertEqual(self.fake.calls, [])
        yes = self.button("Yes, delete 1")
        self.write(self.FILM + "/extra.mkv", 5)
        self.assertIn("Nothing was deleted", self.press(yes))
        self.assertEqual(self.fake.calls, [])
        self.press(ask)
        self.press(self.button("Yes, delete 1"))
        self.assertIn("DELETED ON THIS PC", self.fake.messages[-2][1]["text"])
        self.assertEqual(self.fake.movies, [])

    def test_old_confirmation(self):
        self.press("cmpask:here")
        yes = self.button("Yes, delete 1")
        self.press(yes.rsplit(":", 1)[0] + ":1000")
        self.assertIn("expired", self.last()["text"])
        self.assertEqual(self.fake.calls, [])

    def test_nothing_many_when_the_server_is_empty_or_off(self):
        self.press("cmpask:here")
        yes = self.button("Yes, delete 1")
        self.needs["files"] = {}
        self.assertIn("no videos at all", self.text())
        self.assertNotIn("cmpask", self.buttons())
        self.assertIn("nothing is deleted", self.press(yes))
        self.patch(server_state=mock.Mock(side_effect=bot.ServiceError("Server: off")))
        self.assertIn("Server: off", self.press(yes))
        self.assertIn("Could not get data", self.text())
        self.assertEqual(self.fake.calls, [])

    def test_own_files_are_left_out(self):
        self.write(self.FILM + "/work/notes.md", 1)
        self.assertIn("files of your own", self.text())
        self.assertNotIn("cmpask", self.buttons())
        self.assertIn("nothing to delete", self.press("cmpask:here"))


class MonitorTest(BotTest):
    def setUp(self):
        super().setUp()
        self.monitor = bot.Monitor()
        self.monitor.poll()
        self.monitor.state["outbox"].clear()

    def sent(self):
        """Poll once and return the messages for one chat."""
        self.monitor.poll()
        texts = [text for chat, text, *_ in self.monitor.state["outbox"] if chat == "1"]
        self.monitor.state["outbox"].clear()
        return texts

    def test_quiet_when_nothing_changes(self):
        self.assertEqual(self.sent(), [])

    def test_new_request(self):
        self.fake.requests = [seerr_request(status=1)]
        self.assertIn("NEW REQUEST", self.sent()[0])
        self.assertEqual(self.sent(), [])

    def test_download_lifecycle(self):
        self.fake.queue["Radarr"] = [movie_record()]
        self.fake.torrents = [torrent()]
        self.assertIn("DOWNLOAD STARTED", self.sent()[0])
        self.fake.torrents = [torrent(progress=1, state="uploading", completion_on=2000)]
        self.assertIn("DOWNLOAD FINISHED", self.sent()[0])
        self.assertEqual(self.sent(), [])

    def test_import_is_announced_once_jellyfin_lists_it(self):
        self.patch(GROUP_QUIET=0)
        self.fake.history["Radarr"] = [
            movie_record(eventType="downloadFolderImported", date="2020-01-01T00:00:00Z", sourceTitle="x")
        ]
        self.assertEqual(self.sent(), [])
        self.assertIn(("POST", "/Library/Refresh"), self.fake.changes("Jellyfin"))
        self.fake.jellyfin = [{"Id": "j1", "Type": "Movie", "Name": "Example Movie", "ProviderIds": {"Tmdb": "100"}}]
        self.assertIn("READY TO WATCH", self.sent()[0])

    def test_failed_download(self):
        self.patch(GROUP_QUIET=0)
        failed = {"eventType": "downloadFailed", "date": "2020-01-01T00:00:00Z", "sourceTitle": "x"}
        self.fake.history["Radarr"] = [movie_record(**failed, data={"message": "No space"})]
        self.assertIn("No space", self.sent()[0])
        # "Try another release" has its own message.
        self.fake.history["Radarr"] = [movie_record(**failed | {"id": 8}, data={"message": bot.MARKED_FAILED})]
        self.assertEqual(self.sent(), [])

    def test_no_download_found(self):
        self.patch(SEARCH_WAIT=0)
        self.fake.movies = [{"id": 5, "hasFile": False, "isAvailable": True, "monitored": True, **MOVIE}]
        self.fake.requests = [seerr_request()]
        self.monitor.state["last_request"] = 11
        self.monitor.next_search_check = 0
        self.assertIn("NO DOWNLOAD FOUND", self.sent()[0])

    def test_cancelled_download_is_not_reported_as_missing(self):
        self.patch(SEARCH_WAIT=0)
        self.fake.movies = [{"id": 5, "hasFile": False, "isAvailable": True, "monitored": False, **MOVIE}]
        self.fake.requests = [seerr_request()]
        self.monitor.state["last_request"] = 11
        self.monitor.next_search_check = 0
        self.assertEqual(self.sent(), [])

    def test_service_down_and_recovered(self):
        up = dict.fromkeys(bot.SERVICES, True)
        self.patch(check_services=lambda: up)
        up["Radarr"] = False
        self.assertEqual(self.sent(), [])
        self.monitor.state["alerts"]["service:Radarr"]["since"] -= 100
        self.assertIn("SERVICE DOWN", self.sent()[0])
        up["Radarr"] = True
        self.assertIn("SERVICE RECOVERED", self.sent()[0])

    def test_server_started(self):
        self.patch(boot_id=lambda: "boot-2")
        self.assertIn("SERVER STARTED", self.sent()[0])
        self.assertEqual(self.sent(), [])

    def test_server_started_replaces_recovery_messages(self):
        up = dict.fromkeys(bot.SERVICES, True)
        self.patch(check_services=lambda: up)
        up["Radarr"] = up["Sonarr"] = False
        self.sent()
        for name in ("Radarr", "Sonarr"):
            self.monitor.state["alerts"][f"service:{name}"]["since"] -= 100
        self.assertEqual(len(self.sent()), 2)
        up["Radarr"] = up["Sonarr"] = True
        self.patch(boot_id=lambda: "boot-2")
        (text,) = self.sent()
        self.assertIn("SERVER STARTED", text)
        self.assertEqual(self.sent(), [])

    def watch(self, number, **changes):
        item = {
            "Id": f"e{number}", "Type": "Episode", "Name": f"Part {number}", "SeriesId": "s1",
            "SeriesName": "Example Show", "ParentIndexNumber": 1, "IndexNumber": number, "RunTimeTicks": 100,
        }  # fmt: skip
        session = {"UserId": "u1", "UserName": "Alex", "DeviceName": "TV", "NowPlayingItem": item}
        self.fake.sessions = [session | changes]

    def test_started_watching(self):
        self.watch(1, PlayState={"PositionTicks": 40})
        (text,) = self.sent()
        for part in ("STARTED WATCHING", "Example Show", "S01E01 – Part 1", "Alex", "TV", "40%"):
            self.assertIn(part, text)
        self.assertEqual(self.sent(), [])
        self.watch(2)
        self.assertEqual(self.sent(), [], "the next episode is not announced")
        self.watch(2, UserId="u2", UserName="Sam")
        self.assertIn("Sam", self.sent()[0])

    def test_watching_again_later(self):
        self.watch(1)
        self.sent()
        self.fake.sessions = []
        self.monitor.state["watching"]["u1:s1"] -= bot.WATCH_GAP + 5
        self.sent()
        self.watch(2)
        self.assertEqual(len(self.sent()), 1)

    def test_browsing_and_music_are_not_watching(self):
        self.fake.sessions = [
            {"UserId": "u1"},
            {"UserId": "u1", "NowPlayingItem": {"Id": "a1", "Type": "Audio", "Name": "Song"}},
        ]
        self.assertEqual(self.sent(), [])

    def test_low_disk(self):
        self.patch(LOW_DISK_GB=10**9)
        self.monitor.poll()
        _, text, buttons, _ = self.monitor.state["outbox"][0]
        self.assertIn("DISK ALMOST FULL", text)
        self.assertEqual(buttons, [[bot.LARGEST_BUTTON]])

    def test_unsent_messages_survive_a_restart(self):
        self.monitor.notify("hello")
        self.monitor.save()
        with mock.patch.object(bot, "telegram", side_effect=OSError("offline")):
            with self.assertRaises(OSError):
                bot.Monitor().flush()
        restarted = bot.Monitor()
        restarted.flush()
        self.assertEqual([body["text"] for _, body in self.fake.messages], ["hello", "hello"])
        with open(bot.STATE_FILE) as file:
            self.assertEqual(json.load(file)["outbox"], [])

    def test_refused_message_does_not_block_the_rest(self):
        refused = urllib.error.HTTPError("", 403, "blocked", None, None)
        self.addCleanup(refused.close)
        self.monitor.notify("hello")
        with mock.patch.object(bot, "telegram", side_effect=[refused, None]) as telegram:
            self.monitor.flush()
        self.assertEqual(telegram.call_count, 2)


class HeartbeatTest(BotTest):
    def test_off_without_an_address(self):
        bot.Monitor().heartbeat()
        bot.fetch.assert_not_called()

    def test_pings_once_a_minute(self):
        self.patch(HEALTHCHECK_URL="https://example.com/secret", fetch=mock.Mock())
        monitor = bot.Monitor()
        monitor.heartbeat()
        monitor.heartbeat()
        bot.fetch.assert_called_once()
        monitor.next_heartbeat = 0
        monitor.heartbeat()
        self.assertEqual(bot.fetch.call_count, 2)

    def test_failure_is_logged_without_the_address(self):
        log = mock.Mock()
        self.patch(HEALTHCHECK_URL="secret", fetch=mock.Mock(side_effect=ValueError("bad url: secret")), log=log)
        bot.Monitor().heartbeat()
        self.assertNotIn("secret", str(log.call_args))


if __name__ == "__main__":
    unittest.main()
