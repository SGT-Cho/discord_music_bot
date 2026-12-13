"""Small in-memory index for local YouTube titles and artists."""

import re
import unicodedata
from bisect import bisect_left
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from heapq import heapify, heappop


_LABELS = re.compile(
    r"[\[(]\s*(?:(?:official\s+)?(?:music\s*video|mv|audio|video|lyrics?|visualizer)|가사|뮤직비디오)"
    r"(?:\s*[/|]\s*(?:lyrics?|가사))?\s*[\])]",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[\W_]+")


def normalized(text: str) -> str:
    folded = unicodedata.normalize("NFKC", text).casefold()
    return _NON_ALNUM.sub("", folded)


@dataclass(frozen=True)
class SearchEntry:
    video_id: str
    title: str
    uploader: str
    aliases: frozenset[str]
    terms: str
    _ordered_aliases: tuple[str, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        object.__setattr__(self, "_ordered_aliases", tuple(sorted(self.aliases)))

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
        folded_title, folded_clean = normalized(title), normalized(clean)
        names = {folded_title, folded_clean}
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
            names.add(folded_clean + artist)
        names.discard("")
        return cls(video_id, title.strip(), uploader, frozenset(names), folded_title + " " + artist)

    def rank(self, query, words):
        if query in self.aliases:
            return 0
        position = bisect_left(self._ordered_aliases, query)
        if position < len(self._ordered_aliases) and self._ordered_aliases[position].startswith(query):
            return 1
        if query in self.terms or all(word in self.terms for word in words):
            return 2
        return None


class SearchIndex(MutableMapping[str, SearchEntry]):
    """Keep exact aliases current whenever cached track metadata changes."""

    def __init__(self):
        self._entries: dict[str, SearchEntry] = {}
        self._aliases: dict[str, list[str]] = {}

    def __getitem__(self, video_id):
        return self._entries[video_id]

    def __setitem__(self, video_id, entry):
        if video_id in self._entries:
            del self[video_id]
        self._entries[video_id] = entry
        for alias in entry.aliases:
            self._aliases.setdefault(alias, []).append(video_id)

    def __delitem__(self, video_id):
        entry = self._entries.pop(video_id)
        for alias in entry.aliases:
            ids = self._aliases[alias]
            ids.remove(video_id)
            if not ids:
                del self._aliases[alias]

    def __iter__(self):
        return iter(self._entries)

    def __len__(self):
        return len(self._entries)

    def ranked(self, query, words, *, exact=False):
        if exact:
            matches = [(0, self._entries[video_id]) for video_id in self._aliases.get(query, ())]
        else:
            matches = ((entry.rank(query, words), entry) for entry in self._entries.values())
        ordered = [(rank, len(entry.title), entry.video_id, entry)
                   for rank, entry in matches if rank is not None]
        heapify(ordered)
        while ordered:
            yield heappop(ordered)[3]
