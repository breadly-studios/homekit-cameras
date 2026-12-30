# Deploying

This guide uses Portainer. With Docker Compose alone, follow the quick start in
[README.md](README.md#quick-start) and set the same variables in `.env`.

The root `docker-compose.yml` builds the image from this repository and runs
one service. Homebridge can keep running next to it until you are happy with
the result.

The app is for watching UniFi Protect cameras in Apple Home, above all from
away. Protect goes on recording as before; Apple Home does not record unless
you turn that on, see below.

**To watch from away you need a home hub**, an Apple TV or a HomePod that stays
at home. Without one, Apple Home only works on the home network.

## Before you start

1. **API key.** Sign in to the console by its local address as an
   administrator, open Settings, then Control Plane, then Integrations, and
   create an API key. `https://<console>/protect/integrations/` leads there
   too. The key is shown once. UniFi has no read-only keys, so treat it like a
   password. A key from the Site Manager website does not work, and the app
   needs no user account.
2. **Data folder.** `DATA_DIR` is the folder *above* the app's own folder. The
   compose file adds `/homekit-cameras` itself, so leave that out:

   | `DATA_DIR` | The data is in | |
   | --- | --- | --- |
   | `/srv` | `/srv/homekit-cameras` | right |
   | `/srv/homekit-cameras` | `/srv/homekit-cameras/homekit-cameras` | wrong |

   The container runs as user `1000:1000`. Create the folder for it before the
   first start, because Docker creates a missing one as root. For
   `DATA_DIR=/srv`:

   ```sh
   sudo mkdir -p /srv/homekit-cameras
   sudo chown 1000:1000 /srv/homekit-cameras
   ```

   The folder above it can stay owned by root.

3. **Certificate.** A UNVR usually has a self-signed certificate, and this app
   does not talk to a console it cannot verify. Get the fingerprint on the
   server and compare it with what a browser shows for `https://<console>`:

   ```sh
   openssl s_client -connect <console>:443 </dev/null 2>/dev/null \
     | openssl x509 -noout -fingerprint -sha256
   ```

   When the certificate is replaced or expires, set the new fingerprint.
   Without it, the log and the status page show the fingerprint they saw.

4. **Firewall.** Without these rules the bridge still shows up in the Home app,
   but pairing hangs. With ufw, for a home network `192.0.2.0/24` (use yours)
   and the default ports:

   ```sh
   # Pairing and control (HOMEKIT_PORT)
   sudo ufw allow from 192.0.2.0/24 to any port 51850 proto tcp
   # Live view: phones and home hubs send reports to changing ports
   sudo ufw allow from 192.0.2.0/24 to any proto udp
   # Status page (STATUS_PORT)
   sudo ufw allow from 192.0.2.0/24 to any port 8583 proto tcp
   ```

   Without the second rule every live view ends after 30 seconds. Phones and
   home hubs in another network or VLAN need the same rules for that network.

5. **Home network.** Set `HOME_NETWORKS` to the networks your phones use at
   home, like `192.0.2.0/24`. Only views to these addresses get the full picture
   quality; all others get what Apple Home asks for from away. If you leave it
   out, the app takes the server's own address and assumes a /24.

## Create the stack

In Portainer add a stack from this Git repository, `refs/heads/main`, compose
path `docker-compose.yml`, and set the variables.

| Variable | Required | Default | Description |
| --- | --- | --- | --- |
| `DATA_DIR` | yes | `./data` | Folder above the data folder, like `/srv`, without `/homekit-cameras` |
| `UNVR_HOST` | yes | | Address of the console, without `https://` |
| `UNVR_API_KEY` | yes | | The API key |
| `UNVR_CERT_FINGERPRINT` | usually | | SHA-256 fingerprint of its certificate |
| `UNVR_STREAM_CERT_FINGERPRINT` | no | same | Only if port 7441 has another certificate |
| `HOMEKIT_PORT` | no | `51850` | TCP port for Apple Home |
| `STATUS_PORT` | no | `8583` | TCP port of the status page |
| `HOMEKIT_NAME` | no | `Cameras` | Name of the bridge, at most 56 characters |
| `HOMEKIT_ADDRESS` | no | automatic | LAN address of the server, if the wrong one is picked; must be one of its own |
| `EXCLUDE_CAMERAS` | no | | Names or ids of cameras and lights to leave out, separated by commas |
| `DOORBELL_CAMERAS` | no | | Names or ids of doorbells that are not recognised |
| `CREATE_STREAMS` | no | `true` | Turn on RTSPS on the cameras, see below |
| `STREAM_QUALITIES` | no | `high,medium,low` | Streams to use |
| `HOMEKIT_RECORDING` | no | `false` | Let Apple Home record too, see below |
| `TWO_WAY_TALK` | no | `false` | Talk through cameras that have a speaker, see below |
| `LIGHTS` | no | `false` | Offer flood lights in Apple Home, see below |
| `LOW_CPU` | no | `false` | Save CPU at the cost of the picture, see below |
| `INSTANT_START` | no | `false` | Keep the camera streams open, so that views start sooner, see below |
| `MAX_BITRATE_KBPS` | no | `8000` | Highest bit rate of converted video at home, 500 to 20000 |
| `REMOTE_BITRATE_KBPS` | no | `0` | Allow this much away from home; `0` keeps to what Apple Home asks for |
| `HOME_HUBS` | no | | Addresses of home hubs that are not found by themselves |
| `HOME_NETWORKS` | no | the server's /24 | Networks at home, like `192.0.2.0/24,198.51.100.0/24` |
| `UNVR_PORT`, `UNVR_STREAM_PORT` | no | `443`, `7441` | Ports of the console |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` shows the ffmpeg commands without secrets |
| `MEMORY_LIMIT` | no | `8g` | Most memory for the container, see Memory below |
| `PIDS_LIMIT` | no | `4096` | Most processes and threads in it |
| `GIT_COMMIT` | no | | Commit to show as the version; leave it out with Portainer |

The app changes one setting on your cameras: it turns on their RTSPS streams.
To do that yourself in Protect, set `CREATE_STREAMS=false`. With `LIGHTS=true` it
also switches lights, when Apple Home asks for it.

## Pair

Open `http://<server>:8583`. In the Home app choose Add Accessory and scan the
code. Apple warns that the accessory is not certified; choose to add it
anyway. The page stops showing the code once something is paired. While it is
shown, anyone on your network can pair.

If the same cameras are still in Homebridge, they show up twice until you
remove the Homebridge ones.

## Network

The container uses the server's network directly (`network_mode: host`), so give
the server a fixed address. Apple Home finds bridges with multicast DNS, and
Docker's own networks do not pass that on.

If the server has a firewall, allow this from the home network; the ufw
commands are under Before you start:

| Port | Protocol | Purpose |
| --- | --- | --- |
| `5353` | UDP multicast | Discovery |
| `HOMEKIT_PORT` | TCP | Apple Home |
| `32768-60999` | TCP | Only with `HOMEKIT_RECORDING=true`; HAP-python picks a free port per camera |
| any | UDP | Reports from phones during a live view, and their voice with `TWO_WAY_TALK=true` |
| `STATUS_PORT` | TCP | Status page |

The app connects to the console on 443 and 7441 (TCP). Live video goes from
the server straight to the phone or home hub (UDP). With `TWO_WAY_TALK=true` the
server also sends sound to the cameras (UDP), to the address and port that the
console names, usually port 7004. If phones and cameras are
in different VLANs, multicast DNS must be repeated between them.

## Picture quality and CPU

The app always starts from the camera's sharpest working stream and gives Apple
Home the best picture it takes: 1080p at up to 30 frames per second, with as
many bits as the picture needs, up to `MAX_BITRATE_KBPS`. 2K and H.265 streams
are converted while someone watches. While nobody does, no ffmpeg runs, and no
camera is read unless `INSTANT_START` is on.

A stream is passed on untouched, with the camera's own bit rate, if it is H.264,
fits the size that was asked for and has at most 30 frames per second. The
view must also be one at home. `MAX_BITRATE_KBPS` has no
effect on such a stream; lower its bit rate in Protect instead.

More than 1080p is not possible in this camera mode, because HomeKit only knows
H.264 up to level 4.0 here. 2K and 4K need the newer camera mode of iOS 27.

The size of a live view is the one that the phone asks for.

Converting one 2K stream at 30 frames per second takes about two cores of an
Intel i7-4790K (4 cores, 8 threads), which can do about three at a time. While
several run, new ones use a faster, slightly less efficient setting. The status
page shows under Picture quality when a conversion could not keep up, or when
the sharpest stream is missing and a smaller one is used. The column Live views
shows what the phone asked for last.

`LOW_CPU=true` prefers streams that can be passed on untouched. For a 2K camera
that is the 720p stream, at almost no CPU. It also keeps converted video to the
bit rate Apple Home asks for. A stream that is passed on has the bit rate of the
camera, also away from home, until the phone asks for less. Changing these settings needs no new pairing.

## Watching from away

Apple Home asks for little from away, reported are about 300 kbit/s, and the
connection may not carry more. So the app keeps to what is asked, in the asked
size at the full frame rate. That looks softer than at home. When the phone
asks for less during a view, or reports lost packets while it gets more than it
asked for, the app lowers the bit rate without interrupting the view.

HomeKit does not say where a phone is. A view counts as one at home only if all
of this is true, and as one from away otherwise:

- The video goes to an address in `HOME_NETWORKS`.
- That address is not a home hub. The app finds Apple TVs and HomePods on the
  network by itself. While it knows none, it takes every view for one from away
  and says so on the status page.
- The sound is asked for as at home, and the picture is larger than a watch's.

The log shows for every view what was asked, and why it counts as away. If
views at home are marked as "through the home hub", Apple Home sends them that
way at home as well.

To try for a better picture from away, set `REMOTE_BITRATE_KBPS`. Homebridge's
UniFi plugin uses 1000. If a view then stalls or stops, go back to `0`.

A view starts with the camera's next keyframe, so the wait depends on how often
the camera sends one. `INSTANT_START` avoids that wait.

## Instant start

With `INSTANT_START=true` the app keeps one stream per camera open all the time
and holds what came since the last keyframe, without converting it. A view then
shows that keyframe at once and goes on with the live picture a moment later.
The picture quality is the same.

Measured with four simulated cameras (10 Mbit/s each, a keyframe every 4
seconds) on a busy Intel i5-8259U:

| | off | on |
| --- | --- | --- |
| First picture, on average | 3.0 s | 1.2 s |
| CPU while nobody watches | none | about 20 % of one core |
| Memory of the app while nobody watches | 40 MB | 60 to 70 MB |
| Traffic from the console while nobody watches | none | about 44 Mbit/s, all day |

The traffic is the bit rate of the sharpest streams together. The time to gain
is half of the time between two keyframes. When a stream breaks off, the app
opens it again, and until then views start as without the setting. So does a
stream that is passed on untouched: when `LOW_CPU` does that for the usual view
of 1080p, the app keeps no stream of that camera open. The setting needs no new
pairing.

## Memory

Converting video takes the most: about 250 MB for each live view and 720 MB for
each recording of a 2K camera. Measured with four simulated 2K cameras (10
Mbit/s, half of them H.265) at 1080p with 30 fps and the highest bit rate, with
snapshots all the time, on a processor with 16 threads:

| | Memory | Processes and threads |
| --- | --- | --- |
| One view per camera | 0.9 GB | 450 |
| Four views per camera, the most there can be | 3.2 GB | 1,680 |
| One view per camera, all four recording, `INSTANT_START` on | 3.7 GB | 930 |
| Two views per camera, all four recording, `INSTANT_START` on | 4.4 GB | 1,310 |

ffmpeg starts more threads on a processor with more of them, and then needs more
memory too. The container may use 8 GB and 4096 threads. When it needs more,
the kernel ends a conversion. Raise `MEMORY_LIMIT` and `PIDS_LIMIT` if you have
many cameras or a processor with many threads.

## Recording in Apple Home

With `HOMEKIT_RECORDING=true` a camera also offers HomeKit Secure Video, which
needs an iCloud+ plan. Then choose Stream & Allow Recording in the camera's
settings in the Home app. The app reads one stream per camera all the time and
keeps the last seconds in memory. It converts while something is recorded; a
stream is only copied if it has a keyframe at least every 4 seconds. The app
measures that again about once an hour.

You can change this setting at any time. The pairing stays, and so do the
cameras, motion sensors and doorbells with their numbers, on which rooms and
automations depend. The app raises its configuration number, which tells Apple
Home to look again.

A camera that you turn off in the Home app then shows no live view and no new
picture there until you turn it on again. Protect is not affected.

## Two-way talk

With `TWO_WAY_TALK=true` a live view in the Home app has a talk button for every
camera with a speaker. The status page shows under Talk which cameras have one.

- If the button is missing after you change the setting, close the Home app and
  open it again. The pairing stays, and so do all rooms and automations.
- One phone at a time can talk through a camera. Another one gets its turn after
  two seconds of silence.
- The app opens the camera's speaker only when somebody talks, and lets it go
  after ten seconds of silence. If someone already talks through the camera in
  the Protect app, the status page says that it is busy.
- Trouble with talking never ends the live view.
- If `UNVR_API_KEY` is refused for this, the status page shows it under Last
  error.

This was tested with a simulated console only. How loud it is, how long the delay
is and whether you hear an echo depends on the camera.

## Lights

The status page lists the flood lights that the console knows. With `LIGHTS=true`
each one is a light in Apple Home, which can be switched and dimmed. UniFi lights
have six levels, so Apple Home may show 50 % after you ask for 45 %.

- Switching a light off does not change its settings in Protect. When it turns on
  for motion, Apple Home shows it as on, and it may turn on again by itself.
- The flood light in a camera is a light of its own named after the camera, like
  `Driveway Light`. It can be switched, but not dimmed.
- **Look at the list before you set `LIGHTS=true`.** Ubiquiti's description does not
  say clearly which cameras report a flood light. If the list shows a light that
  does not exist, add its name to `EXCLUDE_CAMERAS`.
- A light that is gone from Protect disappears from Apple Home after 24 hours.
  `EXCLUDE_CAMERAS` removes it at once.

You can turn both settings on and off at any time. The numbers of the cameras and
their services, on which rooms and automations depend, stay the same. A light gets
its old number back, but Apple Home forgets its room while it is off.

## Health

The status page shows the version of the app at the bottom, and the log shows
it at the start. Portainer shows the same number as the tag of the image, like
`homekit-cameras:0.2.0`, and Git has the tag `v0.2.0`. After an update it must
have changed. [README.md](README.md#version) tells how to find the exact commit.

`/healthz` answers as long as the app works. A console that is down does not
make the container unhealthy, because a restart would not help; the status page
and `/status.json` show it.

A camera that you remove from Protect disappears from Apple Home after 24
hours, so that a console problem does not cost you its room and automations.
`EXCLUDE_CAMERAS` removes it at once.

## When something breaks

- **The console restarts or the network is gone:** the app tries again, at least
  every 36 seconds. Cameras, rooms and automations stay. Views that run go on as
  long as the console still sends video. When a camera is back, the app reads it
  again at once, so that recordings have their first seconds soon.
- **A camera drops out during a view:** the picture freezes and goes on in the
  same view when the camera is back within 30 seconds. Then the view ends.
- **The server gets another address:** the app ends after a minute and Docker
  starts it again with the new one, unless `HOMEKIT_ADDRESS` names the old one.
- **The container is killed or the power fails:** the pairing and the camera
  list are written so that they stay whole, each with a copy (`.bak`). A
  missing or damaged file is replaced by its copy.

## Security

- Anyone on the home network can open the status page. It shows camera names,
  motion and errors, but never the API key or stream addresses. It cannot
  change anything. Do not make it reachable from the internet.
- The pairing code shows only until the first pairing, and only when the page is
  opened by address or by a name that exists only at home.
- Until then anyone who can open the page can pair, so pair soon after the first
  start. When the last person with full rights is removed from the bridge, the
  page shows the code again.
- When a device is removed from the home, its connections end within seconds. So do
  all live views and recordings that run at that moment, also those of others,
  who just open them again.
- A device that is not paired can keep few connections open and send little over
  them. Pairing needs far less, also after some wrong codes.
- The container runs without root rights, on a read-only file system.
- HomeKit pairing (SRP-3072, X25519, Ed25519) is fixed by Apple's protocol, so it
  cannot be made quantum-safe yet. Live video and the voice from a phone are
  encrypted with AES-128 (SRTP), which HomeKit prescribes as well.
- With `TWO_WAY_TALK=true` the voice goes from the server to the camera without
  encryption, because UniFi's API offers none for this. Someone who can listen in
  on the network between them can hear it.

## Update, back up, start over

Every deploy builds the image again, so there is nothing to pull. Each version
leaves its image on the server. To free the space, remove the unused ones in
Portainer under Images.

Pairing and the lists of cameras and lights are in `${DATA_DIR}/homekit-cameras`, so updates
keep them. Back up that folder and keep it private, as it holds the pairing
keys.

To pair from scratch, remove the bridge in the Home app, stop the stack, move
the whole folder away and start again. A missing `homekit.state` alone comes back from
its copy.

## If something is wrong

| What you see | What to do |
| --- | --- |
| Certificate message on the page | Compare the fingerprint, then set the variable it names |
| The console refused the API key | Create a new key and update `UNVR_API_KEY` |
| Home stays at "setting up" | See Pairing hangs below |
| A camera's tile stays dark | Look for `no new picture` in the log: the console was slow or refused a snapshot. For up to 90 seconds the last picture is shown instead |
| A tile is dark for some seconds after a live view | See A dark tile below |
| `HOMEKIT_ADDRESS is` ... in the log, and the app does not start | The server does not have that address; correct it or leave it empty |
| The bridge does not show up in Home | Check UDP 5353, and `HOMEKIT_ADDRESS` if the page shows the wrong address |
| `is damaged or missing` in the log | The file had no good copy; restore the data folder from a backup. With `lights.json` only the lights are missing until then |
| `address already in use` in the log | Set another `HOMEKIT_PORT` or `STATUS_PORT` |
| Recording stays off | Choose Stream & Allow Recording for the camera in the Home app |
| No talk button | See Two-way talk; the column Talk must say Ready |
| `Talk: ` ... under Last error | The live view is not affected. For `someone else uses this`, end the talk in the Protect app |
| A doorbell is only a camera | Add its name to `DOORBELL_CAMERAS` |

### A dark tile

The column Last snapshot on the status page tells whether the picture was late.
Under the last snapshot it shows the first one after a live view: how long after
the view the Home app asked, how long the app took to answer, and what it sent:

| Result | Meaning |
| --- | --- |
| `fresh` | A new picture from the console |
| `reused` | The picture from at most 5 seconds before |
| `failed` | The console was slow or refused; an older picture was shown if there was one |

If the answer took well under a second and was not `failed`, the picture was
there in time, and the Home app darkened the tile itself. If it took seconds,
the console was slow. Every picture that took longer than a second also gets a
line with `slow snapshot` in the log.

### Pairing hangs

Discovery can work while pairing does not, because a firewall such as ufw lets
multicast DNS through but not `HOMEKIT_PORT`. The log shows how far a phone gets:

| Last line in the log | Meaning |
| --- | --- |
| No `Connection made to` with the phone's address | The phone cannot reach the server: firewall, VLAN, or a wrong address on the status page |
| `Connection made to` | It got through but did not start pairing |
| `Pairing: a phone started` | The phone gave up or lost the connection |
| `Pairing: the phone sent a wrong code` | Use the code on the status page; after five wrong ones wait for the time the log names |
| `Pairing: done` | Paired; what follows happens in the Home app |

The firewall rules are under Before you start. After changing them, cancel in
the Home app and add the bridge again; the container can keep running.

A slow or silent console does not hold up pairing.
