"""PDF-native figure and table detection in Poppler's top-left page coordinates.

Inspired by PaperForge-ocr (Apache-2.0), especially its Form XObject traversal,
visual clustering and global caption assignment. No OCR or model required.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from hashlib import blake2s  # 只对页边小图的压缩内容计算指纹。
from io import BytesIO  # 预览与下载不落盘。
from math import isfinite
from threading import Lock
from typing import NamedTuple

import pypdfium2 as pdf
import pypdfium2.raw as raw

from . import panels


class Box(NamedTuple):
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def w(self):
        return self.x1 - self.x0

    @property
    def h(self):
        return self.y1 - self.y0

    def overlap(self, other):
        return min(self.x1, other.x1) - max(self.x0, other.x0)

    def contains(self, other):
        return self.x0 <= (other.x0 + other.x1) / 2 <= self.x1 and self.y0 <= (other.y0 + other.y1) / 2 <= self.y1


def bounds(block):
    return Box(block.x0, block.y0, block.x1, block.y1)


def union(boxes):
    return Box(min(b.x0 for b in boxes), min(b.y0 for b in boxes), max(b.x1 for b in boxes), max(b.y1 for b in boxes))


def page_matrix(page):
    l, b, r, t = page.get_bbox()
    return {
        0: pdf.PdfMatrix(1, 0, 0, -1, -l, t),
        90: pdf.PdfMatrix(0, 1, 1, 0, -b, -l),
        180: pdf.PdfMatrix(-1, 0, 0, 1, r, -b),
        270: pdf.PdfMatrix(0, -1, -1, 0, t, r),
    }[page.get_rotation()]


def page_marks(page, kinds):  # 复用表单变换，确保页边识别和实际裁切使用同一坐标。
    view = page_matrix(page)
    width, height = page.get_size()
    for obj in page.get_objects(filter=kinds):  # 预查页边时只需位图。
        matrix = pdf.PdfMatrix()
        parent = obj.container
        while parent:
            matrix = matrix.multiply(parent.get_matrix())
            parent = parent.container
        try:
            rect = matrix.multiply(view).on_rect(*obj.get_bounds())
        except pdf.PdfiumError:
            continue
        if not all(map(isfinite, rect)):
            continue
        box = Box(max(0, rect[0]), max(0, rect[1]), min(width, rect[2]), min(height, rect[3]))
        if box.w < 0 or box.h < 0:
            continue
        yield obj, box  # 对象只在当前页打开时使用。


def repeated_margins(doc):  # 同一图片还要在多页相同页边位置出现，才视作页眉或页脚。
    candidates, counts = [], Counter()  # 按页去重，避免同页重复绘制被误判。
    for page in doc:  # 不缓存全篇的矢量路径。
        w, h = page.get_size()  # 用相对比例限制页边范围。
        marks = {}  # 当前页候选及其真实边界。
        for obj, box in page_marks(page, [raw.FPDF_PAGEOBJ_IMAGE]):  # 跳过正文路径。
            if box.w > w / 3 or box.h > h / 10 or (box.y1 > h * 0.12 and box.y0 < h * 0.88):  # 保留大图及正文中的小图。
                continue  # 不读取主体图片的数据。
            try:  # 部分损坏的图片仍可由 PDFium 渲染。
                data = obj.get_data()  # 使用原始数据，无需解码位图。
            except pdf.PdfiumError:  # 取不到内容时不按几何相似性删除。
                continue  # 保留图片。
            if len(data):  # 空流缺乏辨识证据。
                key = tuple(round(v) for v in box), blake2s(data).digest()  # 同位置不同图片仍保留。
                marks[key] = box  # 后续按完整边界排除。
        candidates.append(marks)  # 按原页顺序记录。
        counts.update(marks.keys())  # 每页每个指纹最多计一次。
        page.close()  # 及时释放原生资源。
    return [{b for k, b in marks.items() if counts[k] >= max(2, len(doc) / 2)} for marks in candidates]  # 至少两页且覆盖半篇。


def objects(page, margins=()):  # 在聚类之前剔除已确认的装饰图。
    images, paths = [], []  # 保持原有返回结构。
    for obj, box in page_marks(page, [raw.FPDF_PAGEOBJ_PATH, raw.FPDF_PAGEOBJ_IMAGE]):  # 遍历本页实际图形。
        if obj.type == raw.FPDF_PAGEOBJ_IMAGE and box in margins:  # 同位置矢量笔画仍可属于图表。
            continue  # 不让刊标把相邻整图的边界拉到页顶。
        (images if obj.type == raw.FPDF_PAGEOBJ_IMAGE else paths).append(box)
    return images, paths


CAPTION_RE = re.compile(
    r"^(?:(Extended\s+Data|Supplementary)\s+)?"
    r"(Figure|Fig\.?|Table|Scheme|Chart|图|表)\s*"
    r"(S?\d+)\s*"
    r"([.:|│¦—–\-]|(?=\s+[A-Z\u4e00-\u9fff(])|$)\s*",
    re.I,
)
_PROSE_AFTER_FIG_RE = re.compile(
    r"^(?:exhibits?|shows?|illustrates?|presents?|demonstrates?|compares?|summarizes?|depicts?|indicates?|lists?|reports?|reveals?|confirms?|provides?|highlights?|is|are|was|were|can|also|further|however|moreover|furthermore)\b",
    re.I,
)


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

    # A standalone label may precede the graphic.
    if re.match(r"^\([a-z]\)\s+(?:shows?|illustrates?|presents?|is)\b", rest, re.I):
        return None
    if rest and len(rest) < 3 and not sep:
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


# Ingestion jobs run on separate server threads. PDFium is not thread-safe.
_pdf_lock = Lock()


@dataclass
class Caption:
    info: dict
    parts: list
    external: bool = False  # 外部附件说明只供核对，不参与图形分配。

    @property
    def box(self):
        return union([bounds(b) for b in self.parts])

    @property
    def text(self):
        return " ".join(b.text for b in self.parts)

    @property
    def table(self):
        return self.info["kind"] == "table"

    @property
    def standalone(self):
        return not CAPTION_RE.sub("", self.text).strip()

    @property  # 兼容补充材料的字母编号和单独前缀。
    def supplement(self):  # 区分可独立下载的附图说明。
        return self.info["id"].startswith(("fig-s", "table-s"))  # 编号在解析时已经归一化。


ATTACHMENT = re.compile(r"(?:found|available)\s+at\s*:?\s*(?:doi:|https?://)|\b\d+(?:\.\d+)?\s*[KMG]B\s+(?:EPS|PDF|TIFF?|PNG|JPE?G)\b", re.I)  # 外链或显式文件说明。


def caption_candidates(doc, blocks):
    """Learn separate prefix styles for tables and figures from explicit delimiters."""
    profiles = {"figure": Counter(), "table": Counter()}
    hits = []
    for i, group in enumerate(blocks):
        candidates = [(b, _match_caption(b.text)) for b in group if CAPTION_RE.match(b.text)]
        if not candidates:
            continue
        page = doc[i]
        text = page.get_textpage()
        view = page_matrix(page)
        for b, info in candidates:
            if not info:
                continue
            # Invert the orthogonal view transform at the first printed letter.
            x = b.x0 + 2 - view.e
            y = (b.lines[0]["y0"] + b.lines[0]["y1"]) / 2 - view.f
            idx = text.get_index(view.a * x + view.b * y, view.c * x + view.d * y, 3, 3)
            style = (
                (round(raw.FPDFText_GetFontSize(text, idx), 1), raw.FPDFText_GetFontWeight(text, idx) >= 600)
                if idx is not None
                else None
            )
            explicit = bool(CAPTION_RE.match(b.text)[4])
            if style and explicit:
                profiles[info["kind"]][style] += 1
            hits.append((i, Caption(info, [b]), style, explicit))
        page.close()

    result = [[] for _ in blocks]
    for i, cap, style, explicit in hits:
        profile = profiles[cap.info["kind"]]
        if not explicit and not cap.standalone and not continued(cap):
            modal = profile.most_common(1)
            if style and modal and style != modal[0][0] and not style[1]:
                continue
            if not (style and style[1]) and re.match(r"[a-z]", CAPTION_RE.sub("", cap.text)):
                continue
        if cap.supplement:  # 仅对补充材料识别独立附件。
            c = cap.box  # 外链可能在紧接标题的下一文本块。
            tail = next((b for b in blocks[i] if 0 <= b.y0 - c.y1 <= 4 and abs(b.x0 - c.x0) < 5 and not CAPTION_RE.match(b.text)), None)  # 不跨栏或跨下一图注。
            if tail and ATTACHMENT.search(tail.text) and not ATTACHMENT.search(cap.text):  # 只接续有附件证据的文字。
                cap.parts.append(tail)  # 核对提示保留完整来源。
            cap.external = bool(ATTACHMENT.search(cap.text))  # 禁止从公式或相邻页猜图。
        result[i].append(cap)
    return result


def continued(cap):
    return cap.table and re.match(r"\(?(?:cont(?:inued|’d|'d)\b|cont\.(?=\s|\)|$))", CAPTION_RE.sub("", cap.text), re.I)  # 续表也可能仅写缩写和句点。


def assemble_columns(caps, blocks, width):
    for cap in caps:
        b = cap.parts[0]
        if cap.table or cap.standalone or not width * 0.44 < b.x1 < width * 0.53:
            continue
        for other in blocks:
            if (
                other.x0 > b.x1
                and other.x0 > width * 0.48
                and abs(other.y0 - b.y0) < 4
                and abs(other.avg_line_h - b.avg_line_h) < 1
                and abs(other.y1 - b.y1) < 25
                and not CAPTION_RE.match(other.text)
            ):
                cap.parts.append(other)
                break


FOOTNOTE = re.compile(r"^(?:[a-f](?:\s|[A-Z=]|$)|Notes?\b|Abbreviations|Source\b|Sn sensitivity|R Pearson|[*†‡])")


def prose(b):
    return len(b.text) > 100 and b.x1 - b.x0 > 115 and len(re.findall(r"[a-z]{3,}", b.text)) >= 10


def row_labels(block, data, rule, bands):  # 判断长文本旁边是否有独立的行标签列。
    peers = [b for b in data if bounds(block).overlap(b) < 0 and b.x1 - b.x0 < rule.w / 4]  # 必须是互不重叠的窄列。
    for first in peers:  # 允许另一列被拆成多块。
        if first.y0 > block.y0 + 2 or first.y1 < block.y0:  # 必须与首行同高。
            continue  # 不把表头误作首行标签。
        if first.y1 >= block.y1 - 2:  # 一块文字覆盖整列。
            return True  # 保留原有单块情形。
        if not any(-2 <= line.y0 - block.y1 <= block.avg_line_h for line in bands):  # 仅当长列紧接一条对齐横线才跨多行拼合。
            continue  # 两侧有零碎文字的普通段落仍可截止表格。
        if any(abs(last.x0 - first.x0) <= 4 and last.y0 <= block.y1 and abs(last.y1 - block.y1) <= 3 for last in peers):  # 首尾行在同一列对齐。
            return True  # 多行单元格不能作为正文截断表格。
    return False  # 没有列结构支持，使用原有正文判据。


def framed_note_end(top, bottom, paths, data):  # 侧边线可以包围底线以外的多行注释。
    for edge in paths:  # 要求细边线从表顶连续延伸至表脚。
        if edge.w > 3 or min(abs(edge.x0 - top.x0), abs(edge.x1 - top.x1)) > 5:  # 必须贴住一侧。
            continue  # 不采纳正文分隔线。
        if not -32 <= edge.y0 - top.y0 <= 3 or edge.y1 < bottom + 6:  # 避免整页装饰线。
            continue  # 仅覆盖表体不足以推断表脚。
        end = bottom  # 逐块检查表脚是否与底线相连。
        for b in data:  # 已按顶部排序。
            if b.y0 < bottom - 1:  # 正常单元格已处理。
                continue  # 不扩张数据区。
            if b.y0 > end + 9 or b.y1 > edge.y1 + 5 or b.x0 < top.x0 - 4 or b.x1 > top.x1 + 4:  # 有明显空白或文字跨界。
                break  # 不越过表框吞入正文。
            end = max(end, b.y1)  # 允许上下标与同一行拆块。
        if abs(end - edge.y1) <= 5:  # 只有文字末行与边线末端吻合才采纳。
            return end  # 扩展至实际表脚文字。
    return bottom  # 无框线证据沿用原有脚注启发式。


def table_regions(caps, paths, blocks, height):  # 先确定表体，再检查独立表脚。
    """Rejoin per-cell borders and shaded rows before matching top and bottom rules."""
    if not any(c.table for c in caps):
        return []
    rows = []
    for line in sorted((p for p in paths if p.w > 4 and p.h <= 32), key=lambda p: (round(p.y0), p.x0)):
        if rows and abs(rows[-1].y0 - line.y0) < 1 and rows[-1].overlap(line) >= -2:
            rows[-1] = union([rows[-1], line])
        else:
            rows.append(line)
    regions = []
    for cap in caps:
        if not cap.table or cap.external:  # 附件文字不能为同页无关横线提供表题。
            continue
        c = cap.box
        first = next(
            (r for r in rows if r.w > 80 and -1 <= r.y0 - c.y1 <= 22 and r.overlap(c) > min(c.w, r.w) * 0.5), None
        )
        if not first:
            continue
        stop = min([height * 0.96] + [o.box.y0 for o in caps if o.box.y0 > c.y1 and first.overlap(o.box) > 10])
        aligned = [r for r in rows if first.y0 <= r.y0 < stop and abs(r.x0 - first.x0) < 5 and abs(r.x1 - first.x1) < 5]  # 与顶线左右端点同时对齐。
        data = sorted((b for b in blocks if first.overlap(b) > 0 and first.y0 <= b.y0 < stop), key=lambda b: b.y0)
        note_end = -100  # Footnotes may be split over multiple Poppler blocks.
        for b in data:
            if FOOTNOTE.match(b.text) or b.y0 - note_end < 3:
                note_end = max(note_end, b.y1)
            elif (
                prose(b)
                and b.avg_line_h > 7
                and b.x1 - b.x0 > first.w * 0.33
                and not row_labels(b, data, first, aligned)  # 跨多行的单元格可与独立行标签对齐。
            ):
                stop = b.y0
                break
        bands = [r for r in aligned if r.y0 < stop - 7]  # 排除正文之后或紧贴下个标题的线。
        if not bands:
            continue
        bottom = max(r.y1 for r in bands)
        if continued(cap):  # 续表还须有多条横线及同一行的不同列文字。
            cells = [b for b in data if b.y1 <= bottom + 2]  # 不使用表后段落作证。
            if len(bands) < 2 or not any(abs(a.y0 - b.y0) <= 3 and a.x1 < b.x0 for a in cells for b in cells):  # 排除单条分隔线及纯文字。
                continue  # 由待核对入口处理。
        bottom = framed_note_end(first, bottom, paths, data)  # 强边框证据可以补回误判成正文的整块表脚。
        for b in data:
            if b.y0 >= stop or b.y0 > bottom + 12:
                break
            if b.y0 <= bottom + 3 or FOOTNOTE.match(b.text) or b.avg_line_h < 7 or bottom - first.y0 < 30:
                bottom = max(bottom, b.y1)
        if bottom - first.y0 >= 15:
            regions.append(Box(first.x0, first.y0, first.x1, bottom))
    return regions


def cluster(seeds, walls, caps):
    """Agglomerate nearby marks, keeping each adjacent caption's column separate."""
    regions = []
    cuts = [
        (a.box.x1 + b.box.x0) / 2
        for a in caps
        for b in caps
        if a.box.x1 < b.box.x0 and abs(a.box.y0 - b.box.y0) < 120
    ]
    for box in sorted(seeds, key=lambda b: -b.w * b.h):
        i = 0
        while i < len(regions):
            r = regions[i]
            i += 1
            if r.overlap(box) < -24 or max(r.y0, box.y0) - min(r.y1, box.y1) > 32:
                continue
            if any(r.x1 <= x <= box.x0 or box.x1 <= x <= r.x0 for x in cuts):
                continue
            merged = union([r, box])
            if any(merged.overlap(w) > 8 and merged.y0 < (w.y0 + w.y1) / 2 < merged.y1 for w in walls):
                continue
            if merged == r:
                break
            regions.pop(i - 1)
            box = merged
            i = 0
        else:
            regions.append(box)
    return [r for r in regions if r.w >= 38 and r.h >= 25]


