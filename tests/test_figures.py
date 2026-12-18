"""Geometric regressions with PDF points in a 600 × 800 page."""

import unittest
from pathlib import Path
from shutil import which  # 仅完整导入测试需要外部 Poppler 命令。
from tempfile import TemporaryDirectory

import pypdfium2 as pdf
from PIL import Image

from paperlens.figures import (
    Box,
    Caption,
    _match_caption,
    assignment,
    caption_candidates,
    extract_figures,
    link_mentions,
    locate,
    objects,
    page_matrix,
    repeated_margins,  # 验证页边图片需要跨页内容证据。
)
from paperlens.panels import descriptions
from paperlens.pdf_parser import RawBlock
from paperlens.pdf_parser import ingest_pdf  # 复核短句通过实际段落切片流程。


def block(text, x, y, width=220, height=10, page=1):
    line = dict(text=text, x0=x, x1=x + width, y0=y, y1=y + height)
    return RawBlock(page, x, y, x + width, y + height, 600, 800, text, [line], height)


def regions(blocks, images=(), paths=()):
    caps = [Caption(info, [b]) for b in blocks if (info := _match_caption(b.text))]
    return list(locate(caps, blocks, list(images), list(paths), 600, 800))


class Figures(unittest.TestCase):
    def test_repeated_margin_identity(self):  # 重复刊标、同位置不同图和重复正文图分开判断。
        with TemporaryDirectory() as temp, pdf.PdfDocument.new() as doc:  # 生成三张真实页面。
            path = Path(temp) / "repeat.pdf"  # 只使用临时文件。
            for color in ("orange", "green", "pink"):  # 页边的另一张图位置相同而内容不同。
                page = doc.new_page(600, 800)  # 统一可视页面大小。
                for x, y, hue in [(12, 740, "red"), (350, 740, color), (145, 680, "blue")]:  # 蓝色主图紧挨红色页眉。
                    img = pdf.PdfImage.new(doc)  # 创建真实图片对象。
                    bitmap = pdf.PdfBitmap.from_pil(Image.new("RGB", (14, 8), hue))  # 用颜色区分压缩数据。
                    img.set_bitmap(bitmap)  # 嵌入本页图像。
                    img.set_matrix(pdf.PdfMatrix(140, 0, 0, 48, x, y))  # 左下坐标转换。
                    page.insert_obj(img)  # 每页三个位置。
                page.gen_content()  # 固化页面内容。
                page.close()  # 释放本页。
            doc.save(path)  # 用重新加载的文档测试原始流。
            with pdf.PdfDocument(path) as restored:  # 核对逐页排除情况。
                margins = repeated_margins(restored)  # 扫描边缘。
                self.assertEqual(margins, [{Box(12, 12, 152, 60)}] * 3)  # 只有红色图满足条件。
                images, _ = objects(restored[0], margins[0])  # 检查聚类前的证据。
                self.assertEqual(len(images), 2)  # 不能误删主体或其他页边小图。
                crop = regions([block("Figure 1. View", 145, 130)], images)[0]  # 刊标与图相隔十二点。
                self.assertGreater(crop[1].y0, 60)  # 刊标不进入自动裁图。

    def test_split_row_labels(self):  # 多行长单元格与另一列多个短行共同构成表体。
        blocks = [  # 表头和表尾使用同宽横线。
            block("Table 1. Classification", 50, 50),  # 上方题注。
            block("Data", 50, 75, 50),  # 表头。
            block("First", 50, 99, 50),  # 与长段第一行对齐。
            block("Last", 50, 159, 42),  # 与长段末行对齐。
            block("This cell lists several methods for estimating a distribution. " * 4, 160, 99, 390, 70),  # 看似正文的表内长段。
            block("Notes: Includes controls.", 50, 177, 410),  # 表脚保留。
            block("The subsequent paragraph must stay outside the table. " * 4, 50, 202, 500),  # 真正的正文。
        ]  # 表格上下界从横线取得。
        rules = [Box(50, y, 550, y + 1) for y in (70, 95, 173)]  # 真实横线位置。
        _, box, matched = regions(blocks, paths=rules)[0]  # 取同页候选。
        self.assertTrue(matched and 187 <= box.y1 < 202)  # 表脚与正文分别落在框内外。

    def test_text_inside_vector_frames(self):  # 小字号说明文字不能拆散相邻矢量块。
        note = block("This long note describes each step in the calculation. " * 4, 61, 138, 134, 60)  # 多行说明。
        note.avg_line_h = 8  # 小于图注字体。
        caption = block("Figure 1. Workflow", 50, 330, 500, 12)  # 两组路径共享图注。
        paths = [Box(55, 130, 200, 310), Box(214, 115, 540, 282)]  # 图内边框与右侧绘图。
        crops = regions([caption, note], paths=paths)  # 应合成一幅整图。
        self.assertEqual(len(crops), 1)  # 没有遗留半幅图。
        self.assertGreaterEqual(crops[0][1].x1, 540)  # 右侧绘图完整。
        note.avg_line_h = 13  # 改成独立的正文框，保留阻隔。
        self.assertEqual(len(regions([caption, note], paths=paths)), 2)  # 不跨正文框合并。

    def test_text_outside_chart(self):  # 残句、示例调用、整行正文和引图句必须留在图外。
        caption = block("Figure 1. Workflow", 60, 320, 400)  # 同一图注。
        for text in ("their reports.", "draw(x = data, by = group)", "The signal is shown in Figure 1:", "analysis, adjusting for experimental conditions."):  # 四类邻接文本。
            with self.subTest(text=text):  # 分别定位出错的文本类型。
                lead = block(text, 60, 78, 360)  # 左对齐且独立成行。
                crop = regions([lead, caption], images=[Box(60, 100, 460, 305)])[0]  # 自动整图。
                self.assertGreater(crop[1].y0, lead.y1)  # 上邻文本未被吞入。

    def test_keep_scale_and_legend(self):  # 与正文间距相同的图内标注不应丢失。
        blocks = [block("Figure 1. Scale", 60, 330, 400), block("Scale bar: 10 µm.", 60, 78, 90), block("Control", 220, 306, 65)]  # 单位和居中图例。
        blocks.append(block("Voltage (V, mV)", 60, 308, 110))  # 括号内有逗号也可能是轴单位。
        _, box, _ = regions(blocks, images=[Box(60, 100, 460, 298)])[0]  # 图上下均有标签。
        self.assertLessEqual(box.y0, 78)  # 比例尺完整。
        self.assertGreaterEqual(box.y1, 321)  # 图例、单位和留白完整。

    @unittest.skipUnless(which("pdftotext") and which("pdftoppm"), "需要 Poppler 进行真实导入")  # 无外部命令时保留几何测试。
    def test_adjacent_text_survives_ingestion(self):  # 短残句和示例代码不可被短段过滤器二次删除。
        with TemporaryDirectory() as temp:  # 不操作真实论文库。
            path = Path(temp) / "example.pdf"  # 合成正文、插图和图注。
            lines = ["their reports.", "draw(x = data, by = group)"]  # 两段都不足原切片最小长度。
            with pdf.PdfDocument.new() as doc:  # 跳过首页题名区。
                doc.new_page(600, 800).close()  # 第一页留白。
                for index, lead in enumerate(lines, 1):  # 每页一个图表。
                    page = doc.new_page(600, 800)  # 生成第二、三页。
                    for value, y in [(lead, 100), (f"Figure {index}. Sample illustration", 320)]:  # 图前写正文、图后写说明。
                        text = pdf.raw.FPDFPageObj_NewTextObj(doc, b"Helvetica", 12)  # 字号足以判断残句。
                        pdf.raw.FPDFText_SetText(text, (pdf.raw.FPDF_WCHAR * (len(value) + 1))(*map(ord, value)))  # 原生文字供 Poppler 提取。
                        item = pdf.PdfObject(text)  # 包装绘图对象。
                        item.set_matrix(pdf.PdfMatrix(e=60, f=800-y))  # 文字与整图左侧对齐。
                        page.insert_obj(item)  # 加入页面。
                    rect = pdf.raw.FPDFPageObj_CreateNewRect(60, 500, 400, 185)  # 文字与外框之间留出空白。
                    pdf.raw.FPDFPath_SetDrawMode(rect, pdf.raw.FPDF_FILLMODE_WINDING, 0)  # 实际绘制矩形。
                    page.insert_obj(pdf.PdfObject(rect))  # 用作矢量整图。
                    page.gen_content()  # 固化页面内容。
                    page.close()  # 及时释放页面。
                doc.save(path)  # 供解析器读取独立原件。
            result = ingest_pdf(path, Path(temp) / "out", "example")  # 包含段落过滤和裁图。
            self.assertEqual([s["text"] for s in result["slices"]], lines)  # 两段均保留且顺序不变。
            self.assertEqual([f["inner_text"] for f in result["figures"]], ["", ""])  # 未重复写入图内文字。

    def test_staggered_columns(self):
        blocks = [
            block("Figure 1. Overview", 50, 280, 500),
            block("Figure 3. Right side", 310, 550),
            block("Figure 2. Left side", 50, 620),
            block("The body paragraph should remain outside the plot. " * 6, 310, 578, 220, 120),
        ]
        crops = regions(blocks, [Box(100, 60, 500, 270), Box(70, 320, 294, 610), Box(306, 320, 542, 540)])
        self.assertEqual(len(crops), 3)
        self.assertTrue(all(matched for _, _, matched in crops))
        self.assertLess(crops[2][1].x1, 300)
        self.assertGreater(crops[1][1].x0, 300)
        self.assertGreater(crops[2][1].y0, 300)
        self.assertLess(crops[1][1].y1, 550)

    def test_assignment_is_global(self):
        self.assertEqual(assignment([[3, 5], [4, 300], [500, 400]]), [1, 0, None])

    def test_table_rules_and_footnote(self):
        blocks = [
            block("Table 1. Datasets", 48, 360),
            block("Average number of labels per peptide in this test set " * 3, 48, 401, 140, 45),
            block("a The test set was selected independently.", 48, 457, 440),
            block("These results were consistent with the experiments. " * 5, 48, 487),
        ]
        paths = [Box(48, y, 553, y + 0.5) for y in (380, 395, 453)]
        ((_, box, matched),) = regions(blocks, paths=paths)
        self.assertTrue(matched)
        self.assertGreaterEqual(box.x1, 553)
        self.assertGreater(box.y0, 370)
        self.assertTrue(467 <= box.y1 < 487)

    def test_caption_or_reference(self):
        for line in (
            "Fig. 2 shows associations.",
            "Figure 2b illustrates results.",
            "Table 6 exhibits a comparison.",
            "Fig. 2. However, the result changed.",
        ):
            self.assertIsNone(_match_caption(line))
        self.assertEqual(_match_caption("Fig. 2 | Model training.")["id"], "fig-2")

    def test_mentions_keep_parent_links(self):
        slices = [{"text": "Fig. 2b, Figure 2(b) and Fig. 2b,c. Supplementary Fig. 2a."}]
        link_mentions(slices, [dict(id="fig-2", panels=[{"label": "b"}, {"label": "c"}])])
        self.assertEqual(slices[0]["linked_figures"], ["fig-2"])
        self.assertEqual([m["panels"] for m in slices[0]["figure_mentions"]], [["b"], ["b"], ["b", "c"]])
        self.assertEqual(descriptions("Figure 2. (a) Left. (b) Right.")["b"], "Right.")

    def test_fallback_no_objects(self):
        blocks = [
            block("The previous paragraph has ended. " * 5, 50, 160, 500, 65),
            block("Figure 4. No drawing objects", 50, 510),
        ]
        ((_, box, matched),) = regions(blocks)
        self.assertFalse(matched)
        self.assertGreater(box.y0, 225)
        self.assertLess(box.y1, 510)

    def test_label_above_description_below_and_columns(self):
        image = Box(50, 125, 550, 315)
        desc = block("Description of the experiment.", 50, 322)
        ((cap, box, _),) = regions([block("Figure 5", 50, 100), desc], [image])
        self.assertIn(desc.text, cap.text)
        self.assertLess(box.y1, desc.y0)
        left = block("Fig. 6 | Left half", 50, 322, 240)
        right = block("and the right half.", 310, 322, 240)
        ((cap, box, _),) = regions([left, right], [image])
        self.assertEqual(cap.text, left.text + " " + right.text)

    def test_continued_tables_and_missing_numbers(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            with pdf.PdfDocument.new() as doc:
                for _ in range(2):
                    doc.new_page(600, 800).close()
                doc.save(root / "test.pdf")
            blocks = []
            for i, title in enumerate(("Table 2. Results", "Table 2 (continued)"), 1):
                blocks.extend([block(title, 50, 60, page=i), block("Data row", 50, 90, page=i)])
            figures, _, issues = extract_figures(root / "test.pdf", [{}, {}], blocks, root)
            self.assertEqual([f["id"] for f in figures], ["table-2"])  # 无表线的续页只给核对提示，不能凭空白伪造第二张表。
            self.assertIn(dict(type="missing_number", label="Table 1"), issues)
            self.assertEqual(sum(i["type"] == "unmatched_caption" for i in issues), 2)
            with Image.open(root / "table-2.png") as im:
                self.assertAlmostEqual(im.info["dpi"][0], 300, places=1)

    def test_wide_row_and_barriers(self):  # 通栏图注应接回左右分开的图块。
        caption = block("Figure 1. Overview", 50, 318, 500)  # 图注覆盖三列。
        paths = [Box(x, 110, x + 120, 300) for x in (50, 240, 430)]  # 各列同高，间距较大。
        ((_, box, matched),) = regions([caption], paths=paths)  # 只产生一个整图。
        self.assertTrue(matched and box.x0 < 50 and box.x1 > 550)  # 最外列不能丢失。
        narrow = block("Figure 1. Single column", 50, 318, 120)  # 不足以支持合并。
        self.assertEqual(len(regions([narrow], paths=paths)), 3)  # 两列保留核对入口。
        rule = Box(30, 195, 560, 196)  # 跨越全页的分隔线。
        self.assertEqual(len(regions([caption], paths=paths + [rule])), 3)  # 分隔线阻止补列。

    def test_two_column_trailing_lines(self):  # 图形路径包围框稍微越过双栏最后一行。
        caption = block("Figure 1. Graph", 50, 460, 500)  # 通栏图注。
        body = [block("Long prose in this column continues on another page. " * 4, x, 90, 225, 120) for x in (50, 320)]  # 两栏末行齐平。
        plot = Box(55, 204, 530, 450)  # 路径边界与末行少量重叠。
        self.assertGreater(regions(body + [caption], paths=[plot])[0][1].y0, 210)  # 排除两栏末行。
        self.assertLess(regions(body + [caption], images=[plot])[0][1].y0, 204)  # 位图本身有像素时不盲切。

    def test_footnote_inside_side_border(self):  # 多行表脚可能被拆成若干长段。
        cap = block("Table 1. Results", 55, 90, 180)  # 单栏表格。
        rules = [Box(55, y, 290, y + 1) for y in (108, 135, 205)]  # 表格横线。
        edge = Box(52, 86, 53, 270)  # 表格侧边框延伸到注释底部。
        note = block("The values are listed separately for each group. " * 4, 55, 213, 235, 56)  # 无固定前缀。
        body = block("A separate paragraph follows the table. " * 4, 50, 285, 240, 80)  # 表后正文。
        crop = regions([cap, note, body], paths=rules + [edge])[0][1]  # 有边框证据才可扩展。
        self.assertTrue(269 <= crop.y1 < 285)  # 表脚保留，正文不入框。
        self.assertLess(regions([cap, note, body], paths=rules)[0][1].y1, 213)  # 无边框时不能吞入普通正文。

    def test_form_transform_and_caption_style(self):
        # Place a translated form, then two similar prefixes in different type sizes.
        with pdf.PdfDocument.new() as source, pdf.PdfDocument.new() as doc:
            page = source.new_page(100, 100)
            rect = pdf.raw.FPDFPageObj_CreateNewRect(5, 15, 70, 60)
            pdf.raw.FPDFPath_SetDrawMode(rect, pdf.raw.FPDF_FILLMODE_WINDING, 0)
            page.insert_obj(pdf.PdfObject(rect))
            page.gen_content()
            page.close()
            page = doc.new_page(600, 800)
            form = source.page_as_xobject(0, doc)
            obj = form.as_pageobject()
            obj.set_matrix(pdf.PdfMatrix(2, 0, 0, 2, 50, 310))
            page.insert_obj(obj)
            blocks = [block("Figure 1. Main plot", 60, 470), block("Figure 2 Results are further discussed", 60, 510)]
            for b, size in zip(blocks, [9, 13]):
                text = pdf.raw.FPDFPageObj_NewTextObj(doc, b"Helvetica", size)
                pdf.raw.FPDFText_SetText(text, (pdf.raw.FPDF_WCHAR * (len(b.text) + 1))(*map(ord, b.text)))
                obj = pdf.PdfObject(text)
                obj.set_matrix(pdf.PdfMatrix(e=60, f=800 - b.y1))
                page.insert_obj(obj)
            page.gen_content()
            self.assertEqual(objects(page)[1], [Box(60, 340, 200, 460)])
            page.close()
            self.assertEqual([cap.text for cap in caption_candidates(doc, [blocks])[0]], [blocks[0].text])

    def test_panel_grid_and_mentions(self):
        from paperlens.panels import detect

        with TemporaryDirectory() as temp:
            path = Path(temp) / "plot.png"
            Image.new("RGB", (400, 200), "white").save(path)
            labels = [block("A", 5, 5, 9), block("(b)", 105, 5, 9)]
            children = detect(path, Box(0, 0, 200, 100), labels, [], "(a) Left. (b) Right.")
            self.assertEqual([p[0] for p in children], ["a", "b"])
            self.assertLessEqual(children[0][1].x1, children[1][1].x0)
            self.assertEqual(children[1][2], "Right.")

    def test_rotated_cropbox(self):
        with pdf.PdfDocument.new() as doc:
            page = doc.new_page(600, 800)
            page.set_cropbox(10, 20, 590, 780)
            page.set_rotation(90)
            self.assertEqual(page_matrix(page).on_rect(20, 30, 120, 130), (10, 10, 110, 110))
            page.close()


if __name__ == "__main__":
    unittest.main()
