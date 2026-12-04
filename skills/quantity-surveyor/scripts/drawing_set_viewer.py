#!/usr/bin/env python3
"""Publish paired PDF pages as a portable offline viewer and optional print PDF."""
import argparse
import base64
from contextlib import ExitStack
from html import escape
import io
import ipaddress
import json
import math
import os
import shutil
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit

from drawing_overlay import OLD, NEW, COMMON, NO_COVERAGE, compare_detail


LEGEND = (
    (OLD, "Red · earlier only"), (NEW, "Blue · later only"),
    (COMMON, "Gray · shared"), (NO_COVERAGE, "Pale gold · outside later page"),
)


def color_hex(rgb):
    return "#%02x%02x%02x" % rgb


def required_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be nonempty text")
    return value.strip()


def source_url(value):
    value = required_text(value, "source URL")
    url = urlsplit(value)
    host = (url.hostname or "").rstrip(".").lower()
    if (url.scheme not in ("http", "https") or not host or url.username is not None or
            any(ch.isspace() or ord(ch) < 32 or ch == chr(92) for ch in value)):
        raise ValueError("Source links require an absolute HTTP(S) URL without credentials")
    # A source link is opened only on request. Never resolve a hostname or fetch it during export.
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host or host.endswith((".localhost", ".local", ".internal")):
            raise ValueError("Use a public hostname for the source link")
    else:
        if not address.is_global:
            raise ValueError("Use a public address for the source link")
    if url.port is not None and not 1 <= url.port <= 65535:
        raise ValueError("Invalid source URL port")
    return value


def point_rows(value, width, field):
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an array")
    for row in value:
        if (not isinstance(row, list) or len(row) != width or
                any(type(n) not in (float, int) or not math.isfinite(n) for n in row)):
            raise ValueError(f"{field} entries require {width} finite numbers")
    return value


def read_manifest(path):
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("sheets"), list) or not raw["sheets"]:
        raise ValueError("Provide a sheets array with at least one pair")
    title = required_text(raw.get("title", "Drawing revisions"), "title")
    coverage = raw.get("coverage", [])
    if not isinstance(coverage, list):
        raise ValueError("coverage must be an array of text notes")
    notes = [required_text(line, "coverage note") for line in coverage]
    pairs = []
    identifiers = set()
    for row in raw["sheets"]:
        if not isinstance(row, dict):
            raise ValueError("Each sheet pair must be an object")
        key = required_text(row.get("id"), "sheet id")
        if key in identifiers:
            raise ValueError(f"Duplicate pair id: {key}")
        identifiers.add(key)
        pair = {"id": key, "title": required_text(row.get("title", key), "sheet title")}
        for side in ("earlier", "later"):
            source = row.get(side)
            if not isinstance(source, dict) or type(source.get("page")) is not int or source["page"] < 1:
                raise ValueError(f"{key}: {side} requires a file and one-based page")
            file = (path.parent / required_text(source.get("file"), "PDF file")).resolve()
            pair[side] = {"file": file, "page": source["page"]}
            if "url" in source:
                pair[side]["url"] = source_url(source["url"])
            label = side + "_label"
            pair[label] = required_text(row.get(label, raw.get(label, side.title())), label)
        pair["anchors"] = point_rows(row.get("anchors", []), 4, "anchors")
        pair["checks"] = point_rows(row.get("checks", []), 4, "checks")
        if row.get("focus") is not None:
            box = point_rows([row["focus"]], 4, "focus")[0]
            if not (0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1):
                raise ValueError(f"{key}: focus must be a normalized rectangle [left, top, right, bottom]")
            pair["focus"] = box
        if "note" in row:
            pair["note"] = required_text(row["note"], "sheet note")
        pairs.append(pair)
    return title, notes, pairs


def png_bytes(image):
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def pair_metadata(pair, result):
    meta = {key: pair[key] for key in ("id", "title", "earlier_label", "later_label", "note", "focus") if key in pair}
    for side in ("earlier", "later"):
        source = pair[side]
        meta[side] = f"{source['file'].name} · page {source['page']}"
        if "url" in source:
            meta[side+"_url"] = source["url"]
    meta["width"], meta["height"] = result.overlay.size
    meta["registration"] = result.report["registration"]["status"]
    meta["warnings"] = result.report["warnings"]
    meta["report"] = result.report
    return meta


