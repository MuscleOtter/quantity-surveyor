"""Exercise the installed CLI against known geometry in two-page drawing revisions."""

import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

try:
    import pymupdf
    from PIL import Image
except ImportError:
    pymupdf = Image = None


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "skills" / "quantity-surveyor" / "scripts" / "drawing_overlay.py"

WHITE = (255, 255, 255)
RED = (210, 40, 40)
BLUE = (30, 90, 205)
GRAY = (105, 105, 105)
NO_COVERAGE = (248, 232, 182)
SHARED = (45, 65)
REMOVED = (110, 65)
ADDED = (155, 115)
CONTROLS = [(20, 20), (200, 35), (65, 145)]


def draw_marker(page, center):
    x, y = center
    page.draw_rect(pymupdf.Rect(x - 5, y - 5, x + 5, y + 5), color=None, fill=(0, 0, 0))


def make_pdf(path, markers, rotation=0, crop=None):
    with pymupdf.open() as doc:
        cover = doc.new_page(width=240, height=180)
        draw_marker(cover, (12, 12))
        plan = doc.new_page(width=240, height=180)
        for center in markers:
            draw_marker(plan, center)
        if crop:
            plan.set_cropbox(pymupdf.Rect(crop))
        plan.set_rotation(rotation)
        doc.save(path)


def registration_args(pairings):
    args = []
    for flag, (point, other) in zip(("--anchor", "--anchor", "--check"), pairings):
        args.extend([flag, *map(str, point), *map(str, other)])
    return args