def assignment(costs):
    """Rectangular Hungarian algorithm. Each caption also has an unmatched slot."""
    n = len(costs)
    if not n:
        return []
    m = len(costs[0]) + n
    u, v = [0] * (n + 1), [0] * (m + 1)
    owner, prev = [0] * (m + 1), [0] * (m + 1)
    for i in range(1, n + 1):
        owner[0] = i
        j = 0
        dist = [float("inf")] * (m + 1)
        seen = set()
        while owner[j]:
            seen.add(j)
            row = owner[j]
            delta = float("inf")
            for k in range(1, m + 1):
                if k in seen:
                    continue
                price = costs[row - 1][k - 1] if k <= m - n else 180
                reduced = price - u[row] - v[k]
                if reduced < dist[k]:
                    dist[k], prev[k] = reduced, j
                if dist[k] < delta:
                    delta, nxt = dist[k], k
            for k in range(m + 1):
                if k in seen:
                    u[owner[k]] += delta
                    v[k] -= delta
                else:
                    dist[k] -= delta
            j = nxt
        while j:
            owner[j] = owner[prev[j]]
            j = prev[j]
    result = [None] * n
    for j in range(1, m - n + 1):
        if owner[j]:
            result[owner[j] - 1] = j - 1
    return result


def cost(cap, region, walls, ruled):
    if cap.external or (continued(cap) and (not ruled or not -1 <= region.y0 - cap.box.y1 <= 22)):  # 附件不配图，续表必须紧邻本页的表格线。
        return 1000  # 由未匹配提示提供原页入口。
    c = cap.box
    above = region.y1 <= c.y0 + 2
    if region.overlap(c) <= 0 or (not above and region.y0 < c.y1 - 2) or (ruled and not cap.table):
        return 1000
    lo, hi = (region.y1, c.y0) if above else (c.y1, region.y0)
    blocked = any(lo < (w.y0 + w.y1) / 2 < hi and region.overlap(w) > 10 for w in walls)
    return (
        hi
        - lo
        + 90 * (1 - region.overlap(c) / min(region.w, c.w))
        + 65 * (above == (cap.table or cap.standalone))
        + 200 * blocked
    )


