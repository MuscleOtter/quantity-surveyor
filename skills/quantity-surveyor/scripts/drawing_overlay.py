#!/usr/bin/env python3
"""Compare the visible ink on two PDF pages locally. Coordinates use displayed PDF points."""
import argparse
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import tempfile
import textwrap


WHITE = (255, 255, 255)
OLD = (210, 40, 40)
NEW = (30, 90, 205)
COMMON = (105, 105, 105)
NO_COVERAGE = (248, 232, 182)
# Large drawings may need a lower render resolution on a laptop.
MAX_PIXELS = 32_000_000


@dataclass
class DrawingPage:
    image: object
    info: dict


@dataclass
class Comparison:
    earlier: object
    later: object
    overlay: object
    report: dict


def file_digest(path):
    hasher = hashlib.sha256()
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b''):
            hasher.update(block)
    return hasher.hexdigest()


def render_page(path, page_number, dpi, *, clip=None):
    """Render a displayed page or a bounded clip. A disjoint clip has no image."""
    import pymupdf
    from PIL import Image

    path = Path(path)
    if not isinstance(dpi, int) or not 1 <= dpi <= 600:
        raise ValueError('DPI must be an integer between 1 and 600.')
    if not isinstance(page_number, int) or page_number < 1:
        raise ValueError('Page numbers start at 1.')
    with pymupdf.open(path) as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise ValueError(f'{path.name}: supply a readable, unlocked PDF.')
        if page_number > len(doc):
            raise ValueError(f'{path.name} contains {len(doc)} pages; requested {page_number}.')
        page = doc[page_number - 1]
        width, height = page.rect.width, page.rect.height
        region = page.rect if clip is None else page.rect & pymupdf.Rect(clip)
        raster_bounds = (region * pymupdf.Matrix(dpi / 72, dpi / 72)).irect
        if raster_bounds.width * raster_bounds.height > MAX_PIXELS:
            raise ValueError(f'{path.name}: view is too large at {dpi} dpi; use a lower DPI or a smaller detail.')
        image = None
        origin = [0, 0]
        if not region.is_empty:
            pixmap = page.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False, annots=True, clip=region)
            image = Image.frombytes('L', (pixmap.width, pixmap.height), pixmap.samples)
            origin = [pixmap.x, pixmap.y]
        info = {
            'file': path.name, 'sha256': file_digest(path), 'page': page_number,
            'display_size_pt': [width, height], 'cropbox_pt': list(page.cropbox),
            'rotation_deg': page.rotation, 'dpi': dpi, 'origin_px': origin,
            'render_bounds_pt': list(region) if not region.is_empty else None,
        }
    return DrawingPage(image, info)


def registration(old, new, anchors, checks, max_error_pt):
    if not math.isfinite(max_error_pt) or max_error_pt <= 0:
        raise ValueError('Maximum check error must be positive and finite.')
    old_size = old.info['display_size_pt']
    new_size = new.info['display_size_pt']
    if not anchors and not checks:
        if any(abs(a - b) > 0.01 for a, b in zip(old_size, new_size)):
            raise ValueError('Different display sizes. Supply two --anchor pairs and a separate --check.')
        return (1., 0., 0., 0., 1., 0.), 'unverified', []
    if len(anchors) != 2 or not checks:
        raise ValueError('Registration requires exactly two --anchor pairs and at least one independent --check.')
    for pair in [*anchors, *checks]:
        if len(pair) != 4 or not all(math.isfinite(c) for c in pair):
            raise ValueError('Each anchor and check requires four finite coordinates.')
        if any(c < 0 or c > edge for c, edge in zip(pair, old_size + new_size)):
            raise ValueError('Control point lies outside the displayed page.')
    x1, y1, u1, v1 = anchors[0]
    x2, y2, u2, v2 = anchors[1]
    dx, dy, du, dv = x2 - x1, y2 - y1, u2 - u1, v2 - v1
    length_old = math.hypot(dx, dy)
    length_new = math.hypot(du, dv)
    if min(length_old, length_new) <= 1:
        raise ValueError('Fit anchors must be distinct and well separated in both views.')
    # Similarity maps old display points to new display points.
    squared_distance = dx*dx + dy*dy
    a = (dx * du + dy * dv) / squared_distance
    b = (dx * dv - dy * du) / squared_distance
    tx = u1 - a * x1 + b * y1
    ty = v1 - b * x1 - a * y1
    errors = []
    off_axis = False
    for x, y, u, v in checks:
        old_distance = abs(dx * (y-y1) - dy * (x-x1)) / length_old
        new_distance = abs(du * (v-v1) - dv * (u-u1)) / length_new
        if min(old_distance, new_distance) > 1:
            off_axis = True
        errors.append(math.hypot(a*x - b*y + tx - u, b*x + a*y + ty - v))
    if not off_axis:
        raise ValueError('Place an independent check away from the line through the two fit anchors.')
    if max(errors) > max_error_pt:
        raise ValueError(f'Alignment check failed ({max(errors):.2f} pt on later page exceeds {max_error_pt:g} pt).')
    return (a, -b, tx, b, a, ty), 'checked', errors


