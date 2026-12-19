"""Table-aware curriculum parser for PTU course books.

The subject master is keyed by course code, not department curriculum. Preserve
all observations while choosing one representative row per code; conflicting
credits are resolved conservatively by the upload endpoint.
"""
import io
import re
from collections import defaultdict
import pdfplumber

CODE = re.compile(r'[A-Z]{2}U[A-Z]\d{2,4}[A-Z]?')
ROMANS = ('I','II','III','IV','V','VI','VII','VIII')
PLACEHOLDER = re.compile(r'^professional\s+elective\s*[-–]?\s*(?:[IVX]+|\d+)$', re.I)


def clean(s):
    return ' '.join((s or '').split())


def codes(s):
    return [x for x in re.split(r'\s*/\s*',clean(s).upper()) if CODE.fullmatch(x)]


def sems(s):
    return tuple(x for x in re.findall(r'\b[IVX]+\b', clean(s)) if x in ROMANS)


def credit(s):
    try:
        v = float(clean(s))
        return v if 0 < v <= 30 else None
    except ValueError:
        return None


def extract_curriculum(content):
    observations = defaultdict(list)
    uncredited = defaultdict(list)
    def add(code, name, value, semester, source, page):
        name = clean(name)
        if not name or PLACEHOLDER.fullmatch(name):
            return
        for c in codes(code):
            row = dict(code=c, name=name, credits=value, semesters=tuple(semester), source=source, page=page)
            (observations if value is not None else uncredited)[c].append(row)

    with pdfplumber.open(io.BytesIO(content)) as pdf:
        for page in pdf.pages:
            number = page.page_number
            try:
                headings = [(line['top'], sems(line['text'])) for line in page.extract_text_lines()
                            if re.fullmatch(r'Semester\s+[IVX]+', clean(line['text']), re.I)]
                tables = sorted(page.find_tables(), key=lambda t: t.bbox[1])
                for table in tables:
                    rows = [[clean(c) for c in r] for r in table.extract()]
                    if not rows: continue
                    width = len(rows[0]); header = ' '.join(rows[0]).lower()
                    if width == 7 and 'periods' in header:
                        semester = next((s for y,s in reversed(headings) if y < table.bbox[1]), ())
                        # Some source pages omit a Semester II heading; Mathematics II
                        # identifies the second first-year curriculum table.
                        if any(r[0]=='MAUC102' for r in rows): semester=('II',)
                        elif any(r[0]=='MAUC101' for r in rows): semester=('I',)
                        for r in rows:
                            if not codes(r[0]): continue
                            names = [clean(n) for n in re.split(r'\s+/\s+',r[1])]
                            cs = codes(r[0])
                            if len(cs)>1 and len(cs)==len(names):
                                for c,n in zip(cs,names): add(c,n,credit(r[6]),semester,'main',number)
                            else: add(r[0],r[1],credit(r[6]),semester,'main',number)
                    elif width == 6:
                        # CCC | code | name | semester | credit | total credit.
                        # This also handles continuation pages with no header.
                        for r in rows:
                            add(r[1],r[2],credit(r[4]),sems(r[3]),'summary',number)
                    elif width == 4 and ('professional' in header and 'elective' in header):
                        context=()
                        for r in rows:
                            if sems(r[3]): context=sems(r[3])
                            add(r[1],r[2],4.0,context,'professional',number)
                    elif width == 4 and 'ancillary' in header:
                        pos=0
                        for r in rows:
                            if r[0]: pos=0
                            if codes(r[1]):
                                add(r[1],r[2],3.0,(ROMANS[3+pos%4],),'ancillary',number); pos+=1
                    elif width == 4 and 'engineering science' in header:
                        for r in rows: add(r[0],r[1],None,sems(r[3]),'cross-listed',number)
                    elif width in (2,5):
                        # Ancillary tables may have a merged/misaligned name cell.
                        # Continuations start directly with a code (no header).
                        pos=0
                        if codes(rows[0][0]):
                            # infer sequence position from preceding row's code in the
                            # same stream; otherwise leave it unspecified.
                            c=codes(rows[0][0])[0]
                            if c[-3:].isdigit(): pos=(int(c[-3:])-101)%4
                        for r in rows:
                            if codes(r[0]):
                                add(r[0],' '.join(x for x in r[1:] if x),3.0,(ROMANS[3+pos%4],),'ancillary',number); pos+=1
            finally:
                page.close()
    # Cross-listed rows without a credit column are not guessed; another table
    # with explicit credits normally supplies the same course.
    for c, rows in uncredited.items():
        if c not in observations:
            observations[c].extend(rows)
    return observations


RANK = {'main': 0, 'summary': 1, 'professional': 2, 'ancillary': 3, 'cross-listed': 4}


def choose_curriculum(observations, existing=None):
    """Return one record per code and disclose conflicts in source credits.

    Existing is {code: {name, credits, semester}}. A credit conflict never
    silently changes a previously valid credit value in the academic master.
    """
    existing = existing or {}
    result, warnings = [], []
    for code, rows in sorted(observations.items()):
        credited = [r for r in rows if r['credits'] is not None]
        if not credited:
            warnings.append(f'{code}: no credit value in document; not imported.'); continue
        ordered = sorted(credited,key=lambda r:(RANK[r['source']],r['page']))
        chosen = ordered[0].copy(); old = existing.get(code)
        values = {r['credits'] for r in credited}
        if len(values)>1:
            if old and old['credits'] in values:
                chosen['credits']=old['credits']
            warnings.append(f'{code}: conflicting credits {", ".join(str(v) for v in sorted(values))}; using {chosen["credits"]:g}.')
        # Common subjects can be taught in different semesters or have different
        # titles across departments. Keep an existing semester if supported.
        possible = {s for r in credited for s in r['semesters']}
        preferred = chosen['semesters'][0] if chosen['semesters'] else ''
        semester = old['semester'] if old and old['semester'] in possible else (preferred or next((s for s in ROMANS if s in possible),''))
        # Select the corresponding actual title when the existing title matches
        # a source row (case/punctuation/spacing insensitive).
        def key(s): return re.sub(r'[^a-z0-9]+','',s.lower())
        if old:
            match=next((r for r in ordered if key(r['name'])==key(old['name'])),None)
            if match: chosen['name']=match['name']
        result.append(dict(code=code,name=chosen['name'],credits=chosen['credits'],semester=semester))
    return result,warnings