def fallback(cap, blocks, caps, width, height):
    """Text-only whitespace heuristic for pages lacking usable drawing objects."""
    c = cap.box
    below = cap.table or cap.standalone
    others = [o.box for o in caps if o != cap]
    walls = others + [bounds(b) for b in blocks if prose(b) and not FOOTNOTE.match(b.text)]
    narrow = (c.x1 < width * 0.53 or c.x0 > width * 0.47) and any(
        w.overlap(c) <= 0 and -180 < w.y0 - c.y1 < 140 for w in walls
    )
    left = width * (0.5 if narrow and c.x0 > width * 0.47 else 0.05)
    right = width * (0.5 if narrow and c.x1 < width * 0.53 else 0.95)
    col = Box(left, 0, right, height)
    if below:
        top = c.y1 + 2
        bottom = min([height * 0.95] + [w.y0 - 4 for w in walls if w.y0 > top and col.overlap(w) > 10])
        if cap.table:
            rows = sorted((b for b in blocks if top <= b.y0 < bottom and col.overlap(b) > 5), key=lambda b: b.y0)
            end = top
            for b in rows:
                if b.y0 - end > 36:
                    break
                end = max(end, b.y1)
            bottom = min(bottom, end + 5)
    else:
        bottom = c.y0 - 2
        top = max([height * 0.055] + [w.y1 + 4 for w in walls if w.y1 < bottom and col.overlap(w) > 10])
    return Box(left, top, right, bottom)


