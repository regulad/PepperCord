"""PepperCord's compliant mode, for where a platform's rules bind the bot, as Discord's Terms of Service do.

PEPPERCORD_COMPLIANT turns it on. In it, the extensions that aren't compliant don't load: music and downloads, and the
PO token provider their yt-dlp would ask.
"""

from collections.abc import Mapping

DISABLED_EXTENSIONS = frozenset(
    {
        "extensions.audio.music",
        "extensions.external.youtube_dl_ext",
        "extensions.external.pot_provider",
    }
)


def is_compliant(config: Mapping[str, str]) -> bool:
    """Whether compliant mode is on: any value of PEPPERCORD_COMPLIANT but 0."""
    return config.get("PEPPERCORD_COMPLIANT", "").strip() not in ("", "0")


def disabled_extensions(config: Mapping[str, str]) -> frozenset[str]:
    """The extensions that aren't loaded."""
    return DISABLED_EXTENSIONS if is_compliant(config) else frozenset()


__all__: list[str] = ["DISABLED_EXTENSIONS", "disabled_extensions", "is_compliant"]
