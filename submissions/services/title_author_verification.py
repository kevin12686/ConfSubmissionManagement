import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

import fitz

from submissions.services.author_accent_warnings import has_possible_detached_accent


HEADER_PADDING = 10
HEADER_GAP = 6
HEADER_TO_CONTENT_MARGIN = 8
BODY_FONT_SIZE = 9
BODY_LINE_HEIGHT = 12
LABEL_FONT_SIZE = 7
AUTHOR_BADGE_WIDTH = 24
AUTHOR_WARNING_TEXT = "Possible detached accent"
AUTHOR_WARNING_GAP = 8
DEFAULT_CONTENT_FRACTION = 1 / 3
MAX_CONTENT_FRACTION = 0.60
BLANK_PIXEL_THRESHOLD = 252
VERIFICATION_FONT_ALIAS = "verification_unicode"
VERIFICATION_FONT_NAME = "cjk"
VERIFICATION_MATH_FONT_ALIAS = "verification_math"
VERIFICATION_MATH_FONT_PATH = (
    Path(__file__).resolve().parents[1]
    / "assets"
    / "fonts"
    / "NotoSansMath-Regular.ttf"
)


@dataclass(frozen=True)
class _VerificationFontFace:
    alias: str
    label: str
    font: fitz.Font


@dataclass(frozen=True)
class _VerificationTextRun:
    text: str
    face: _VerificationFontFace


@dataclass(frozen=True)
class _AuthorWordMatch:
    rect: fitz.Rect
    partial: bool


@dataclass(frozen=True)
class _AuthorTextMatch:
    rects: tuple[fitz.Rect, ...]
    partial: bool


@dataclass(frozen=True)
class _AuthorWarningLayout:
    x: float
    line_offset: int
    lines: list[str]


def generate_verification_image(
    pdf_path,
    extracted_title,
    extracted_authors,
    source_label,
    target_dir,
    author_names,
):
    """Render one collision-safe review image for every extraction source."""
    pdf_path = Path(pdf_path)
    target_dir = Path(target_dir)
    source_slug = _safe_source_slug(source_label)
    output_path = target_dir / f"{pdf_path.stem}-{source_slug}.png"
    authors = list(author_names)
    missing_authors = []

    with fitz.open(pdf_path) as source_document:
        if not source_document.page_count:
            raise ValueError("PDF has no pages.")

        source_page = source_document[0]
        source_rect = source_page.rect
        search_clip = fitz.Rect(
            source_rect.x0,
            source_rect.y0,
            source_rect.x1,
            source_rect.y0 + (source_rect.height * MAX_CONTENT_FRACTION),
        )
        title_rects = _find_text_rects(source_page, extracted_title, search_clip)
        author_matches = []
        author_rects = []
        for author in authors:
            matches = _find_author_text_matches(source_page, author, search_clip)
            rects = [
                rect
                for match in matches
                for rect in match.rects
            ]
            author_matches.append(matches)
            author_rects.append(rects)
            if not matches:
                missing_authors.append(author)
        author_match_states = [
            (
                "missing"
                if not matches
                else "partial"
                if any(match.partial for match in matches)
                else "matched"
            )
            for matches in author_matches
        ]
        source_clip = _content_clip(source_rect, title_rects, author_rects)

        header_layout = _build_header_layout(
            source_rect.width,
            pdf_path.name,
            extracted_title,
            authors,
            source_label,
            author_match_states,
        )
        header_height = header_layout["height"]
        top_blank_height = _safe_top_blank_height(source_page, source_clip)
        source_offset = _source_offset(header_height, top_blank_height)

        target_dir.mkdir(parents=True, exist_ok=True)
        output_document = fitz.open()
        try:
            output_page = output_document.new_page(
                width=source_rect.width,
                height=source_offset + source_clip.height,
            )
            output_page.show_pdf_page(
                fitz.Rect(
                    0,
                    source_offset,
                    source_rect.width,
                    source_offset + source_clip.height,
                ),
                source_document,
                0,
                clip=source_clip,
            )
            _draw_header(output_page, header_layout, source_rect.width)
            _draw_title_evidence(output_page, title_rects, source_offset, source_clip)
            _draw_author_evidence(
                output_page,
                author_matches,
                source_offset,
                source_clip,
            )

            pixmap = output_page.get_pixmap(dpi=300, alpha=False)
            pixmap.save(output_path)
        finally:
            output_document.close()

    return output_path, missing_authors


