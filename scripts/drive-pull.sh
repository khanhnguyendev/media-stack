#!/usr/bin/env bash
# Copy one movie or show from Google Drive into the media folder.
#
#   sudo ./scripts/drive-pull.sh <Google Drive folder link>
#
# DRIVE_FOLDER_ID in .env must be a Drive folder that contains "movies" and "tvshows", and
# the link a folder inside one of them. A season folder inside a show
# works too. Only videos and subtitles are copied. Nothing is deleted on either side,
# and running it again continues an unfinished copy.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
REMOTE=${DRIVE_REMOTE:-gdrive:}

fail() { echo "Error: $*" >&2; exit 1; }
get_env() { sed -n "s/^$1=//p" .env 2>/dev/null | tail -1 | tr -d '\r'; }

export RCLONE_CONFIG_GDRIVE_TYPE=drive RCLONE_CONFIG_GDRIVE_SCOPE=drive.readonly
export RCLONE_CONFIG_GDRIVE_SERVICE_ACCOUNT_FILE=$PWD/rclone/gdrive.json
RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID=$(get_env DRIVE_FOLDER_ID)
export RCLONE_CONFIG_GDRIVE_ROOT_FOLDER_ID

[ $# -eq 1 ] || fail "usage: $0 <Google Drive folder link>"
id=$(sed -nE 's#.*(folders/|[?&]id=)([A-Za-z0-9_-]{10,}).*#\2#p' <<<"$1")
[ -n "$id" ] || fail "this is not a link to a Google Drive folder"
media=${MEDIA_PATH:-$(get_env MEDIA_PATH)}
[ -d "$media" ] || fail "the media folder '$media' does not exist"

path=
for kind in movies tvshows; do
    folders=$(rclone lsf "$REMOTE/$kind" --dirs-only --recursive --max-depth 2 --format ip --separator $'\t') ||
        # 3: Drive has no such folder yet.
        [ $? -eq 3 ] || fail "could not read $REMOTE/$kind"
    path=$(awk -F '\t' -v id="$id" '$1 == id { print $2; exit }' <<<"$folders")
    [ -z "$path" ] || break
done
[ -n "$path" ] || fail "the folder is not in $REMOTE/movies or $REMOTE/tvshows"
path=$kind/${path%/}

video='*.{mkv,mp4,m4v,avi,mov,webm,ts,m2ts}'
# Title, season and file: looking deeper takes minutes when other folders are mixed in.
slashes=${path//[^\/]/}
depth=(--max-depth $((3 - ${#slashes})))
only=("${depth[@]}" --ignore-case --include "$video" --include '*.{srt,ass,ssa,sub,idx,sup,vtt}')
[ -n "$(rclone lsf "$REMOTE/$path" --recursive --files-only "${depth[@]}" --ignore-case --include "$video")" ] ||
    fail "$path has no video on Drive yet. Wait for the upload to finish"

need=$(rclone size "$REMOTE/$path" "${only[@]}" --json | sed -nE 's/.*"bytes": ?([0-9]+).*/\1/p')
free=$(df --output=avail -B1 "$media" | tail -1)
# Keep 5 GB free for the system.
[ "$need" -lt $((free - 5000000000)) ] ||
    fail "$path needs $((need / 1000000000)) GB and only $((free / 1000000000)) GB is free"

echo "Copying $path ($((need / 1000000)) MB) to $media/$path"
rclone copy "$REMOTE/$path" "$media/$path" "${only[@]}" --transfers 4 --stats 30s --stats-one-line --stats-log-level NOTICE
# The containers run as this user.
chown -R 1000:1000 "$media/$kind/$(cut -d/ -f2 <<<"$path")"

key=$(get_env JELLYFIN_KEY)
if [ -n "$key" ] && curl -fsS -m 20 -X POST -K - http://127.0.0.1:8096/Library/Refresh \
    <<<"header = \"Authorization: MediaBrowser Token=\\\"$key\\\"\""; then
    echo "Done. Jellyfin is scanning the library."
else
    echo "Done. Start a library scan in Jellyfin to see it."
fi
