# media-stack

Jellyfin for your home network, running on Windows with Docker Desktop. Request and download tools are included but off by default.

| Service | Purpose | Address | Available to |
|---|---|---|---|
| Jellyfin | Stream your media | `http://<LAN_IP>:8096` | Home network |
| Seerr | Request movies and shows | `http://<LAN_IP>:5055` | Home network |
| Radarr | Manage movies | `http://localhost:7878` | This PC |
| Sonarr | Manage TV shows | `http://localhost:8989` | This PC |
| Prowlarr | Manage indexers | `http://localhost:9696` | This PC |
| Bazarr | Find subtitles | `http://localhost:6767` | This PC |
| Homepage | Dashboard for everything above | `http://localhost:3000` | This PC |
| qBittorrent | Download client | `http://localhost:5080` | This PC |
| Telegram bot | Notifications and status commands | Telegram | Chats you allow |

> **There is no VPN in this stack.** When qBittorrent runs, your public IP is visible to other peers. Only download content you have the right to download.

## Setup

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/).

1. Create a media folder with `movies` and `tvshows` inside it.
2. Copy the example settings, then edit `.env`:

   ```powershell
   Copy-Item .env.example .env
   ```

3. Start Jellyfin:

   ```powershell
   docker compose up -d
   ```

4. Open `http://localhost:8096` and create your admin account straight away. Add `/data/movies` and `/data/tvshows` as libraries.

To run the other services, set `COMPOSE_PROFILES=downloads` in `.env` and run `docker compose up -d` again.

## Run on an Ubuntu VPS

`scripts/setup-vps.sh` does the whole setup on an Ubuntu or Debian server. It installs Docker, creates `/srv/media`, writes `.env` with the server's public IP and time zone, and starts the stack. Then it sets up and connects every app, which the sections below describe doing by hand:

- Jellyfin: admin account, *Movies* and *Shows* libraries, API key
- qBittorrent: login, save path `/downloads/torrents`, API key
- Radarr and Sonarr: login, root folder, qBittorrent
- Prowlarr: login, Radarr and Sonarr, public indexers
- Seerr: Jellyfin sign-in, libraries, Radarr and Sonarr
- Bazarr: Radarr and Sonarr, subtitle languages and free providers
- All API keys in `.env`, so the dashboard and the Telegram bot work

```bash
sudo apt-get install -y git
git clone <your-repo-url> media-stack && cd media-stack
sudo ./scripts/setup-vps.sh
```

Every app gets the same login: `ADMIN_USERNAME` and `ADMIN_PASSWORD` in `.env`. If you don't set a password before the first run, the script generates one and saves it there. To choose your own, create `.env` from `.env.example` first and fill in those lines. Add subtitle provider accounts and the Telegram lines there too if you have them.

The admin pages stay on `127.0.0.1`. Open them through an SSH tunnel from your own computer, then use the `localhost` addresses above:

```bash
ssh -N -L 3000:localhost:3000 -L 7878:localhost:7878 -L 8989:localhost:8989 -L 9696:localhost:9696 -L 6767:localhost:6767 -L 5080:localhost:5080 <user>@<server-ip>
```

Options, which you can also pass on a later run:

| Option | Effect |
|---|---|
| `--profiles downloads,telegram` | Also run the Telegram bot. The default is `downloads`. |
| `--domain watch.example.com` | Serve Jellyfin over HTTPS with Caddy. Point the domain's DNS at the server first. |
| `--requests-domain requests.example.com` | Serve Seerr over HTTPS as well. |
| `--languages vi,en` | Subtitle languages, most wanted first. This is the default. |
| `--media /mnt/data/media`, `--tz Asia/Ho_Chi_Minh`, `--ip <address>` | Override the defaults. |
| `--skip-apps` | Start the containers without setting up the apps. |

Running it again is safe: it keeps `.env`, adds only what is missing, and resets each app's login to the one in `.env`. It also resets Bazarr's *Auto subtitles* profile. To redo only the app setup, run `sudo python3 scripts/configure-apps.py`. Many VPS providers forbid torrents, so check their terms first.

## Connect the download tools

1. **qBittorrent:** get the temporary password with `docker logs qbittorrent`, sign in as `admin` and change it.
2. **Radarr and Sonarr:** set the root folder to `/downloads/movies` in Radarr and `/downloads/tvshows` in Sonarr. Add qBittorrent as the download client, with host `qbittorrent` and port `5080`.
3. **Prowlarr:** add your indexers. Under *Settings > Apps*, add Radarr (`http://radarr:7878`) and Sonarr (`http://sonarr:8989`) with their API keys. Use `http://prowlarr:9696` as the Prowlarr server.
4. **Seerr:** sign in with Jellyfin (`http://jellyfin:8096`), then add Radarr and Sonarr.

5. **Bazarr:** add Sonarr (host `sonarr`, port `8989`) and Radarr (host `radarr`, port `7878`) with their API keys, then choose languages and subtitle providers.

Containers reach each other by service name, not `localhost`.

## Setup scripts