def _aligned_layers(old, new, matrix, dpi, ink_threshold):
    """Map earlier image pixels to the later raster, accounting for both clip origins."""
    from PIL import Image, ImageChops

    size = old.image.size
    if new.image is None:
        return Image.new('L', size, 255), Image.new('RGB', size, NO_COVERAGE), 0
    a, c, tx, b, d, ty = matrix
    ox, oy = old.info['origin_px']
    nx, ny = new.info['origin_px']
    pixels = (a, c, a*ox + c*oy + tx*dpi/72 - nx,
              b, d, b*ox + d*oy + ty*dpi/72 - ny)
    later = new.image.transform(size, Image.Transform.AFFINE, pixels,
                                resample=Image.Resampling.BILINEAR, fillcolor=255)
    coverage = Image.new('L', new.image.size, 255).transform(
        size, Image.Transform.AFFINE, pixels, resample=Image.Resampling.NEAREST, fillcolor=0)
    old_ink = old.image.point([1 if v <= ink_threshold else 0 for v in range(256)])
    new_ink = later.point([2 if v <= ink_threshold else 0 for v in range(256)])
    classes = ImageChops.add(old_ink, new_ink)
    classes.paste(4, mask=ImageChops.invert(coverage))
    classes.putpalette([channel for color in (WHITE, OLD, NEW, COMMON, NO_COVERAGE) for channel in color])
    return later, classes.convert('RGB'), coverage.histogram()[255]


def compare_pages(old, new, *, dpi, anchors=(), checks=(), max_error_pt=1.5, ink_threshold=224):
    if old.info['dpi'] != dpi or new.info['dpi'] != dpi:
        raise ValueError('Both inputs must be rendered at the comparison DPI.')
    if not isinstance(ink_threshold, int) or not 0 <= ink_threshold <= 254:
        raise ValueError('Ink threshold must be an integer from 0 to 254.')
    matrix, status, errors = registration(old, new, anchors, checks, max_error_pt)
    a, c, _, b, d, _ = matrix
    size = old.image.size
    later, overlay, covered = _aligned_layers(old, new, matrix, dpi, ink_threshold)
    if covered == 0:
        raise ValueError('The registered page footprints do not overlap.')
    old_missing = 100 * (1 - covered / (size[0] * size[1]))
    # The determinant converts old-frame pixel area to later-frame pixel area.
    new_missing = max(0., 100 * (1 - covered * abs(a*d - b*c) / (new.image.width * new.image.height)))
    warnings = []
    if status == 'unverified':
        warnings.append('Alignment unverified: equal page sizes and origins only.')
    if old_missing > 0 or new_missing > 0.000001:
        warnings.append(f'Partial coverage: {old_missing:.2f}% of earlier page has no later coverage; '
                        f'{new_missing:.2f}% of later page is outside this frame. Inspect both originals.')
    report = {
        'old': old.info, 'new': new.info, 'dpi': dpi, 'drawing_size_px': list(size),
        'registration': {'status': status, 'old_to_new_pt': list(matrix), 'anchors': list(anchors),
                         'checks': list(checks), 'check_errors_pt': errors, 'max_error_pt': max_error_pt},
        'coverage': {'frame': 'earlier displayed page', 'earlier_outside_overlap_percent': old_missing,
                     'later_outside_frame_percent': new_missing, 'method': 'approximate raster footprint'},
        'ink_threshold': ink_threshold,
        'legend': {'red': 'earlier ink only', 'blue': 'later ink only', 'gray': 'coincident ink',
                   'pale gold': 'outside later page coverage'},
        'warnings': warnings,
        'limits': 'Grayscale ink comparison. Fine strokes, color-only edits, scan shadows, glare and '
                  'raster jitter need source review. Colors do not establish additions, deletions or cost.',
    }
    return Comparison(old.image, later, overlay, report)