MENTION = re.compile(
    r"\b(?:(Extended\s+Data|Supplementary)\s+)?(Figures?|Figs?\.?|Table|Scheme)\s*(S?\d+)"
    rf"((?:\s*\({panels.TOKEN}\)|{panels.TOKEN}\b)(?:\s*,\s*(?:\({panels.TOKEN}\)|{panels.TOKEN}\b))*)?",
    re.I,
)


def link_mentions(slices, figures):
    available = {f["id"]: {p["label"] for p in f.get("panels", [])} for f in figures}
    for item in slices:
        links, mentions = [], []
        for match in MENTION.finditer(item["text"]):
            qualifier, kind, number, suffix = match.groups()
            prefix = {"table": "table", "scheme": "scheme"}.get(kind.lower(), "fig")
            if qualifier:
                if qualifier.lower().startswith("extended"):
                    prefix = "ext-fig"
                elif number.isdigit():
                    prefix += "-s"
            fid = f"{prefix}-{number.lower()}"
            if fid not in available:
                continue
            if fid not in links:
                links.append(fid)
            keys = re.findall(panels.TOKEN, (suffix or "").lower())
            mentions.append(
                dict(text=match[0], start=match.start(), figure=fid, panels=[k for k in keys if k in available[fid]])
            )
        item["linked_figures"] = links
        item["figure_mentions"] = mentions


def framed_text(block, paths, caps, width, height):  # 小字号、图注和紧密包围文字的矢量框共同提供图内证据。
    if not any(not c.table and c.box.overlap(block) > 0 and block.avg_line_h < c.parts[0].avg_line_h * 0.9 for c in caps):  # 正文字号的说明框仍阻隔图形。
        return False  # 没有同栏图注时不改变正文判定。
    return any(  # 避免把整页背景或跨栏底色算作框线。
        p.w <= min(width / 2, (block.x1 - block.x0) * 1.4) and p.h < height / 2  # 宽度贴合文字且高度有限。
        and p.x0 <= block.x0 + 2 and p.x1 >= block.x1 - 2  # 覆盖左右边。
        and p.y0 <= block.y0 + 2 and p.y1 >= block.y1 - 2  # 覆盖上下边。
        for p in paths  # 只采纳真实绘图对象。
    )  # 未被包围的正文仍是聚类边界。


