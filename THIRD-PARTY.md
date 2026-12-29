# What comes from others

homekit-cameras itself is under the [GNU AGPL 3.0 or later](LICENSE). Everything
below can be used together with it.

## In this repository

| What | Where | License |
| --- | --- | --- |
| [Overpass and Overpass Mono](https://github.com/RedHatOfficial/Overpass), Latin subsets | `src/homekit_cameras/breadly/fonts/` | SIL Open Font License 1.1, in [OFL.txt](src/homekit_cameras/breadly/fonts/OFL.txt) |
| [UI Colors](https://iamsajid.com/ui-colors/) by Sajid: names and formula of the green palette | `src/homekit_cameras/breadly/breadly.css` | MIT |

The other pictures, the logo and the style sheet are our own.

## Installed by the build

Nothing of this is in the repository. `docker compose build` downloads it, with
the versions and hashes in `uv.lock` for the Python packages.

| What | License |
| --- | --- |
| HAP-python | Apache-2.0 |
| cryptography, chacha20poly1305-reuseable | Apache-2.0 or BSD-3-Clause |
| httpx, httpcore, idna, pylibsrtp, pycparser | BSD-3-Clause |
| anyio, h11, ifaddr | MIT |
| cffi | MIT-0 |
| typing-extensions | PSF-2.0 |
| certifi | MPL-2.0 |
| zeroconf | LGPL-2.1-or-later |
| ffmpeg, from Debian | GPL-2.0-or-later as Debian builds it |

The app starts ffmpeg as a separate program and uses zeroconf as an unchanged
library. Both licenses allow that.

**If you pass on a built image**, you also pass on ffmpeg, zeroconf and the rest
of Debian. Their licenses then apply to you, among them the duty to offer the
source code of the GPL and LGPL parts. That is why this project publishes only
its source and no image.
