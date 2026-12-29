"""One ordered application download, while retaining individually inspectable sources."""

from pathlib import Path

SCRIPTS = (
    "i18n",
    "theme",
    "cache",
    "dialogs",
    "filters",
    "export",
    "metrics",
    "admin-session",
    "youtube-admin",
    "collection-monitor",
    "platforms",
    "ui",
    "favourites",
    "youtube",
    "catalog",
    "track-menu",
    "search",
    "player",
    "stations",
    "playlists",
    "listening-timer",
    "home",
    "radio-page",
    "library",
    "compare",
    "music-review",
    "admin",
    "charts",
    "dashboard",
    "navigation",
    "pwa",
)


def application_bundle():
    return b"\n;\n".join((Path("app/static") / f"{name}.js").read_bytes() for name in SCRIPTS)
