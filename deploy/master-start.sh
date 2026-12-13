#!/usr/bin/env bash
# Start (or restart and update) the RSPS master server in Docker.
#
#   deploy/master-start.sh                          # plain HTTP on :8780, UDP on :8781
#   deploy/master-start.sh --domain rbx.rednd.xyz   # HTTPS on :443 via Caddy (automatic
#                                                   # Let's Encrypt certificate), UDP on :8781
#   deploy/master-start.sh -- --no-relay            # extra args after -- go to the master
#
# Re-running it rebuilds the image from this checkout and replaces the running
# container, so it is also the update command.
#
# Moderation (blocked names, admin IPs): edit master-data/moderation.json, created
# from master-data/moderation.example.json on the first run. The master re-reads it
# within 5 seconds of a save; no restart needed. Bans and name colors made from the
# launcher's Admin tab are saved in master-data/bans.json and name_colors.json.
#
# Environment overrides: HTTP_PORT (8780), UDP_PORT (8781).
# Firewall: open UDP $UDP_PORT, plus TCP 80+443 with --domain or TCP $HTTP_PORT without.
# With --domain, the DNS record must point straight at this server (Cloudflare: grey
# cloud / DNS only), and ports 80 and 443 must be free.
set -euo pipefail

cd "$(dirname "$0")/.."

NAME=rsps-master
CADDY=rsps-caddy
IMAGE=rsps-master
NETWORK=rsps-net
HTTP_PORT=${HTTP_PORT:-8780}
UDP_PORT=${UDP_PORT:-8781}
DOMAIN=""
EXTRA=()

while [ $# -gt 0 ]; do
	case "$1" in
	--domain)
		DOMAIN=${2:?--domain needs a hostname}
		shift 2
		;;
	--)
		shift
		EXTRA=("$@")
		break
		;;
	-h | --help)
		sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
		exit 0
		;;
	*)
		echo "unknown option: $1 (see --help)" >&2
		exit 2
		;;
	esac
done

command -v docker >/dev/null || { echo "docker is not installed" >&2; exit 1; }

echo "==> building image $IMAGE"
docker build -q -f deploy/Dockerfile -t "$IMAGE" . >/dev/null

docker network inspect "$NETWORK" >/dev/null 2>&1 || docker network create "$NETWORK" >/dev/null

echo "==> (re)starting $NAME"
docker rm -f "$NAME" >/dev/null 2>&1 || true

# moderation and bans: the folder is mounted (not the files) so edits show up in the
# container, and the master runs as you so it can save bans.json there
DATA="$PWD/master-data"
mkdir -p "$DATA"
if [ ! -e "$DATA/moderation.json" ]; then
	cp "$DATA/moderation.example.json" "$DATA/moderation.json"
	echo "==> created $DATA/moderation.json (blocked names, admin IPs)"
fi

ARGS=(--public-udp-port "$UDP_PORT" --moderation /data/moderation.json)
PORTS=(-p "$UDP_PORT:8781/udp")
if [ -n "$DOMAIN" ]; then
	ARGS+=(--trust-proxy) # Caddy passes the real client IP in X-Forwarded-For
else
	PORTS+=(-p "$HTTP_PORT:8780/tcp")
fi

docker run -d --name "$NAME" --network "$NETWORK" --restart unless-stopped \
	--user "$(id -u):$(id -g)" -v "$DATA:/data" "${PORTS[@]}" "$IMAGE" "${ARGS[@]}" "${EXTRA[@]}" >/dev/null

if [ -n "$DOMAIN" ]; then
	echo "==> (re)starting $CADDY for https://$DOMAIN"
	docker rm -f "$CADDY" >/dev/null 2>&1 || true
	docker run -d --name "$CADDY" --network "$NETWORK" --restart unless-stopped \
		-p 80:80 -p 443:443 -v rsps-caddy-data:/data -v rsps-caddy-config:/config \
		caddy:2 caddy reverse-proxy --from "$DOMAIN" --to "$NAME:8780" >/dev/null
else
	docker rm -f "$CADDY" >/dev/null 2>&1 || true
fi

# health check from inside the container (works with or without --domain)
echo -n "==> waiting for the master"
for _ in $(seq 1 30); do
	if docker exec "$NAME" python -c \
		"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8780/api/health', timeout=2)" \
		>/dev/null 2>&1; then
		echo " ok"
		if [ -n "$DOMAIN" ]; then
			echo "master: https://$DOMAIN  (UDP $UDP_PORT)"
			echo "Caddy fetches the certificate on first use; check with: docker logs -f $CADDY"
		else
			echo "master: http://<this-server>:$HTTP_PORT  (UDP $UDP_PORT)"
		fi
		echo "logs:   docker logs -f $NAME"
		exit 0
	fi
	echo -n "."
	sleep 1
done
echo " failed"
docker logs --tail 30 "$NAME" >&2
exit 1
