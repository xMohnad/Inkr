from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
from collections import OrderedDict
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from fontTools.ttLib import TTFont, TTLibError
from fontTools.ttLib.ttCollection import TTCollection

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from pymkv import MKVTrack

__all__ = [
    "FONT_FILE_EXTENSIONS",
    "SUPPORTED_SUBTITLE_CODECS",
    "FontFile",
    "FontLibrary",
    "FontUsage",
    "SubtitleFontInfo",
    "analyze_ass_file",
    "analyze_ass_lines",
    "analyze_subtitle_fonts",
    "is_subtitle_track",
    "is_supported_subtitle",
]

logging.getLogger("fontTools").setLevel(logging.CRITICAL)

SUPPORTED_SUBTITLE_CODECS: frozenset[str] = frozenset({"SubStationAlpha"})
"""mkvmerge's human-readable codec name, shared by both ASS and SSA."""

FONT_FILE_EXTENSIONS: frozenset[str] = frozenset({".ttf", ".otf", ".ttc", ".otc"})
"""File extensions treated as fonts when scanning a folder."""

_SUBTITLE_FILE_EXTENSIONS: frozenset[str] = frozenset({".ass", ".ssa"})
_NAME_IDS: frozenset[int] = frozenset({1, 4, 16})  # Family, Full name, Typographic family
_ITALIC_OR_OBLIQUE_MASK = 1 | (1 << 9)  # OS/2 fsSelection: bit 0 = Italic, bit 9 = Oblique
_MAX_CACHE_SIZE = 32

_CacheKey = tuple[Path, int, int, int]
_analysis_cache: OrderedDict[_CacheKey, SubtitleFontInfo] = OrderedDict()
_analysis_cache_lock = threading.Lock()


def is_subtitle_track(track: MKVTrack) -> bool:
    """Return whether `track` is a subtitle track."""
    return (track.track_type or "").lower() == "subtitles"


def is_supported_subtitle(track: MKVTrack) -> bool:
    """Return whether `track` is a subtitle format this module can parse (ASS/SSA)."""
    return (track.track_codec or "") in SUPPORTED_SUBTITLE_CODECS


def _normalize_font_name(name: str) -> str:
    """Strip the '@' prefix ASS uses for vertical text (e.g. '@Arial' -> 'Arial')."""
    name = name.strip()
    if name.startswith("@"):
        name = name[1:].strip()
    return name


def _parse_weight(value: str) -> int:
    r"""Parse a \b tag value into an OS/2-style weight (100-900)."""
    try:
        val = round(float(value))
    except ValueError:
        return 400
    if val == 0:
        return 400
    if val == 1:
        return 700
    if val < 100:
        return 400
    return val


def _parse_bool_field(value: str) -> bool:
    """Return whether a Style Bold/Italic field ('-1'/'1' vs '0') is true."""
    return value.strip() not in ("", "0")


class FontUsage(NamedTuple):
    """A font name plus the weight/italic state it was used with."""

    name: str
    weight: int = 400
    italic: bool = False

    @property
    def normalized_name(self) -> str:
        """Return the case-folded, stripped font name used for matching and sorting."""
        return self.name.strip().lower()

    @property
    def is_bold(self) -> bool:
        """Return whether this usage is bold."""
        return self.weight >= 700

    @property
    def sort_key(self) -> tuple[str, int, bool]:
        """Return a stable sort key for displaying usages."""
        return (self.normalized_name, self.weight, self.italic)


class FontFile(NamedTuple):
    """One font face found on disk, with the info needed to match it to a `FontUsage`."""

    path: Path
    family_names: frozenset[str]
    weight: int = 400
    italic: bool = False

    def match_key(self, usage: FontUsage) -> tuple[bool, int]:
        """Return a ranking key comparing this face to `usage` (lower is better)."""
        return (self.italic != usage.italic, abs(self.weight - usage.weight))


@dataclass(frozen=True, slots=True)
class SubtitleFontInfo:
    """Fonts a subtitle track needs, deduplicated and sorted, plus embedding state."""

    usages: tuple[FontUsage, ...] = ()
    has_embedded_fonts: bool = False

    @classmethod
    def from_usages(cls, usages: Iterable[FontUsage], *, has_embedded_fonts: bool = False) -> SubtitleFontInfo:
        """Build a deduplicated, sorted `SubtitleFontInfo` from raw usages."""
        ordered = tuple(sorted(set(usages), key=lambda u: u.sort_key))
        return cls(usages=ordered, has_embedded_fonts=has_embedded_fonts)

    def __len__(self) -> int:
        """Return the number of distinct font usages."""
        return len(self.usages)

    def __iter__(self) -> Iterator[FontUsage]:
        """Iterate over the distinct font usages in display order."""
        return iter(self.usages)