def detached_line(block, box, padding=0):  # 图外左对齐的叙述句或函数调用不作为坐标标签扩入。
    gap = max(box.y0 - block.y1, block.y0 - box.y1) + padding  # 读取已裁图时还原留白。
    if not 4 <= gap <= 16 or abs(block.x0 - box.x0 - padding) > 6:  # 图内、贴边和居中的图例仍按原规则处理。
        return False  # 仅处理独立的相邻行。
    text = block.text.strip()  # 保留原始句末与代码符号。
    if re.match(r"^[\w.]+\(.*[,=].*\)\s*;?$", text):  # 函数名紧接参数，避免误判带括号和逗号的单位。
        return True  # 示例代码留在正文。
    words = re.findall(r"[a-zA-Z]{3,}", text)  # 避免把少量单位字符误认作正文。
    fragment = text[:1].islower() and len(words) >= 2 and not re.search(r"\d", text)  # 页首残句可能很短。
    sentence = len(words) >= 5 or fragment or MENTION.search(text) is not None  # 引图句可能仅有几个词。
    return block.avg_line_h >= 9 and text.endswith((".", ":", "?", "!")) and sentence  # 数字比例尺和短图例仍保留。


def expand_row(cap, anchor, regions, used, walls, width):  # 仅在同页独立分配后合并宽间距、同高度的未认领列。
    c = cap.box  # 图注须覆盖整行。
    if cap.table or c.w < width * 0.65 or not 0 <= c.y0 - anchor.y1 <= 36:  # 限制为紧邻通栏图注的上方图形。
        return anchor  # 单栏图保持独立。
    row = anchor  # 从已配对的列向左右扩展。
    for index in sorted(range(len(regions)), key=lambda i: -anchor.overlap(regions[i])):  # 先检查最近的列。
        r = regions[index]  # 已分给其他图注的区域不可复用。
        if index in used or not -c.w * 0.2 <= row.overlap(r) < 0 or c.overlap(r) < r.w * 0.9:  # 列间隙和图注覆盖度。
            continue  # 不拼接无关图。
        if min(r.w, anchor.w) < max(r.w, anchor.w) * 0.65 or max(abs(r.y0 - anchor.y0), abs(r.y1 - anchor.y1)) > anchor.h * 0.12:  # 两端对齐且列宽相近。
            continue  # 保留不同尺寸的独立图块。
        merged = union([row, r])  # 组图必须位于连续的非正文区域。
        if any(merged.overlap(w) > 5 and merged.y0 < w.y1 and w.y0 < merged.y1 for w in walls):  # 不能跨越正文、表格、图注和分隔线。
            continue  # 存疑列仍保留核对提示。
        row = merged  # 后续可以接入第三列。
        used.add(index)  # 不再列为未配对区域。
    return row  # 仅调整整图外框。


def above_prose(box, prose_boxes):  # 路径的未裁剪边界可能稍微越过相邻正文末行。
    ends = [b for b in prose_boxes if b.overlap(box) > 8 and b.y0 < box.y0 and -3 <= b.y1 - box.y0 <= 10]  # 只考虑紧靠上缘的长段落。
    return max((b.y1 for b in ends if any(b.overlap(other) <= 0 and abs(b.y1 - other.y1) < 3 for other in ends)), default=-1)  # 需要两个独立栏位的末行对齐。


