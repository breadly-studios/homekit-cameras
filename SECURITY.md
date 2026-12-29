# Security

## Report a problem

Please don't open a public issue for a security problem. On this repository's
GitHub page choose **Security**, then **Report a vulnerability**. Only the
maintainers can read the report.

Tell us the version from the bottom of the status page, what an attacker needs,
and how to repeat it. Leave out your API key, your pairing code and the contents
of the data folder.

This is a small project in our spare time, so we can't promise a time for an
answer. Fixes go into the newest version only.

## What to expect of the app

- It is made for a home network. Never make its ports reachable from the
  internet; Apple Home reaches it from away through your home hub.
- Anyone on the home network can open the status page, and can pair until the
  first pairing is done.
- The UniFi API key can do more than this app needs, because UniFi has no
  read-only keys. Keep it out of issues and logs that you share.
- The data folder holds the pairing keys. Keep it and its backups private.

[DEPLOY.md](DEPLOY.md#security) has the details.
