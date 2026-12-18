"""整图相邻页配对与只读调框的合成回归用例。"""

import unittest  # 使用项目现有测试框架。
from io import BytesIO  # 解码只读预览。
from pathlib import Path  # 构造隔离文件路径。
from tempfile import TemporaryDirectory  # 不读写论文库。

import pypdfium2 as pdf  # 合成实际分页和绘图对象。
from PIL import Image  # 检查像素和分辨率。

from paperlens.figures import Box, extract_figures, review_png  # 覆盖定位、排除与渲染。
from paperlens.pdf_parser import RawBlock  # 模拟 Poppler 的文字块。


def line(page, text, y, left=50, width=500):  # 用可视页面点坐标构造文字。
    part = dict(text=text, x0=left, y0=y, x1=left + width, y1=y + 10)  # 单行高十点。
    return RawBlock(page, left, y, left + width, y + 10, 600, 800, text, [part], 10)  # 对应合成页面。


class WholeReview(unittest.TestCase):  # 只测试整图。
    def setUp(self):  # 每个用例独立的原件。
        temp = TemporaryDirectory()  # 不留下测试裁图。
        self.addCleanup(temp.cleanup)  # 即使断言失败也清理。
        self.path = Path(temp.name) / "source.pdf"  # 与导入目录同名。
        self.cap = line(2, "Figure 1. Main plot", 82)  # 默认图注在次页开头。
        self.plot = Box(50, 490, 550, 750)  # 默认图形在上页底部。

    def render(self, blocks, first=(), second=()):  # 合成两页 PDF 并走真实定位流程。
        with pdf.PdfDocument.new() as doc:  # 不依赖任何论文样本。
            for marks in (first, second):  # 每页分别写入图形。
                page = doc.new_page(600, 800)  # 与文字块尺寸一致。
                for b in marks:  # 支持填充矩形和横线。
                    rect = pdf.raw.FPDFPageObj_CreateNewRect(b.x0, 800 - b.y1, b.w, b.h)  # 转为左下原点。
                    pdf.raw.FPDFPath_SetDrawMode(rect, pdf.raw.FPDF_FILLMODE_WINDING, 0)  # 填充矢量区域。
                    page.insert_obj(pdf.PdfObject(rect))  # 插入真实页面对象。
                page.gen_content()  # 将对象写入内容流。
                page.close()  # 释放页面。
            doc.save(self.path)  # 保留测试原件。
        return extract_figures(self.path, [{}, {}], blocks, self.path.parent / "out")  # 读取图表和正文排除范围。

    def test_previous_page_graphic(self):  # 页首图注唯一对应前页插图。
        label = line(1, "Distance", 700, width=42)  # 图内短标签。
        figures, excluded, issues = self.render([self.cap, label], [self.plot])  # 无同页候选。
        self.assertFalse(issues)  # 成功消除未配对提示。
        self.assertEqual((figures[0]["page"], figures[0]["caption_page"]), (1, 2))  # 保留双页来源。
        self.assertEqual(figures[0]["inner_text"], label.text)  # 只接管插图页内文字。
        self.assertTrue(excluded[1][0].contains(label) and excluded[2][0].contains(self.cap))  # 分页排除。

    def test_continuation_requires_previous_table_and_cells(self):  # 前表和续表都需要可靠证据。
        rules = [Box(50, y, 550, y + 1) for y in (75, 100, 200)]  # 两页都有横线。
        for title in ("Table 1. cont.", "Table 1 (continued)"):  # 缩写和完整形式。
            captions = [line(1, "Table 1. Measurements", 55), line(2, title, 55)]  # 前后同编号。
            row = [line(2, "Sample", 120, 50, 120), line(2, "Value", 120, 300, 120)]  # 两列文字。
            figures, _, issues = self.render(captions + row, rules, rules)  # 满足条件时配对。
            self.assertFalse(issues)  # 无重复编号提示。
            self.assertEqual(figures[1]["continued_from"], figures[0]["id"])  # 保留关联。
            self.assertNotEqual(figures[0]["image"], figures[1]["image"])  # 不覆盖首页。
            for blocks in (captions, captions[1:] + row):  # 缺表内文字或缺前表。
                figures, _, issues = self.render(blocks, rules, rules)  # 证据不足不能伪配。
                self.assertFalse(any(f["page"] == 2 for f in figures))  # 不生成续页图片。
                self.assertTrue(any(i.get("reason") == "continuation" and i["page"] == 2 for i in issues))  # 保留续页核对入口。

    def test_external_caption_never_borrows_a_plot(self):  # 外链说明可能和公式或上页图同栏。
        blocks = [line(2, "Figure S1. Supporting image", 82), line(2, "Available at: https://example.org/download", 94)]  # 附件地址紧邻补充图号。
        for marks in ([], [Box(60, 38, 540, 76)]):  # 纯文字页以及公式框靠近图注的情形。
            figures, excluded, issues = self.render(blocks, [self.plot], marks)  # 上页也有未认领图。
            self.assertFalse(figures or any(excluded.values()))  # 不裁公式，不删除正文。
            notice = next(i for i in issues if i["type"] == "unmatched_caption")  # 原页入口仍可用。
            self.assertEqual(notice["page"], 2)  # 定位到真实说明页。
            self.assertEqual(notice["reason"], "external")  # 明确提示外部附件。
            self.assertIn("example.org", notice["caption"])  # 附件说明没有丢失。

    def test_next_page_rules(self):  # 页尾表题对应下页纯横线表格。
        blocks = [line(1, "Table 1. Outcomes", 730), line(2, "Group", 60), line(2, "Treatment", 105)]  # 表题、列头、数据。
        rules = [Box(50, y, 550, y + 0.5) for y in (50, 80, 210)]  # 明确上下边界。
        figures, _, issues = self.render(blocks, second=rules)  # 只有三条横线。
        self.assertFalse(issues)  # 表题与表格双向唯一。
        self.assertEqual((figures[0]["page"], figures[0]["caption_page"]), (2, 1))  # 在第二页裁切。
        self.assertGreater(figures[0]["bbox"][3], 210)  # 不漏底线。

    def test_axis_at_break(self):  # 贴近分页处的长横轴和短单位。
        axis = Box(45, 750, 565, 752)  # 线条比绘图区宽，可能被误当作分隔线。
        unit = line(1, "Time (s)", 757, left=258, width=47)  # 图外单位不应丢失。
        figures, _, _ = self.render([self.cap, unit], [self.plot, axis])  # 跨页配对。
        self.assertGreaterEqual(figures[0]["bbox"][2], axis.x1)  # 右端完整。
        self.assertGreaterEqual(figures[0]["bbox"][3], unit.y1)  # 单位完整。

    def test_same_page_wins(self):  # 存在上页大图也不改派同页图注。
        figures, _, _ = self.render([line(2, self.cap.text, 118)], [self.plot], [Box(50, 54, 550, 108)])  # 同页候选。
        self.assertEqual(figures[0]["page"], 2)  # 使用同页图形。
        self.assertNotIn("caption_page", figures[0])  # 保持原清单格式。

    def test_ambiguous_or_blocked(self):  # 不因空间相近而覆盖正文。
        body = "This short paragraph must remain in the reading order."  # 短于普通正文阈值。
        cases = [  # 逐项验证拒配条件。
            ([self.cap], [Box(50, 490, 265, 750), Box(335, 490, 550, 750)]),  # 相邻双候选。
            ([line(2, self.cap.text, 85, width=410)], [Box(50, 490, 265, 750), Box(335, 490, 550, 750)]),  # 图注仅盖住部分右图。
            ([line(2, self.cap.text, 85, width=200)], [Box(330, 490, 550, 750)]),  # 不同栏。
            ([self.cap, line(2, body, 55)], [self.plot]),  # 图注与分页之间的短段。
            ([self.cap, line(1, body, 754)], [self.plot]),  # 图形与分页之间的短段。
            ([self.cap, line(1, body, 660)], [self.plot]),  # 疑似正文落在大框内。
            ([line(2, self.cap.text, 230)], [self.plot]),  # 图注位于页中。
            ([self.cap, line(2, "Figure 2. Another plot", 110)], [self.plot]),  # 两个编号争同一图。
        ]  # 不得把歧义当作高置信度。
        for blocks, marks in cases:  # 每次生成独立内容流。
            with self.subTest(blocks=blocks):  # 保留失败场景。
                figures, excluded, issues = self.render(blocks, marks)  # 检查实际输出。
                self.assertTrue(any(i["type"] == "unmatched_caption" for i in issues))  # 可人工核对。
                self.assertTrue(all("caption_page" not in f and not f["inner_text"] for f in figures))  # 不误配。
                self.assertFalse(any(excluded.values()))  # 回退框和存疑图注都不排除正文。

    def test_preview_is_read_only(self):  # 不产生额外文件或写回源文件。
        self.render([], [self.plot])  # 实际可渲染的二页文档。
        before = self.path.read_bytes()  # 缓存原件字节。
        for box, dpi in ((None, 110), ([50, 500, 194, 572], 300)):  # 原页或两英寸宽的选区。
            png, size = review_png(self.path, 1, box)  # 复用服务端渲染函数。
            self.assertEqual(size, (600, 800))  # 原始几何不随分辨率变化。
            with Image.open(BytesIO(png)) as image:  # PNG 可直接另存。
                self.assertAlmostEqual(image.info["dpi"][0], dpi, places=1)  # 写入真实分辨率。
                if box:  # 验证点坐标至像素的裁切精度。
                    self.assertAlmostEqual(image.width, 600, delta=1)  # 允许边缘取整。
                    self.assertEqual(image.convert("RGB").getpixel((50, 50)), (0, 0, 0))  # 像素来自指定矩形。
        self.assertEqual(before, self.path.read_bytes())  # 原件未变。
        self.assertEqual(list(self.path.parent.rglob("*.png")), [])  # 没有写入服务器文件。

    def test_invalid_preview(self):  # 页码、非数值、过小或越界选区。
        self.render([])  # 使用空白双页。
        for page in (True, -1, 0, 3, 1.5):  # 不将布尔值当作第一页。
            with self.assertRaises(ValueError):  # 拒绝错误页码。
                review_png(self.path, page, None)  # 不触发实际渲染。
        for box in ([0, 0], [0, 0, 610, 80], [0, 0, 40, 2], [4, 10, 0, 40], [0, float("nan"), 44, 88]):  # 非法矩形。
            with self.assertRaises(ValueError):  # 不自动截断或纠正。
                review_png(self.path, 1, box)  # 使用合法页码隔离选区校验。