def locate(caps, blocks, images, paths, width, height):  # 同页优先，分别识别正文与图内文字。
    assemble_columns(caps, blocks, width)
    tables = table_regions(caps, paths, blocks, height)
    prose_boxes = [bounds(b) for b in blocks if prose(b) and not framed_text(b, paths, caps, width, height)]  # 防止带文本的流程图被拆成多块。
    walls = [c.box for c in caps] + tables + prose_boxes
    separators = [p for p in paths if p.h < 5 and p.w > width * 0.72]
    marks = [
        p
        for p in images + paths
        if max(p.w, p.h) > 2
        and p.h < height * 0.94
        and p.y1 > height * 0.06
        and p.y0 < height * 0.94
        and not (p.h < 5 and p.w > width * 0.72)
        and not any(t.contains(p) for t in tables)
    ]
    # Clusters made only of thin horizontal strokes are often equation fractions.
    regions = tables + [
        r for r in cluster(marks, walls + separators, caps) if any(m.h > 1 and r.contains(m) for m in marks)
    ]
    costs = [[cost(c, r, walls, r in tables) for r in regions] for c in caps]
    chosen = assignment(costs)
    used = {idx for idx in chosen if idx is not None}  # 所有同页配对优先于组图补列。
    for cap, idx in zip(caps, chosen):
        if idx is None:
            yield cap, fallback(cap, blocks, caps, width, height), False
            continue
        box = expand_row(cap, regions[idx], regions, used, walls + separators, width)  # 不跨其他已配对的图注。
        if cap.standalone and not cap.table:
            desc = next(
                (
                    b
                    for b in blocks
                    if box.overlap(b) > 0
                    and 0 <= b.y0 - box.y1 < 20
                    and len(b.text) > 12
                    and not CAPTION_RE.match(b.text)
                ),
                None,
            )
            if desc:
                cap.parts.append(desc)
        if not cap.table:
            # Include detached axis and panel labels. Avoid crossing caption or prose boundaries.
            labels = [
                bounds(b)
                for b in blocks
                if b not in cap.parts
                and not CAPTION_RE.match(b.text)
                and not prose(b)
                and not detached_line(b, box)  # 不将独立正文或示例代码当成图例。
                and bounds(b).overlap(box) >= -17
                and not any(b.y1 <= r.y1 < box.y0 and r.overlap(b) > 0 for r in separators)
                and b.y0 <= box.y1 + 12
                and b.y1 >= box.y0 - 16
                and not any(other is not cap and b in other.parts for other in caps)
                and not any(r.contains(b) for r in regions if r != box)
            ]
            box = union([box] + labels)
        above = box.y0 < cap.parts[0].y0
        top = max(0, box.y0 - 3, cap.parts[0].y1 + 1 if not above else 0)
        if above and not cap.table and not any(box.contains(im) and im.y0 <= box.y0 + 10 for im in images):  # 不裁掉有位图证据的上边。
            top = max(top, above_prose(box, prose_boxes) + 1)  # 双栏末行留在正文。
        bottom = min(height, box.y1 + 3, cap.parts[0].y0 - 1 if above else height)
        if len(cap.parts) > 1 and not above:
            bottom = min(bottom, cap.parts[-1].y0 - 1)
        yield cap, Box(max(0, box.x0 - 3), top, min(width, box.x1 + 3), bottom), True
    for i, r in enumerate(regions):
        if i not in used:  # 去除已归入完整组图的独立列。
            axes = [s for s in separators if abs(s.y0 - r.y1) <= 3 and abs(s.x0 - r.x0) < 20 and abs(s.x1 - r.x1) < 20]  # 与图底相接的长轴不应被当作页间分隔线。
            yield None, union([r] + axes), False  # 保留潜在跨页图的完整底边。


def clip(page, box, path, dpi=300):  # 默认保留原始高清裁剪分辨率。
    w, h = page.get_size()
    bitmap = page.render(scale=dpi / 72, crop=(box.x0, max(0, h - box.y1), max(0, w - box.x1), box.y0))  # 转换为四边距。
    try:
        bitmap.to_pil().save(path, format="PNG", dpi=(dpi, dpi))  # 兼容文件和内存流。
    finally:
        bitmap.close()


def review_png(path, page_number, box):  # 在内存中渲染原页或调整后的独立副本。
    if type(page_number) is not int or page_number < 1:  # 拒绝布尔值、非整数和负索引。
        raise ValueError("页码无效")  # 不允许负数绕到最后一页。
    with _pdf_lock, pdf.PdfDocument(path) as doc:  # 与导入串行访问 PDFium。
        if page_number > len(doc):  # 始终以源文件页数为准。
            raise ValueError("页码超出原文范围")  # 指明页码问题。
        page = doc[page_number - 1]  # 转换阅读器页码。
        w, h = page.get_size()  # 与图表边界使用相同的可视坐标。
        dpi = 110 if box is None else 300  # 整页用于调框，选区用于高清预览和导出。
        if box is None:  # 请求整页时不采纳客户端提供的页面尺寸。
            rect = Box(0, 0, w, h)  # 使用 PDF 的实际可视范围。
        else:  # 调框必须提供四个有限的 PDF 点坐标。
            if not isinstance(box, list) or len(box) != 4 or not all(type(x) in (int, float) and 0 <= x <= max(w, h) for x in box):  # 验证类型及数值。
                raise ValueError("选区坐标无效")  # 避免非法参数传入原生库。
            rect = Box(*box)  # 坐标顺序为左、上、右、下。
            if rect.w < 3 or rect.h < 3 or rect.x1 > w or rect.y1 > h:  # 拒绝倒置和越界选区。
                raise ValueError("选区越界或过小")  # 由用户在原页重新框选。
        if rect.w * rect.h * (dpi / 72) ** 2 > 24000000 or max(w, h) > 10000:  # 限制单次内存占用。
            raise ValueError("预览范围过大")  # 不静默降低输出清晰度。
        output = BytesIO()  # 手动操作不写入原论文目录。
        clip(page, rect, output, dpi)  # 与自动整图复用裁剪逻辑。
        return output.getvalue(), (w, h)  # 前端按原始点坐标还原边界。


