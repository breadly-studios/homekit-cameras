#!/bin/sh
# Builds the image and drives the real container from a second one: first a
# new installation, then the same data in a new container (an update).
set -eu
cd "$(dirname "$0")/.."
name="homekit-cameras-check-$$"
app_image="$name:app" test_image="$name:test"

clean() {
    docker rm -f "$name-app" >/dev/null 2>&1 || true
    docker volume rm "$name-data" "$name-shared" >/dev/null 2>&1 || true
    docker network rm "$name" >/dev/null 2>&1 || true
    docker rmi "$app_image" "$test_image" >/dev/null 2>&1 || true
}
trap clean EXIT

docker build -q -t "$app_image" . >/dev/null
docker build -q --target test -t "$test_image" . >/dev/null
docker network create "$name" >/dev/null

check() {
    docker run --rm --network "$name" --network-alias unvr -e APP_HOST=app \
        -v "$name-shared:/shared" "$test_image" "$@"
}
pin=$(check sh -c 'uv run --no-sync python -c "
import sys; sys.path.insert(0, \"tests\")
from pathlib import Path
from fake_protect import FakeProtect
print(FakeProtect(Path(\"/shared\")).fingerprint)"')

start() { # recording
    docker run -d --name "$name-app" --network "$name" --network-alias app \
        --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges \
        -v "$name-data:/data" -e UNVR_HOST=unvr -e UNVR_PORT=8443 \
        -e UNVR_API_KEY=test-key-for-the-fake-console -e UNVR_CERT_FINGERPRINT="$pin" \
        -e HOMEKIT_RECORDING="$1" -e HOME_HUBS=192.0.2.99 "$app_image" >/dev/null
}
run_check() {
    check uv run --no-sync python tests/container_check.py "$@" || {
        docker logs "$name-app"
        exit 1
    }
}

echo "== new installation, without recording"
start false
run_check
sleep 5
echo "processes while nobody watches:"
docker top "$name-app" -o pid,args | tail -n +2
# Port 7441 (1D11) is where the console has its streams.
streams=$(docker exec "$name-app" cat /proc/net/tcp | awk '$3 ~ /:1D11$/ && $4 == "01"' | wc -l)
echo "open streams while nobody watches: $streams"
[ "$streams" = 0 ]
[ "$(docker top "$name-app" -o pid,args | grep -c '[f]f[mp]')" = 0 ]
docker inspect -f 'user {{.Config.User}}, health {{.State.Health.Status}}' "$name-app"
started=$(date +%s)
docker stop -t 20 "$name-app" >/dev/null
echo "stopped in $(($(date +%s) - started)) s, exit code $(docker inspect -f '{{.State.ExitCode}}' "$name-app")"
docker rm "$name-app" >/dev/null

echo "== same data in a new container, with recording"
start true
run_check again
