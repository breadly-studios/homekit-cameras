# Changelog

What is different in each version. Versions before 0.6.7 have only their tags.

## 0.6.8

### When you update

Nothing to do: no setting has changed.

### Changed

- The library `anyio` is now 4.17.0. That version closes a security hole that this app could not be attacked through,
  because it does not use the affected part.
- The status page has the newest version of our look: a new drawing of the city in the background, stronger contrast, and
  text that grows with the text size set in the browser.

## 0.6.7

### When you update

Nothing to do: no setting has changed.

### Fixed

- When many cameras come back at the same moment, for example after the console has restarted, the video of all of them
  starts again. Before, some of these connections could be cut off right away.
- Recordings follow it better when a camera changes its stream. Before, the app could go on with old values and then copy
  a recording with too few keyframes, or convert it for no reason.
- The recording buffer no longer moves to a stream that has just failed.
- A stream whose keyframes can't be measured is only tried again at the next look, and its recordings are converted
  until then.

### Changed

- With debug logging on, the log says once when two-way talk drops sound that came back from the camera's own stream.