def _safe_source_slug(value):
    slug = re.sub(r"[^A-Za-z0-9.-]+", "_", str(value or "").strip()).strip("._")
    return slug.lower() or "extraction"


def _safe_top_blank_height(page, clip):
    """Return the visibly blank top band using a conservative grayscale scan."""
    pixmap = page.get_pixmap(
        matrix=fitz.Matrix(1, 1),
        colorspace=fitz.csGRAY,
        alpha=False,
        annots=True,
        clip=clip,
    )
    samples = pixmap.samples
    for row_index in range(pixmap.height):
        start = row_index * pixmap.stride
        row = samples[start : start + pixmap.width]
        if row and min(row) < BLANK_PIXEL_THRESHOLD:
            return row_index * (clip.height / pixmap.height)
    return clip.height


def _source_offset(header_height, top_blank_height):
    return max(
        0,
        header_height + HEADER_TO_CONTENT_MARGIN - top_blank_height,
    )


def _content_clip(source_rect, title_rects, author_rect_groups):
    default_bottom = source_rect.y0 + (source_rect.height * DEFAULT_CONTENT_FRACTION)
    maximum_bottom = source_rect.y0 + (source_rect.height * MAX_CONTENT_FRACTION)
    matched_rects = list(title_rects)
    for rects in author_rect_groups:
        matched_rects.extend(rects)
    evidence_bottom = max((rect.y1 for rect in matched_rects), default=default_bottom)
    bottom = min(max(default_bottom, evidence_bottom + 18), maximum_bottom)
    return fitz.Rect(source_rect.x0, source_rect.y0, source_rect.x1, bottom)


def _build_header_layout(
    page_width,
    filename,
    title,
    authors,
    source_label,
    author_match_states=None,
):
    content_width = max(page_width - (HEADER_PADDING * 2), 120)
    filename_lines = _wrap_text(filename, content_width, BODY_FONT_SIZE)
    title_lines = _wrap_text(
        title or "Missing extracted title",
        content_width,
        BODY_FONT_SIZE,
    )
    author_width = content_width - AUTHOR_BADGE_WIDTH - 8
    author_lines = [_wrap_text(author, author_width, BODY_FONT_SIZE) for author in authors]
    author_warnings = [
        _author_warning_layout(author, lines, author_width)
        for author, lines in zip(authors, author_lines, strict=True)
    ]
    if not author_lines:
        author_lines = [["Missing extracted authors"]]
        author_warnings = [None]
        author_match_states = ["missing"]
    else:
        provided_states = list(author_match_states or [])
        author_match_states = [
            (
                provided_states[index]
                if index < len(provided_states)
                and provided_states[index] in {"matched", "partial", "missing"}
                else "matched"
            )
            for index in range(len(author_lines))
        ]

    y = HEADER_PADDING
    source_badge_height = 19
    y += source_badge_height + 5
    filename_top = y
    y += max(len(filename_lines), 1) * BODY_LINE_HEIGHT
    y += HEADER_GAP

    title_label_top = y
    y += LABEL_FONT_SIZE + 4
    title_top = y
    y += max(len(title_lines), 1) * BODY_LINE_HEIGHT
    y += HEADER_GAP

    authors_label_top = y
    y += LABEL_FONT_SIZE + 4
    authors_top = y
    author_row_heights = [
        max(len(lines), warning.line_offset + len(warning.lines) if warning else 0)
        * BODY_LINE_HEIGHT + 3
        for lines, warning in zip(author_lines, author_warnings, strict=True)
    ]
    y += sum(author_row_heights)
    y += HEADER_PADDING

    return {
        "height": y,
        "source_label": f"REVIEW SAMPLE | {source_label.upper()}",
        "filename_lines": filename_lines,
        "filename_top": filename_top,
        "title_lines": title_lines,
        "title_label_top": title_label_top,
        "title_top": title_top,
        "author_lines": author_lines,
        "author_match_states": author_match_states,
        "author_warnings": author_warnings,
        "author_row_heights": author_row_heights,
        "authors_label_top": authors_label_top,
        "authors_top": authors_top,
    }


