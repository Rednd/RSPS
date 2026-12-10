#!/usr/bin/env bash
# Stop the RSPS master server (and its Caddy HTTPS proxy, if running).
#
#   deploy/master-stop.sh           # stop and remove the containers
#   deploy/master-stop.sh --purge   # also remove the image, network and Caddy's
#                                   # certificate volumes
set -euo pipefail

PURGE=0
case "${1:-}" in
--purge) PURGE=1 ;;
"") ;;
-h | --help)
	sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
	exit 0
	;;
*)
	echo "unknown option: $1 (see --help)" >&2
	exit 2
	;;
esac

command -v docker >/dev/null || { echo "docker is not installed" >&2; exit 1; }

for c in rsps-caddy rsps-master; do
	if docker inspect "$c" >/dev/null 2>&1; then
		docker rm -f "$c" >/dev/null
		echo "stopped $c"
	fi
done

if [ "$PURGE" = 1 ]; then
	docker image rm rsps-master >/dev/null 2>&1 && echo "removed image rsps-master" || true
	docker network rm rsps-net >/dev/null 2>&1 && echo "removed network rsps-net" || true
	for v in rsps-caddy-data rsps-caddy-config; do
		docker volume rm "$v" >/dev/null 2>&1 && echo "removed volume $v" || true
	done
fi
