"""Deterministic PDF parser: layout-aware slicing, paragraph screenshots, figures, references & links.

Uses Poppler (`pdftotext -bbox-layout` and `pdftoppm`) + Pillow so it runs reliably
across Python versions without fragile native bindings.
"""

from __future__ import annotations

import json
import re
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from PIL import Image

NS = {"x": "http://www.w3.org/1999/xhtml"}

SECTION_PATTERNS = [
    ("abstract", re.compile(r"^(?:ABSTRACT)\s*:?", re.I)),
    ("introduction", re.compile(r"^(?:■\s*)?(?:\d+\.?\s*)?(?:INTRODUCTION)\b", re.I)),
    (
        "methods",
        re.compile(
            r"^(?:■\s*)?(?:\d+\.?\s*)?(?:MATERIALS?\s+AND\s+METHODS?|METHODS?|EXPERIMENTAL(?:\s+SECTION)?)\b",
            re.I,
        ),
    ),
    (
        "results",
        re.compile(
            r"^(?:■\s*)?(?:\d+\.?\s*)?(?:RESULTS?(?:\s+AND\s+DISCUSSION)?|DISCUSSION)\b",
            re.I,
        ),
    ),
    (
        "conclusions",
        re.compile(r"^(?:■\s*)?(?:\d+\.?\s*)?(?:CONCLUSIONS?|SUMMARY)\b", re.I),
    ),
    (
        "associated",
        re.compile(
            r"^(?:■\s*)?(?:ASSOCIATED\s+CONTENT|SUPPORTING\s+INFORMATION|DATA\s+AVAILABILITY|AUTHOR\s+INFORMATION|ACKNOWLEDGMENTS?)\b",
            re.I,
        ),
    ),
    ("references", re.compile(r"^(?:■\s*)?(?:REFERENCES?|BIBLIOGRAPHY)\b", re.I)),
]

CAPTION_RE = re.compile(
    r"^(?:(Extended\s+Data|Supplementary)\s+)?"
    r"(Figure|Fig\.?|Table|Scheme|Chart|图|表)\s*"
    r"(S?\d+)\s*"
    r"([.:|│¦—–\-]|(?=\s+[A-Z\u4e00-\u9fff]))\s*",
    re.I,
)
_PROSE_AFTER_FIG_RE = re.compile(
    r"^(?:shows?|illustrates?|presents?|demonstrates?|compares?|summarizes?|depicts?|indicates?|lists?|reports?|reveals?|confirms?|provides?|highlights?|is|are|was|were|can|also|further|however|moreover|furthermore)\b",
    re.I,
)
URL_RE = re.compile(r"https?://[^\s\)\],;\"'<>]+", re.I)
GITHUB_RE = re.compile(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", re.I)
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")


def _match_caption(text: str) -> dict[str, str] | None:
    """Match a genuine Figure/Table/Scheme caption across ACS, Nature (|), Cell, Science, IEEE, arXiv & CN layouts."""
    s = (text or "").strip()
    m = CAPTION_RE.match(s)
    if not m:
        return None
    qual = (m.group(1) or "").strip()
    raw_kind = m.group(2).strip()
    num = m.group(3).strip()
    sep = (m.group(4) or "").strip()
    rest = s[m.end() :].strip()

    # Reject empty captions or prose sentences referencing a figure without caption separator
    if len(rest) < 6:
        return None
    if not sep and _PROSE_AFTER_FIG_RE.match(rest):
        return None
    # Reject body prose like "Fig. 2. However, ..." or "Figure 1. As shown above..."
    if sep == "." and re.match(r"^(?:However|Moreover|Furthermore|In\s+addition|As\s+shown|Notably)\b", rest, re.I):
        return None

    low = raw_kind.lower()
    is_table = ("table" in low) or (low == "表")
    is_ext = "extended" in qual.lower()
    is_supp = ("supplementary" in qual.lower()) or num.upper().startswith("S")

    if is_table:
        prefix = "table-s" if (is_supp and not num.upper().startswith("S")) else "table"
        label_base = "Table"
    elif is_ext:
        prefix = "ext-fig"
        label_base = "Extended Data Fig."
    elif is_supp and not num.upper().startswith("S"):
        prefix = "fig-s"
        label_base = "Supplementary Fig."
    elif "scheme" in low:
        prefix = "scheme"
        label_base = "Scheme"
    else:
        prefix = "fig"
        label_base = "Figure"

    fig_id = f"{prefix}-{num.lower()}"
    return {
        "id": fig_id,
        "kind": "table" if is_table else "figure",
        "label": f"{label_base} {num}",
        "num": num,
    }


@dataclass
class RawBlock:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    page_w: float
    page_h: float
    text: str
    lines: list[dict[str, Any]]
    avg_line_h: float


def _clean_text(text: str) -> str:
    # Fix soft hyphens and join hyphenated line-breaks cleanly
    text = text.replace("\u00ad", "").replace("\ufb01", "fi").replace("\ufb02", "fl")
    text = re.sub(r"-\s*\n\s*", "", text)
    # Rejoin URLs wrapped across lines after '/', '.', or '-'
    text = re.sub(r"(https?://\S*[/.\-])\s*\n\s*(\S+)", r"\1\2", text)
    text = re.sub(r"\s+", " ", text).strip()
    # Second pass in case a URL broke right after https://
    text = re.sub(r"(https?://)\s+([A-Za-z0-9_.-]+)", r"\1\2", text)
    text = re.sub(r"(https?://[A-Za-z0-9_.-]+/)\s+([A-Za-z0-9_./?=&%-]+)", r"\1\2", text)
    text = re.sub(r"(https?://[A-Za-z0-9_-]+\.)\s+([A-Za-z0-9_./?=&%-]+)", r"\1\2", text)
    return text


def _is_margin_noise(b: RawBlock) -> bool:
    w, h = b.page_w, b.page_h
    txt = b.text.strip()
    if not txt:
        return True
    # Vertical sidebar watermark (e.g., ACS "Downloaded from pubs.acs.org ...")
    if b.x0 > w * 0.90 or b.x1 < w * 0.05:
        return True
    if "Downloaded from" in txt or "pubs.acs.org/Biomac" in txt:
        return True
    # Header / footer running lines
    if b.y1 < h * 0.075 and len(txt) < 120:
        return True
    if b.y0 > h * 0.925 and len(txt) < 180:
        return True
    # License / page number / received-accepted metadata box
    if re.match(r"^\d{1,5}$", txt):
        return True
    if re.match(r"^(Received|Revised|Accepted|Published|Cite This|ACCESS|Metrics|Open Access|This article is licensed)", txt, re.I):
        return True
    return False


def _detect_column(b: RawBlock) -> int:
    """Return 0 for full-width, 1 for left column, 2 for right column."""
    mid = b.page_w / 2.0
    width = b.x1 - b.x0
    if width > b.page_w * 0.56:
        return 0
    center = (b.x0 + b.x1) / 2.0
    return 1 if center < mid else 2


_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff\ufffe\uffff]")
_STRAY_AMP_RE = re.compile(r"&(?!(?:amp|lt|gt|quot|apos|#\d+|#x[0-9a-fA-F]+);)")