def _author_warning_layout(author, lines, width):
    if not has_possible_detached_accent(author):
        return None
    x = _text_width(lines[-1], BODY_FONT_SIZE) + AUTHOR_WARNING_GAP
    if x + _text_width(AUTHOR_WARNING_TEXT, BODY_FONT_SIZE) <= width:
        return _AuthorWarningLayout(x, len(lines) - 1, [AUTHOR_WARNING_TEXT])
    return _AuthorWarningLayout(
        0, len(lines), _wrap_text(AUTHOR_WARNING_TEXT, width, BODY_FONT_SIZE)
    )


def _draw_header(page, layout, page_width):
    _register_verification_fonts(page)
    page.draw_rect(
        fitz.Rect(0, 0, page_width, layout["height"]),
        color=(0.72, 0.76, 0.80),
        fill=(0.96, 0.97, 0.98),
        width=0.6,
    )
    badge_width = min(
        _text_width(layout["source_label"], BODY_FONT_SIZE) + 18,
        page_width - (HEADER_PADDING * 2),
    )
    badge_rect = fitz.Rect(
        HEADER_PADDING,
        HEADER_PADDING,
        HEADER_PADDING + badge_width,
        HEADER_PADDING + 19,
    )
    page.draw_rect(
        badge_rect,
        color=(0.72, 0.10, 0.12),
        fill=(1, 0.95, 0.95),
        width=0.9,
    )
    _draw_verification_text(
        page,
        fitz.Point(badge_rect.x0 + 8, badge_rect.y0 + 13),
        layout["source_label"],
        BODY_FONT_SIZE,
        (0.58, 0.05, 0.07),
    )

    _draw_lines(
        page,
        layout["filename_lines"],
        HEADER_PADDING,
        layout["filename_top"],
        BODY_FONT_SIZE,
        (0.20, 0.24, 0.29),
    )

    _draw_section_label(page, "EXTRACTED TITLE", layout["title_label_top"])
    _draw_lines(
        page,
        layout["title_lines"],
        HEADER_PADDING,
        layout["title_top"],
        BODY_FONT_SIZE,
        (0.05, 0.25, 0.72),
    )

    _draw_section_label(page, "EXTRACTED AUTHORS", layout["authors_label_top"])
    y = layout["authors_top"]
    for index, lines in enumerate(layout["author_lines"], start=1):
        if lines == ["Missing extracted authors"]:
            _draw_lines(
                page,
                lines,
                HEADER_PADDING,
                y,
                BODY_FONT_SIZE,
                (0.64, 0.08, 0.10),
            )
        else:
            match_state = layout["author_match_states"][index - 1]
            if match_state == "partial":
                badge_border = (0.88, 0.36, 0.02)
                badge_fill = (1.00, 0.92, 0.78)
                badge_text = (0.66, 0.24, 0.01)
                author_text = (0.55, 0.22, 0.04)
            elif match_state == "missing":
                badge_border = (0.72, 0.10, 0.12)
                badge_fill = (1.00, 0.88, 0.88)
                badge_text = (0.58, 0.05, 0.07)
                author_text = (0.58, 0.05, 0.07)
            else:
                badge_border = (0.07, 0.38, 0.20)
                badge_fill = (0.88, 0.97, 0.90)
                badge_text = (0.04, 0.31, 0.15)
                author_text = (0.12, 0.25, 0.17)
            badge_rect = fitz.Rect(
                HEADER_PADDING,
                y - 1,
                HEADER_PADDING + AUTHOR_BADGE_WIDTH,
                y + BODY_LINE_HEIGHT - 1,
            )
            page.draw_rect(
                badge_rect,
                color=badge_border,
                fill=badge_fill,
                width=0.8,
            )
            _draw_verification_text(
                page,
                fitz.Point(badge_rect.x0 + 5, badge_rect.y0 + 9),
                f"A{index}",
                7,
                badge_text,
            )
            author_x = HEADER_PADDING + AUTHOR_BADGE_WIDTH + 8
            _draw_lines(
                page,
                lines,
                author_x,
                y,
                BODY_FONT_SIZE,
                author_text,
            )
            warning = layout["author_warnings"][index - 1]
            if warning:
                _draw_lines(
                    page,
                    warning.lines,
                    author_x + warning.x,
                    y + warning.line_offset * BODY_LINE_HEIGHT,
                    BODY_FONT_SIZE,
                    (0.48, 0.26, 0.03),
                )
        y += layout["author_row_heights"][index - 1]

    page.draw_line(
        fitz.Point(0, layout["height"] - 1),
        fitz.Point(page_width, layout["height"] - 1),
        color=(0.25, 0.31, 0.38),
        width=1,
    )


