"""Geometric regressions with PDF points in a 600 × 800 page."""

import unittest
from pathlib import Path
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
)
from paperlens.panels import descriptions
from paperlens.pdf_parser import RawBlock


def block(text, x, y, width=220, height=10, page=1):
    line = dict(text=text, x0=x, x1=x + width, y0=y, y1=y + height)
    return RawBlock(page, x, y, x + width, y + height, 600, 800, text, [line], height)


def regions(blocks, images=(), paths=()):
    caps = [Caption(info, [b]) for b in blocks if (info := _match_caption(b.text))]
    return list(locate(caps, blocks, list(images), list(paths), 600, 800))


class Figures(unittest.TestCase):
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
            self.assertEqual(figures[1]["continued_from"], figures[0]["id"])
            self.assertEqual(len({f["image"] for f in figures}), 2)
            self.assertIn(dict(type="missing_number", label="Table 1"), issues)
            self.assertEqual(sum(i["type"] == "unmatched_caption" for i in issues), 2)
            with Image.open(root / "table-2.png") as im:
                self.assertAlmostEqual(im.info["dpi"][0], 300, places=1)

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
