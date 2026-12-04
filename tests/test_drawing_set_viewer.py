"""Exercise the portable HTML and PDF against actual local page renders."""
import base64
from html.parser import HTMLParser
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import unicodedata
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/quantity-surveyor/scripts"
sys.path.insert(0, str(SCRIPTS))
import drawing_set_viewer as viewer


class Manifest(HTMLParser):
    def __init__(self):
        super().__init__()
        self.inside = False
        self.value = None

    def handle_starttag(self, tag, attrs):
        self.inside = tag == "script" and dict(attrs).get("id") == "manifest"

    def handle_data(self, data):
        if self.inside:
            self.value = json.loads(data)

    def handle_endtag(self, tag):
        if tag == "script":
            self.inside = False


class ViewerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            import pymupdf
            import PIL
        except ImportError:
            raise unittest.SkipTest("Viewer export tests require PyMuPDF and Pillow")

    def setUp(self):
        import pymupdf
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for name, x in [("early", 31), ("late", 45)]:
            with pymupdf.open() as doc:
                page = doc.new_page(width=100, height=80)
                for at in (x, 20):
                    page.draw_rect((at,15,at+5,24), color=None, fill=(0,0,0))
                doc.save(self.root / (name+".pdf"))
        self.manifest = self.root / "pairs.json"
        self.dest = self.root / "set.html"
        self.record = {"title": "North <&> / revisions", "earlier_label": "Tender",
                       "coverage": ["Unpaired P-23 splits across two successors."],
                       "sheets": [{"id": "W1", "title": "Elevation", "earlier": {"file": "early.pdf", "page": 1},
                                   "later": {"file": "late.pdf", "page": 1, "url":"https://example.org/late.pdf#page=1"}, "focus": [.1,.1,.6,.6],
                                   "note": "Read </script> as submitted text."}]}
        self.save_manifest()

    def save_manifest(self):
        self.manifest.write_text(json.dumps(self.record))

    def test_pair_selection_data_markup_safety_and_printable_sources(self):
        import pymupdf
        from PIL import Image
        from drawing_overlay import OLD, NEW, COMMON
        second = dict(self.record["sheets"][0], id="W2", later_label="Addendum 2",
                      anchors=[[5,5,5,5],[80,5,80,5]], checks=[[5,60,5,60]])
        self.record["sheets"].append(second)
        self.save_manifest()
        pdf = self.root/"set.pdf"
        viewer.build(self.manifest, self.dest, pdf, dpi=72)
        html = self.dest.read_text()
        parser = Manifest()
        parser.feed(html)
        contents = parser.value
        self.assertEqual(contents["title"], self.record["title"])
        self.assertEqual(contents["coverage"], self.record["coverage"])
        self.assertEqual([r["registration"] for r in contents["sheets"]], ["unverified","checked"])
        row = contents["sheets"][0]
        self.assertEqual(row["earlier_label"], "Tender")
        self.assertEqual(row["later_url"], "https://example.org/late.pdf#page=1")
        self.assertEqual(contents["sheets"][1]["later_label"],"Addendum 2")
        self.assertEqual(row["note"],self.record["sheets"][0]["note"])
        self.assertNotIn("Read </script>", html)
        self.assertNotIn(str(self.root), html)
        layers = {k: Image.open(io.BytesIO(base64.b64decode(v))) for k,v in row["images"].items()}
        self.assertEqual(set(layers), {"earlier","later","overlay"})
        self.assertEqual(layers["earlier"].getpixel((32,17)),0)
        self.assertEqual(layers["later"].getpixel((32,17)),255)
        self.assertEqual([layers["overlay"].getpixel(pt) for pt in [(32,17),(47,17),(22,17)]],[OLD,NEW,COMMON])
        with pymupdf.open(pdf) as doc:
            self.assertGreaterEqual(len(doc), 3)
            self.assertTrue(all(page.get_images() for page in list(doc)[:2]))
            text = " ".join(" ".join(page.get_text().split()) for page in doc)
            text = unicodedata.normalize("NFKC",text)
            self.assertIn("https://example.org/late.pdf#page=1", [x["uri"] for x in doc[0].get_links() if "uri" in x])
            for term in ["W1", "W2", "Addendum 2", "early.pdf", "late.pdf",
                         "unverified", "checked", "Red", "Blue", "Pale gold", "Unpaired P-23"]:
                self.assertIn(term,text)

    def test_detail_renders_source_geometry_and_shares_it_in_browser_and_print(self):
        import pymupdf
        from PIL import Image
        from drawing_overlay import COMMON, NEW, OLD, NO_COVERAGE
        self.record["sheets"][0]["focus"] = [.301, .19, .501, .322]
        extra = dict(self.record["sheets"][0], id="W2")
        del extra["focus"]
        self.record["sheets"].append(extra)
        self.save_manifest()
        pdf = self.root / "print.pdf"
        viewer.build(self.manifest, self.dest, pdf, dpi=72)
        html = self.dest.read_text()
        parser = Manifest()
        parser.feed(html)
        row = parser.value["sheets"][0]
        self.assertEqual(row["detail"]["dpi"],576)
        self.assertNotIn("detailImages",parser.value["sheets"][1])
        layers = {k: Image.open(io.BytesIO(base64.b64decode(v))) for k,v in row["detailImages"].items()}
        self.assertEqual(set(layers), {"earlier", "later", "overlay"})
        # The region covers 30.1..50.1, 15.2..25.76 points at 8 display pixels/pt.
        left, top, _, _ = row["detail"]["bounds"]
        self.assertAlmostEqual(left*100*8,240)
        self.assertAlmostEqual(top*80*8,121)
        self.assertEqual(layers["overlay"].size, (161,86))
        for x, color, old_gray, new_gray in [(32, OLD, 0, 255), (47, NEW, 255, 0)]:
            px = (x*8-240,17*8-121)
            self.assertEqual(layers["earlier"].getpixel(px),old_gray)
            self.assertEqual(layers["later"].getpixel(px),new_gray)
            self.assertEqual(layers["overlay"].getpixel(px),color)
        # The earlier PDF's rectangle ends at x=36pt. On an overview pixel with
        # a partial edge, direct 576-dpi samples retain the eight subpixel positions.
        old_detail = layers["earlier"]
        self.assertEqual(old_detail.getpixel((36*8-240-1,17*8-121)),0)
        self.assertEqual(old_detail.getpixel((36*8-240,17*8-121)),255)
        for color in (OLD, NEW, COMMON, NO_COVERAGE):
            self.assertIn("#%02x%02x%02x" % color,html)
        with pymupdf.open(pdf) as doc:
            # W1 overview + labeled focus, W2 overview only, one notes page.
            self.assertEqual(len(doc),4)
            detail = doc[1]
            text = unicodedata.normalize("NFKC", " ".join(detail.get_text().split()))
            for term in ("W1", "Change detail", "[0.301, 0.19, 0.501, 0.322]", "--detail-dpi", "Read </script>"):
                self.assertIn(term,text)
            self.assertNotIn("Change detail",doc[2].get_text())
            self.assertIn("W2",doc[2].get_text())
            image, = detail.get_images()
            crop = Image.open(io.BytesIO(doc.extract_image(image[0])["image"])).convert("RGB")
            expected = layers["overlay"].convert("RGB")
            self.assertEqual((crop.size,crop.tobytes()),(expected.size,expected.tobytes()))
            rect, = detail.get_image_rects(image[0])
            self.assertLessEqual(rect.width,crop.width/2+0.01)
            self.assertLessEqual(rect.height,crop.height/2+0.01)

    def test_existing_detail_resolution_reuses_available_samples(self):
        row = self.record["sheets"][0]
        row["focus"] = [.301,.19,.501,.322]
        self.save_manifest()
        pdf = self.root/"set.pdf"
        viewer.build(self.manifest,self.dest,pdf,dpi=72,detail_dpi=72)
        parser=Manifest()
        parser.feed(self.dest.read_text())
        sheet=parser.value["sheets"][0]
        self.assertNotIn("detailImages",sheet)
        self.assertEqual(sheet["detail"], {"dpi":72,"crop_px":[30,15,51,26]})
        import pymupdf
        with pymupdf.open(pdf) as doc:
            self.assertEqual(doc[1].get_images()[0][2:4],(21,11))

    def test_failed_later_pair_preserves_existing_exports(self):
        self.record["sheets"].append(dict(self.record["sheets"][0], id="broken", later={"file":"late.pdf","page":9}))
        self.save_manifest()
        pdf = self.root/"set.pdf"
        for p in (self.dest,pdf):
            p.write_bytes(b"keep")
        with self.assertRaisesRegex(ValueError,"broken"):
            viewer.build(self.manifest,self.dest,pdf,dpi=72)
        self.assertEqual([self.dest.read_bytes(),pdf.read_bytes()], [b"keep",b"keep"])
        self.assertFalse(list(self.root.glob(".drawing-view-*")))

    def test_failed_second_publish_restores_html_and_keeps_pdf(self):
        pdf = self.root/"set.pdf"
        self.dest.write_bytes(b"previous HTML")
        pdf.write_bytes(b"previous PDF")
        replace = viewer.os.replace
        def fail_pdf(src, dst):
            if dst == pdf:
                raise OSError("simulated PDF publication failure")
            replace(src, dst)
        with patch.object(viewer.os, "replace", side_effect=fail_pdf):
            with self.assertRaisesRegex(OSError,"simulated"):
                viewer.build(self.manifest,self.dest,pdf,dpi=72)
        self.assertEqual(self.dest.read_bytes(),b"previous HTML")
        self.assertEqual(pdf.read_bytes(),b"previous PDF")
        self.assertFalse(list(self.root.glob(".drawing-*")))

    def test_invalid_manifest_and_overwrite(self):
        for field, bad in [("focus",[0,0,1.1,1]),("anchors",[[0,0,0]]),("checks",[["0",0,0,0]])]:
            self.record["sheets"][0][field] = bad
            self.save_manifest()
            with self.assertRaises(ValueError):
                viewer.read_manifest(self.manifest)
            del self.record["sheets"][0][field]
        self.save_manifest()
        with self.assertRaises(ValueError):
            viewer.build(self.manifest, self.dest, self.root/"early.pdf")
        self.assertFalse(self.dest.exists())
        for invalid in ["file:///private/file.pdf","javascript:alert(1)","https://127.0.0.1/file","https://a:b@example.org/test"]:
            self.record["sheets"][0]["earlier"]["url"]=invalid
            self.save_manifest()
            with self.assertRaises(ValueError):
                viewer.read_manifest(self.manifest)


if __name__ == "__main__":
    unittest.main()