def _draw_section_label(page, label, top):
    _draw_verification_text(
        page,
        fitz.Point(HEADER_PADDING, top + LABEL_FONT_SIZE),
        label,
        LABEL_FONT_SIZE,
        (0.30, 0.35, 0.41),
    )


def _draw_lines(page, lines, x, top, font_size, color):
    for index, line in enumerate(lines):
        _draw_verification_text(
            page,
            fitz.Point(x, top + font_size + (index * BODY_LINE_HEIGHT)),
            line,
            font_size,
            color,
        )


def _register_verification_fonts(page):
    for face in _verification_fonts():
        page.insert_font(
            fontname=face.alias,
            fontbuffer=face.font.buffer,
        )


def _draw_verification_text(page, point, text, font_size, color):
    x = point.x
    for run in _verification_text_runs(text):
        page.insert_text(
            fitz.Point(x, point.y),
            run.text,
            fontname=run.face.alias,
            fontsize=font_size,
            color=color,
        )
        x += run.face.font.text_length(run.text, fontsize=font_size)


def _draw_title_evidence(page, rects, source_offset, source_clip):
    for source_rect in rects:
        rect = _translated_rect(source_rect, source_offset, source_clip)
        page.draw_rect(
            rect,
            color=None,
            fill=(1, 0.95, 0),
            fill_opacity=0.42,
            overlay=True,
        )
        page.draw_line(
            fitz.Point(rect.x0, rect.y1 + 0.6),
            fitz.Point(rect.x1, rect.y1 + 0.6),
            color=(0.05, 0.28, 0.82),
            width=1.3,
            overlay=True,
        )


def _draw_author_evidence(page, author_match_groups, source_offset, source_clip):
    for matches in author_match_groups:
        for match in matches:
            if match.partial:
                outline_color = (0.88, 0.36, 0.02)
                fill_color = (1.00, 0.68, 0.18)
                underline_color = (0.78, 0.28, 0.01)
            else:
                outline_color = (0.05, 0.45, 0.20)
                fill_color = (0.25, 0.95, 0.35)
                underline_color = (0.03, 0.35, 0.15)
            for source_rect in match.rects:
                rect = _translated_rect(source_rect, source_offset, source_clip)
                page.draw_rect(
                    rect,
                    color=outline_color,
                    fill=fill_color,
                    fill_opacity=0.30,
                    width=1.1,
                    overlay=True,
                )
                page.draw_line(
                    fitz.Point(rect.x0, rect.y1 + 0.6),
                    fitz.Point(rect.x1, rect.y1 + 0.6),
                    color=underline_color,
                    width=1.2,
                    overlay=True,
                )


def _translated_rect(source_rect, source_offset, source_clip):
    return fitz.Rect(
        source_rect.x0 - source_clip.x0,
        source_offset + source_rect.y0 - source_clip.y0,
        source_rect.x1 - source_clip.x0,
        source_offset + source_rect.y1 - source_clip.y0,
    )


def _find_text_rects(page, text, clip):
    return _find_normalized_text_rects(page, text, clip)


def _find_author_text_rects(page, text, clip):
    return [
        rect
        for match in _find_author_text_matches(page, text, clip)
        for rect in match.rects
    ]