def prepare_detail(pair, overview, desired_dpi):
    """Resolve a focused region, bounding extra renders to a useful review size."""
    if "focus" not in pair:
        return None, None
    focus = pair["focus"]
    page_width, page_height = overview.report["old"]["display_size_pt"]
    span_x, span_y = (focus[2]-focus[0])*page_width, (focus[3]-focus[1])*page_height
    # Leave two pixels for the floor/ceil rounding of clip edges.
    dpi = max(1, int(min(desired_dpi, 2798*72/max(span_x,span_y),
                         1998*72/math.sqrt(span_x*span_y))))
    base_dpi = overview.report["dpi"]
    if dpi <= base_dpi:
        # The overview already contains all the samples used at this resolution.
        box = tuple(rnd(frac*extent*base_dpi/72) for frac, extent, rnd in
                    zip(focus, (page_width,page_height)*2, (math.floor,math.floor,math.ceil,math.ceil)))
        return {"dpi": base_dpi, "crop_px": box}, None
    detail = compare_detail(pair["earlier"]["file"], pair["later"]["file"], overview.report, focus, dpi=dpi)
    actual_bounds = detail.report["detail"]["earlier_bounds_pt"]
    # The displayed overview raster may include a fractional page-edge pixel.
    normalized = [v*base_dpi/(72*size) for v,size in zip(actual_bounds,overview.overlay.size*2)]
    return {"dpi": dpi, "bounds": normalized, "size": detail.overlay.size,
            "warnings": detail.report["warnings"]}, detail


def write_layers(doc, comparison, overlay_png):
    doc.write("{")
    for i, key in enumerate(("overlay","earlier","later")):
        if i:
            doc.write(",")
        data = overlay_png if key == "overlay" else png_bytes(getattr(comparison,key))
        doc.write(f'"{key}":"')
        doc.write(base64.b64encode(data).decode("ascii"))
        doc.write('"')
    doc.write("}")


def html_json(value):
    # Manifest names, notes and filenames are data even when they contain markup.
    return json.dumps(value, ensure_ascii=True, separators=(",", ":")).replace("<", r"\u003c")


HEAD = """<!DOCTYPE html>
<html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Drawing revisions</title>
<style>
*{box-sizing:border-box}body{margin:0;color:#182124;background:#f7f8f5;font:16px/1.45 system-ui,sans-serif}
main{max-width:1500px;margin:auto;padding:16px clamp(14px,3vw,48px)}h1{font-size:clamp(23px,3vw,35px);line-height:1.15;margin:0 0 12px}
nav,.bar{display:flex;align-items:center;flex-wrap:wrap;gap:8px 14px;margin:8px 0}button,select{font:inherit;max-width:100%;border:1px solid #687576;border-radius:4px;padding:5px 9px;background:white;color:inherit}
button{cursor:pointer}button[aria-pressed=true]{background:#1f3d40;color:white}button:disabled{opacity:.55}button:focus-visible,select:focus-visible,#port:focus-visible{outline:3px solid #c55e00}
.group{display:inline-flex;flex-wrap:wrap;gap:4px;align-items:center}#port{background:#dee1dd;height:65vh;min-height:240px;overflow:auto;border:1px solid #85908d;overscroll-behavior:contain}
#stage{position:relative;display:grid;place-items:center;min-width:100%;min-height:100%;width:max-content}#image{display:block;user-select:none;max-width:none}#detail-image{position:absolute;max-width:none;pointer-events:none;user-select:none}
#port.movable{cursor:grab}#port.drag{cursor:grabbing}#source,#note,#status,#legend{margin:5px 0}#status{font-weight:600}#legend{display:flex;gap:14px;flex-wrap:wrap}.swatch{display:inline-block;width:12px;height:12px;margin-right:5px}
details{margin:10px 0}ul{margin:5px 0}output{font-variant-numeric:tabular-nums}noscript{color:#822}
</style><main>
<h1 id="title"></h1>
<nav aria-label="Sheet and layer"><label>Sheet <select id="sheets"></select></label>
<div class="group" role="group" aria-label="Drawing layer"><button data-mode="overlay">Overlay</button><button data-mode="earlier">Earlier</button><button data-mode="later">Later</button></div>
<div class="group" role="group" aria-label="Scale"><button id="fit">Fit sheet</button><button id="detail">Detail</button><button id="less" aria-label="Zoom out">−</button><output id="scale"></output><button id="more" aria-label="Zoom in">+</button></div></nav>
<p id="source"></p><p id="legend">""" + "".join(
    f'<span><i class="swatch" aria-hidden="true" style="background:{color_hex(color)}"></i>{label}</span>'
    for color, label in LEGEND
) + """</p>
<div id="port" tabindex="0" aria-label="Drawing. Drag or scroll to pan when zoomed."><div id="stage"><img id="image" alt="" draggable="false"><img id="detail-image" alt="" aria-hidden="true" draggable="false" hidden></div></div>
<p id="status"></p><ul id="warnings"></ul><p id="note"></p><details id="coverage"><summary>Comparison coverage</summary><p id="count"></p><ul id="scope"></ul></details>
<noscript>Enable JavaScript in this local file to use the viewer.</noscript></main>
<script type="application/json" id="manifest">"""

