#!/usr/bin/env bash
# Sets up media-stack on an Ubuntu or Debian server (such as a VPS) in one step:
# installs Docker, creates the media folders and .env, optionally adds HTTPS, starts the stack,
# then connects the apps to each other (scripts/configure-apps.py), adds Prowlarr indexers
# and sets up Bazarr's subtitles. Every app gets the login ADMIN_USERNAME / ADMIN_PASSWORD from .env.
#
# Safe to run again: an existing .env is kept, and only the options you pass change it.
#
#   sudo ./scripts/setup-vps.sh
#   sudo ./scripts/setup-vps.sh --profiles downloads,telegram
#   sudo ./scripts/setup-vps.sh --domain watch.example.com --requests-domain requests.example.com
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: sudo ./scripts/setup-vps.sh [options]

  --media PATH              Media folder (default for a new .env: /srv/media)
  --ip ADDRESS              Address used in links to Jellyfin and Seerr (default: this server's public IP)
  --tz ZONE                 Time zone, for example Asia/Ho_Chi_Minh (default: the server's time zone)
  --profiles LIST           Extra services: downloads, telegram, or downloads,telegram
                            (default for a new .env: downloads)
  --domain NAME             Serve Jellyfin over HTTPS at this domain. Its DNS must point to this server.
  --requests-domain NAME    Serve Seerr over HTTPS at this domain as well (needs --domain).
  --languages LIST          Subtitle languages for Bazarr, most wanted first (default: vi,en)
  --skip-apps               Start the containers but don't configure the apps.
  --no-start                Prepare everything but don't start the containers.
  -h, --help                Show this help.
EOF
}

die() { echo "Error: $*" >&2; exit 1; }
info() { echo -e "\033[1;34m==>\033[0m $*"; }
warn() { echo -e "\033[1;33mWarning:\033[0m $*" >&2; }

STACK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$STACK_DIR/.env"
CADDYFILE="$STACK_DIR/caddy/Caddyfile"

OPT_MEDIA="" OPT_IP="" OPT_TZ="" OPT_PROFILES="" OPT_DOMAIN="" OPT_REQUESTS_DOMAIN="" OPT_LANGUAGES="vi,en"
NO_START=0 SKIP_APPS=0
while [ $# -gt 0 ]; do
    case "$1" in
        --media|--ip|--tz|--profiles|--domain|--requests-domain|--languages)
            [ $# -ge 2 ] || die "$1 needs a value."
            case "$1" in
                --media) OPT_MEDIA="$2" ;;
                --ip) OPT_IP="$2" ;;
                --tz) OPT_TZ="$2" ;;
                --profiles) OPT_PROFILES="$2" ;;
                --domain) OPT_DOMAIN="$2" ;;
                --requests-domain) OPT_REQUESTS_DOMAIN="$2" ;;
                --languages) OPT_LANGUAGES="$2" ;;
            esac
            shift 2 ;;
        --no-start) NO_START=1; shift ;;
        --skip-apps) SKIP_APPS=1; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "Unknown option: $1" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "Run this script with sudo."
[ -z "$OPT_REQUESTS_DOMAIN" ] || [ -n "$OPT_DOMAIN" ] || die "--requests-domain needs --domain as well."
[ -f "$STACK_DIR/docker-compose.yml" ] || die "docker-compose.yml not found in $STACK_DIR."

if [ -r /etc/os-release ]; then
    . /etc/os-release
    case "${ID:-}" in
        ubuntu|debian) ;;
        *) warn "This script is made for Ubuntu and Debian. Detected: ${PRETTY_NAME:-unknown}." ;;
    esac
fi

# --- Docker ------------------------------------------------------------------
if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    info "Installing Docker"
    apt-get update -qq
    apt-get install -y -qq ca-certificates curl >/dev/null
    curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true
if ! command -v python3 >/dev/null 2>&1; then
    info "Installing Python"
    apt-get update -qq
    apt-get install -y -qq python3 >/dev/null
fi
info "Using $(docker --version) and Compose $(docker compose version --short)"

# Let the user who ran sudo use docker without sudo, after they sign in again.
if [ -n "${SUDO_USER:-}" ] && [ "$SUDO_USER" != "root" ] && ! id -nG "$SUDO_USER" | grep -qw docker; then
    usermod -aG docker "$SUDO_USER"
    info "Added $SUDO_USER to the docker group. Sign out and in again to use docker without sudo."
fi

# --- .env --------------------------------------------------------------------
get_env() {
    [ -f "$ENV_FILE" ] || return 0
    grep -E "^$1=" "$ENV_FILE" | tail -n 1 | cut -d= -f2- | sed -E "s/^['\"]//; s/['\"]$//"
}