def _find_author_text_matches(page, text, clip):
    text = unicodedata.normalize("NFC", str(text or "").strip())
    target_words = re.findall(r"\S+", text)
    if not target_words:
        return []

    words = [
        word
        for word in page.get_text("words", clip=clip, sort=True)
        if str(word[4]).strip()
    ]
    raw_lines = _raw_line_characters(page, clip)
    matches = []
    word_count = len(target_words)
    for start in range(len(words) - word_count + 1):
        candidate_words = words[start : start + word_count]
        adjusted_words = []
        partial = False
        for index, (word, target_word) in enumerate(
            zip(candidate_words, target_words, strict=True)
        ):
            word_match = _author_word_match_rect(
                word,
                target_word,
                raw_lines,
                allow_leading_marker=index == 0,
                allow_trailing_text=index == word_count - 1,
            )
            if word_match is None:
                break
            rect = word_match.rect
            partial = partial or word_match.partial
            adjusted_words.append(
                (rect.x0, rect.y0, rect.x1, rect.y1, *word[4:])
            )
        else:
            matches.append(
                _AuthorTextMatch(
                    rects=tuple(_merge_word_rects(adjusted_words)),
                    partial=partial,
                )
            )
    complete_matches = [match for match in matches if not match.partial]
    return complete_matches or matches


def _find_normalized_text_rects(
    page,
    text,
    clip,
):
    text = (text or "").strip()
    if not text:
        return []

    target = _normalized_match_text(text)
    if not target:
        return []

    words = [
        word
        for word in page.get_text("words", clip=clip, sort=True)
        if _normalized_match_text(word[4])
    ]
    raw_lines = _raw_line_characters(page, clip)
    matches = []
    for start in range(len(words)):
        combined = ""
        matched = []
        for word in words[start:]:
            combined += _normalized_match_text(word[4])
            matched.append(word)
            if combined == target:
                matches.extend(
                    _title_character_match_rects(matched, text, raw_lines)
                )
                break
            if not target.startswith(combined):
                break
    return matches


def _title_character_match_rects(words, target_text, raw_lines):
    """Return only PDF character geometry represented by the extracted title."""
    word_character_keys = _title_candidate_character_keys(words, raw_lines)

    if not word_character_keys:
        return []

    source_characters = [
        (key, raw_lines[key[0]][key[1]])
        for key in word_character_keys
    ]
    source_normalized = "".join(
        _normalized_match_text(character["c"])
        for _key, character in source_characters
    )
    if source_normalized != _normalized_match_text(target_text):
        return []

    selected_keys = {
        key
        for key, character in source_characters
        if _normalized_match_text(character["c"])
    }
    selected_keys.update(
        _matching_title_symbol_keys(source_characters, target_text)
    )

    line_ranges = defaultdict(list)
    for line_key, character_index in word_character_keys:
        line_ranges[line_key].append(character_index)

    rects = []
    for line_key, character_indexes in line_ranges.items():
        characters = raw_lines[line_key]
        current = None
        for character_index in range(min(character_indexes), max(character_indexes) + 1):
            character = characters[character_index]
            key = (line_key, character_index)
            if key in selected_keys:
                character_rect = fitz.Rect(character["bbox"])
                if current is None:
                    current = character_rect
                else:
                    current.include_rect(character_rect)
                continue
            if str(character.get("c", "")).isspace():
                continue
            if current is not None:
                rects.append(current)
                current = None
        if current is not None:
            rects.append(current)
    return rects


def _title_candidate_character_keys(words, raw_lines):
    words_by_line = defaultdict(list)
    for word in words:
        words_by_line[(word[5], word[6])].append(word)

    keys = []
    line_keys = list(words_by_line)
    for line_position, line_key in enumerate(line_keys):
        characters = raw_lines.get(line_key, [])
        line_words = words_by_line[line_key]
        x0 = min(word[0] for word in line_words)
        x1 = max(word[2] for word in line_words)
        character_indexes = []
        for index, character in enumerate(characters):
            character_rect = fitz.Rect(character["bbox"])
            character_center_x = (character_rect.x0 + character_rect.x1) / 2
            if x0 <= character_center_x <= x1:
                character_indexes.append(index)
        if not character_indexes:
            return []

        start = min(character_indexes)
        end = max(character_indexes)
        if line_position == 0:
            start = _extend_title_character_boundary(
                characters,
                start,
                direction=-1,
                anchor=x0,
            )
        if line_position == len(line_keys) - 1:
            end = _extend_title_character_boundary(
                characters,
                end,
                direction=1,
                anchor=x1,
            )
        keys.extend((line_key, index) for index in range(start, end + 1))
    return keys


