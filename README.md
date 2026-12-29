# homekit-cameras

Shows UniFi Protect cameras in Apple Home, at home and away. It is one
self-hosted container that replaces Homebridge and its UniFi Protect plugin.
The UniFi console (UNVR) keeps recording on its own; this app is for viewing.

- **Live view** with sound, in up to 1080p at 30 frames per second. It starts
  from the camera's sharpest stream and passes it on untouched if it fits.
- **From away** the app keeps to the lower bit rate that Apple Home asks for,
  and goes lower during a view if the connection needs it.
- **Snapshots, motion and doorbell rings** for the Home app, notifications and
  automations.
- **Two-way talk and flood lights** are off by default and can be turned on. You
  can talk through every camera with a speaker, and switch and dim the lights.
- **Recording in Apple Home** (HomeKit Secure Video) is off by default and can
  be turned on.
- **Nothing runs while nobody watches**: no video is read or converted, unless
  you turn on `INSTANT_START`, which keeps the streams open so that views start
  about two seconds sooner.
- **It recovers by itself** when the console restarts or a camera drops out. A
  running view freezes and goes on, instead of ending.
- A status page shows the pairing code, streams, live views, how long snapshots
  take, problems and the version of the app.

## Requirements

- A UniFi console with the official local Protect API and an API key. Built for
  Protect 7.4.119.
- An Apple TV or HomePod as home hub, to watch from away.
- A Linux server with Docker on the home network. Converting one 2K camera
  takes about two cores of an Intel i7-4790K while someone watches.

## Quick start

You need Git and Docker with Compose on the server, and an API key from the
console: sign in to it by its local address, then Settings, Control Plane,
Integrations.

```sh
git clone https://github.com/breadly-studios/homekit-cameras.git
cd homekit-cameras
mkdir -p data/homekit-cameras
sudo chown 1000:1000 data/homekit-cameras   # the app runs as this user
cp .env.example .env
chmod 600 .env                              # it will hold the API key
nano .env                                   # set UNVR_HOST and UNVR_API_KEY
docker compose up -d --build
```

Open `http://<server>:8583`. The page first shows the fingerprint of the
console's certificate. Compare it with what your browser shows for the console,
set it as `UNVR_CERT_FINGERPRINT` in `.env` and run `docker compose up -d`
again. Then scan the pairing code on the page with the Home app.

Pair right away: until then anyone on your network who opens the page can.

If the page or the pairing does not work, it is most likely a firewall.
[DEPLOY.md](DEPLOY.md) has the rules for that, the installation with Portainer,
all settings and the details about picture quality, watching from away and
recording.

## Limits

- At most 1080p at 30 frames per second, and always H.264: this HomeKit camera
  mode knows nothing larger. 2K is not supported.
- No chimes.
- HomeKit does not say whether a phone is at home. The app decides from the
  signs it has, and takes a view for one from away when it is not sure.
- A view starts with the camera's next keyframe, unless `INSTANT_START` is on.

**In daily use since December 2026** in one home, with one console: pairing and
live views work at home and over 5G. Two-way talk, lights, recording in Apple
Home, doorbells and failures of the console were only tested with a fake console and a HomeKit controller written for the
tests.

## How it works

| File | Purpose |
| --- | --- |
| `app.py` | Starts and connects the parts |
| `config.py` | Settings from environment variables |
| `hub.py` | Keeps the connection to the console, follows cameras and events |
| `protect.py`, `websocket.py`, `tls.py` | Client for the official Protect API |
| `relay.py` | Opens the verified TLS connection for camera streams |
| `warm.py` | Keeps streams open for an instant start |
| `streams.py` | Picks a stream and decides between copying and converting |
| `ffmpeg.py`, `video.py` | Live views, snapshots, probing |
| `live.py` | A live view, and its change to another bit rate |
| `talk.py` | Carries the voice from a phone to the speaker of a camera |
| `lights.py` | Flood lights in Apple Home |
| `pacer.py` | Encrypts live video and sound and sends them evenly |
| `whereabouts.py` | Tells views at home from views from away |
| `recorder.py` | Keeps the last seconds in memory and makes recordings |
| `homekit.py` | The bridge in Apple Home, on top of HAP-python |
| `registry.py`, `statefile.py` | Remembers cameras and lights, so Apple Home does not lose them |
| `status.py`, `qr.py` | Status page and pairing code |
| `snapshots.py`, `version.py` | Notes about snapshots, and the app's version |