def _sanitize_poppler_xml(xml_str: str) -> str:
    """Strip illegal XML 1.0 control chars & fix stray ampersands emitted by Poppler on math/symbol fonts."""
    cleaned = _ILLEGAL_XML_RE.sub("", xml_str)
    cleaned = _STRAY_AMP_RE.sub("&amp;", cleaned)
    return cleaned


def parse_bbox_xml(pdf_path: Path) -> tuple[list[dict[str, Any]], list[RawBlock]]:
    """Extract all text blocks with exact coordinates via `pdftotext -bbox-layout`."""
    res = subprocess.run(
        ["pdftotext", "-bbox-layout", str(pdf_path), "-"],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
    )
    root = ET.fromstring(_sanitize_poppler_xml(res.stdout))
    pages_meta: list[dict[str, Any]] = []
    blocks: list[RawBlock] = []

    for p_idx, page_el in enumerate(root.findall(".//x:page", NS), start=1):
        pw = float(page_el.attrib["width"])
        ph = float(page_el.attrib["height"])
        pages_meta.append({"page": p_idx, "width": pw, "height": ph})

        for blk in page_el.findall(".//x:block", NS):
            x0 = float(blk.attrib["xMin"])
            y0 = float(blk.attrib["yMin"])
            x1 = float(blk.attrib["xMax"])
            y1 = float(blk.attrib["yMax"])
            lines_data = []
            line_texts = []
            heights = []
            for ln in blk.findall("x:line", NS):
                lx0 = float(ln.attrib["xMin"])
                ly0 = float(ln.attrib["yMin"])
                lx1 = float(ln.attrib["xMax"])
                ly1 = float(ln.attrib["yMax"])
                words = [w.text or "" for w in ln.findall("x:word", NS)]
                lt = " ".join(w for w in words if w)
                if lt.strip():
                    line_texts.append(lt)
                    heights.append(ly1 - ly0)
                    lines_data.append(
                        {"x0": lx0, "y0": ly0, "x1": lx1, "y1": ly1, "text": lt}
                    )
            if not line_texts:
                continue
            joined = "\n".join(line_texts)
            avg_h = sum(heights) / len(heights) if heights else 9.0
            blocks.append(
                RawBlock(
                    page=p_idx,
                    x0=x0,
                    y0=y0,
                    x1=x1,
                    y1=y1,
                    page_w=pw,
                    page_h=ph,
                    text=_clean_text(joined),
                    lines=lines_data,
                    avg_line_h=avg_h,
                )
            )
    return pages_meta, blocks


def render_pages(pdf_path: Path, pages_dir: Path, dpi: int = 180) -> dict[int, Path]:
    """Render all PDF pages to PNG via pdftoppm."""
    pages_dir.mkdir(parents=True, exist_ok=True)
    prefix = pages_dir / "page"
    subprocess.run(
        ["pdftoppm", "-png", "-r", str(dpi), str(pdf_path), str(prefix)],
        check=True,
    )
    rendered: dict[int, Path] = {}
    for p in sorted(pages_dir.glob("page-*.png")):
        m = re.search(r"page-(\d+)\.png$", p.name)
        if m:
            rendered[int(m.group(1))] = p
    return rendered


def _crop_pdf_box(
    page_img_path: Path,
    pdf_w: float,
    pdf_h: float,
    box: tuple[float, float, float, float],
    out_path: Path,
    pad: float = 8.0,
) -> tuple[int, int]:
    im = Image.open(page_img_path)
    iw, ih = im.size
    sx = iw / pdf_w
    sy = ih / pdf_h
    x0 = max(0, int((box[0] - pad) * sx))
    y0 = max(0, int((box[1] - pad) * sy))
    x1 = min(iw, int((box[2] + pad) * sx))
    y1 = min(ih, int((box[3] + pad) * sy))
    if x1 <= x0 + 4 or y1 <= y0 + 4:
        x0, y0, x1, y1 = 0, 0, iw, ih
    cropped = im.crop((x0, y0, x1, y1))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    cropped.save(out_path)
    return cropped.size


