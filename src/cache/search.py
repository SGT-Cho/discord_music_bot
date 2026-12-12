"""Small in-memory index for local YouTube titles and artists."""

import re
import unicodedata
from dataclasses import dataclass


_LABELS = re.compile(
    r"[\[(]\s*(?:(?:official\s+)?(?:music\s*video|mv|audio|video|lyrics?|visualizer)|가사|뮤직비디오)"
    r"(?:\s*[/|]\s*(?:lyrics?|가사))?\s*[\])]",
    re.IGNORECASE,
)


def normalized(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return "".join(c for c in folded if c.isalnum())


@dataclass(frozen=True)
class SearchEntry:
    video_id: str
    title: str
    uploader: str
    aliases: frozenset[str]
    terms: str

    @classmethod
    def build(cls, video_id, data):
        title = data.get("title")
        if not isinstance(title, str) or not title.strip() or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            return None
        title = unicodedata.normalize("NFC", title)
        uploader = data.get("uploader")
        uploader = unicodedata.normalize("NFC", uploader.strip()) if isinstance(uploader, str) else ""
        artist = normalized(uploader.removesuffix(" - Topic"))
        clean = _LABELS.sub(" ", title).strip()
        parts = re.split(r"\s+[-–—]\s+", clean, maxsplit=1)
        names = {normalized(title), normalized(clean)}
        if len(parts) == 2:
            left, right = map(normalized, parts)
            # Some uploads use 'Track - Artist (Album)' instead of
            # 'Artist - Track'. Use the uploader to disambiguate the order.
            right_credit = normalized(parts[1].split("(", 1)[0])
            if artist and artist == right_credit:
                names.update((left, artist + left, left + artist))
            else:
                names.update((right, right + left))
                # Bilingual artist credits such as '가수 (Artist) - Track'.
                # Do not strip qualifiers like '(Live)' from the song title.
                credit = re.fullmatch(r"(.+?)\s*\(([^()]+)\)", parts[0].strip())
                if credit:
                    for alias in map(normalized, credit.groups()):
                        names.update((alias + right, right + alias))
        if artist:
            names.update(artist + name for name in tuple(names))
            names.add(normalized(clean) + artist)
        names.discard("")
        return cls(video_id, title.strip(), uploader, frozenset(names), normalized(title) + " " + artist)

    def rank(self, query, words):
        if query in self.aliases:
            return 0
        if any(name.startswith(query) for name in self.aliases):
            return 1
        if query in self.terms or all(word in self.terms for word in words):
            return 2
        return None