Two optional scripts do part of the setup above. Add the API keys to `.env` first (see [Dashboard](#dashboard)), make sure the apps are running, then run the commands in PowerShell from the `media-stack` folder. Add `-WhatIf` to the end of a command to preview it without saving anything.

### Add indexers to Prowlarr

Needs `PROWLARR_KEY`. It tests each indexer, adds the ones that pass and skips any you already have.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\add-prowlarr-indexers.ps1
```

To choose the indexers yourself:

```powershell
powershell -ExecutionPolicy Bypass -Command "& .\scripts\add-prowlarr-indexers.ps1 -IndexerNames 'YTS','Internet Archive'"
```

Add `-SkipTest` to add indexers without testing them.

### Configure Bazarr

Needs `BAZARR_KEY`, `RADARR_KEY` and `SONARR_KEY`. It connects Radarr and Sonarr, adds subtitle providers, and creates a language profile named *Auto subtitles* that becomes the default for new titles.

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-bazarr.ps1
```

The default is Vietnamese, with English as a fallback. To choose other languages, list them with the most wanted first:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\setup-bazarr.ps1 -Languages vi,en
```

Free providers need no account. To use OpenSubtitles.com, SubDL or SubSource as well, fill in their lines in `.env` before running the script.

Running it again resets the *Auto subtitles* profile and makes it the default again. Your other profiles are kept.

## Dashboard

The tiles at `http://localhost:3000` need an API key from each app. Add them to `.env`, then run `docker compose up -d`.

| Setting | Where to find the key |
|---|---|
| `JELLYFIN_KEY` | *Dashboard > API Keys* (create one) |
| `SEERR_KEY` | *Settings > General* |
| `QBITTORRENT_KEY` | *Options > WebUI > Authentication > API Key* |
| `RADARR_KEY`, `SONARR_KEY`, `PROWLARR_KEY`, `BAZARR_KEY` | *Settings > General* |

The layout is in `homepage/services.yaml`. CPU and memory figures are for Docker's Linux environment, not all of Windows.

## Telegram bot

The bot tells you when:

- the server starts or comes back online, and for how long it was off
- someone makes a request, and whether it needs approval
- a download starts, finishes, fails or stalls for 30 minutes
- an approved request has no download after 30 minutes, and whether it just isn't released yet
- a movie or episode is ready to watch, or could not be imported
- someone starts watching a movie or show (later episodes of the same show are not announced)
- a service stops responding or recovers
- the media drive is almost full

Commands: `/status`, `/downloading`, `/search <name>`, `/requests`, `/library`, `/recent`, `/upcoming`, `/watching`, `/subtitles` (titles missing Vietnamese subtitles), `/sync` (copy titles from Google Drive), `/disk`, `/health`, `/help`.

To set it up, fill in the API keys from [Dashboard](#dashboard) first, then:

1. In Telegram, send `/newbot` to [@BotFather](https://t.me/BotFather) and copy the token to `TELEGRAM_TOKEN` in `.env`.
2. Set `COMPOSE_PROFILES=downloads,telegram` and run `docker compose up -d`.
3. Send `/start` to your bot. It replies with your chat ID.
4. Copy the ID to `TELEGRAM_CHAT_ID` and run `docker compose up -d` again. You should get a start message within three minutes.

To use a group, add the bot to it and send `/start` there. Separate several IDs with commas. Everyone in an allowed chat can use every command; other chats are ignored.

Admins can also approve or decline requests from the notification or `/requests`, request titles from `/search`, search again for a request with no download, start a subtitle search from `/subtitles`, and scan Jellyfin from `/library`. In `/downloading` they can pause, resume or cancel downloads and limit the speed. To delete a title, tap its number in `/library` or under **Largest titles**, then **Delete**. This removes its files, torrents and Seerr request after a confirmation. Shows are deleted with every season, and titles that Radarr or Sonarr doesn't manage can't be deleted from the bot. Anyone whose private chat is in `TELEGRAM_CHAT_ID` is an admin. To choose admins yourself, for example when you only use a group, list their user IDs in `TELEGRAM_ADMIN_IDS`. If someone without permission presses a button, the bot shows them their user ID. Requests made through the bot are approved automatically and appear in Seerr under the owner's name.

After each import the bot has Jellyfin scan its libraries, and it sends *Ready to watch* once the title can be played.

The bot runs on the same PC, so it cannot warn you while the PC is off. It reports the time offline after the next start. Restarting Docker Desktop also counts as a server start.

To be told while the server is off, create a check at [healthchecks.io](https://healthchecks.io) (free) with a period of 5 minutes and a grace time of 10 minutes, and connect its Telegram integration. Put the check's ping URL in `HEALTHCHECK_URL` and run `docker compose up -d`. The bot pings it every minute while it runs. The [setup guide](docs/setup-guide.html) has the steps.

If a server can't use torrents, a PC at home can download for it: it fetches the requests approved on the server, and you copy the finished titles over through Google Drive with one tap. See "Download at home for a server" in `docs/setup-guide.html`.

After editing `telegram-bot/bot.py`, run the tests and restart the bot. The tests use made-up data and don't contact any service.

```powershell
docker run --rm -v "./telegram-bot:/app:ro" python:3.14-alpine python -B -m unittest discover -s /app/tests
docker compose restart telegram-bot
```