TAIL = """</script><script>
'use strict';
const data=JSON.parse(document.getElementById('manifest').textContent);
const by=id=>document.getElementById(id), port=by('port'), img=by('image'), hi=by('detail-image'), select=by('sheets');
let sheet, mode='overlay', zoom=1, layout='fit', drag;
function list(id, values){
  by(id).replaceChildren(...values.map(value=>{const li=document.createElement('li');li.textContent=value;return li;}));
}
by('title').textContent=document.title=data.title;
by('count').textContent=data.sheets.length+' matched sheet pair(s) supplied for review.';
list('scope',data.coverage);
data.sheets.forEach((s,i)=>select.add(new Option(s.id===s.title?s.id:s.id+' · '+s.title,i)));
function fitScale(){return Math.min(Math.max(1,port.clientWidth-18)/sheet.width, Math.max(1,port.clientHeight-18)/sheet.height);}
function placeDetail(){
  hi.hidden=!sheet.detailImages||zoom<=1;
  if(hi.hidden)return;
  const [l,t,r,b]=sheet.detail.bounds;
  Object.assign(hi.style,{left:(img.offsetLeft+l*img.offsetWidth)+'px', top:(img.offsetTop+t*img.offsetHeight)+'px',
    width:((r-l)*img.offsetWidth)+'px', height:((b-t)*img.offsetHeight)+'px'});
}
function changeScale(next, fx=.5, fy=.5){
  zoom=Math.max(1,Math.min(24,next));
  const scale=fitScale()*zoom;
  img.style.width=sheet.width*scale+'px';img.style.height=sheet.height*scale+'px';
  port.scrollLeft=img.offsetLeft+fx*img.offsetWidth-port.clientWidth/2;
  port.scrollTop=img.offsetTop+fy*img.offsetHeight-port.clientHeight/2;
  port.classList.toggle('movable',zoom>1);by('scale').textContent=Math.round(zoom*100)+'%';
  by('less').disabled=zoom<=1;by('more').disabled=zoom>=24;placeDetail();
}
function fit(){layout='fit';changeScale(1);}
function detail(){
  if(!sheet.focus)return;
  layout='detail';const [x,y,r,b]=sheet.focus;
  const wanted=Math.min((port.clientWidth-18)/((r-x)*sheet.width),(port.clientHeight-18)/((b-y)*sheet.height));
  changeScale(wanted/fitScale(),(x+r)/2,(y+b)/2);
}
function adjust(factor){
  layout='manual';const fx=(port.scrollLeft+port.clientWidth/2-img.offsetLeft)/img.offsetWidth;
  const fy=(port.scrollTop+port.clientHeight/2-img.offsetTop)/img.offsetHeight;changeScale(zoom*factor,fx,fy);
}
function layer(key){
  mode=key;img.src='data:image/png;base64,'+sheet.images[key];
  if(sheet.detailImages){hi.src='data:image/png;base64,'+sheet.detailImages[key];}else{hi.removeAttribute('src');}
  placeDetail();
  img.alt=sheet.title+' · '+(key==='overlay'?'overlay':sheet[key+'_label']);
  for(const btn of document.querySelectorAll('[data-mode]')){
    const m=btn.dataset.mode;btn.textContent=m==='overlay'?'Overlay':sheet[m+'_label'];btn.setAttribute('aria-pressed',String(m===key));
  }
  by('legend').style.visibility=key==='overlay'?'visible':'hidden';
}
function choose(){
  sheet=data.sheets[Number(select.value)];by('detail').hidden=!sheet.focus;
  const labels=['earlier','later'].map(side=>{
    const url=sheet[side+'_url'], label=document.createElement(url?'a':'span');
    label.textContent=sheet[side+'_label']+' · '+sheet[side];
    if(url){label.href=url;label.target='_blank';label.rel='noopener noreferrer';}
    return label;
  });
  by('source').replaceChildren(labels[0],'  →  ',labels[1]);
  by('status').textContent='Registration: '+sheet.registration+' · earlier-page frame';
  const notes=[...sheet.warnings];
  if(sheet.detail?.warnings)notes.push(...sheet.detail.warnings.filter(w=>!notes.includes(w)));
  if(sheet.detail)notes.push('Detail render: '+sheet.detail.dpi+' dpi. Scan detail is limited by the original image.');
  list('warnings',notes);by('note').textContent=sheet.note||'';layer(mode);fit();
}
select.onchange=choose;
for(const btn of document.querySelectorAll('[data-mode]'))btn.onclick=()=>layer(btn.dataset.mode);
by('fit').onclick=fit;by('detail').onclick=detail;by('more').onclick=()=>adjust(1.5);by('less').onclick=()=>adjust(1/1.5);
port.onpointerdown=e=>{
  if(e.pointerType!=='mouse'||e.button!==0||zoom<=1||e.target===port)return;
  drag=[e.clientX,e.clientY,port.scrollLeft,port.scrollTop];port.setPointerCapture(e.pointerId);port.classList.add('drag');
};
port.onpointermove=e=>{if(drag){port.scrollLeft=drag[2]+drag[0]-e.clientX;port.scrollTop=drag[3]+drag[1]-e.clientY;}};
port.onlostpointercapture=()=>{drag=null;port.classList.remove('drag');};
port.onkeydown=e=>{if(e.key==='+')adjust(1.5);else if(e.key==='-')adjust(1/1.5);else if(e.key==='0')fit();else return;e.preventDefault();};
new ResizeObserver(()=>{if(layout==='fit')fit();else if(layout==='detail')detail();}).observe(port);
choose();
</script></html>"""


