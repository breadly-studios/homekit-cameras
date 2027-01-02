"""The look of the status page: the Breadly Studios design language, Night Shift."""

from __future__ import annotations

import re
from importlib import resources

# breadly/ is an unchanged copy of dist/ from our design language, a repository of its own. To
# update it, copy the folder of a newer tag over it. logo.svg is its small Night Shift icon.
_FOLDER = resources.files(__package__) / "breadly"
_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".woff2": "font/woff2",
    ".svg": "image/svg+xml",
    ".png": "image/png",
}


def _read() -> dict[str, tuple[str, bytes]]:
    names = ["breadly.css", "logo.svg"]
    names += [f"fonts/{f.name}" for f in (_FOLDER / "fonts").iterdir() if f.name.endswith("woff2")]
    names += [f"images/{f.name}" for f in (_FOLDER / "images").iterdir()]
    return {
        f"/breadly/{name}": (_TYPES[name[name.rindex(".") :]], (_FOLDER / name).read_bytes())
        for name in names
    }


# Everything the page may load, by path. Nothing else is ever read for a request.
FILES = _read()
_match = re.search(rb"design language ([\d.]+)", FILES["/breadly/breadly.css"][1])
VERSION = _match[1].decode() if _match else ""

HEAD = (
    '<meta name="theme-color" content="#08070f">'
    f'<link rel="icon" href="/breadly/logo.svg?v={VERSION}" type="image/svg+xml">'
    f'<link rel="stylesheet" href="/breadly/breadly.css?v={VERSION}">'
)
LOGO = f'<img src="/breadly/logo.svg?v={VERSION}" alt="" width="40" height="40">'

STYLE = """
main{max-width:76rem;margin:0 auto;padding:var(--space-24) var(--space-16) var(--space-32)}
header{display:flex;align-items:center;gap:var(--space-12)}h1,h2,p{margin:0}
.facts{margin:var(--space-16) 0 0;color:var(--text-soft)}.facts p{margin-top:var(--space-4)}
h2{margin:var(--space-32) 0 var(--space-12)}.scroll{overflow-x:auto;padding:var(--space-4) 0}
.br-table td{vertical-align:top}.br-table tr:last-child td{border-bottom:0}
main>p{margin-top:var(--space-12)}.pin{margin-top:var(--space-12);font:600 1.75rem var(--font-mono)}
.qr{width:14rem;margin-top:var(--space-12)}
small{font-size:.8125rem;color:var(--text-muted)}footer{margin-top:var(--space-24)}
footer a{color:inherit}
"""

_MARKS = {"good": "M2.5 6.5l2.5 2.5 4.5-6", "critical": "M3 3l6 6M9 3l-6 6"}


def state(kind: str, words: str) -> str:
    """A state as a mark and words, never color alone. The words are already escaped."""
    mark = f'<i><svg viewBox="0 0 12 12" aria-hidden="true"><path d="{_MARKS[kind]}"/></svg></i>'
    return f'<span class="br-status {kind}">{mark}{words}</span>'
