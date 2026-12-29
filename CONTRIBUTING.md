# Contributing

Bug reports and small fixes are welcome. For something bigger please open an
issue first, so that nobody works for nothing.

## Report a bug

- The version from the bottom of the status page, and the version of Protect
- Your camera model, and whether the view was at home or away
- The log around the problem: `docker compose logs homekit-cameras`. Set
  `LOG_LEVEL=DEBUG` for the ffmpeg commands.

Read the log before you post it. It has no API key or stream addresses, but it
does have the names of your cameras and addresses in your network.

Security problems go a [different way](SECURITY.md).

## Change the code

The README has the [layout of the code](README.md#how-it-works) and the
[commands for the checks](README.md#development). You need no camera and no
UniFi console: the tests bring a pretend one.

- Every change in behavior comes with a test.
- Use made-up names, and addresses from the ranges for documentation, like
  `192.0.2.1`, in code and tests.
- New dependencies need a very good reason. Never write cryptography yourself.
- Leave the version numbers alone; the release sets them.

GitHub gets a copy of our own repository. So we take an accepted pull request
into ours, and it shows up on GitHub with the next release, with you named as
co-author. The pull request is then closed by hand instead of merged.

What you contribute is under the [GNU AGPL 3.0 or later](LICENSE), like the rest.