@dataclass(frozen=True, slots=True)
class FontLibrary:
    """An immutable, name-indexed collection of font faces for fast matching."""

    faces: tuple[FontFile, ...] = ()
    _by_name: dict[str, tuple[FontFile, ...]] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_faces(cls, faces: Iterable[FontFile]) -> FontLibrary:
        """Build an indexed library from an iterable of `FontFile` objects."""
        face_tuple = tuple(faces)
        buckets: dict[str, list[FontFile]] = {}
        for face in face_tuple:
            for name in face.family_names:
                buckets.setdefault(name.strip().lower(), []).append(face)
        return cls(
            faces=face_tuple,
            _by_name={name: tuple(group) for name, group in buckets.items()},
        )

    @classmethod
    def scan(cls, directory: Path) -> FontLibrary:
        """Scan `directory` recursively for font files and index every readable face."""
        faces: list[FontFile] = []
        for root, _, files in os.walk(directory):
            for name in files:
                if os.path.splitext(name)[1].lower() in FONT_FILE_EXTENSIONS:
                    faces.extend(_read_font_faces(Path(root, name)))
        return cls.from_faces(faces)

    def __len__(self) -> int:
        """Return the number of indexed font faces."""
        return len(self.faces)

    def __bool__(self) -> bool:
        """Return whether the library contains at least one font face."""
        return bool(self.faces)

    def __iter__(self) -> Iterator[FontFile]:
        """Iterate over all indexed font faces."""
        return iter(self.faces)

    def match(self, usage: FontUsage) -> FontFile | None:
        """Return the face that best matches `usage`, or `None` if not found."""
        candidates = self._by_name.get(usage.normalized_name)
        if not candidates:
            return None
        return min(candidates, key=lambda face: face.match_key(usage))

    def match_all(self, usages: Iterable[FontUsage]) -> dict[FontUsage, FontFile | None]:
        """Match every usage in `usages` against this library."""
        return {usage: self.match(usage) for usage in usages}


@dataclass(frozen=True, slots=True)
class _ParsedAss:
    """The subset of an ASS/SSA file relevant to font detection."""

    styles: dict[str, FontUsage]
    dialogue_lines: list[tuple[str, str]]
    """(style name, raw text) for each Dialogue event."""
    has_embedded_fonts: bool


def _parse_ass_minimal(lines: Iterable[str]) -> _ParsedAss:
    """Parse the fields needed for font detection out of ASS/SSA source lines."""
    styles: dict[str, FontUsage] = {}
    dialogue_lines: list[tuple[str, str]] = []
    has_fonts_section = False
    section = ""

    for line in lines:
        if not (line := line.strip()):
            continue

        if line[0] == "[" and line[-1] == "]":
            section = line.lower()
            continue

        if section == "[fonts]":
            has_fonts_section = True
            continue

        if section == "[graphics]":
            continue

        prefix = line[:9].lower()

        if section == "[events]" and prefix.startswith("dialogue:"):
            parts = line[9:].split(",", 9)
            if len(parts) == 10:
                dialogue_lines.append((parts[3].strip(), parts[9]))

        elif section in ("[v4+ styles]", "[v4 styles]") and prefix.startswith("style:"):
            parts = line[6:].split(",", 9)
            if len(parts) < 9 or not (name := parts[0].strip()):
                continue

            styles[name] = FontUsage(
                name=_normalize_font_name(parts[1]),
                weight=700 if _parse_bool_field(parts[7]) else 400,
                italic=_parse_bool_field(parts[8]),
            )

    return _ParsedAss(styles, dialogue_lines, has_fonts_section)


_RELEVANT_RE = re.compile(r"\\(?:fn|r|i\d|b\d)")

_TAG_RE = re.compile(
    r"\\(?:"
    r"fn(?P<fn>[^\\}]*)"
    r"|r(?P<r>[^\\}]*)"
    r"|i(?P<i>\d)"
    r"|b(?P<b>\d+)"
    r"|[a-z]+\([^)]*\)"
    r")"
)
"""Matches tracked tags (\\fn, \\r, \\i, \\b); the last branch consumes and skips tags with (...) arguments."""


