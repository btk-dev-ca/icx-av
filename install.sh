#!/usr/bin/env bash
# ICX AV Manager installer / updater for a Docker host (e.g. a Raspberry Pi).
#   tar xzf icx-av-X.Y.Z.tar.gz && cd icx-av-X.Y.Z && sudo ./install.sh
# Re-running it with a newer tarball updates in place; /opt/icx-av/data is kept.
set -euo pipefail
cd "$(dirname "$0")"
VER=$(sed -n 's/^__version__ = "\(.*\)"/\1/p' avswitch/__init__.py)
DEST=/opt/icx-av
echo "== ICX AV Manager $VER"
command -v docker >/dev/null || { echo "Docker is required"; exit 1; }

echo "-- building image icx-av:$VER"
docker build -t "icx-av:$VER" -t icx-av:latest .

# Updates can run without sudo once /opt/icx-av exists and is writable by this
# user (and the user is in the docker group); the first install needs root.
if [ "$(id -u)" -ne 0 ] && [ ! -w "$DEST" ]; then
  echo "!! $DEST doesn't exist or isn't writable by $(id -un): run the first install with sudo"; exit 1
fi
mkdir -p "$DEST/data/secrets"
cp docker-compose.build.yml "$DEST/docker-compose.yml"
cp config.example.toml "$DEST/data/config.example.toml"
if [ "$(id -u)" -eq 0 ]; then
  # owned by uid 1000 (pi, and the container user) so later updates need no sudo
  chown 1000:1000 "$DEST" "$DEST/docker-compose.yml"
  chown -R 1000:1000 "$DEST/data"
fi
chmod 700 "$DEST/data/secrets"
if [ ! -f "$DEST/data/config.toml" ]; then
  echo "-- switches and accounts are managed in the web page (Settings tab)."
fi

# keep a copy of the previous image so a bad update can be rolled back
if docker image inspect icx-av:previous >/dev/null 2>&1; then docker rmi icx-av:previous >/dev/null || true; fi
RUNNING=$(docker inspect -f '{{.Config.Image}}' icx-av 2>/dev/null || true)
if [ -n "$RUNNING" ] && [ "$RUNNING" != "icx-av:$VER" ]; then docker tag "$RUNNING" icx-av:previous || true; fi

cd "$DEST"
ICXAV_VERSION=$VER docker compose up -d --force-recreate
sleep 3
if docker exec icx-av python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8088/app.css',timeout=4)"; then
  echo "== running: http://$(hostname -I | awk '{print $1}'):8088"
else
  echo "!! container did not answer; logs:"; docker logs --tail 40 icx-av
  echo "   roll back with: cd $DEST && ICXAV_VERSION=previous docker compose up -d --force-recreate"
  exit 1
fi