class PrintSet:
    def __init__(self, title, coverage):
        import pymupdf
        self.pdf = pymupdf.open()
        self.title = title
        self.coverage = coverage
        self.entries = []

    def add(self, meta, overlay_png, detail):
        import pymupdf
        width, height = (1190, 842) if meta["width"] >= meta["height"] else (842, 1190)
        page = self.pdf.new_page(width=width, height=height)
        heading = escape(meta["id"] if meta["id"] == meta["title"] else meta["id"] + " · " + meta["title"])
        sources = []
        for side in ("earlier", "later"):
            label = escape(meta[side+"_label"] + " · " + meta[side])
            if side+"_url" in meta:
                label = f'<a href="{escape(meta[side+"_url"], quote=True)}">{label}</a>'
            sources.append(label)
        pair = " → ".join(sources)
        legend = " &nbsp; ".join(
            f'<span style="color:{color_hex(color)}">■</span> {label}' for color, label in LEGEND
        )
        status = escape(meta["registration"])
        header = (f"<b>{heading}</b><br>{pair}<br>{legend} &nbsp; | &nbsp; Registration: {status}"
                  f" &nbsp; | &nbsp; Earlier-page frame · pair {len(self.entries)+1} · see review notes at end")
        page.insert_htmlbox(pymupdf.Rect(18, 9, width-18, 78), header)
        page.insert_image(pymupdf.Rect(18, 82, width-18, height-16), stream=overlay_png)
        if detail is not None:
            self.add_detail(meta, detail, header)
        self.entries.append(meta)

    def add_detail(self, meta, crop, header):
        import pymupdf
        width, height = (1190, 842) if crop.width >= crop.height else (842, 1190)
        page = self.pdf.new_page(width=width, height=height)
        focus_label = ", ".join(format(n, ".12g") for n in meta["focus"])
        page.insert_htmlbox(pymupdf.Rect(18, 9, width-18, 108),
                            f"<b>Change detail</b> · {header}<br>"
                            f"Focus in the earlier-page frame (left, top, right, bottom): [{focus_label}]<br>"
                            f"{crop.width} × {crop.height} pixels · detail render {meta['detail']['dpi']} dpi. "
                            f"Scans retain the source image’s resolution. Adjust --detail-dpi for vector documents.")
        # A small crop may occupy only part of the page. Preserve its native samples
        # and at least 144 pixels per printed inch; interpolation cannot recover fine marks.
        scale = min((width-36)/crop.width, (height-216)/crop.height, 72/144)
        w, h = crop.width*scale, crop.height*scale
        left = (width-w)/2
        top = 114 + (height-216-h)/2
        page.insert_image(pymupdf.Rect(left, top, left+w, top+h), stream=png_bytes(crop))
        notes = [meta["note"]] if meta.get("note") else []
        notes.extend(meta["detail"].get("warnings", []))
        if notes:
            note_width = min(width-36, max(w, 360))
            note_left = (width-note_width)/2
            page.insert_htmlbox(pymupdf.Rect(note_left, top+h+8, note_left+note_width, top+h+83),
                                "<br>".join(escape(line) for line in notes))

    def finish(self, path):
        import pymupdf
        # Story paginates long coverage notes rather than clipping the last rows.
        summary = f"<h1>{escape(self.title)}</h1><h2>Comparison coverage</h2><p>{len(self.entries)} matched sheet pairs supplied.</p>"
        for note in self.coverage:
            summary += f"<p>{escape(note)}</p>"
        for m in self.entries:
            label = escape(m["id"] + " · " + m["title"])
            lines = [m["earlier_label"] + " · " + m["earlier"], m["later_label"] + " · " + m["later"],
                     "Registration: " + m["registration"] + " · earlier-page frame", *m["warnings"]]
            if m.get("note"):
                lines.append(m["note"])
            summary += f"<h3>{label}</h3>" + "".join(f"<p>{escape(line)}</p>" for line in lines)
            for name, key in (("Earlier", "old"), ("Later", "new")):
                digest = escape(m["report"][key]["sha256"])
                summary += f"<p>{name} SHA-256:<br><code>{digest}</code></p>"
        stream = io.BytesIO()
        writer = pymupdf.DocumentWriter(stream)
        paper = pymupdf.paper_rect("a4")
        frame = paper + (36, 36, -36, -36)
        story = pymupdf.Story(summary)
        story.write(writer, lambda *_: (paper, frame, None))
        writer.close()
        with pymupdf.open("pdf", stream.getvalue()) as notes:
            self.pdf.insert_pdf(notes)
        self.pdf.save(path, garbage=4, deflate=True)


