#!/usr/bin/env python3
"""Validate public structure, immutable evidence and distribution equivalence."""
import sys
sys.dont_write_bytecode = True
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import tempfile
import zipfile
import xml.etree.ElementTree as ET

ROOT=Path(__file__).resolve().parents[1]
SKILL=ROOT/'skills/quantity-surveyor'
EVAL=ROOT/'evaluation'


def require(value,message):
    if not value:
        raise ValueError(message)


def digest(p):
    return hashlib.sha256(p.read_bytes()).hexdigest()


def verify_manifest(base,manifest):
    for name,record in json.loads(manifest.read_text()).items():
        expected=record['sha256'] if isinstance(record,dict) else record
        require(digest(base/name)==expected,'Hash mismatch: '+name)


def main():
    refresh=EVAL/'trade-workbook-refresh'
    revision_pins=EVAL/'revision-review/candidate-hashes.json'
    drawing_reference='references/large-drawing-sets.md'
    metadata_fields={'SKILL.md': 'version: "{}"', 'version.json': '"version": "{}"'}
    require(set(json.loads(revision_pins.read_text()))==set(metadata_fields)|{drawing_reference},
            'Expected release hashes for both metadata files and the drawing reference')
    overlay_baseline=EVAL/'overlay-workflow/released-2.1.2'
    for name,expected in json.loads(revision_pins.read_text()).items():
        prior=overlay_baseline/name if name in metadata_fields else SKILL/name
        require(digest(prior)==expected,'Frozen 2.1.2 source changed: '+name)

    def previous_release_file(name):
        # This reference was byte-identical from v2.0.3 through v2.1.1.
        if name==drawing_reference:
            return refresh/'baseline-2.0.3'/name
        return overlay_baseline/name if name in metadata_fields else SKILL/name

    def previous_release_text(name):
        text=previous_release_file(name).read_text()
        if name in metadata_fields:
            field=metadata_fields[name]
            current=field.format('2.1.2')
            require(text.count(current)==1,'Missing or ambiguous release version: '+name)
            return text.replace(current,field.format('2.1.1'))
        return text

    refresh_changes=json.loads((refresh/'changes.json').read_text())
    verify_manifest(refresh/'baseline-2.0.3', refresh/'baseline-hashes.json')
    initial=json.loads((refresh/'frozen.json').read_text())
    for name,expected in initial.items():
        archived='candidate-hashes-with-caches.json' if name=='candidate-hashes.json' else name
        require(digest(refresh/archived)==expected,'Initial transfer freeze changed: '+name)
    for name in ('baseline-hashes','candidate-hashes'):
        original=json.loads((refresh/(name+'-with-caches.json')).read_text())
        filtered={k:v for k,v in original.items() if '__pycache__' not in Path(k).parts and Path(k).suffix not in ('.pyc','.pyo')}
        require(json.loads((refresh/(name+'.json')).read_text())==filtered,'Portable source hashes diverge: '+name)
    verify_manifest(refresh, refresh/'response-hashes.json')
    wording=EVAL/'vendor-neutral-wording'
    wording_changes=json.loads((wording/'changes.json').read_text())
    def apply_wording(name, text):
        for before,after in wording_changes.get(name, []):
            require(text.count(before)==1,'Wording source missing or ambiguous: '+name)
            text=text.replace(before,after)
        return text
    for name,expected in json.loads((refresh/'candidate-hashes.json').read_text()).items():
        source=wording/'released-2.1.0'/name if name in wording_changes else previous_release_file(name)
        require(digest(source)==expected,'Transfer candidate source changed: '+name)
        if name in wording_changes:
            require(previous_release_text(name)==apply_wording(name,source.read_text()),'Unexpected wording delta: '+name)
    def apply_refresh(name, text):
        for before,after in refresh_changes.get(name, []):
            require(text == before, 'Unexpected pre-refresh instruction base: '+name)
            text=after
        return apply_wording(name, text)
    def v2_source(name):
        archived=EVAL/'v2-drawing-workflow/released-candidate'/name.removeprefix('skills/quantity-surveyor/')
        baseline=refresh/'baseline-2.0.3'/name.removeprefix('skills/quantity-surveyor/')
        return archived if archived.is_file() else (baseline if baseline.is_file() else ROOT/name)
    editorial=json.loads((EVAL/'documentation-refresh/editorial-changes.json').read_text())
    routing=json.loads((EVAL/'routing-refresh/changes.json').read_text())
    s=(SKILL/'SKILL.md').read_text()
    require(s.startswith('---\n'),'Missing frontmatter')
    head,body=s[4:].split('\n---\n',1)
    require(re.search(r'^name: quantity-surveyor$',head,re.M),'Name mismatch')
    description=re.search(r'^description: (.+)$',head,re.M)
    require(description,'Missing description')
    require(len(description.group(1).strip('"'))<=200,'Description exceeds conservative Claude upload guidance')
    manifest=json.loads((SKILL/'version.json').read_text())
    require(re.fullmatch(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)',manifest['version']),'Expected stable major.minor.patch version')
    require('version: "'+manifest['version']+'"' in head,'Version mismatch')
    for name,record in json.loads((EVAL/'frozen.json').read_text())['files'].items():
        require(digest(EVAL/name)==record['sha256'],'Frozen suite mismatch: '+name)
    verify_manifest(EVAL/'candidate-round2',EVAL/'candidate-round2-hashes.json')
    for round_name in ['round1','round2']:
        verify_manifest(EVAL/round_name/'responses',EVAL/round_name/'response-hashes.json')
    old=(EVAL/'candidate-round2/SKILL.md').read_text().split('\n---\n',1)[1]
    qs_body=v2_source('skills/quantity-surveyor/SKILL.md').read_text().split('\n---\n',1)[1].split('\n## Optional release updates\n',1)[0]
    # v2 adds explicit routing and a drawing-set gate; preserve the historical
    # base without claiming its old behavioral score applies to the additions.
    qs_body=qs_body.replace('- Multi-sheet drawing review, large sets, revision comparison or drawing-based take-off: [large-drawing-sets.md](references/large-drawing-sets.md).\n','')
    qs_body=qs_body.replace('For drawing sets, inventory and select the applicable issue before measuring. Track reviewed sheets/views, unresolved references and quantity evidence across batches. Text extraction alone is not visual inspection; unread scope is not zero. Apply the large-set reference proportionately, without imposing a full register on a simple dimension calculation.\n\n','')
    require(qs_body==old,'Historical QS base changed; update evidence deliberately')
    initial=json.loads((EVAL/'v2-drawing-workflow/frozen-initial.json').read_text())
    for name,expected in initial.items():
        archived=EVAL/'v2-drawing-workflow/initial-candidate'/name.removeprefix('skills/quantity-surveyor/')
        source=archived if archived.is_file() else v2_source(name)
        require(digest(source)==expected,'Initial v2 review source changed: '+name)
    for name,expected in json.loads((EVAL/'v2-drawing-workflow/frozen.json').read_text()).items():
        source=v2_source(name)
        require(digest(source)==expected,'Frozen v2 source changed: '+name)
        if source != ROOT/name:
            renamed=source.read_text().replace('universal-quantity-surveyor','quantity-surveyor').replace('"2.0.0"','"2.0.3"')
            for before,after in editorial.get(name.removeprefix('skills/quantity-surveyor/'),[]):
                require(before in renamed,'Editorial source text missing: '+name)
                renamed=renamed.replace(before,after)
            for before,after in routing.get(name.removeprefix('skills/quantity-surveyor/'),[]):
                require(renamed.count(before)==1,'Routing source text missing or ambiguous: '+name)
                renamed=renamed.replace(before,after)
            renamed=apply_refresh(name.removeprefix('skills/quantity-surveyor/'), renamed)
            require(previous_release_text(name.removeprefix('skills/quantity-surveyor/'))==renamed,'Unexpected release/editorial/routing/refresh delta: '+name)
    verify_manifest(EVAL/'v2-drawing-workflow',EVAL/'v2-drawing-workflow/response-hashes.json')
    for name in json.loads((EVAL/'candidate-round2-hashes.json').read_text()):
        if name not in ('SKILL.md','README.md'):
            require(digest(v2_source('skills/quantity-surveyor/'+name))==digest(EVAL/'candidate-round2'/name),'Scored reference/helper changed: '+name)
    allowed=set(json.loads((EVAL/'candidate-round2-hashes.json').read_text()))-{'README.md'}
    allowed |= {'references/updates.md','scripts/check_updates.py','version.json','references/large-drawing-sets.md','templates/drawing-register.csv','templates/quantity-evidence.csv'}
    allowed |= set(json.loads((refresh/'added-files.json').read_text()))
    overlay_manifest=EVAL/'overlay-workflow/package-hashes.json'
    overlay_files=json.loads(overlay_manifest.read_text())
    verify_manifest(SKILL,overlay_manifest)
    allowed |= set(overlay_files)
    actual={p.relative_to(SKILL).as_posix() for p in SKILL.rglob('*') if p.is_file() and '__pycache__' not in p.parts}
    require(actual==allowed,'Unexpected or missing distributable files: '+str(actual^allowed))
    # Inspect the saved optional workbook as a distribution artifact, without
    # claiming that XML inspection recalculates its formulas.
    ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with zipfile.ZipFile(SKILL/'assets/templates/estimating-template.xlsx') as z:
        require(z.testzip() is None,'Invalid estimating workbook')
        require(not any('externalLinks/' in n or 'vbaProject' in n for n in z.namelist()),'Unexpected external link or macro')
        workbook=ET.fromstring(z.read('xl/workbook.xml'))
        sheets=workbook.find('m:sheets',ns)
        require([s.get('name') for s in sheets]==['Summary','Drawings','Takeoff','Rates','Queries','Codes','Revision'],'Workbook sheets changed')
        require(all(s.get('state','visible')=='visible' for s in sheets),'Hidden workbook sheet')
        for n in z.namelist():
            if n.endswith('.xml'):
                text=z.read(n).decode('utf-8')
                require(not re.search(r'/U[s]ers/[A-Za-z0-9]|/Volumes/',text,re.I),'Private path or mapping in workbook')
            if re.fullmatch(r'xl/worksheets/sheet\d+\.xml',n):
                sheet=ET.fromstring(z.read(n))
                require(not any(c.get('t')=='e' for c in sheet.findall('.//m:c',ns)),'Workbook cached formula error')
    require(not list((ROOT/'docs').rglob('CLAUDE.md')),'User-facing guides must not use the reserved CLAUDE.md filename')
    for template in (SKILL/'templates').iterdir():
        require('(templates/'+template.name+')' in s,'Template missing from core routing: '+template.name)
    documents=list((ROOT/'docs').glob('*.md'))+[ROOT/'README.md',ROOT/'quantity-surveyor-review.md',ROOT/'CONTRIBUTING.md']+list(SKILL.rglob('*.md'))
    for p in documents:
        for label,url in re.findall(r'\[([^\]]+)\]\(([^)]+)\)',p.read_text()):
            if re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*:',url) or url.startswith('#'):continue
            local=url.split('#',1)[0]
            require((p.parent/local).exists(),'Broken local link in '+p.relative_to(ROOT).as_posix()+': '+url)
    for p in ROOT.rglob('*'):
        if not p.is_file() or any(part in ('.git','__pycache__','work','dist') for part in p.relative_to(ROOT).parts):continue
        if p.suffix in ('.md','.json','.py','.csv','.yml','.txt'):
            require(not re.search(r'/U[s]ers/[A-Za-z0-9]', p.read_text()),'Private absolute host path in '+p.relative_to(ROOT).as_posix())
    spec=importlib.util.spec_from_file_location('builder',ROOT/'tools/build_release.py')
    builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
    require((ROOT/'llms-full.txt').read_text()==builder.combined_markdown(),'Generated llms-full.txt is stale; rebuild with --sync-discovery')
    require(manifest['name']=='quantity-surveyor','Manifest name mismatch')
    require('Current source: '+manifest['version'] in (ROOT/'llms.txt').read_text(),'Discovery version mismatch')
    with tempfile.TemporaryDirectory(prefix='qs-package-') as temporary:
        out=Path(temporary);builder.build(out)
        with zipfile.ZipFile(out/'quantity-surveyor.zip') as z:
            names=z.namelist()
            require(all(name.startswith('quantity-surveyor/') for name in names),'ZIP enclosing folder mismatch')
            require(set(n.split('/',1)[1] for n in names)==allowed,'ZIP contents mismatch')
            require(z.testzip() is None,'Invalid ZIP')
            for p in builder.source_files():
                require(z.read('quantity-surveyor/'+p.relative_to(SKILL).as_posix())==p.read_bytes(),'ZIP bytes differ')
        require((out/'estimating-template.xlsx').read_bytes()==(SKILL/'assets/templates/estimating-template.xlsx').read_bytes(),'Standalone workbook differs')
        checksums=(out/'SHA256SUMS.txt').read_text().splitlines()
        expected_names={'quantity-surveyor.zip','quantity-surveyor.md','universal-quantity-surveyor.zip','universal-quantity-surveyor.md',*builder.DOWNLOADS.values()}
        require({entry.split('  ',1)[1] for entry in checksums}==expected_names,'Release checksum files differ')
        for source,filename in builder.DOWNLOADS.items():
            require((out/filename).read_bytes()==(SKILL/source).read_bytes(),'Standalone download differs: '+filename)
        for entry in checksums:
            expected,name=entry.split('  ',1)
            require(digest(out/name)==expected,'Release checksum mismatch: '+name)
        for suffix in ('.zip','.md'):
            require((out/('universal-quantity-surveyor'+suffix)).read_bytes()==(out/('quantity-surveyor'+suffix)).read_bytes(),'Legacy alias differs')
        doc=(out/'quantity-surveyor.md').read_text()
        require(len(re.findall(r'<a id="',doc))==1+len(list((SKILL/'references').glob('*.md')))+len(list((SKILL/'templates').glob('*'))),'Missing combined section')
        require(not re.search(r'\]\((?:\.\.?/)?(?:references|templates)/',doc),'Unresolved combined reference')
    print('PASS: standard folder, versions, frozen suite, sealed answers, historical base preservation, frozen v2 sources, local links, discovery and complete distributions.')


if __name__=='__main__':
    main()