def _extend_title_character_boundary(characters, boundary, *, direction, anchor):
    index = boundary + direction
    while 0 <= index < len(characters):
        character = characters[index]
        value = str(character.get("c", ""))
        rect = fitz.Rect(character["bbox"])
        distance = anchor - rect.x1 if direction < 0 else rect.x0 - anchor
        if _normalized_match_text(value) or distance > max(rect.height, 12):
            break
        boundary = index
        index += direction
    return boundary


def _matching_title_symbol_keys(source_characters, target_text):
    target_symbols = _title_symbols_by_normalized_offset(target_text)
    source_symbols = defaultdict(list)
    normalized_offset = 0
    for key, character in source_characters:
        value = str(character.get("c", ""))
        normalized = _normalized_match_text(value)
        if normalized:
            normalized_offset += len(normalized)
        elif value and not value.isspace() and not _is_combining_character(value):
            source_symbols[normalized_offset].append((value, key))

    selected = set()
    for offset, symbols in source_symbols.items():
        source_values = [value for value, _key in symbols]
        matcher = SequenceMatcher(
            None,
            source_values,
            target_symbols.get(offset, []),
            autojunk=False,
        )
        for block in matcher.get_matching_blocks():
            for index in range(block.size):
                selected.add(symbols[block.a + index][1])
    return selected


def _title_symbols_by_normalized_offset(value):
    symbols = defaultdict(list)
    normalized_offset = 0
    for character in unicodedata.normalize("NFC", str(value or "")):
        normalized = _normalized_match_text(character)
        if normalized:
            normalized_offset += len(normalized)
        elif (
            character
            and not character.isspace()
            and not _is_combining_character(character)
        ):
            symbols[normalized_offset].append(character)
    return symbols


def _is_combining_character(value):
    return bool(value) and all(
        unicodedata.category(character).startswith("M")
        for character in value
    )


def _merge_word_rects(words):
    merged = []
    current = None
    current_line = None
    for word in words:
        rect = fitz.Rect(word[:4])
        line_key = (word[5], word[6])
        if current is not None and line_key == current_line:
            current.include_rect(rect)
        else:
            if current is not None:
                merged.append(current)
            current = rect
            current_line = line_key
    if current is not None:
        merged.append(current)
    return merged


def _raw_line_characters(page, clip):
    lines = {}
    raw_text = page.get_text("rawdict", clip=clip, sort=False)
    for block_index, block in enumerate(raw_text.get("blocks", [])):
        block_number = block.get("number", block_index)
        for line_index, line in enumerate(block.get("lines", [])):
            lines[(block_number, line_index)] = [
                character
                for span in line.get("spans", [])
                for character in span.get("chars", [])
            ]
    return lines


def _author_word_match_rect(
    word,
    target_word,
    raw_lines,
    *,
    allow_leading_marker,
    allow_trailing_text,
):
    word_rect = fitz.Rect(word[:4])
    characters = raw_lines.get((word[5], word[6]), [])
    word_characters = []
    for character in characters:
        character_rect = fitz.Rect(character["bbox"])
        character_center = fitz.Point(
            (character_rect.x0 + character_rect.x1) / 2,
            (character_rect.y0 + character_rect.y1) / 2,
        )
        if word_rect.contains(character_center):
            word_characters.append((character["c"], character_rect))

    units = _normalized_author_character_units(word_characters)
    candidate = "".join(character for character, _rect in units)
    target = unicodedata.normalize("NFC", target_word)
    if not candidate or not target:
        return None

    search_start = 0
    while True:
        match_start = candidate.find(target, search_start)
        if match_start < 0:
            return None
        match_end = match_start + len(target)
        prefix = candidate[:match_start]
        suffix = candidate[match_end:]
        if (
            (not prefix or allow_leading_marker and _is_external_author_prefix(prefix))
            and (not suffix or allow_trailing_text)
        ):
            matched_rects = [rect for _character, rect in units[match_start:match_end]]
            if not matched_rects:
                return None
            matched_rect = fitz.Rect(matched_rects[0])
            for character_rect in matched_rects[1:]:
                matched_rect.include_rect(character_rect)
            return _AuthorWordMatch(
                rect=matched_rect,
                partial=bool(suffix and suffix[0].isalpha()),
            )
        search_start = match_start + 1