@unittest.skipUnless(pymupdf and Image, "install PyMuPDF and Pillow for overlay rendering tests")
class DrawingOverlayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.old = self.root / "prior issue.pdf"
        self.new = self.root / "later issue.pdf"
        self.png = self.root / "changes.png"
        self.report = self.root / "comparison.json"

    def compare(self, *args, old_page=2, new_page=2, python_flags=()):
        command = [
            sys.executable, *python_flags, str(TOOL), str(self.old), str(self.new),
            "--old-page", str(old_page), "--new-page", str(new_page),
            "--out", str(self.png), "--dpi", "72", "--report", str(self.report), *args,
        ]
        return subprocess.run(command, cwd=self.root, capture_output=True, text=True)

    def success(self, *args, **kwargs):
        run = self.compare(*args, **kwargs)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        return json.loads(self.report.read_text())

    def check_pixels(self, expected):
        with Image.open(self.png) as image:
            rgb = image.convert("RGB")
            for point, color in expected:
                with self.subTest(point=point):
                    self.assertEqual(rgb.getpixel(point), color)

    def assert_refused(self, run):
        self.assertNotEqual(run.returncode, 0, run.stdout)
        self.assertFalse(self.png.exists(), "a refused comparison wrote an overlay")

    def test_selected_pages_show_change_direction_and_common_ink(self):
        make_pdf(self.old, [SHARED, REMOVED])
        make_pdf(self.new, [SHARED, ADDED])
        source_hash = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in (self.old, self.new)}
        report = self.success()
        for label, path in [("old", self.old), ("new", self.new)]:
            self.assertEqual(report[label]["file"], path.name)
            self.assertEqual(report[label]["sha256"], source_hash[path])
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), source_hash[path])
        self.assertEqual(report["old"]["page"], 2)
        self.assertEqual(report["new"]["page"], 2)
        self.assertEqual(report["registration"]["status"], "unverified")
        self.assertEqual(report["drawing_size_px"], [240, 180])
        with Image.open(self.png) as image:
            self.assertGreater(image.height, 180, "the output should include a legend")
            self.assertEqual(json.loads(image.info["drawing_overlay"]), report)
        self.check_pixels([(SHARED, GRAY), (REMOVED, RED), (ADDED, BLUE), ((12, 12), WHITE)])

    def test_identical_first_pages_have_no_change_colors_in_drawing(self):
        make_pdf(self.old, [REMOVED])
        make_pdf(self.new, [ADDED])
        report = self.success(old_page=1, new_page=1)
        w, h = report["drawing_size_px"]
        with Image.open(self.png) as image:
            drawing = image.convert("RGB").crop((0, 0, w, h))
            channels = [channel.tobytes() for channel in drawing.split()]
            self.assertEqual(channels[0], channels[1])
            self.assertEqual(channels[1], channels[2])
        self.check_pixels([((12, 12), GRAY), (REMOVED, WHITE), (ADDED, WHITE)])

    def test_shifted_issue_aligns_without_hiding_additions(self):
        def shift(point):
            return (point[0] + 8, point[1] + 7)

        make_pdf(self.old, [*CONTROLS, SHARED, REMOVED])
        make_pdf(self.new, [shift(p) for p in [*CONTROLS, SHARED, ADDED]])
        args = registration_args([(p, shift(p)) for p in CONTROLS])
        report = self.success(*args)
        self.assertEqual(report["registration"]["status"], "checked")
        self.assertLess(max(report["registration"]["check_errors_pt"]), 0.001)
        self.check_pixels([(SHARED, GRAY), (REMOVED, RED), (ADDED, BLUE), (shift(SHARED), WHITE)])

    def test_pdf_rotation_and_crop_use_displayed_page_coordinates(self):
        crop = (5, 6, 225, 170)
        make_pdf(self.old, [*CONTROLS, SHARED, REMOVED], crop=crop)
        make_pdf(self.new, [*CONTROLS, SHARED, ADDED], rotation=90, crop=crop)

        def displayed(point):
            return (point[0] - crop[0], point[1] - crop[1])

        def rotated(point):
            x, y = displayed(point)
            return (crop[3] - crop[1] - y, x)

        args = registration_args([(displayed(p), rotated(p)) for p in CONTROLS])
        report = self.success(*args)
        self.assertEqual(report["registration"]["status"], "checked")
        self.assertEqual(report["drawing_size_px"], [220, 164])
        self.check_pixels([(displayed(SHARED), GRAY), (displayed(REMOVED), RED), (displayed(ADDED), BLUE)])

    def test_source_resolution_detail_on_shifted_rotated_crop(self):
        from unittest.mock import patch
        with patch.object(sys, "path", [str(TOOL.parent), *sys.path]):
            import drawing_overlay as overlay

        crop = (5, 6, 225, 170)
        width, height = 220, 164
        removed = (110.35, 65.45)  # Sub-point edges distinguish native detail from an enlarged preview.
        added = (155.60, 115.25)

        def shift(point):
            return (point[0] + 8, point[1] + 7)

        def earlier(point):
            return (point[0] - crop[0], point[1] - crop[1])

        def later(point):
            x, y = earlier(shift(point))
            return (height - y, x)

        make_pdf(self.old, [*CONTROLS, SHARED, removed], crop=crop)
        make_pdf(self.new, [shift(p) for p in [*CONTROLS, SHARED, added]], rotation=90, crop=crop)
        controls = [(*earlier(p), *later(p)) for p in CONTROLS]

        def compare_full(dpi):
            return overlay.compare_pages(
                overlay.render_page(self.old, 2, dpi), overlay.render_page(self.new, 2, dpi),
                dpi=dpi, anchors=controls[:2], checks=controls[2:],
            )

        focus = (0.157, 0.273, 1.0, 0.773)
        detail = overlay.compare_detail(self.old, self.new, compare_full(72).report, focus, dpi=432)
        bounds = (
            math.floor(focus[0] * width * 6), math.floor(focus[1] * height * 6),
            math.ceil(focus[2] * width * 6), math.ceil(focus[3] * height * 6),
        )
        full = compare_full(432)
        for name in ("earlier", "later", "overlay"):
            with self.subTest(layer=name):
                expected = getattr(full, name).crop(bounds)
                actual = getattr(detail, name)
                self.assertEqual(actual.size, expected.size)
                self.assertTrue(actual.tobytes() == expected.tobytes(), f"detail differs on {name}")

        for point, color in [(SHARED, GRAY), (removed, RED), (added, BLUE), ((223, 80), NO_COVERAGE)]:
            x, y = earlier(point)
            at = (round(6*x) - bounds[0], round(6*y) - bounds[1])
            self.assertEqual(detail.overlay.getpixel(at), color)
        self.assertGreater(detail.report["coverage"]["earlier_outside_overlap_percent"], 0)

    def test_uncovered_edges_are_reported_without_a_removal_claim(self):
        # The later printed page moved right by 8 pt relative to the earlier plan.
        # The earlier sheet's right edge and later sheet's left edge are unpaired.
        def shift(point):
            return (point[0] + 8, point[1])

        old_outside = (237, 100)
        make_pdf(self.old, [*CONTROLS, old_outside])
        make_pdf(self.new, [shift(p) for p in CONTROLS])
        args = registration_args([(p, shift(p)) for p in CONTROLS])
        report = self.success(*args)
        coverage = report["coverage"]
        expected_percent = 100 * 8 / 240
        self.assertAlmostEqual(coverage["earlier_outside_overlap_percent"], expected_percent, delta=0.25)
        self.assertAlmostEqual(coverage["later_outside_frame_percent"], expected_percent, delta=0.25)
        self.check_pixels([(old_outside, NO_COVERAGE), (CONTROLS[2], GRAY)])

    def test_control_point_cannot_be_reused_as_the_checkpoint(self):
        make_pdf(self.old, CONTROLS)
        make_pdf(self.new, CONTROLS)
        args = registration_args([(p, p) for p in [*CONTROLS[:2], CONTROLS[0]]])
        self.assert_refused(self.compare(*args))

    def test_independent_checkpoint_disagrees(self):
        make_pdf(self.old, CONTROLS)
        make_pdf(self.new, CONTROLS)
        pairings = [(p, p) for p in CONTROLS]
        pairings[2] = (CONTROLS[2], (65, 153))
        self.assert_refused(self.compare(*registration_args(pairings), "--max-error-pt", "1"))

    def test_page_outside_the_issue_is_rejected(self):
        make_pdf(self.old, [])
        make_pdf(self.new, [])
        self.assert_refused(self.compare(new_page=3))

    def test_missing_render_dependencies_gives_install_hint(self):
        make_pdf(self.old, [])
        make_pdf(self.new, [])
        run = self.compare(python_flags=("-S",))
        self.assert_refused(run)
        message = (run.stdout + run.stderr).lower()
        self.assertIn("pymupdf", message)
        self.assertIn("pillow", message)


if __name__ == "__main__":
    unittest.main()
