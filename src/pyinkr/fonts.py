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

_STYLE_SECTIONS: frozenset[str] = frozenset({"[v4 styles]", "[v4+ styles]"})
_PARSED_SECTIONS: frozenset[str] = frozenset({"[events]", "[fonts]", *_STYLE_SECTIONS})

_HAS_TAG_RE = re.compile(r"\\(?:fn|r|[bip]\d*(?![a-zA-Z0-9]))")
_TAG_RE = re.compile(r"\\(?:t\([^)]*\)|(fn[^\\]*|r[^\\]*|[bip]\d*(?![a-zA-Z0-9])))")
"""Matches tracked ASS override tags (\\fn, \\r, \\b, \\i, \\p) while skipping \\t(...)."""
_has_tag = _HAS_TAG_RE.search
_find_tags = _TAG_RE.findall

_CacheKey = tuple[Path, int, int, int]
_analysis_cache: OrderedDict[_CacheKey, SubtitleFontInfo] = OrderedDict()
_analysis_cache_lock = threading.Lock()


def is_subtitle_track(track: MKVTrack) -> bool:
    """Return whether `track` is a subtitle track."""
    return (track.track_type or "").lower() == "subtitles"


def is_supported_subtitle(track: MKVTrack) -> bool:
    """Return whether `track` is a subtitle format this module can parse (ASS/SSA)."""
    return (track.track_codec or "") in SUPPORTED_SUBTITLE_CODECS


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


def _normalize_font_name(name: str) -> str:
    """Strip the '@' prefix ASS uses for vertical text (e.g. '@Arial' -> 'Arial')."""
    return name.strip().removeprefix("@")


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


def _has_visible_text(segment: str) -> bool:
    """Return whether a plain-text segment contains anything besides ASS line breaks."""
    if "\\" in segment:
        return bool(segment.replace("\\N", "").replace("\\n", ""))
    return bool(segment)


def _apply_override_block(
    block: str,
    current: FontUsage,
    reset: FontUsage,
    drawing: int,
    line_style: FontUsage,
    styles: dict[str, FontUsage],
) -> tuple[FontUsage, FontUsage, int]:
    """Apply tracked tags inside a single `{...}` override block and return updated state."""
    for tok in _find_tags(block):
        if not tok:
            continue

        tag = tok[0]
        if tag == "f":  # \fn<name>
            name = _normalize_font_name(tok[2:])
            if not name or name == "0":
                name = reset.name
            if name != current.name:
                current = FontUsage(name, current.weight, current.italic)
        elif tag == "b":  # \b[weight]
            val = tok[1:]
            weight = _parse_weight(val) if val else reset.weight
            if weight != current.weight:
                current = FontUsage(current.name, weight, current.italic)
        elif tag == "i":  # \i[0|1]
            val = tok[1:]
            italic = (int(val) != 0) if val else reset.italic
            if italic != current.italic:
                current = FontUsage(current.name, current.weight, italic)
        elif tag == "p":  # \p[level]
            val = tok[1:]
            drawing = int(val) if val else 0
        else:  # \r[style]
            val = tok[1:].strip()
            current = styles.get(val, line_style) if val else line_style
            reset = current

    return current, reset, drawing


def _process_dialogue_text(
    text: str,
    line_style: FontUsage,
    styles: dict[str, FontUsage],
    usages: set[FontUsage],
) -> None:
    """Walk `{...}` override blocks in a dialogue line and collect fonts used by rendered text."""
    if not text:
        return

    if "{" not in text:
        if _has_visible_text(text):
            usages.add(line_style)
        return

    current = reset = line_style
    drawing = 0
    pos = 0
    find = text.find

    while (bstart := find("{", pos)) != -1:
        bend = find("}", bstart)
        if bend == -1:
            # Unclosed '{' is treated as plain text (matches Aegisub/VSFilter).
            break

        if drawing == 0 and bstart > pos and _has_visible_text(text[pos:bstart]):
            usages.add(current)

        block = text[bstart + 1 : bend]
        if "\\" in block and _has_tag(block) is not None:
            current, reset, drawing = _apply_override_block(block, current, reset, drawing, line_style, styles)

        pos = bend + 1

    if drawing == 0 and _has_visible_text(text[pos:]):
        usages.add(current)


def analyze_ass_lines(lines: Iterable[str]) -> SubtitleFontInfo:
    """Analyze ASS/SSA subtitle lines and return the fonts they require."""
    styles: dict[str, FontUsage] = {}
    usages: set[FontUsage] = set()
    pending_lines: list[tuple[str, str]] = []
    has_embedded_fonts = False
    section = ""

    for line in lines:
        if not (line := line.strip()):
            continue

        if line.startswith("[") and line.endswith("]"):
            low = line.lower()
            # Uuencoded data in [Fonts] uses ASCII 33..96 (no lowercase), so only known headers leave [Fonts].
            if section != "[fonts]" or low in _PARSED_SECTIONS:
                section = low
            continue

        if section == "[events]" and line.startswith("Dialogue:"):
            parts = line[9:].split(",", 9)
            if len(parts) != 10:
                continue
            style_name = parts[3].strip()
            text = parts[9]
            if not styles:
                pending_lines.append((style_name, text))
            elif (line_style := styles.get(style_name)) is not None:
                _process_dialogue_text(text, line_style, styles, usages)

        elif section in _STYLE_SECTIONS and line.startswith("Style:"):
            parts = line[6:].split(",", 9)
            if len(parts) < 9 or not (name := parts[0].strip()):
                continue
            styles[name] = FontUsage(
                name=_normalize_font_name(parts[1]),
                weight=700 if _parse_bool_field(parts[7]) else 400,
                italic=_parse_bool_field(parts[8]),
            )

        elif section == "[fonts]" and line.startswith("fontname: "):
            has_embedded_fonts = True

    for style_name, text in pending_lines:
        if (line_style := styles.get(style_name)) is not None:
            _process_dialogue_text(text, line_style, styles, usages)

    return SubtitleFontInfo.from_usages(usages, has_embedded_fonts=has_embedded_fonts)


def analyze_ass_file(path: Path) -> SubtitleFontInfo:
    """Analyze an ASS/SSA subtitle file on disk and return the fonts it requires."""
    with path.open(encoding="utf-8-sig", errors="ignore", newline="\n") as f:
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
