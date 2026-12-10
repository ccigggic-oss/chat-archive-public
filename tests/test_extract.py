"""Unit tests for OCR/document extraction and attachment full-text search."""

from __future__ import annotations

import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from chat_archive.db import ArchiveDB
from chat_archive.extract import clean_ocr_text, detect_type, extract_one


class TestExtract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_clean_ocr_text(self) -> None:
        self.assertEqual(clean_ocr_text("采 购 订 单\r\n\r\n\r\nPO 123\n  结 算 单  "), "采购订单\n\nPO 123\n结算单")

    def test_detect_type_magic_sniffing(self) -> None:
        pdf_no_ext = self.root / "blob_pdf"
        pdf_no_ext.write_bytes(b"%PDF-1.7\n%test")
        self.assertEqual(detect_type(pdf_no_ext, "blob_pdf", "file"), "pdf")

        docx_no_ext = self.root / "blob_docx"
        with zipfile.ZipFile(docx_no_ext, "w") as zf:
            zf.writestr("word/document.xml", "<w:document/>")
        self.assertEqual(detect_type(docx_no_ext, "blob_docx", "file"), "docx")

    def test_office_plain_html_extractors(self) -> None:
        # docx
        docx_path = self.root / "sample.docx"
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr(
                "word/document.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                "<w:body><w:p><w:r><w:t>第一段合同条款</w:t></w:r></w:p>"
                "<w:p><w:r><w:t>第二段付款节点</w:t></w:r></w:p></w:body></w:document>",
            )
        st, eng, txt, err = extract_one(docx_path, "sample.docx", "file")
        self.assertEqual((st, eng, err), ("done", "zipxml:docx", ""))
        self.assertIn("第一段合同条款", txt)
        self.assertIn("第二段付款节点", txt)

        # xlsx
        xlsx_path = self.root / "sample.xlsx"
        with zipfile.ZipFile(xlsx_path, "w") as zf:
            zf.writestr(
                "xl/sharedStrings.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<si><t>采购单号</t></si><si><t>PO-2026-9988</t></si></sst>",
            )
            zf.writestr(
                "xl/worksheets/sheet1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                "<sheetData><row><c t=\"inlineStr\"><is><t>内联备注字段</t></is></c></row></sheetData></worksheet>",
            )
        st, eng, txt, err = extract_one(xlsx_path, "sample.xlsx", "file")
        self.assertEqual((st, eng, err), ("done", "zipxml:xlsx", ""))
        self.assertIn("PO-2026-9988", txt)
        self.assertIn("内联备注字段", txt)

        # pptx
        pptx_path = self.root / "sample.0.pptx"
        with zipfile.ZipFile(pptx_path, "w") as zf:
            zf.writestr(
                "ppt/slides/slide1.xml",
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>季度汇报标题</a:t></a:r></a:p></p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
            )
        st, eng, txt, err = extract_one(pptx_path, "sample.0.pptx", "file")
        self.assertEqual((st, eng, err), ("done", "zipxml:pptx", ""))
        self.assertIn("季度汇报标题", txt)

        # gb18030 plain text
        txt_path = self.root / "gb.txt"
        txt_path.write_bytes("中文编码测试内容".encode("gb18030"))
        st, eng, txt, err = extract_one(txt_path, "gb.txt", "file")
        self.assertEqual((st, eng, err), ("done", "plain", ""))
        self.assertIn("中文编码测试内容", txt)

        # html tag stripping
        html_path = self.root / "page.html"
        html_path.write_text(
            "<html><head><style>.x{color:red}</style><script>var secret=1;</script></head>"
            "<body><h1>审批通知 &amp; 明细</h1><p>金额 1000 元</p></body></html>",
            encoding="utf-8",
        )
        st, eng, txt, err = extract_one(html_path, "page.html", "file")
        self.assertEqual((st, eng, err), ("done", "html", ""))
        self.assertIn("审批通知 & 明细", txt)
        self.assertNotIn("secret", txt)
        self.assertNotIn("<h1>", txt)

    def test_xlsx_streaming_char_cap(self) -> None:
        xlsx_path = self.root / "huge.xlsx"
        items = "".join(f"<si><t>采购订单明细行{i:05d}ABCDEF</t></si>" for i in range(20000))
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            + items
            + "</sst>"
        )
        with zipfile.ZipFile(xlsx_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("xl/sharedStrings.xml", xml)
        st, eng, txt, err = extract_one(xlsx_path, "huge.xlsx", "file")
        self.assertEqual((st, eng, err), ("done", "zipxml:xlsx", ""))
        self.assertLessEqual(len(txt), 200_000)
        self.assertGreater(len(txt), 190_000)

    @unittest.skipUnless(shutil.which("tesseract"), "tesseract not installed")
    def test_image_ocr(self) -> None:
        img_path = self.root / "hello.png"
        im = Image.new("RGB", (600, 200), "white")
        draw = ImageDraw.Draw(im)
        font = None
        for candidate in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ):
            if Path(candidate).is_file():
                font = ImageFont.truetype(candidate, 64)
                break
        if font is None:
            font = ImageFont.load_default(size=64) if hasattr(ImageFont, "load_default") else ImageFont.load_default()
        draw.text((40, 60), "HELLO 2026", fill="black", font=font)
        # Ensure file > 6KB by saving uncompressed BMP/PNG or adding subtle border/noise if needed
        im.save(img_path, format="PNG", compress_level=0)
        st, eng, txt, err = extract_one(img_path, "hello.png", "image")
        self.assertEqual(st, "done", f"unexpected status={st} err={err}")
        self.assertEqual(eng, "tesseract")
        self.assertIn("HELLO", txt.upper())

    def test_search_includes_and_excludes_attachments(self) -> None:
        db_path = self.root / "search.db"
        with ArchiveDB(db_path) as db:
            db.upsert_conversation({
                "platform": "feishu",
                "conversation_id": "oc_1",
                "name": "财务群",
                "chat_type": "group",
            })
            db.upsert_messages([{
                "platform": "feishu",
                "conversation_id": "oc_1",
                "message_id": "msg_img_1",
                "sender_id": "ou_u1",
                "sender_name": "测试用户甲",
                "msg_type": "image",
                "content": "[图片]",
                "created_at": "2026-11-10 10:00:00",
            }])
            db.upsert_attachments([{
                "platform": "feishu",
                "conversation_id": "oc_1",
                "message_id": "msg_img_1",
                "resource_key": "img_key_1",
                "resource_type": "image",
                "kind": "image",
                "file_name": "invoice_scan.png",
                "local_path": "feishu/oc_1/invoice_scan.png",
                "status": "downloaded",
            }])
            att_id = int(db.conn.execute("SELECT id FROM attachments WHERE resource_key='img_key_1'").fetchone()[0])
            db.store_attachment_text(
                att_id, "done", "tesseract",
                "电子发票 发票号码 INV-778899 金额 12000 元",
                "", "invoice_scan.png",
            )

            res_with = db.search_messages("INV-778899", include_attachments=True)
            self.assertEqual(res_with["total"], 1)
            self.assertEqual(len(res_with["items"]), 1)
            hits = res_with["items"][0]["attachment_hits"]
            self.assertEqual(len(hits), 1)
            self.assertIn("INV-778899", hits[0]["snippet"])

            res_without = db.search_messages("INV-778899", include_attachments=False)
            self.assertEqual(res_without["total"], 0)
            self.assertEqual(res_without["items"], [])


if __name__ == "__main__":
    unittest.main()