def compare_detail(old_path, new_path, report, focus, dpi=432):
    """Re-render a normalized earlier-frame detail from both PDFs at the requested DPI."""
    if (len(focus) != 4 or not all(math.isfinite(v) for v in focus) or
            not (0 <= focus[0] < focus[2] <= 1 and 0 <= focus[1] < focus[3] <= 1)):
        raise ValueError('Detail focus must be [left, top, right, bottom] in normalized earlier coordinates.')
    if not isinstance(dpi, int) or not 1 <= dpi <= 600:
        raise ValueError('Detail DPI must be an integer between 1 and 600.')
    scale = dpi / 72
    width, height = report['old']['display_size_pt']
    # Pixel-aligned clipping makes the detail locatable in the full-sheet coordinate frame.
    bounds = [rounder(frac * dim * scale) / scale for frac, dim, rounder in
              zip(focus, (width, height, width, height), (math.floor, math.floor, math.ceil, math.ceil))]
    old = render_page(old_path, report['old']['page'], dpi, clip=bounds)
    if old.info['sha256'] != report['old']['sha256'] or old.image is None:
        raise ValueError('Earlier source changed or the requested detail is empty. Compare the sheets again.')
    ox, oy = old.info['origin_px']
    left, top = ox/scale, oy/scale
    right, bottom = (ox + old.image.width)/scale, (oy + old.image.height)/scale
    xform = report['registration']['old_to_new_pt']
    a, c, tx, b, d, ty = xform
    corners = [(a*x+c*y+tx, b*x+d*y+ty) for x in (left,right) for y in (top,bottom)]
    xs, ys = zip(*corners)
    # Include neighbors needed by the interpolation filter at the ROI edges.
    pad = 2 / scale
    new_clip = (min(xs)-pad, min(ys)-pad, max(xs)+pad, max(ys)+pad)
    new = render_page(new_path, report['new']['page'], dpi, clip=new_clip)
    if new.info['sha256'] != report['new']['sha256']:
        raise ValueError('Later source changed. Compare the sheets again.')
    later, overlay, covered = _aligned_layers(old, new, xform, dpi, report['ink_threshold'])
    missing = 100 * (1 - covered / (overlay.width * overlay.height))
    warnings = []
    if report['registration']['status'] == 'unverified':
        warnings.append('Detail uses the unverified sheet alignment.')
    if missing > 0:
        warnings.append(f'Partial detail coverage: {missing:.2f}% is outside the later page. Inspect both originals.')
    detail_report = {
        **report, 'old': old.info, 'new': new.info, 'dpi': dpi,
        'drawing_size_px': list(overlay.size), 'warnings': warnings,
        'coverage': {'frame': 'earlier displayed detail', 'earlier_outside_overlap_percent': missing,
                     'method': 'approximate raster footprint'},
        'sheet_coverage': report['coverage'],
        'detail': {'focus_normalized': list(focus), 'earlier_bounds_pt': [left,top,right,bottom],
                   'later_clip_pt': new.info['render_bounds_pt'], 'earlier_origin_px': [ox,oy]},
    }
    return Comparison(old.image, later, overlay, detail_report)