# Replace KEY=..., or a commented-out "# KEY=...", or add the line at the end.
set_env() {
    local tmp
    tmp="$(mktemp)"
    K="$1" V="$2" awk '
        !done && $0 ~ "^#? *" ENVIRON["K"] "=" { print ENVIRON["K"] "=" ENVIRON["V"]; done = 1; next }
        { print }
        END { if (!done) print ENVIRON["K"] "=" ENVIRON["V"] }
    ' "$ENV_FILE" > "$tmp"
    cat "$tmp" > "$ENV_FILE"
    rm -f "$tmp"
}

detect_ip() {
    local ip
    ip="$(curl -4 -fsS --max-time 5 https://api.ipify.org 2>/dev/null || true)"
    if ! [[ "$ip" =~ ^[0-9]+(\.[0-9]+){3}$ ]]; then
        ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1)}')"
    fi
    echo "${ip:-127.0.0.1}"
}

NEW_ENV=0
if [ ! -f "$ENV_FILE" ]; then
    cp "$STACK_DIR/.env.example" "$ENV_FILE"
    NEW_ENV=1
    info "Created .env from .env.example"
fi
chmod 600 "$ENV_FILE"
[ -z "${SUDO_USER:-}" ] || chown "$SUDO_USER": "$ENV_FILE"

if [ "$NEW_ENV" -eq 1 ]; then
    set_env MEDIA_PATH "${OPT_MEDIA:-/srv/media}"
    set_env LAN_IP "${OPT_IP:-$(detect_ip)}"
    set_env TZ "${OPT_TZ:-$(timedatectl show -p Timezone --value 2>/dev/null || echo UTC)}"
    set_env COMPOSE_PROFILES "${OPT_PROFILES:-downloads}"
else
    [ -z "$OPT_MEDIA" ] || set_env MEDIA_PATH "$OPT_MEDIA"
    [ -z "$OPT_IP" ] || set_env LAN_IP "$OPT_IP"
    [ -z "$OPT_TZ" ] || set_env TZ "$OPT_TZ"
    [ -z "$OPT_PROFILES" ] || set_env COMPOSE_PROFILES "$OPT_PROFILES"
fi

# --- HTTPS -------------------------------------------------------------------
if [ -n "$OPT_DOMAIN" ]; then
    MY_IP="$(get_env LAN_IP)"
    for name in "$OPT_DOMAIN" $OPT_REQUESTS_DOMAIN; do
        resolved="$(getent ahostsv4 "$name" 2>/dev/null | awk 'NR == 1 {print $1}')"
        if [ -z "$resolved" ]; then
            warn "$name doesn't resolve yet. Add a DNS A record pointing to this server, or HTTPS will fail."
        elif [ "$resolved" != "$MY_IP" ]; then
            warn "$name points to $resolved, not $MY_IP. HTTPS will fail if that isn't this server."
        fi
    done

    mkdir -p "$(dirname "$CADDYFILE")"
    {
        echo "# Written by scripts/setup-vps.sh. Run it again with --domain to change this file."
        echo "$OPT_DOMAIN {"
        echo "	reverse_proxy jellyfin:8096"
        echo "}"
        if [ -n "$OPT_REQUESTS_DOMAIN" ]; then
            echo "$OPT_REQUESTS_DOMAIN {"
            echo "	reverse_proxy seerr:5055"
            echo "}"
        fi
    } > "$CADDYFILE"
    info "Wrote $CADDYFILE"
fi

# Keep HTTPS on once it's set up, also when --profiles leaves it out. Delete caddy/ to turn it off.
if [ -n "$OPT_DOMAIN" ] || { [ -n "$OPT_PROFILES" ] && [ -f "$CADDYFILE" ]; }; then
    profiles="$(get_env COMPOSE_PROFILES)"
    case ",$profiles," in
        *,https,*) ;;
        *) set_env COMPOSE_PROFILES "${profiles:+$profiles,}https" ;;
    esac
fi

PROFILES="$(get_env COMPOSE_PROFILES)"
has_profile() { case ",$PROFILES," in *,"$1",*) return 0 ;; *) return 1 ;; esac; }
if has_profile https && [ ! -f "$CADDYFILE" ]; then
    die "COMPOSE_PROFILES includes https, but there is no caddy/Caddyfile. Run this script with --domain."
fi
if has_profile telegram && [ -z "$(get_env TELEGRAM_TOKEN)" ]; then
    warn "The telegram profile is on but TELEGRAM_TOKEN is empty. The bot won't work until you set it."
fi