def adjacent_matches(plans, blocks, sizes):  # 只补充同页分配后剩下的图注和图形。
    proposals = {}  # 候选必须双向唯一，避免多个图注争用同一图形。
    claimed = Counter()  # 记录每个图形被提议的次数。
    ids = Counter(c.info["id"] for rows in plans for c, _, _ in rows if c)  # 排除重复编号及续表。
    for i, rows in enumerate(plans):  # 页索引从零开始。
        w, h = sizes[i]  # 使用旋转后的可视页面尺寸。
        for k, (cap, _, matched) in enumerate(rows):  # 沿用可靠的同页配对。
            if not cap or matched or cap.external or cap.standalone or continued(cap) or ids[cap.info["id"]] != 1:  # 附件与续表不跨页借图。
                continue  # 保留原来的核对提示。
            c = cap.box  # 使用已拼接的图注范围。
            j = i + (1 if cap.table else -1)  # 页首图注找上页末图，页末表题找下页首表。
            if not 0 <= j < len(plans) or (h - c.y1 if cap.table else c.y0) > h * 0.16:  # 必须贴近分页处。
                continue  # 不尝试隔页猜测。
            if any(b.overlap(c) > 0 and not other for other, b, _ in rows):  # 同列仍有未配对图形时有歧义。
                continue  # 同页证据优先。
            width, height = sizes[j]  # 相邻页纸张尺寸可能不同。
            column = Box(c.x0 * width / w, 0, c.x1 * width / w, height)  # 按相对栏位比较。
            nearby = []  # 先排除只部分对齐的竞争者带来的歧义。
            for n, (other, box, _) in enumerate(plans[j]):  # 不拆走任何已匹配区域。
                if other or box.w < width * 0.25 or not height * 0.1 <= box.h <= height * 0.83:  # 排除小标记及整页底图。
                    continue  # 保留不可靠区域供核对。
                if (box.y0 if cap.table else height - box.y1) > height * 0.16:  # 图形也要靠近同一分页处。
                    continue  # 不跨越大段留白。
                if column.overlap(box) >= 0.2 * min(column.w, box.w):  # 小部分重叠也可能属于同一组图。
                    nearby.append((n, box))  # 先计入所有可能的同栏图形。
                    claimed[j, n] += 1  # 反向也要求没有其他图注争用。
            if len(nearby) != 1:  # 不能靠较强的对齐度拆散组图。
                continue  # 由阅读者核对。
            n, box = nearby[0]  # 再检查唯一候选是否有充分证据。
            if column.overlap(box) < 0.72 * min(column.w, box.w):  # 要求同栏对齐。
                continue  # 排除另一栏的图。
            if abs(box.x0 - column.x0) > width * 0.13 and abs(box.x1 - column.x1) > width * 0.13:  # 至少一侧对齐。
                continue  # 缩窄误配范围。
            first = [b for b in blocks[i] if b.y0 >= c.y1] if cap.table else [b for b in blocks[i] if b.y1 <= c.y0]  # 图注至页边。
            second = [b for b in blocks[j] if b.y0 < box.y1 + 3] if cap.table else [b for b in blocks[j] if b.y1 > box.y0 - 3]  # 图形至页边，含内部与边缘。
            if any(c.overlap(b) > 0 and len(b.text) >= 30 for b in first):  # 图注侧不可隔着正文。
                continue  # 不删除段落。
            if any(box.overlap(b) > 0 and (prose(b) or CAPTION_RE.match(b.text)) for b in second):  # 防止吞入正文或相邻图注。
                continue  # 转交人工复核。
            if any(box.overlap(b) > 0 and len(b.text) >= 30 and (not cap.table or not box.contains(b)) for b in second):  # 仅表内允许长单元格。
                continue  # 中间文字打断配对。
            proposals[i, k] = (j, n)  # 保存图注到区域的映射。
    for (i, k), (j, n) in proposals.items():  # 全局检查通过后再更新原位置。
        if claimed[j, n] == 1:  # 反向也必须唯一。
            cap = plans[i][k][0]  # 保留原页图注文字。
            r = plans[j][n][1]  # 在真实图形页渲染。
            if not cap.table:  # 仅补齐紧贴底轴的短刻度和单位。
                ticks = [bounds(b) for b in blocks[j] if 0 <= b.y0 - r.y1 <= 8 and r.overlap(b) > 0 and len(b.text) <= 14 and b.x1 - b.x0 < r.w / 3]  # 避开宽行正文。
                r = union([r] + ticks)  # 避免跨页时漏掉图例单位。
            w, h = sizes[j]  # 边缘留白不能超出原页。
            padded = Box(max(0, r.x0 - 3), max(0, r.y0 - 3), min(w, r.x1 + 3), min(h, r.y1 + 3))  # 保留边框笔画。
            plans[j][n] = (cap, padded, True)  # 图注与图形各自在原页排除。
            plans[i][k] = None  # 标记已处理的原始图注。
    return [[row for row in rows if row] for rows in plans]  # 过滤已重定位的占位项。


def ruled_page_top(paths, blocks, width, height):  # 无同页图注时，普通聚类会忽略纯横线组成的表格。
    rules = sorted((p for p in paths if p.h < 2 and p.w >= width / 4), key=lambda p: p.y0)  # 按纵向查找长线。
    if len(rules) < 3 or rules[0].y0 > height * 0.16:  # 至少需要顶线、表头线和底线。
        return None  # 不凭单条页眉线定位。
    top, header, *rest = rules  # 只接受页首边界一致的表。
    if not 6 < header.y0 - top.y0 < 45 or any(abs(r.x0 - top.x0) > 3 or abs(r.x1 - top.x1) > 3 for r in rules):  # 排除错位线条。
        return None  # 存疑时不跨页。
    box = union([top, rest[-1]])  # 底线须覆盖数据区。
    cells = [b for b in blocks if box.contains(b)]  # 横线之间还必须有真实表格文字。
    if any(b.y1 <= header.y0 for b in cells) and any(b.y0 > header.y1 for b in cells):  # 检查表头和数据。
        return box  # 后续仍需通过栏位、正文与唯一性检查。
    return None  # 无文字支持时保留待核对。