`CameraAccessory` in `homekit.py` is one camera in the established HomeKit
mode. The iOS 27 mode would be a second accessory class on the same
`CameraVideo`.

Dependencies: `HAP-python` for the HomeKit protocol, because pairing is
cryptography and that is not something to write yourself, and `httpx` for HTTP.
Two packages that come with HAP-python are also used directly: `pylibsrtp`
encrypts live video and `zeroconf` finds home hubs. ffmpeg comes from Debian.
HAP-python also asks for orjson, which has unfixed memory errors in every
release, so `hap_json.py` takes its place.

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest -q -m "not integration"   # seconds
uv run pytest -q                        # minutes, needs ffmpeg and openssl
tests/upgrade_check.sh [older commit]   # an existing pairing survives, 3 minutes
tests/container_check.sh                # the real container, needs Docker
uv run python tests/soak.py 30          # half an hour of restless viewers
uv run python tests/soak.py 30 instant  # the same with INSTANT_START
uv run python tests/start_time.py       # what INSTANT_START gains and costs
```

The tests bring their own console (`tests/fake_protect`) and their own HomeKit
controller (`tests/controller.py`). Set `TEST_MEDIA_DIR` to a folder to keep
the generated test videos between runs. On a computer that is busy with other
work the tests allow more time.

## Version

The status page and the start of the log show the version, like
`0.2.0 (code 1a2b3c4d5e)`. The image has the same number as its tag, and Git has
it as a tag, like `v0.2.0`.

The number is in `pyproject.toml`, from where the app takes it, in `uv.lock` and
in `docker-compose.yml`. A test checks that the numbers are the same. For the
maintainers: don't change it by hand. Our release tool sets all three, merges to
`main` and tags the commit, and **that goes live** on servers that follow `main`.

What follows the number tells exactly which code runs, also between releases:

- `commit` is the git commit. The image gets it from the build argument
  `GIT_COMMIT`: `GIT_COMMIT=$(git rev-parse HEAD) docker compose build`.
- `code` appears when there is none, as with Portainer, which builds without git
  data. It is git's own hash of the source folder. This prints the same for a
  commit: `git rev-parse --short=10 <commit>:src/homekit_cameras`.

## Updating HAP-python

Everything is pinned: `pyproject.toml` names exact versions and `uv.lock` has
the hashes of all packages below them. These steps are for the maintainers.

1. Read the release notes, above all about `camera.py`, instance IDs and the
   stored state.
2. Change the version in `pyproject.toml` and run `uv lock && uv sync`. Pin
   `pylibsrtp` and `zeroconf` there to the versions that the lockfile gets. A
   new package in `uv.lock` needs approval first.
3. Check whether orjson has a release without the memory errors that
   `hap_json.py` names. If so, delete that file, its call in `__init__.py` and
   the override in `pyproject.toml`. If not, the tests tell when HAP-python
   uses more of orjson than `hap_json.py` has.
4. Run all checks above. `tests/upgrade_check.sh origin/main` pairs with the
   version on `main`, updates it, and fails if a camera, a number or the
   pairing is lost.
5. Run `uv export --no-dev --no-emit-project | uvx pip-audit -r /dev/stdin
   --disable-pip` for known vulnerabilities.

## Contributing and security

[CONTRIBUTING.md](CONTRIBUTING.md) tells how to report a bug or change the code.
Please report security problems [in private](SECURITY.md).

## License

[GNU Affero General Public License 3.0 or later](LICENSE). In short: you may use,
change and pass on this app. If you pass on a changed version, or let others use
one over a network, give them its source code under the same license. For that,
put the address of your source in `SOURCE_URL` in
[version.py](src/homekit_cameras/version.py); the status page links to it.

[THIRD-PARTY.md](THIRD-PARTY.md) lists the fonts and packages from others and
their licenses.

This project is not connected with, approved or certified by Apple or Ubiquiti.
Apple Home and HomeKit are trademarks of Apple Inc.; UniFi and UniFi Protect are
trademarks of Ubiquiti Inc. As with Homebridge, the Home app says that the
bridge is not certified.