def _normalized_author_character_units(characters):
    clusters = []
    for character, rect in characters:
        if not character:
            continue
        if clusters and unicodedata.category(character).startswith("M"):
            clusters[-1][0] += character
            clusters[-1][1].include_rect(rect)
        else:
            clusters.append([character, fitz.Rect(rect)])

    units = []
    for cluster_text, cluster_rect in clusters:
        for character in unicodedata.normalize("NFC", cluster_text):
            units.append((character, fitz.Rect(cluster_rect)))
    return units


def _is_external_author_prefix(value):
    return all(not character.isalnum() for character in value)


def _normalized_match_text(value):
    normalized = unicodedata.normalize("NFKD", str(value or "")).casefold()
    return "".join(character for character in normalized if character.isalnum())


def _wrap_text(text, max_width, font_size):
    text = re.sub(r"\s+", " ", str(text or "").strip())
    if not text:
        return [""]

    lines = []
    current = ""
    for token in text.split(" "):
        candidate = token if not current else f"{current} {token}"
        if _text_width(candidate, font_size) <= max_width:
            current = candidate
            continue
        if current:
            lines.append(current)
            current = ""
        if _text_width(token, font_size) <= max_width:
            current = token
            continue
        pieces = _split_long_token(token, max_width, font_size)
        lines.extend(pieces[:-1])
        current = pieces[-1]
    if current:
        lines.append(current)
    return lines or [""]


def _split_long_token(token, max_width, font_size):
    pieces = []
    current = ""
    for character in token:
        candidate = current + character
        if current and _text_width(candidate, font_size) > max_width:
            pieces.append(current)
            current = character
        else:
            current = candidate
    if current:
        pieces.append(current)
    return pieces or [token]


def _text_width(text, font_size):
    return sum(
        run.face.font.text_length(run.text, fontsize=font_size)
        for run in _verification_text_runs(text)
    )


def _verification_text_runs(text):
    text = str(text)
    faces = _verification_fonts()
    unsupported = sorted(
        {
            character
            for character in text
            if not character.isspace()
            and not any(face.font.has_glyph(ord(character)) for face in faces)
        }
    )
    if unsupported:
        codepoints = ", ".join(f"U+{ord(character):04X}" for character in unsupported)
        font_labels = ", ".join(face.label for face in faces)
        raise ValueError(
            "Verification evidence cannot represent all header characters with "
            f"the bundled verification fonts ({font_labels}): {codepoints}."
        )

    runs = []
    for character in text:
        face = faces[0]
        if not character.isspace():
            face = next(
                candidate
                for candidate in faces
                if candidate.font.has_glyph(ord(character))
            )
        if runs and runs[-1].face.alias == face.alias:
            previous = runs[-1]
            runs[-1] = _VerificationTextRun(previous.text + character, previous.face)
        else:
            runs.append(_VerificationTextRun(character, face))
    return tuple(runs)


@lru_cache(maxsize=1)
def _verification_font():
    """Return MuPDF's bundled Unicode fallback; initialization failures are fatal."""
    try:
        return fitz.Font(fontname=VERIFICATION_FONT_NAME)
    except Exception as exc:
        raise RuntimeError(
            "The bundled Unicode font required for verification evidence is unavailable."
        ) from exc


@lru_cache(maxsize=1)
def _verification_fonts():
    if not VERIFICATION_MATH_FONT_PATH.is_file():
        raise RuntimeError(
            "The bundled math font required for verification evidence is unavailable."
        )
    try:
        math_font = fitz.Font(fontfile=str(VERIFICATION_MATH_FONT_PATH))
    except Exception as exc:
        raise RuntimeError(
            "The bundled math font required for verification evidence is unavailable."
        ) from exc
    return (
        _VerificationFontFace(
            alias=VERIFICATION_FONT_ALIAS,
            label="Bundled Unicode",
            font=_verification_font(),
        ),
        _VerificationFontFace(
            alias=VERIFICATION_MATH_FONT_ALIAS,
            label="Noto Sans Math",
            font=math_font,
        ),
    )