def labeled_overlay(overlay, report):
    from PIL import Image, ImageDraw, ImageFont

    font_size = max(14, min(44, round(report['dpi'] * .14)))
    font = ImageFont.load_default(size=font_size)
    line = round(font_size * 1.55)
    margin = font_size
    width = max(overlay.width, 56 * font_size)
    rows = [
        (OLD, f"Red: earlier only | {report['old']['file']} | PDF page {report['old']['page']}"),
        (NEW, f"Blue: later only | {report['new']['file']} | PDF page {report['new']['page']}"),
        (COMMON, 'Gray: coincident ink'),
        (NO_COVERAGE, 'Pale gold: outside later page coverage'),
        (COMMON, f"Alignment: {report['registration']['status']} | Earlier-page frame"),
    ]
    for warning in report['warnings']:
        rows.append((COMMON, warning))
    wrapped = [(color, part) for color, label in rows
               for part in textwrap.wrap(label, width=max(32, int((width-4*margin)/font_size)), break_long_words=True)]
    panel = Image.new('RGB', (width, overlay.height + 2*margin + line*len(wrapped)), WHITE)
    panel.paste(overlay)
    draw = ImageDraw.Draw(panel)
    draw.line((0, overlay.height, width, overlay.height), fill=COMMON)
    for row, (color, label) in enumerate(wrapped):
        y = overlay.height + margin + row*line
        draw.rectangle((margin,y+2,margin+font_size,y+font_size+2), fill=color)
        draw.text((3*margin,y), label, fill=(35,35,35), font=font)
    return panel


def write_output(path, writer):
    # Stage the complete file alongside the destination before replacing an earlier export.
    fd, name = tempfile.mkstemp(dir=path.parent, prefix='.' + path.name + '-', suffix='.tmp')
    os.close(fd)
    temp = Path(name)
    try:
        writer(temp)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        'Example: drawing_overlay.py tender.pdf bulletin.pdf --old-page 3 --new-page 1 --out diff.png. '
        'Install optional dependencies PyMuPDF and Pillow>=10.1 in a local Python environment.'))
    parser.add_argument('old', type=Path, help='Earlier issued PDF')
    parser.add_argument('new', type=Path, help='Later issued PDF')
    parser.add_argument('--old-page', type=int, default=1)
    parser.add_argument('--new-page', type=int, default=1)
    parser.add_argument('--out', type=Path, required=True, help='Labeled PNG')
    parser.add_argument('--report', type=Path, help='Optional JSON sidecar (also embedded in PNG)')
    parser.add_argument('--dpi', type=int, default=144)
    for arg in ('anchor', 'check'):
        parser.add_argument('--'+arg, nargs=4, type=float, action='append', default=[],
                            metavar=('OLD_X','OLD_Y','NEW_X','NEW_Y'),
                            help='Corresponding points from upper left of each displayed page, in PDF points.')
    parser.add_argument('--max-error-pt', type=float, default=1.5, help='Maximum check residual in later-page points')
    parser.add_argument('--ink-threshold', type=int, default=224, help='Grayscale value 0..254, inclusive ink cutoff')
    args = parser.parse_args()
    try:
        from PIL.PngImagePlugin import PngInfo
        outputs = [args.out] + ([args.report] if args.report else [])
        paths = [p.resolve() for p in outputs]
        if len(set(paths)) != len(paths) or set(paths) & {args.old.resolve(), args.new.resolve()}:
            raise ValueError('Output files must be distinct from each other and the input PDFs.')
        if args.out.suffix.lower() != '.png' or (args.report and args.report.suffix.lower() != '.json'):
            raise ValueError('Use .png for --out and .json for --report.')
        if any(not p.parent.is_dir() or p.is_dir() for p in outputs):
            raise ValueError('Each output must be a file in an existing directory.')
        old = render_page(args.old, args.old_page, args.dpi)
        new = render_page(args.new, args.new_page, args.dpi)
        result = compare_pages(old, new, dpi=args.dpi, anchors=args.anchor, checks=args.check,
                               max_error_pt=args.max_error_pt, ink_threshold=args.ink_threshold)
        data = json.dumps(result.report, indent=2, ensure_ascii=False)
        metadata = PngInfo()
        metadata.add_itxt('drawing_overlay', data)
        panel = labeled_overlay(result.overlay, result.report)
        write_output(args.out, lambda temp: panel.save(temp, format='PNG', pnginfo=metadata))
        if args.report:
            write_output(args.report, lambda temp: temp.write_text(data+'\n', encoding='utf-8'))
        for warning in result.report['warnings']:
            print(warning)
    except ModuleNotFoundError as exc:
        parser.exit(2, f'Missing optional dependency {exc.name}. Install PyMuPDF and Pillow>=10.1.\n')
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f'{parser.prog}: {exc}\n')


if __name__ == '__main__':
    main()
