"""Panel labels, per-panel captions and whitespace cuts for embedded plates."""

from __future__ import annotations

import re
from itertools import groupby
from string import ascii_lowercase

from PIL import Image

ROMAN = ("i", "ii", "iii", "iv", "v", "vi")
TOKEN = r"(?:iii|ii|iv|vi|[a-z])"
MARK = re.compile(
    rf"\(({TOKEN}(?:\s*[,−–-]\s*{TOKEN})*)\)|(?:[.!?]\s+|\bLogo\s+)([a-z](?:,\s*[a-z])?)(?=\s+[A-Z])",
    re.I,
)


def descriptions(text):
    marks = []
    for m in MARK.finditer(text):
        if m[2] and not (
            text[m.end() :].lstrip()[:1].isupper() or "Logo" in m[0] or text[m.end() :].lstrip().startswith("t-")
        ):
            continue
        keys = re.findall(TOKEN, (m[1] or m[2]).lower())
        if len(keys) == 2 and "," not in m[0] and all(len(k) == 1 for k in keys):
            keys = list(ascii_lowercase[ord(keys[0]) - 97 : ord(keys[-1]) - 96])
        if keys and not any(k in prior for _, _, prior in marks for k in keys):
            marks.append((m.start(), m.end(), keys))
    result = {}
    for i, (start, end, keys) in enumerate(marks):
        stop = marks[i + 1][0] if i + 1 < len(marks) else len(text)
        desc = text[end:stop].strip(" ,;")
        # Postfix labels, e.g. "preprocessing (a), embedding (b)".
        if (
            not desc
            or text[end:].lstrip().startswith(",")
            or (text[end:].startswith(".") and re.search(r"[a-z]\s+$", text[:start]))
        ):
            desc = re.split(r"[:,]", text[:start])[-1].strip().removeprefix("and ")
        elif (
            desc == "and"
            or desc.startswith(("and ", "."))
            or text[:start].endswith("and ")
            or re.search(r"\) and \w+ $", text[:start])
        ):
            sentences = re.split(r"(?<=\.)\s+", text)
            refs = [part for part in sentences if text[start:end] in part]
            desc = max(refs, key=len, default=desc)
        desc = desc.removesuffix(" and").rstrip(" ,")
        for key in keys:
            result[key] = desc
    return result


def sequence(keys, alphabet):
    out = []
    for letter in alphabet:
        if letter not in keys:
            break
        out.append(letter)
    return out if len(out) > 1 else []


def gutters(mask, axis):
    """Return interior runs of blank pixels in a binary projection."""
    projection = mask.getprojection()[axis]
    pos = 0
    for ink, group in groupby(projection):
        end = pos + len(list(group))
        if not ink and pos and end < len(projection):
            yield (pos + end) / 2, end - pos
        pos = end


def nearest(mask, axis, target, tolerance):
    choices = [
        (abs(pos - target) - min(width, 6), pos)
        for pos, width in gutters(mask, axis)
        if abs(pos - target) < tolerance
    ]
    return min(choices)[1] if choices else target


def label_grid(mask, anchors):
    """Walk rows of top-left labels, retaining neighbours spanning multiple rows."""
    rows = []
    for key, (x, y) in sorted(anchors.items(), key=lambda item: item[1][1]):
        if not rows or y - rows[-1][0][1] > 14:
            rows.append([])
        rows[-1].append((x, y, key))
    # Snap to whitespace just above each row, ignoring neighbouring spanning plots.
    def row_cut(row, left, right):
        y = min(a[1] for a in row)
        band = mask.crop((left, y - 14, right, y + 3))
        gaps = [y - 14 + pos for pos, _ in gutters(band, 1)]
        if gaps:
            return min(gaps, key=lambda p: abs(y - 4 - p))
        return y - 4 if not band.getprojection()[1][10] else y

    out = {}
    for index, row in enumerate(rows):
        row.sort()
        y = min(a[1] for a in row)
        for i, (x, _, key) in enumerate(row):
            left = max(0, x - 5)
            right = row[i + 1][0] - 5 if i + 1 < len(row) else mask.width
            bottom = mask.height
            if i == 0 and left < 40:
                left = 0
            for l, t, r, b in out.values():
                if l > x + 20 and t < y < b - 10:
                    right = min(right, l)
            if right - left < 10:
                continue
            top = 0 if index == 0 else row_cut(row, left, right)
            for below in rows[index + 1 :]:
                next_y = min(a[1] for a in below)
                if below[0][0] >= right:
                    continue
                # A neighbouring column can have another plot midway down this one.
                probe = mask.crop((left + 4, next_y - 22, right - 4, next_y))
                aligned = any(abs(a[0] - x) < 16 for a in below)
                spanning = (
                    i == len(row) - 1
                    and i > 0
                    and len(below) == 1
                    and below[0][0] < x - 30
                    and index + 2 < len(rows)
                    and any(abs(a[0] - x) < 50 for a in rows[index + 2])
                )
                if aligned or (not spanning and 0 in probe.getprojection()[1]):
                    bottom = row_cut(below, left, right)
                    break
            strip = mask.crop((0, top, mask.width, bottom))
            if left:
                left = nearest(strip, 0, left - 5, 30)
            if right < mask.width:
                right = nearest(strip, 0, right - 5, 30)
            out[key] = (left, top, right, bottom)
    return out


