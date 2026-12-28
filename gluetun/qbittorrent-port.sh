#!/bin/sh
# Gluetun runs this when the VPN's forwarded port changes: qbittorrent-port.sh <port> <interface>
# qBittorrent accepts it without a login because both share one network ("bypass_local_auth").
port="$1"
interface="$2"
pidfile=/tmp/qbittorrent-port.pid

# Only the latest port counts, so stop an earlier run that is still waiting for qBittorrent.
[ -f "$pidfile" ] && kill "$(cat "$pidfile")" 2>/dev/null

# In the background: Gluetun has to renew the port with the provider while qBittorrent starts.
(
    tries=0
    until wget -q -T 10 -O /dev/null \
        --post-data "json={\"listen_port\":$port,\"current_network_interface\":\"$interface\",\"random_port\":false,\"upnp\":false}" \
        http://127.0.0.1:5080/api/v2/app/setPreferences 2>/dev/null; do
        tries=$((tries + 1))
        if [ "$tries" -ge 360 ]; then
            echo "qBittorrent did not accept port $port"
            exit 1
        fi
        sleep 5
    done
    echo "qBittorrent now uses port $port on $interface"
) >/proc/1/fd/1 2>&1 &
echo $! > "$pidfile"
