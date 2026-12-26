#!/usr/bin/env bash
# Run on a server with DRIVE_ONLY=yes. Lets the PC that downloads for it read what it needs.
#
#   sudo ./scripts/allow-home.sh "<the line in link/id_ed25519.pub on that PC>"
#
# The key belongs to the user "medialink", which has no shell. All it can do is open a connection
# to the Telegram bot's port 5060 on this server. Running it again replaces the key.
set -euo pipefail

fail() { echo "Error: $*" >&2; exit 1; }
[ "$(id -u)" -eq 0 ] || fail "run this with sudo"
[ $# -eq 1 ] || fail "usage: $0 \"<public key>\""
[[ $1 =~ ^ssh-ed25519\ [A-Za-z0-9+/=]+(\ [^\"]*)?$ && $1 != *$'\n'* ]] || fail "this is not an ed25519 public key"

id medialink >/dev/null 2>&1 || useradd --system --create-home --home-dir /home/medialink --shell /usr/sbin/nologin medialink
install -d -m 700 -o medialink -g medialink /home/medialink/.ssh
# permitlisten: a port nobody uses, so that the key can't open ports on the server.
echo "restrict,port-forwarding,permitopen=\"127.0.0.1:5060\",permitlisten=\"127.0.0.1:1\" $1" \
    > /home/medialink/.ssh/authorized_keys
chown medialink:medialink /home/medialink/.ssh/authorized_keys
chmod 600 /home/medialink/.ssh/authorized_keys
echo "Done. The PC can connect as medialink."
