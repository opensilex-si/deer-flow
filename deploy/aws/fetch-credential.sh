#!/usr/bin/env bash
# fetch-credential.sh <file-name> — move one new user's credential file from the
# host to ~/.deerflow-credentials. Needs host/hand_over.py running on the host
# and its port forwarded to this computer. Safe to run again.
set -euo pipefail

name=${1:?usage: fetch-credential.sh <file-name>}
[[ $name =~ ^user_initial_credentials_[0-9a-f]+\.txt$ ]] || {
    echo "not a credential file name: $name" >&2
    exit 1
}
url=http://127.0.0.1:${HAND_OVER_PORT:-8099}/$name
directory=$HOME/.deerflow-credentials
umask 077
mkdir -p "$directory"
chmod 700 "$directory"

# curl -q, first, skips ~/.curlrc, where a tracing line would print the password.
# A new file, so that no earlier file's permissions carry over.
partial=$(mktemp "$directory/.partial.XXXXXX")
trap 'rm -f "$partial"' EXIT
curl -q -fsS --noproxy 127.0.0.1 -o "$partial" "$url"
mv -f "$partial" "$directory/$name"
# The server copy goes only after the local one is in place.
curl -q -fsS --noproxy 127.0.0.1 -X DELETE "$url"
echo "saved $directory/$name"