def raster_grid(mask, letters, romans):
    """Use repeated gutters when labels and plots share one raster XObject."""
    w, h = mask.size
    xs = [p for p, g in gutters(mask, 0) if g >= 12 and w * 0.13 < p < w * 0.87]
    ys = [p for p, g in gutters(mask, 1) if g >= 12 and h * 0.18 < p < h * 0.82]
    if not letters and not romans:
        # Repeated grid with aligned white gutters, no caption letters.
        if (
            len(xs) < 1
            or len(ys) != 1
            or abs(ys[0] - h / 2) > h * 0.08
            or any(abs(p - w * i / (len(xs) + 1)) > w * 0.055 for i, p in enumerate(xs, 1))
        ):
            return {}
        letters = ascii_lowercase[: 2 * (len(xs) + 1)]
    out = {}
    if romans:
        edges = [0] + [nearest(mask, 0, w * i / len(romans), w * 0.07) for i in range(1, len(romans))] + [w]
        out.update({k: (l, 0, r, h) for k, l, r in zip(romans, edges, edges[1:])})
    if not letters:
        return out

    n = len(letters)
    # Repeated labels down the left margin distinguish stacked rows from columns.
    edge = mask.crop((0, 0, 20, h))
    cuts = [p for p, g in gutters(edge, 1) if g > h * 0.14]
    if len(cuts) == n - 1 and (romans or (n == 2 and cuts[0] > 0.45 * h and len(ys) == 1)):
        ys = [nearest(mask, 1, p, h * 0.08) for p in cuts]
    elif n <= 3 and w > 2 * h and not romans:
        ys = []
    elif n == 4 and len(ys) > 1:
        # A row of legends on the right may bridge an otherwise clear row gap.
        broad = mask.crop((0, 0, int(w * 0.88), h))
        gaps = [(p, g) for p, g in gutters(broad, 1) if 0.2 * h < p < 0.8 * h]
        ys = []
        for p, g in sorted(gaps, key=lambda v: -v[1]):
            if g > 12 and all(abs(p - q) > h * 0.18 for q in ys):
                ys.append(p)
        ys = sorted(nearest(mask, 1, p, 10) for p in ys[:2])
    if len(ys) >= n:
        ys = []
    edges = [0] + sorted(ys) + [h]
    rows = len(edges) - 1
    counts = [n // rows] * rows
    counts[-1] += n - sum(counts)
    labels = iter(letters)
    for y0, y1, count in zip(edges, edges[1:], counts):
        row = mask.crop((0, y0, w, y1))
        gaps = [(p, g) for p, g in gutters(row, 0) if g >= 6 and 0.12 * w < p < 0.88 * w]
        if count > 1 and len(gaps) == count - 1:
            splits = [p for p, g in gaps]
        elif count > 1 and len(gaps) > count - 1:
            # A narrow glyph isolated at the upper left often marks a panel.
            header = row.crop((0, 0, w, min(32, row.height))).getprojection()[0]
            splits = []
            for p, g in gaps:
                start = int(p + g / 2)
                if (
                    header[start]
                    and not any(header[start + 16 : start + 20])
                    and (not splits or p - splits[-1] > 0.13 * w)
                ):
                    splits.append(p)
            if len(splits) != count - 1:
                splits = [nearest(row, 0, w * i / count, w * 0.17) for i in range(1, count)]
        else:
            splits = [nearest(row, 0, w * i / count, w * 0.10) for i in range(1, count)]
        for l, r in zip([0] + splits, splits + [w]):
            out[next(labels)] = (l, y0, r, y1)
    return out


def detect(image, box, inner, images, caption):
    desc = descriptions(caption)
    anchors = {}
    for b in inner:
        m = re.fullmatch(rf"\(?({TOKEN})\)?(?:\s+.*)?", b.text, re.I)
        if m and b.avg_line_h >= 6 and (len(b.text) < 6 or m[1].lower() == "a"):
            anchors.setdefault(m[1].lower(), (round((b.x0 - box.x0) * 2), round((b.y0 - box.y0) * 2)))
    keys = sequence(anchors, ascii_lowercase) or sequence(anchors, ROMAN)
    letters = sequence(desc, ascii_lowercase)
    romans = sequence(desc, ROMAN) if "i" not in letters else []
    with Image.open(image) as im:
        mask = im.convert("L").resize((round(box.w * 2), round(box.h * 2))).point(lambda v: 255 if v < 185 else 0)
    if keys:
        grid = label_grid(mask, {k: anchors[k] for k in keys})
        if keys[0] == "a" and "i" not in keys:
            columns = sequence(anchors, ROMAN)
            if columns:
                grid.update(label_grid(mask, {k: anchors[k] for k in columns}))
    else:
        parts = sorted(
            [r for r in images if box.contains(r) and r.w > box.w * 0.15 and r.h > box.h * 0.15],
            key=lambda r: (round(r.y0 / 10), r.x0),
        )
        if (
            1 < len(parts) <= 26
            and (not letters or len(parts) == len(letters))
            and all(a.overlap(b) <= 0 or a.y1 <= b.y0 for i, a in enumerate(parts) for b in parts[i + 1 :])
        ):
            return [(k, r, desc.get(k, caption)) for k, r in zip(letters or ascii_lowercase, parts)]
        grid = raster_grid(mask, letters, romans)
    panels = []
    for key, (l, t, r, b) in grid.items():
        if r - l < 40 or b - t < 40:
            continue
        panel = type(box)(box.x0 + l / 2, box.y0 + t / 2, min(box.x1, box.x0 + r / 2), min(box.y1, box.y0 + b / 2))
        panels.append((key, panel, desc.get(key) or caption))
    return panels