def _extract_citation_numbers(text: str, max_ref: int = 120) -> list[int]:
    """Extract inline citation markers from ACS/Nature superscripts and bracket styles."""
    found: set[int] = set()
    unit_follow = re.compile(
        r"^\s*(?:μM|uM|mM|nM|M\b|nm|mm|cm|Å|%|h\b|min|s\b|days?|weeks?|years?|°C|rpm|mL|μL|mg|g\b|L\b|N\b|mer|aa|residues?|amino|peptides?|sequences?|generations?|folds?|logs?|trials?|replicates?|donors?|strains?|bacteria|models?|features?|layers?|neurons?|sets?|plates?|well|times?|points?|to\b|and\b|or\b|of\b|×|x\b)",
        re.I,
    )
    skip_before = re.compile(
        r"(?:Figure|Fig\.|Table|Supplementary|Scheme|MAD|H37|mc\s*2|OD|IC|MIC|PC|L,|N,|A549|C18|7H|CO|H2|N2|O2|v/v|w/v|n\s*=|k\s*=|R\s*2|p\s*<|at|in|of|by|to|for|from|with|than|between|about|∼|~|≥|≤|>|<|=|\+|-)\s*$",
        re.I,
    )

    def _add_chunk(chunk: str) -> None:
        for part in re.split(r"[,;]+", chunk):
            part = part.strip()
            rng = re.match(r"^(\d{1,3})\s*[-−–]\s*(\d{1,3})$", part)
            if rng:
                a, b = int(rng.group(1)), int(rng.group(2))
                if 1 <= a <= b <= max_ref and (b - a) <= 12:
                    found.update(range(a, b + 1))
            elif part.isdigit():
                n = int(part)
                if 1 <= n <= max_ref:
                    found.add(n)

    # 1. Explicit `ref 10`, `refs 10-12`, `[1, 2]`
    for m in re.finditer(r"(?:\brefs?\.?\s*|\[)([\d,\s\-−–]+)(?:\])?", text, re.I):
        _add_chunk(m.group(1))

    # 2. ACS/Nature superscripts directly after punctuation: e.g. `bacteria. 1,2`, `template.10`, `μM. 10−13`
    for m in re.finditer(r"[.,;)]\s*(\d{1,2}(?:\s*[,−–-]\s*\d{1,2})*)(?=\s+[A-Z]|\s*$|\s*[.,;)])", text):
        tail = text[m.end() : m.end() + 20]
        if not unit_follow.match(tail):
            _add_chunk(m.group(1))

    # 3. Superscripts right after a word (before lowercase continuation or punctuation): e.g. `models 5 and`, `previously 25 for`, `assay 21 was`
    for m in re.finditer(r"(?<=[a-z]{3})\s+(\d{1,2}(?:[,−–-]\d{1,2})*)(?=\s+(?:and|was|were|is|are|for|to|that|in|on|of|with|by|from|as|has|have|used|show|shows)\b|\s*[.,;)])", text):
        head = text[max(0, m.start() - 25) : m.start()]
        tail = text[m.end() : m.end() + 20]
        if not skip_before.search(head) and not unit_follow.match(tail):
            _add_chunk(m.group(1))

    return sorted(found)


_POST_REF_STOP_RE = re.compile(
    r"^(?:Acknowledgements?|Acknowledgments?|Author\s+contributions?|Competing\s+interests?|"
    r"Additional\s+information|Peer\s+review\s+information|Reprints\s+and\s+permissions|"
    r"Publisher['’]s\s+note|Extended\s+Data|Supplementary\s+information|Reporting\s+summary|"
    r"Funding|Ethics\s+declarations?)\s*$",
    re.I,
)
_REF_NOISE_BLOCK_RE = re.compile(
    r"^(?:©\s*The\s+Author|This\s+is\s+an\s+Open\s+Access|Open\s+Access\s+This\s+article|"
    r"Downloaded\s+from\b|Original\s+Article\b|Briefings\s+in\s+Bioinformatics|"
    r"Bioinformatics\s+Advances|Nature\s+Communications|npj\s+)",
    re.I,
)


def _clean_ref_lines(lines: list[str]) -> str:
    """Join wrapped reference lines cleanly, fixing ligatures, soft hyphens and line-broken DOIs/URLs."""
    lig_map = str.maketrans({"\ufb00": "ff", "\ufb01": "fi", "\ufb02": "fl", "\ufb03": "ffi", "\ufb04": "ffl"})
    out = ""
    for raw_ln in lines:
        ln = raw_ln.translate(lig_map).replace("\xad", "-").strip()
        if not ln:
            continue
        if not out:
            out = ln
            continue
        # Rejoin broken URL / DOI across lines (e.g. `https://doi.` + `org/10...` or `10.1016/j.compbiomed.` + `2021.104778`)
        if re.search(r"(?:https?://\S*|10\.\d{4,9}/\S+)$", out) and (
            out.endswith(("/", ".", "-", "_")) or ln.startswith(("org/", "com/", "edu/", "gov/", "net/", "doi.org/"))
        ):
            out = out + ln
        elif out.endswith("-") and not out.endswith(" -") and re.match(r"^[a-z]", ln):
            out = out[:-1] + ln
        else:
            out = out + " " + ln
    # Clean stray space inside `https:// doi.org/` or `doi. org/`
    out = re.sub(r"https?://\s+doi\.\s*org/", "https://doi.org/", out)
    out = re.sub(r"https?://doi\.\s+org/", "https://doi.org/", out)
    out = re.sub(r"\s+", " ", out).strip()
    return out


def _parse_single_reference(num: int, raw_text: str) -> dict[str, Any]:
    """Parse structured authors, title, year, and DOI from a single reference entry string."""
    raw = re.sub(r"\s+", " ", raw_text).strip()

    # Prefer publication year format: `(2024)` or `2024;` or `, 2024,` — else last 4-digit year in citation
    year = None
    for ypat in (
        r"\((19\d{2}|20\d{2})\)",
        r"\b(19\d{2}|20\d{2})\s*[;,]",
        r"\b(19\d{2}|20\d{2})\b",
    ):
        ym = re.findall(ypat, raw)
        if ym:
            year = int(ym[-1])
            break

    first_entry = re.split(r"\s+\(b\)\s+", raw)[0]
    first_entry_clean = re.sub(r"^\(a\)\s*", "", first_entry).strip()

    authors = ""
    title = ""

    # 1. Explicit `et al.` boundary (Nature, Oxford, Springer, Cell)
    m_etal = re.search(r"\bet\s+al\.\s+", first_entry_clean[:220])
    if m_etal:
        authors = first_entry_clean[: m_etal.end()].strip()
        rest = first_entry_clean[m_etal.end() :].strip()
        # Title ends at first period/question mark followed by space + journal/year
        t_parts = re.split(r"(?<=[.?])\s+(?=[A-Z0-9])", rest, maxsplit=1)
        title = t_parts[0].rstrip(".").strip() if t_parts else rest[:180]
    else:
        # 2. Find end of author list: last `. ` where the preceding token is an author initial/surname
        #    and the following segment starts a multi-word title (not another author like `Hiss, J.` or `& Jiang, H.`)
        author_end_re = re.compile(
            r"(?:(?:[A-Z]\.|[A-Z][a-z\-]+,\s*[A-Z]\.(?:\s*[A-Z]\.)?|[A-Z][a-z\-]+\s+[A-Z]{1,3}\.)\s+)"
            r"(?!(?:[A-Z]\.|&|and\b|[A-Z][a-z\-]+,\s*[A-Z]\.|[A-Z][a-z\-]+\s+[A-Z]{1,3}[.,]))"
        )
        # Walk sentence-like breaks after at least 12 chars of author names
        cand_pos = None
        for m in re.finditer(r"\.\s+", first_entry_clean):
            pos = m.end()
            if pos < 8 or pos > 260:
                continue
            tail = first_entry_clean[pos:]
            # Skip if next token looks like another initial (`J.`, `A.`) or `et al.` or `Surname, I.`
            if re.match(r"^(?:[A-Z]\.|et\s+al\.|&\s|[A-Z][a-z\-]+,\s*[A-Z]\.|[A-Z][a-z\-]+\s+[A-Z]{1,3}[,.])", tail):
                continue
            # Good title start: uppercase/digit/quote followed by a real word
            if re.match(r"^[A-Z0-9“\"'(][A-Za-z0-9\-:]+", tail):
                cand_pos = pos
                break
        if cand_pos:
            authors = first_entry_clean[:cand_pos].strip()
            rest = first_entry_clean[cand_pos:].strip()
            t_parts = re.split(r"(?<=[.?])\s+(?=[A-Z0-9])", rest, maxsplit=1)
            title = t_parts[0].rstrip(".").strip() if t_parts else rest[:180]
        else:
            parts = re.split(r"\.\s+", first_entry_clean)
            authors = parts[0].strip() if parts else ""
            title = parts[1].strip() if len(parts) >= 2 else first_entry_clean[:140]

    doi_m = DOI_RE.search(raw)
    return {
        "number": num,
        "raw": raw,
        "authors": authors[:200],
        "title": title[:260],
        "year": year,
        "doi": doi_m.group(1).rstrip(".,;)") if doi_m else None,
    }