# --- Media folders -----------------------------------------------------------
MEDIA="$(get_env MEDIA_PATH)"
[ -n "$MEDIA" ] || die "MEDIA_PATH is empty in .env."
case "$MEDIA" in /*) ;; *) die "MEDIA_PATH must be an absolute Linux path, such as /srv/media. It is: $MEDIA" ;; esac
mkdir -p "$MEDIA/movies" "$MEDIA/tvshows" "$MEDIA/torrents"
# The containers run as user 1000 (PUID in docker-compose.yml).
chown 1000:1000 "$MEDIA" "$MEDIA/movies" "$MEDIA/tvshows" "$MEDIA/torrents"
info "Media folder: $MEDIA"

# --- Firewall ----------------------------------------------------------------
# Docker publishes ports past ufw, so this only matters for ufw's own reports.
# The admin pages listen on 127.0.0.1 only and are not opened here.
if command -v ufw >/dev/null 2>&1 && ufw status | grep -q "Status: active"; then
    info "Opening ports in ufw"
    ufw allow 8096/tcp >/dev/null
    if has_profile downloads; then
        ufw allow 5055/tcp >/dev/null
        ufw allow 6881 >/dev/null
    fi
    if has_profile https; then
        ufw allow 80/tcp >/dev/null
        ufw allow 443 >/dev/null
    fi
fi

# --- Start -------------------------------------------------------------------
cd "$STACK_DIR"
if [ "$NO_START" -eq 1 ]; then
    info "Skipped starting. Run 'sudo docker compose up -d' in $STACK_DIR when ready."
    exit 0
fi
info "Starting the stack (profiles: ${PROFILES:-none})"
docker compose pull --quiet
docker compose up -d --remove-orphans
docker compose ps

# --- Configure the apps ------------------------------------------------------
APPS_OK=1
if [ "$SKIP_APPS" -eq 0 ]; then
    info "Configuring the apps. The first run waits for each app to start, which takes a few minutes."
    python3 "$STACK_DIR/scripts/configure-apps.py" || APPS_OK=0

    if has_profile downloads && [ -n "$(get_env BAZARR_KEY)" ]; then
        # The Prowlarr and Bazarr scripts are PowerShell, so run them in PowerShell's container.
        pwsh() { docker run --rm --network host -v "$STACK_DIR:/stack:ro" mcr.microsoft.com/powershell pwsh -NoProfile -File "$@"; }
        # Not on a DRIVE_ONLY server, which has no Prowlarr.
        if [ -n "$(get_env PROWLARR_KEY)" ]; then
            info "Adding indexers to Prowlarr"
            pwsh /stack/scripts/add-prowlarr-indexers.ps1 -BaseUrl http://127.0.0.1:9696 || { APPS_OK=0; warn "Adding Prowlarr indexers failed."; }
        fi
        info "Setting up subtitles in Bazarr ($OPT_LANGUAGES)"
        pwsh /stack/scripts/setup-bazarr.ps1 -BaseUrl http://127.0.0.1:6767 -Languages "$OPT_LANGUAGES" || { APPS_OK=0; warn "Setting up Bazarr failed."; }

        # A new login only takes effect after a restart.
        docker compose restart $(docker compose ps --services | grep -xE "radarr|sonarr|prowlarr") >/dev/null 2>&1
    fi

    # Give the dashboard and the Telegram bot the API keys that were just saved to .env.
    docker compose up -d
fi

# --- Next steps --------------------------------------------------------------
IP="$(get_env LAN_IP)"
SSH_USER="${SUDO_USER:-root}"
echo
if [ "$SKIP_APPS" -eq 1 ]; then
    info "Started. Set up each app by hand as in docs/setup-guide.html."
elif [ "$APPS_OK" -eq 1 ]; then
    info "Done. Every app is set up and connected."
else
    warn "Some apps aren't fully set up. Read the messages above, then run this script again."
fi
echo "  Sign in to every app with ADMIN_USERNAME and ADMIN_PASSWORD from $ENV_FILE"
echo "  Jellyfin: http://$IP:8096"
[ -z "$OPT_DOMAIN" ] || echo "            https://$OPT_DOMAIN"
if has_profile downloads; then
    echo "  Seerr:    http://$IP:5055"
    [ -z "$OPT_REQUESTS_DOMAIN" ] || echo "            https://$OPT_REQUESTS_DOMAIN"
    echo
    echo "The admin pages only listen on the server itself. To open them, run this on your own computer,"
    echo "keep it running, and use the localhost addresses from the setup guide:"
    echo "  ssh -N -L 3000:localhost:3000 -L 7878:localhost:7878 -L 8989:localhost:8989 -L 9696:localhost:9696 -L 6767:localhost:6767 -L 5080:localhost:5080 $SSH_USER@$IP"
fi
if has_profile telegram && { [ -z "$(get_env TELEGRAM_TOKEN)" ] || [ -z "$(get_env TELEGRAM_CHAT_ID)" ]; }; then
    echo
    echo "Telegram: put TELEGRAM_TOKEN and TELEGRAM_CHAT_ID in .env (see the setup guide), then run 'sudo docker compose up -d'."
fi