def _extract_font_usages(parsed: _ParsedAss) -> set[FontUsage]:
    r"""Walk every dialogue line and collect every distinct font/weight/italic combo used.

    Limitation: font changes inside \t(...) animated transforms aren't tracked.
    """
    styles = parsed.styles
    default = styles.get("Default") or next(iter(styles.values()), None)
    if default is None:
        return set()

    usages: set[FontUsage] = set()
    has_relevant_tag = _RELEVANT_RE.search
    iter_tags = _TAG_RE.finditer

    for style, text in parsed.dialogue_lines:
        line_style = styles.get(style, default)
        usages.add(line_style)

        if "\\" not in text or has_relevant_tag(text) is None:
            continue

        current = line_style
        for m in iter_tags(text):
            if (tag := m.lastgroup) is None:
                continue

            value = m.group(tag).strip()

            if tag == "r":
                current = styles.get(value, line_style) if value else line_style
            elif tag == "b" and value:
                current = FontUsage(current.name, _parse_weight(value), current.italic)
            elif tag == "i" and value:
                current = FontUsage(current.name, current.weight, value != "0")
            else:  # fn
                name = _normalize_font_name(value) if value else line_style.name
                current = FontUsage(name, current.weight, current.italic)

            usages.add(current)

    return usages


def _extract_face_info(path: Path, tt: TTFont) -> FontFile | None:
    """Build a `FontFile` from an open `TTFont`, or `None` if it has no usable name."""
    if "name" not in tt:
        return None

    names: set[str] = set()
    for record in tt["name"].names:
        if record.nameID not in _NAME_IDS:
            continue
        with suppress(UnicodeDecodeError, LookupError):
            if name := record.toUnicode().strip():
                names.add(name.lower())

    if not names:
        return None

    weight, italic = 400, False
    if "OS/2" in tt:
        os2 = tt["OS/2"]
        weight = int(getattr(os2, "usWeightClass", 400)) or 400
        fs = getattr(os2, "fsSelection", 0)
        italic = bool(fs & _ITALIC_OR_OBLIQUE_MASK)

    return FontFile(path=path, family_names=frozenset(names), weight=weight, italic=italic)


def _read_font_faces(path: Path) -> list[FontFile]:
    """Return a `FontFile` for each usable face in `path`, skipping unreadable files."""
    try:
        with path.open("rb") as f:
            magic = f.read(4)
            f.seek(0)
            if magic == b"ttcf":
                tt_fonts = TTCollection(f, lazy=True).fonts
            elif magic in (b"\x00\x01\x00\x00", b"OTTO"):
                tt_fonts = [TTFont(f, lazy=True)]
            else:
                return []

            results: list[FontFile] = []
            for tt in tt_fonts:
                if (face := _extract_face_info(path, tt)) is not None:
                    results.append(face)
            return results
    except (OSError, TTLibError, ValueError):
        return []


def analyze_ass_lines(lines: Iterable[str]) -> SubtitleFontInfo:
    """Analyze ASS/SSA subtitle lines and return the fonts they require."""
    parsed = _parse_ass_minimal(lines)
    usages = _extract_font_usages(parsed)
    return SubtitleFontInfo.from_usages(usages, has_embedded_fonts=parsed.has_embedded_fonts)


def analyze_ass_file(path: Path) -> SubtitleFontInfo:
    """Analyze an ASS/SSA subtitle file on disk and return the fonts it requires."""
    with path.open(encoding="utf-8-sig", errors="ignore") as f:
        return analyze_ass_lines(f)


def _cache_key(track: MKVTrack) -> _CacheKey | None:
    """Build a lightweight cache key for `track` without retaining the track object."""
    try:
        source = Path(track.file_path).resolve()
        stat = source.stat()
    except OSError:
        return None
    return (source, track.track_id, stat.st_mtime_ns, stat.st_size)


def analyze_subtitle_fonts(track: MKVTrack) -> SubtitleFontInfo:
    """Return the fonts `track` needs, and whether it already embeds fonts.

    Results are cached in a bounded cache keyed on source path, track ID,
    modification time, and file size.

    Raises:
        ValueError: if `track` isn't a subtitle track, or isn't in a
            supported format (ASS/SSA).
    """
    if not is_subtitle_track(track):
        raise ValueError("Selected track is not a subtitle track.")

    if not is_supported_subtitle(track):
        raise ValueError(f"Font checking isn't supported for '{track.track_codec}' subtitles (only ASS/SSA).")

    key = _cache_key(track)
    if key is not None:
        with _analysis_cache_lock:
            if (cached := _analysis_cache.get(key)) is not None:
                _analysis_cache.move_to_end(key)
                return cached

    source = Path(track.file_path)
    if source.suffix.lower() in _SUBTITLE_FILE_EXTENSIONS:
        info = analyze_ass_file(source)
    else:
        with tempfile.TemporaryDirectory() as tmp_dir:
            output = Path(track.extract(tmp_dir, silent=True))
            info = analyze_ass_file(output)

    if key is not None:
        with _analysis_cache_lock:
            _analysis_cache[key] = info
            _analysis_cache.move_to_end(key)
            if len(_analysis_cache) > _MAX_CACHE_SIZE:
                _analysis_cache.popitem(last=False)

    return info
