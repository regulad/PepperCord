"""PepperCord's compliant mode, for where a platform's rules bind the bot, as Discord's app verification does.

PEPPERCORD_COMPLIANT turns it on. In it, the music extension doesn't load, and downloads refuse adult websites and
anything a site marks 18+.

An adult website is one that Cloudflare's family resolver filters, along with malware. The resolver is asked over HTTPS,
since a network can intercept plain DNS.
"""

import json
from collections.abc import Callable, Mapping
from functools import lru_cache
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

# 1.1.1.1 for Families, which answers 0.0.0.0 or :: for what it filters.
FAMILY_RESOLVER = "https://family.cloudflare-dns.com/dns-query"
FILTERED_ADDRESSES = frozenset({"0.0.0.0", "::"})
# yt-dlp skips anything a site rates above this.
AGE_LIMIT = 17
DISABLED_EXTENSIONS = frozenset({"extensions.audio.music"})


def is_compliant(config: Mapping[str, str]) -> bool:
    """Whether compliant mode is on: any value of PEPPERCORD_COMPLIANT but 0."""
    return config.get("PEPPERCORD_COMPLIANT", "").strip() not in ("", "0")


def disabled_extensions(config: Mapping[str, str]) -> frozenset[str]:
    """The extensions that aren't loaded."""
    return DISABLED_EXTENSIONS if is_compliant(config) else frozenset()


@lru_cache(maxsize=1024)
def is_filtered_host(host: str) -> bool:
    """Whether the family resolver filters a host. Raises if it can't be asked, so that a download fails closed."""
    request = Request(
        f"{FAMILY_RESOLVER}?name={quote(host)}&type=A",
        headers={"Accept": "application/dns-json"},
    )
    with urlopen(request, timeout=10) as response:
        answers = json.load(response).get("Answer", [])
    return any(answer.get("data") in FILTERED_ADDRESSES for answer in answers)


class DownloadGate:
    """A yt-dlp match_filter that refuses adult content, and remembers that it has."""

    def __init__(self, is_filtered: Callable[[str], bool] = is_filtered_host) -> None:
        self.refused = False
        self._is_filtered = is_filtered

    def __call__(
        self, info: Mapping[str, object], *, incomplete: bool = False
    ) -> str | None:
        return "Refused as adult content" if self.refuses(info) else None

    def refuses(self, info: Mapping[str, object]) -> bool:
        """Whether a video, or any entry of a playlist, is rated 18+ or comes from an adult website."""
        age = info.get("age_limit")
        hosts = {
            urlsplit(str(info.get(key) or "")).hostname
            for key in ("url", "webpage_url")
        }
        entries = info.get("entries")
        refused = (
            (isinstance(age, int) and age > AGE_LIMIT)
            or any(self._is_filtered(host) for host in hosts if host)
            or (
                isinstance(entries, list)
                and any(self.refuses(entry) for entry in entries if entry)
            )
        )
        self.refused = self.refused or refused
        return refused


__all__: list[str] = [
    "AGE_LIMIT",
    "DISABLED_EXTENSIONS",
    "DownloadGate",
    "disabled_extensions",
    "is_compliant",
    "is_filtered_host",
]