def build(manifest, html, pdf=None, dpi=120, max_error_pt=1.5, ink_threshold=224, detail_dpi=576):
    import drawing_overlay
    if type(detail_dpi) is not int or not 1 <= detail_dpi <= 600:
        raise ValueError("Detail DPI must be an integer from 1 to 600")
    title, coverage, pairs = read_manifest(manifest)
    outputs = [html] + ([pdf] if pdf else [])
    output_paths = {p.resolve() for p in outputs}
    protected = {manifest.resolve()} | {p[s]["file"] for p in pairs for s in ("earlier","later")}
    if len(output_paths) != len(outputs) or output_paths & protected:
        raise ValueError("Choose different output files, separate from all inputs")
    if html.suffix.lower() not in (".html", ".htm") or (pdf and pdf.suffix.lower() != ".pdf"):
        raise ValueError("Use an .html file for the viewer and .pdf for the printable set")
    if any(not p.parent.is_dir() or p.is_dir() for p in outputs):
        raise ValueError("Each output must be a file in an existing directory")
    with ExitStack() as cleanup:
        staged = {}
        for path in outputs:
            tmp = NamedTemporaryFile(prefix=".drawing-view-", dir=path.parent, delete=False)
            tmp.close()
            staged[path] = Path(tmp.name)
            cleanup.callback(staged[path].unlink, missing_ok=True)
        printable = PrintSet(title, coverage) if pdf else None
        if printable:
            cleanup.callback(printable.pdf.close)
        with staged[html].open("w", encoding="utf-8") as doc:
            doc.write(HEAD + '{"title":' + html_json(title) + ',"coverage":' + html_json(coverage) + ',"sheets":[')
            for index, pair in enumerate(pairs):
                try:
                    old, new = [drawing_overlay.render_page(pair[side]["file"], pair[side]["page"], dpi)
                                for side in ("earlier", "later")]
                    result = drawing_overlay.compare_pages(old, new, dpi=dpi, anchors=pair["anchors"],
                        checks=pair["checks"], max_error_pt=max_error_pt, ink_threshold=ink_threshold)
                    detail_info, detail = prepare_detail(pair, result, detail_dpi)
                except (ValueError, RuntimeError, OSError) as exc:
                    raise ValueError(f"Sheet {pair['id']}: {exc}") from exc
                meta = pair_metadata(pair, result)
                if detail_info:
                    meta["detail"] = detail_info
                if index:
                    doc.write(",")
                doc.write(html_json(meta)[:-1] + ',"images":')
                overlay_png = png_bytes(result.overlay)
                write_layers(doc, result, overlay_png)
                if detail is not None:
                    doc.write(',"detailImages":')
                    write_layers(doc, detail, png_bytes(detail.overlay))
                doc.write("}")
                if printable:
                    crop = detail.overlay if detail else None
                    if detail_info and crop is None:
                        crop = result.overlay.crop(detail_info["crop_px"])
                    printable.add(meta, overlay_png, crop)
            doc.write("]}" + TAIL)
        if printable:
            printable.finish(staged[pdf])
        # Failure while installing a second format should leave an existing pair usable.
        if not pdf:
            os.replace(staged[html], html)
            return
        backup = None
        if html.exists() or html.is_symlink():
            with NamedTemporaryFile(dir=html.parent, prefix=".drawing-backup-", delete=False) as tmp:
                backup = Path(tmp.name)
            backup.unlink()
            try:
                shutil.copy2(html, backup, follow_symlinks=False)
            except OSError:
                backup.unlink(missing_ok=True)
                raise
        try:
            os.replace(staged[html], html)
            try:
                os.replace(staged[pdf], pdf)
            except OSError:
                try:
                    if backup is None:
                        html.unlink()
                    else:
                        os.replace(backup, html)
                except OSError as exc:
                    retained = str(backup) if backup else str(html)
                    backup = None
                    raise OSError(f"PDF publication and HTML rollback both failed; inspect {retained}") from exc
                raise
        finally:
            if backup is not None:
                backup.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--html", required=True, type=Path)
    parser.add_argument("--pdf", type=Path, help="Also write a printable set of labeled overlays and review notes")
    parser.add_argument("--dpi", type=int, default=120)
    parser.add_argument("--detail-dpi", type=int, default=576, help="Target PDF detail resolution (1–600, bounded by crop size)")
    parser.add_argument("--max-error-pt", type=float, default=1.5, help="Maximum control error, in PDF points")
    parser.add_argument("--ink-threshold", type=int, default=224, help="Grayscale ink cutoff (0–254)")
    args = parser.parse_args()
    try:
        build(args.manifest, args.html, args.pdf, args.dpi, args.max_error_pt, args.ink_threshold, args.detail_dpi)
    except ImportError as exc:
        parser.exit(1, f"Drawing set: {exc}. Use Python with PyMuPDF>=1.24.3 and Pillow>=10.1.\n")
    except (ValueError, OSError, RuntimeError) as exc:
        parser.exit(1, f"Drawing set: {exc}\n")


if __name__ == "__main__":
    main()