def page_plans(doc, blocks):  # 先按页定位，再对剩余图注检查相邻页。
    captions = caption_candidates(doc, blocks)  # 沿用全篇图注样式。
    margins = repeated_margins(doc)  # 先核对页眉页脚的图片指纹。
    plans, pictures, sizes = [], [], []  # 不缓存大量矢量路径。
    for i, caps in enumerate(captions):  # 页边预查后，每页只读取一次全部矢量路径。
        page = doc[i]  # 在外层 PDFium 锁内操作。
        images, paths = objects(page, margins[i])  # 收集排除重复刊标后的图形对象。
        sizes.append(page.get_size())  # 保存页面大小用于栏位换算。
        pictures.append(images)  # 后续裁剪沿用原图片证据。
        plans.append(list(locate(caps, blocks[i], images, paths, *sizes[i])))  # 同页匹配先行。
        if i and not plans[i] and any(c and c.table and not ok and c.box.y1 >= sizes[i - 1][1] * 0.84 for c, _, ok in plans[i - 1]):  # 上一页末有待核对的表题。
            table = ruled_page_top(paths, blocks[i], *sizes[i])  # 仅在没有其他图表的页面补充横线证据。
            if table:  # 将纯横线表格纳入同一套跨页判定。
                plans[i].append((None, table, False))  # 不提前占用图注。
        page.close()  # 及时释放页面对象。
    return adjacent_matches(plans, blocks, sizes), pictures  # 跨页失败时保留原始回退结果。


def extract_figures(path, pages, raw_blocks, directory):
    """Return manifest entries, exclusion boxes for slicing, and review notices."""
    figures, issues, excluded = [], [], {}
    directory.mkdir(parents=True, exist_ok=True)
    blocks = [[] for _ in pages]
    for b in raw_blocks:
        if (
            b.x0 < 0.94 * b.page_w
            and b.y0 > 0.03 * b.page_h
            and b.y1 < 0.97 * b.page_h
            and "Downloaded from" not in b.text
        ):
            blocks[b.page - 1].append(b)
    for group in blocks:
        group.sort(key=lambda b: (b.y0, b.x0))
    seen = set()
    with _pdf_lock, pdf.PdfDocument(path) as doc:
        table_pages = {}  # 续表必须紧随已可靠识别的同编号表格。
        plans, pictures = page_plans(doc, blocks)  # 在任何裁剪或正文过滤前完成配对。
        for i, (rows, group) in enumerate(zip(plans, blocks)):  # 按图形所在页处理。
            page = doc[i]  # 渲染实际图形页。
            images = pictures[i]  # 复用定位时的图片范围。
            height = page.get_height()  # 用于原有页眉页脚过滤。
            p = i + 1  # 清单使用一基页码。
            excluded.setdefault(p, [])  # 避免清空跨页图注的排除范围。
            for cap, box, matched in rows:  # 未配对项继续原有回退。
                if cap is None:
                    if box.y1 < height * 0.12 or box.y0 > height * 0.9:
                        continue
                    # Publication metadata boxes are not uncited figures.
                    if p == 1 and any(
                        box.contains(b) and re.match(r"^(?:Check for updates|Received:|Accepted:|ABSTRACT:)", b.text)
                        for b in group
                    ):
                        continue
                    issues.append(dict(type="unmatched_region", page=p, bbox=list(box)))
                    continue
                fid = cap.info["id"]
                duplicate = fid in seen and not continued(cap)
                invalid = box.h < 6 or box.w < 6
                if continued(cap) and (not matched or table_pages.get(fid) != p - 1):  # 无表线、无前表或跨越多页。
                    invalid = True  # 仅保留核对提示，不生成伪续表。
                if cap.supplement and not matched:  # 不能用公式和正文空白替代补充材料。
                    invalid = True  # 仍可从提示打开原页。
                if not matched or duplicate or invalid:  # 不能安全裁切时保留页码和完整说明。
                    issue = dict(type="unmatched_caption", page=p, label=cap.info["label"], caption=cap.text)  # 兼容普通未配对提示。
                    if cap.external or continued(cap):  # 说明为什么仅提供原页入口。
                        issue["reason"] = "external" if cap.external else "continuation"  # 可选字段不改变旧清单。
                    issues.append(issue)  # 由阅读器汇总显示。
                if invalid or duplicate:
                    continue
                caption_page = cap.parts[0].page  # 保存图注的真实页码。
                if cap.table and matched:  # 允许多页连续续表。
                    table_pages[fid] = p  # 使用原始编号记录最后可靠页。
                extra = {"caption_page": caption_page} if caption_page != p else {}  # 同页清单保持原格式。
                if fid in seen:
                    extra["continued_from"] = fid
                    fid += f"-continued-{p}"
                seen.add(fid)
                filename = fid + ".png"
                clip(page, box, directory / filename)
                inner = [b for b in group if matched and b not in cap.parts and box.contains(b)]  # 回退框不接管正文。
                if matched:  # 只在证据充分时过滤图内文字。
                    excluded[p].append(box)  # 图内文字留在整图记录。
                    excluded.setdefault(caption_page, []).extend(bounds(b) for b in cap.parts)  # 未确认的图注也保留为正文。
                children = []
                if not cap.table:
                    for key, rect, description in panels.detect(directory / filename, box, inner, images, cap.text):
                        name = f"{fid}-{key}.png"
                        clip(page, rect, directory / name)
                        children.append(
                            dict(label=key, bbox=list(rect), image="assets/figures/" + name, description=description)
                        )
                figures.append(
                    dict(
                        id=fid,
                        label=cap.info["label"],
                        kind=cap.info["kind"],
                        page=p,
                        caption=cap.text,
                        bbox=list(box),
                        image="assets/figures/" + filename,
                        inner_text=" ".join(b.text for b in inner),
                        panels=children,
                        **extra,
                    )
                )
            page.close()
    for prefix, label in (("fig", "Figure"), ("table", "Table")):
        numbers = {int(f.split("-")[1]) for f in seen if re.fullmatch(prefix + r"-\d{1,4}", f)}
        for num in range(1, max(numbers, default=0)):
            if num not in numbers:
                issues.append(dict(type="missing_number", label=f"{label} {num}"))
    return figures, excluded, issues