def _extract_references(ref_text: str) -> list[dict[str, Any]]:
    """Fallback flat-text parser for numbered references `(1) ...` / `[1] ...` / `1. ...`."""
    cleaned = re.sub(r"\s+", " ", ref_text).strip()
    if not cleaned:
        return []

    matches = list(re.finditer(r"(?:^|\s)\((\d{1,3})\)\s+", cleaned))
    if len(matches) < 3:
        matches = list(re.finditer(r"(?:^|\s)\[(\d{1,3})\]\s+", cleaned))
    if len(matches) < 3:
        matches = list(re.finditer(r"(?:^|[\s.])(\d{1,3})\.\s+(?=[A-Z])", cleaned))

    refs: list[dict[str, Any]] = []
    seen: set[int] = set()
    for idx, m in enumerate(matches):
        num = int(m.group(1))
        if num in seen or num < 1 or num > 400:
            continue
        if refs and num > refs[-1]["number"] + 15:
            continue
        seen.add(num)
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(cleaned)
        raw = cleaned[start:end].strip()
        if len(raw) >= 12:
            refs.append(_parse_single_reference(num, raw))
    return refs


def _extract_references_from_lines(ref_lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Geometry-first reference parser supporting ALL academic PDF layouts:
    1. Nature/Springer/npj split number column (`1.` at left x0, body at indented x0 on same y0)
    2. ACS `(1)`, IEEE `[1]`, Oxford/PLOS `1.` inline numbered lists (even when DOI touches next number)
    3. APA / Oxford Bioinformatics Advances / Cell unnumbered hanging-indent lists (`x0` flush-left vs indented)
    4. Vertical-gap separated unnumbered entries & flat-text fallback
    """
    if not ref_lines:
        return []

    # 1. Group lines by (page, col) in reading order and recombine same-baseline split lines (fixes Nature split # column!)
    col_groups: list[tuple[tuple[int, int], list[dict[str, Any]]]] = []
    group_map: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for ln in ref_lines:
        key = (ln["page"], ln["col"])
        if key not in group_map:
            group_map[key] = []
            col_groups.append((key, group_map[key]))
        group_map[key].append(ln)

    visual_lines: list[dict[str, Any]] = []
    for key, lines in col_groups:
        # Sort by vertical baseline then horizontal x0
        lines_sorted = sorted(lines, key=lambda l: (round(l["y0"], 1), l["x0"]))
        merged_col: list[dict[str, Any]] = []
        for ln in lines_sorted:
            txt = (ln["text"] or "").strip()
            if not txt:
                continue
            if (
                merged_col
                and abs(ln["y0"] - merged_col[-1]["y0"]) <= 4.2
                and ln["x0"] >= merged_col[-1]["x0"] - 2.0
            ):
                prev = merged_col[-1]
                prev["text"] = f"{prev['text']} {txt}"
                prev["x0"] = min(prev["x0"], ln["x0"])
                prev["x1"] = max(prev["x1"], ln["x1"])
                prev["y0"] = min(prev["y0"], ln["y0"])
                prev["y1"] = max(prev["y1"], ln["y1"])
            else:
                merged_col.append(
                    {
                        "page": ln["page"],
                        "col": ln["col"],
                        "x0": ln["x0"],
                        "x1": ln["x1"],
                        "y0": ln["y0"],
                        "y1": ln["y1"],
                        "text": txt,
                    }
                )

        if not merged_col:
            continue
        xs = sorted(v["x0"] for v in merged_col)
        col_left = xs[max(0, min(len(xs) - 1, len(xs) // 10))]
        for v in merged_col:
            v["col_left"] = col_left
            visual_lines.append(v)

    if not visual_lines:
        return []

    # 2. Strategy 1: Line-start explicit numbered entries (`(1)`, `[1]`, `1.`, or `1 Author...`)
    num_patterns = [
        ("paren", re.compile(r"^\((\d{1,3})\)\s+(.+)$")),
        ("bracket", re.compile(r"^\[(\d{1,3})\]\s+(.+)$")),
        ("dot", re.compile(r"^(\d{1,3})\.\s+(.+)$")),
        ("bare", re.compile(r"^(\d{1,3})\s+([A-Z\u4e00-\u9fff].+)$")),
    ]

    best_style: str | None = None
    best_starts: list[tuple[int, int, str]] = []  # (line_idx, ref_num, rest_text)

    for style_name, pat in num_patterns:
        starts: list[tuple[int, int, str]] = []
        seen_nums: set[int] = set()
        for idx, vl in enumerate(visual_lines):
            # Ignore deeply indented continuation lines for bare numbers (prevents matching page/volume numbers)
            if style_name == "bare" and (vl["x0"] - vl["col_left"]) > 5.0:
                continue
            m = pat.match(vl["text"])
            if not m:
                continue
            num = int(m.group(1))
            if num < 1 or num > 400 or num in seen_nums:
                continue
            # Enforce monotonic-ish sequence (first ref should be <= 5, jumps <= 15)
            if not starts and num > 5:
                continue
            if starts and (num < starts[-1][1] or num > starts[-1][1] + 15):
                continue
            seen_nums.add(num)
            starts.append((idx, num, m.group(2).strip()))
        if len(starts) > len(best_starts):
            best_starts = starts
            best_style = style_name
        if len(starts) >= 5 and style_name in ("paren", "bracket", "dot"):
            break

    if len(best_starts) >= 3:
        refs: list[dict[str, Any]] = []
        for i, (start_idx, num, first_rest) in enumerate(best_starts):
            end_idx = best_starts[i + 1][0] if i + 1 < len(best_starts) else len(visual_lines)
            entry_lines = [first_rest] + [visual_lines[j]["text"] for j in range(start_idx + 1, end_idx)]
            raw = _clean_ref_lines(entry_lines)
            if len(raw) >= 10:
                refs.append(_parse_single_reference(num, raw))
        return refs

    # 3. Strategy 2: Unnumbered Hanging-Indent Geometry (APA / Harvard / Oxford Bioinformatics Advances / Cell)
    flush_count = sum(1 for v in visual_lines if (v["x0"] - v["col_left"]) <= 4.0)
    indent_count = sum(1 for v in visual_lines if (v["x0"] - v["col_left"]) >= 6.0)
    if flush_count >= 3 and indent_count >= 3:
        entries_lines: list[list[str]] = []
        for vl in visual_lines:
            is_flush = (vl["x0"] - vl["col_left"]) <= 4.0
            if is_flush:
                entries_lines.append([vl["text"]])
            elif entries_lines:
                entries_lines[-1].append(vl["text"])
            else:
                entries_lines.append([vl["text"]])

        refs = []
        ref_idx = 0
        for lines_grp in entries_lines:
            raw = _clean_ref_lines(lines_grp)
            if len(raw) < 20:
                continue
            ref_idx += 1
            refs.append(_parse_single_reference(ref_idx, raw))
        if len(refs) >= 3:
            return refs

    # 4. Strategy 3: Fallback flat-text regex parser
    flat_text = " ".join(v["text"] for v in visual_lines)
    return _extract_references(flat_text)


def _split_block_into_paragraphs(blk: RawBlock) -> list[dict[str, Any]]:
    """Split a tall multi-paragraph PDF text block into individual paragraphs using line indents/gaps."""
    lines = blk.lines
    if len(lines) <= 2:
        return [{"x0": blk.x0, "y0": blk.y0, "x1": blk.x1, "y1": blk.y1, "text": blk.text}]

    # Compute left baseline of the block
    xs = sorted(l["x0"] for l in lines)
    left_margin = xs[len(xs) // 4]  # robust 25th percentile left margin
    avg_h = blk.avg_line_h or 9.0

    groups: list[list[dict[str, Any]]] = [[lines[0]]]
    for prev, cur in zip(lines, lines[1:]):
        gap = cur["y0"] - prev["y1"]
        is_indented = (cur["x0"] - left_margin) > 6.5
        starts_heading = bool(
            re.match(r"^(?:■\s*)?[A-Z][A-Za-z0-9\s\-–]{2,55}\.\s+", cur["text"])
            and (is_indented or gap > avg_h * 0.45)
        )
        # Large vertical gap or clear first-line paragraph indent
        if gap > avg_h * 0.85 or (is_indented and len(groups[-1]) >= 2) or starts_heading:
            groups.append([cur])
        else:
            groups[-1].append(cur)

    # Merge tiny orphan lines (< 65 chars) unless they are headings
    merged: list[list[dict[str, Any]]] = []
    for g in groups:
        txt = _clean_text("\n".join(l["text"] for l in g))
        if (
            merged
            and len(txt) < 75
            and not any(pat.match(txt) for _, pat in SECTION_PATTERNS)
            and not CAPTION_RE.match(txt)
        ):
            merged[-1].extend(g)
        else:
            merged.append(g)

    out = []
    for g in merged:
        txt = _clean_text("\n".join(l["text"] for l in g))
        if len(txt) < 25 and not any(pat.match(txt) for _, pat in SECTION_PATTERNS):
            continue
        out.append(
            {
                "x0": min(l["x0"] for l in g),
                "y0": min(l["y0"] for l in g),
                "x1": max(l["x1"] for l in g),
                "y1": max(l["y1"] for l in g),
                "text": txt,
            }
        )
    return out


def ingest_pdf(pdf_path: Path, paper_dir: Path, paper_id: str) -> dict[str, Any]:
    """Run complete deterministic PDF parsing, figure/table detection, paragraph slicing & cropping."""
    paper_dir.mkdir(parents=True, exist_ok=True)
    assets_dir = paper_dir / "assets"
    pages_dir = assets_dir / "pages"
    slices_dir = assets_dir / "slices"
    figs_dir = assets_dir / "figures"

    # Copy PDF if not already at source.pdf
    target_pdf = paper_dir / "source.pdf"
    if pdf_path.resolve() != target_pdf.resolve():
        target_pdf.write_bytes(pdf_path.read_bytes())

    pages_meta, raw_blocks = parse_bbox_xml(target_pdf)
    rendered_pages = render_pages(target_pdf, pages_dir, dpi=180)
    page_dims = {p["page"]: (p["width"], p["height"]) for p in pages_meta}

    # 1. Extract title & authors from Page 1 top blocks
    p1_blocks = [b for b in raw_blocks if b.page == 1 and not _is_margin_noise(b)]
    title = paper_id
    authors_text = ""

    top_candidates = [b for b in p1_blocks if b.y0 < 185 and len(b.text) > 15]
    if top_candidates:
        title_blk = max(top_candidates, key=lambda b: (b.avg_line_h, -b.y0))
        title = title_blk.text
        author_cands = [
            b
            for b in p1_blocks
            if b.y0 >= title_blk.y1 - 2
            and b.y0 < 235
            and len(b.text) > 18
            and not re.match(r"^(Cite This|ACCESS|ABSTRACT)", b.text, re.I)
        ]
        if author_cands:
            authors_text = " ".join(b.text for b in sorted(author_cands, key=lambda x: x.y0))

    # 2. Identify Figures & Tables across all pages (supports ACS, Nature `|`, 2-col split captions, stacked figs & 1-col tables)
    figures: list[dict[str, Any]] = []
    figure_regions_by_page: dict[int, list[tuple[float, float, float, float]]] = {}
    _TABLE_FOOTNOTE_RE = re.compile(
        r"^(?:[a-f][A-Z=]|(?:Note|Notes|Abbreviations|Source\s+data)\b|Sn\s+sensitivity\b|R\s+Pearson\b|\*|†|‡)"
    )

    for p_info in pages_meta:
        p = p_info["page"]
        pw, ph = p_info["width"], p_info["height"]
        p_blocks = [b for b in raw_blocks if b.page == p and not _is_margin_noise(b)]

        # Find caption blocks sorted top-to-bottom, left-to-right
        caption_hits: list[tuple[RawBlock, dict[str, str]]] = []
        for b in sorted(p_blocks, key=lambda item: (round(item.y0 / 6), item.x0)):
            info = _match_caption(b.text)
            if info:
                caption_hits.append((b, info))

        page_boxes: list[tuple[float, float, float, float]] = []
        consumed_caption_siblings: set[int] = set()

        for b, info in caption_hits:
            fig_id = info["id"]
            if any(f["id"] == fig_id for f in figures):
                continue

            # Detect Nature-style 2-column split figure caption (right-column sibling at same y0)
            cap_text = b.text
            cap_x0, cap_y0, cap_x1, cap_y1 = b.x0, b.y0, b.x1, b.y1
            if info["kind"] == "figure" and b.x1 < pw * 0.54:
                for idx_ob, ob in enumerate(p_blocks):
                    if ob is b or idx_ob in consumed_caption_siblings:
                        continue
                    if (
                        abs(ob.y0 - b.y0) < 12.0
                        and ob.x0 > b.x1 - 5
                        and ob.x0 > pw * 0.48
                        and not _match_caption(ob.text)
                    ):
                        cap_text = f"{cap_text} {ob.text}"
                        cap_x1 = max(cap_x1, ob.x1)
                        cap_y1 = max(cap_y1, ob.y1)
                        consumed_caption_siblings.add(idx_ob)
                        break

            # Determine if caption sits strictly inside left or right column
            in_left_col = cap_x1 < pw * 0.53
            in_right_col = cap_x0 > pw * 0.47
            is_narrow_cap = in_left_col or in_right_col

            if info["kind"] == "table":
                # Decide single-column vs full-width table
                single_col_table = False
                if is_narrow_cap:
                    # Check if opposite column right below caption has dense narrative text or another caption
                    opp_has_prose = any(
                        (
                            (ob.x0 > pw * 0.48 if in_left_col else ob.x1 < pw * 0.52)
                            and ob.y1 > cap_y0
                            and ob.y0 < cap_y1 + 140
                            and (len(ob.text) > 160 or _match_caption(ob.text))
                        )
                        for ob in p_blocks
                        if ob is not b
                    )
                    # Or if caption explicitly spans only one column and no full-width block exists right beneath
                    below_full_width = any(
                        ob.y0 >= cap_y1 - 2
                        and ob.y0 <= cap_y1 + 90
                        and _detect_column(ob) == 0
                        and not _match_caption(ob.text)
                        for ob in p_blocks
                    )
                    single_col_table = opp_has_prose or not below_full_width

                if single_col_table and in_left_col:
                    x0 = min(cap_x0, pw * 0.05)
                    x1 = max(cap_x1, pw * 0.50)
                elif single_col_table and in_right_col:
                    x0 = min(cap_x0, pw * 0.50)
                    x1 = max(cap_x1, pw * 0.95)
                else:
                    x0 = min(cap_x0, pw * 0.05)
                    x1 = max(cap_x1, pw * 0.95)

                y0 = max(ph * 0.045, cap_y0 - 4)
                table_bottom = cap_y1 + 18

                # Next caption below inside overlapping horizontal band acts as hard lower bound
                next_cap_y0 = ph * 0.94
                for ob_cap, _ in caption_hits:
                    if ob_cap is b or ob_cap.y0 <= cap_y1:
                        continue
                    if ob_cap.x1 > x0 + 10 and ob_cap.x0 < x1 - 10:
                        next_cap_y0 = min(next_cap_y0, ob_cap.y0 - 6)

                col_blocks_below = sorted(
                    (
                        ob
                        for ob in p_blocks
                        if ob is not b
                        and ob.y0 >= cap_y1 - 2
                        and ob.y0 < next_cap_y0
                        and ob.x1 > x0 + 8
                        and ob.x0 < x1 - 8
                    ),
                    key=lambda item: item.y0,
                )
                prev_y1 = cap_y1
                for ob in col_blocks_below:
                    if _match_caption(ob.text):
                        break
                    is_fn = bool(_TABLE_FOOTNOTE_RE.match(ob.text.strip()))
                    # Stop at narrative prose paragraph starting below the table
                    if len(ob.text) > 220 and not is_fn and (ob.y0 - prev_y1) > 10:
                        break
                    # Stop if there's a big whitespace break after table rows/footnotes
                    if table_bottom > cap_y1 + 40 and (ob.y0 - prev_y1) > 36 and not is_fn:
                        break
                    table_bottom = max(table_bottom, ob.y1)
                    prev_y1 = max(prev_y1, ob.y1)
                    if is_fn and ob.y0 > cap_y1 + 45:
                        # Table footnote usually marks the exact bottom of the table
                        break

                y1 = min(next_cap_y0, ph * 0.95, table_bottom + 6)
            else:
                # Figure graphic is typically ABOVE its caption
                single_col_fig = False
                if is_narrow_cap:
                    # Single-column figure only if the opposite column directly above caption holds dense narrative prose
                    opp_prose_above = any(
                        (
                            (ob.x0 > pw * 0.48 if in_left_col else ob.x1 < pw * 0.52)
                            and ob.y1 > cap_y0 - 180
                            and ob.y0 < cap_y0 - 10
                            and len(ob.text) > 180
                            and not _match_caption(ob.text)
                        )
                        for ob in p_blocks
                    )
                    single_col_fig = opp_prose_above

                if single_col_fig and in_left_col:
                    x0 = min(cap_x0, pw * 0.05)
                    x1 = max(cap_x1, pw * 0.50)
                elif single_col_fig and in_right_col:
                    x0 = min(cap_x0, pw * 0.50)
                    x1 = max(cap_x1, pw * 0.95)
                else:
                    x0 = min(cap_x0, pw * 0.05)
                    x1 = max(cap_x1, pw * 0.95)

                y1 = min(ph * 0.96, cap_y1 + 5)
                y0 = ph * 0.055  # top content margin

                # Clamp below any previously extracted figure/table box on the same page in overlapping X span
                for px0, py0, px1, py1 in page_boxes:
                    if py1 < cap_y0 - 20 and px1 > x0 + 15 and px0 < x1 - 15:
                        y0 = max(y0, py1 + 6)

                # Clamp below any narrative prose paragraph clearly above the figure graphic
                for ob in p_blocks:
                    if ob is b:
                        continue
                    if (
                        ob.y1 < cap_y0 - 80
                        and ob.x1 > x0 + 12
                        and ob.x0 < x1 - 12
                        and len(ob.text) > 180
                        and not _match_caption(ob.text)
                    ):
                        y0 = max(y0, ob.y1 + 6)

            box = (x0, y0, x1, y1)
            page_boxes.append(box)
            figure_regions_by_page.setdefault(p, []).append(box)
            out_img = figs_dir / f"{fig_id}.png"
            _crop_pdf_box(rendered_pages[p], pw, ph, box, out_img, pad=6)

            figures.append(
                {
                    "id": fig_id,
                    "label": info["label"],
                    "kind": info["kind"],
                    "page": p,
                    "caption": cap_text,
                    "image": f"assets/figures/{fig_id}.png",
                    "bbox": list(box),
                }
            )

    # 3. Extract body slices in true reading order (Page -> Full-width top -> Left col -> Right col)
    slices: list[dict[str, Any]] = []
    ref_lines: list[dict[str, Any]] = []
    all_urls: set[str] = set()
    all_dois: set[str] = set()
    github_repos: set[str] = set()

    current_section = "abstract"
    in_references = False
    references_ended = False
    slice_counter = 0

    for p_info in pages_meta:
        p = p_info["page"]
        pw, ph = p_info["width"], p_info["height"]
        p_blocks = [b for b in raw_blocks if b.page == p and not _is_margin_noise(b)]

        # Collect URLs & DOIs from every block on the page
        for b in p_blocks:
            for u in URL_RE.findall(b.text):
                clean_u = u.rstrip(".,;)")
                all_urls.add(clean_u)
                gm = GITHUB_RE.match(clean_u)
                if gm:
                    github_repos.add(gm.group(1).rstrip(".,;)"))
            for d in DOI_RE.findall(b.text):
                all_dois.add(d.rstrip(".,;)"))

        # Filter out blocks that fall inside already-captured Figure/Table regions
        fig_boxes = figure_regions_by_page.get(p, [])
        body_blocks: list[RawBlock] = []
        for b in p_blocks:
            cy = (b.y0 + b.y1) / 2.0
            cx = (b.x0 + b.x1) / 2.0
            inside_fig = any(
                (fx0 - 5 <= cx <= fx1 + 5 and fy0 - 5 <= cy <= fy1 + 5)
                for (fx0, fy0, fx1, fy1) in fig_boxes
            )
            if inside_fig:
                continue
            # Skip title & author header blocks on page 1
            if p == 1 and b.y1 < 245:
                continue
            body_blocks.append(b)

        # Separate page-1 Abstract (top half) from 2-col body
        ordered_blocks: list[RawBlock] = []
        if p == 1:
            abs_blocks = [
                b
                for b in body_blocks
                if b.y0 < ph * 0.52
                and not re.match(r"^(Article Recommendations|\*?\s*Supporting Information|sı)", b.text, re.I)
            ]
            rest = [b for b in body_blocks if b.y0 >= ph * 0.52]
            if abs_blocks:
                # Merge abstract blocks into one clean abstract slice (including TOC graphic to the right!)
                ax0 = min(b.x0 for b in abs_blocks)
                ay0 = min(b.y0 for b in abs_blocks)
                ax1 = max(max(b.x1 for b in abs_blocks), pw * 0.92)
                ay1 = max(b.y1 for b in abs_blocks)
                abstract_text = " ".join(
                    b.text for b in sorted(abs_blocks, key=lambda x: (round(x.y0 / 12), x.x0))
                )
                # Strip TOC graphic label words if mixed in
                abstract_text = re.sub(
                    r"\b(?:Sequence Seed|Mutation & Crossover|Biophysical Parameterization|Random Forest|Neural Network|MIC Determination & Selection)\b",
                    "",
                    abstract_text,
                )
                abstract_text = re.sub(r"\s+", " ", abstract_text).strip()
                slice_counter += 1
                sid = f"S{slice_counter:02d}"
                img_path = slices_dir / f"{sid}.png"
                _crop_pdf_box(rendered_pages[p], pw, ph, (ax0, ay0, ax1, ay1), img_path, pad=10)
                slices.append(
                    {
                        "id": sid,
                        "index": slice_counter,
                        "page": p,
                        "section": "abstract",
                        "section_label": "Abstract 摘要",
                        "text": abstract_text,
                        "image": f"assets/slices/{sid}.png",
                        "bbox": [ax0, ay0, ax1, ay1],
                        "refs": _extract_citation_numbers(abstract_text),
                        "linked_figures": [],
                    }
                )
            body_blocks = rest

        # Sort remaining blocks in true 2-column academic reading order:
        # Left column (col=1) top-to-bottom, then Right column (col=2) top-to-bottom;
        # Full-width blocks (col=0) sorted by vertical position relative to columns.
        left_col = sorted([b for b in body_blocks if _detect_column(b) == 1], key=lambda x: x.y0)
        right_col = sorted([b for b in body_blocks if _detect_column(b) == 2], key=lambda x: x.y0)
        full_col = sorted([b for b in body_blocks if _detect_column(b) == 0], key=lambda x: x.y0)
        ordered_blocks = full_col + left_col + right_col

        for blk in ordered_blocks:
            blk_col = _detect_column(blk)
            blk_txt = blk.text.strip()

            # Check References section header BEFORE paragraph splitting (preserves split number-column blocks like "1."!)
            if not in_references and (
                (SECTION_PATTERNS[-1][1].match(blk_txt) and len(blk_txt) <= 40)
                or (blk.lines and SECTION_PATTERNS[-1][1].match(blk.lines[0]["text"].strip()) and len(blk.lines[0]["text"].strip()) <= 35)
            ):
                in_references = True
                current_section = "references"
                for ln in blk.lines[1:]:
                    ref_lines.append({"page": p, "col": blk_col, **ln})
                continue

            if in_references:
                if references_ended:
                    continue
                # Stop at post-reference sections (Acknowledgements, Author contributions, Competing interests, etc.)
                if (
                    len(blk.lines) <= 2 and _POST_REF_STOP_RE.match(blk_txt)
                ) or (
                    blk.lines and _POST_REF_STOP_RE.match(blk.lines[0]["text"].strip())
                ):
                    references_ended = True
                    continue
                # Skip publisher copyright / Open Access page footers inside reference pages
                if _REF_NOISE_BLOCK_RE.match(blk_txt):
                    continue
                for ln in blk.lines:
                    ref_lines.append({"page": p, "col": blk_col, **ln})
                continue

            sub_paras = _split_block_into_paragraphs(blk)
            for para in sub_paras:
                txt = para["text"].strip()
                if not txt:
                    continue

                # Detect section transitions
                for sec_key, sec_re in SECTION_PATTERNS:
                    if sec_re.match(txt):
                        current_section = sec_key
                        if sec_key == "references":
                            in_references = True
                        break

                if in_references or current_section == "references":
                    for ln in blk.lines:
                        ref_lines.append({"page": p, "col": blk_col, **ln})
                    continue

                if current_section == "associated":
                    # Still scan for SI links / data availability but don't clutter main reading slices unless meaningful
                    if "Supporting Information" in txt or "Data Availability" in txt:
                        pass
                    else:
                        continue

                # Skip pure tiny symbols, isolated formula lines, or lone section markers
                if len(txt) < 45:
                    continue

                # Check figure/table mentions in this paragraph (excluding Supplementary Figures/Tables unless detected)
                linked_figs: list[str] = []
                for fm in re.finditer(r"(?<!Supplementary\s)\b(Extended\s+Data\s+Fig\.?|Figure|Fig\.?|Table|Scheme)\s*(S?\d+)", txt, re.I):
                    raw_k = fm.group(1).lower()
                    fnum = fm.group(2).lower()
                    if "table" in raw_k:
                        prefix = "table"
                    elif "extended" in raw_k:
                        prefix = "ext-fig"
                    elif "scheme" in raw_k:
                        prefix = "scheme"
                    else:
                        prefix = "fig"
                    fid = f"{prefix}-{fnum}"
                    if fid not in linked_figs and any(f["id"] == fid for f in figures):
                        linked_figs.append(fid)

                slice_counter += 1
                sid = f"S{slice_counter:02d}"
                img_path = slices_dir / f"{sid}.png"
                box = (para["x0"], para["y0"], para["x1"], para["y1"])
                _crop_pdf_box(rendered_pages[p], pw, ph, box, img_path, pad=7)

                sec_labels = {
                    "abstract": "Abstract 摘要",
                    "introduction": "Introduction 引言与背景",
                    "methods": "Materials & Methods 研究方法",
                    "results": "Results & Discussion 结果与讨论",
                    "conclusions": "Conclusions 结论与局限",
                    "associated": "Associated Content 补充材料",
                }
                slices.append(
                    {
                        "id": sid,
                        "index": slice_counter,
                        "page": p,
                        "section": current_section,
                        "section_label": sec_labels.get(current_section, current_section),
                        "text": txt,
                        "image": f"assets/slices/{sid}.png",
                        "bbox": list(box),
                        "refs": _extract_citation_numbers(txt),
                        "linked_figures": linked_figs,
                    }
                )

    references = _extract_references_from_lines(ref_lines)
    valid_ref_nums = {r["number"] for r in references}
    if valid_ref_nums:
        for s in slices:
            s["refs"] = [n for n in s["refs"] if n in valid_ref_nums]

    # Identify primary paper DOI (most frequent or matching pubs.acs.org / doi.org)
    primary_doi = None
    if all_dois:
        # Prefer DOI appearing on page 1
        p1_all = " ".join(b.text for b in raw_blocks if b.page == 1)
        m_p1 = DOI_RE.search(p1_all)
        primary_doi = m_p1.group(1).rstrip(".,;)") if m_p1 else sorted(all_dois)[0]

    # Classify discovered external resources
    discovered_resources = {
        "primary_doi": primary_doi,
        "github_repos": sorted(github_repos),
        "web_tools": sorted(
            u for u in all_urls if "github.com" not in u.lower() and "doi.org" not in u.lower() and "orcid.org" not in u.lower() and "pubs.acs.org/Biomac" not in u
        ),
        "si_url": f"https://doi.org/{primary_doi}" if primary_doi else None,
        "all_urls": sorted(all_urls),
    }

    manifest = {
        "paper_id": paper_id,
        "title": title,
        "authors": authors_text,
        "doi": primary_doi,
        "page_count": len(pages_meta),
        "pages": [
            {"page": p["page"], "image": f"assets/pages/page-{p['page']:02d}.png"}
            for p in pages_meta
        ],
        "slice_count": len(slices),
        "figure_count": len(figures),
        "reference_count": len(references),
        "slices": slices,
        "figures": figures,
        "references": references,
        "discovered_resources": discovered_resources,
    }

    (paper_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest
