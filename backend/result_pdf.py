"""PTU result PDF ingestion. Only entries matched to both database masters are retained.

The exam session identifies an attempt; PDF filename and the selected semester
are only fallback metadata, never overrides of a page's printed semester.
"""
import hashlib
import re
import sqlite3
import threading
from collections import Counter, defaultdict
from pathlib import Path

import pypdfium2 as pdfium

LOCK = threading.Lock()  # PDFium is not thread-safe; serialize result imports.
ROMAN = ('I','II','III','IV','V','VI','VII','VIII','IX','X')
MONTH = {m:i for i,m in enumerate(('JAN','FEB','MAR','APR','MAY','JUN','JUL','AUG','SEP','OCT','NOV','DEC'),1)}
POINTS = {'O':10,'A+':9,'A':8,'B+':7,'B':6,'C':5,'D':4,'F':0,'AB':0,'ABSENT':0,'E':0,'S':0,'Z':0,'P':0}
REG = r'(?:\d{9,10}|\d{2}[A-Z]{2,4}\d{3,4})'
CODE = r'[A-Z]{2,6}\d{2,4}'
# A word boundary after '+' would lose the suffix. Use a whitespace/end boundary.
PAIR = re.compile(rf'\b({CODE})\s*[-–—]\s*([A-Za-z]+\+?)(?=\s|$)',re.I)
ROW = re.compile(rf'^\s*\d+\s+({REG})\s+(.*?)\s*$',re.I)
REEVAL = re.compile(rf'\bPTU\s+B\.?\s*Tech\s+(?:(\S+)\s+)?({REG})\s+({CODE})\s+([A-Z]+\+?)\s*$',re.I)
DEPT = re.compile(r'\b(CE|CHE|CSE|ECE|EEE|EIE|IT|ME|MT|AI&DS|AIDS)\b',re.I)

class ImportProblem(ValueError):
    pass

def exam_key(value):
    m = re.search(r'\b(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Za-z]*\s*[-–/]?\s*(20\d{2})\b', value or '', re.I)
    return f'{m[2]}-{MONTH[m[1].upper()]:02d}' if m else ''

def exam_label(key):
    y,m=key.split('-'); return f'{list(MONTH)[int(m)-1].title()} - {y}'

def sem_value(value):
    value=(value or '').strip().upper()
    if value in ROMAN: return value
    if value.isdigit() and 1<=int(value)<=len(ROMAN): return ROMAN[int(value)-1]
    return ''

def parse_pdf(content, filename='', semester=None, mode='auto'):
    if len(content)>25*1024*1024 or not content.lstrip().startswith(b'%PDF-'):
        raise ImportProblem('Choose a valid PDF file (maximum 25 MB).')
    entries=[]; ignored=0; missing_text=0; detected=None; current_exam=''; current_sem=''; current_dept=''; current_btech=None
    doc=pdfium.PdfDocument(content)
    try:
        if not 1<=len(doc)<=400: raise ImportProblem('PDF must contain 1–400 pages.')
        for n in range(len(doc)):
            page=doc[n]
            try:
                tp=page.get_textpage()
                try: text=tp.get_text_range()
                finally: tp.close()
            finally: page.close()
            if not text.strip():
                missing_text+=1; continue
            is_reval=bool(re.search(r'Re\s*[- ]?\s*(?:evaluation|valuation)\s+Results',text,re.I))
            is_regular=bool(re.search(r'Semester\s+Provisional\s+Results',text,re.I))
            kind='reevaluation' if is_reval else 'regular' if is_regular else detected
            if kind and detected and kind!=detected: raise ImportProblem('Mixed regular and re-evaluation document. Upload them separately.')
            detected=kind or detected
            if not detected: continue
            if detected=='reevaluation':
                h=re.search(r'Re\s*[- ]?\s*(?:evaluation|valuation)\s+Results[^\r\n]*',text,re.I)
                if h: current_exam=exam_key(h.group()) or current_exam
            else:
                h=re.search(r'Year\s*:\s*([^\r\n]+)',text,re.I)
                if h: current_exam=exam_key(h[1]) or current_exam
                h=re.search(r'\b([IVX]+|[1-9]\d?)\s*Semester\s+Provisional',text,re.I)
                # Reset on a printed semester-less header; do not leak prior page metadata.
                if is_regular: current_sem=sem_value(h[1]) if h else ''
                h=re.search(r'Degree\s*&\s*Branch\s*([^\r\n]+)',text,re.I)
                if h:
                    current_btech=bool(re.search(r'\bB\.?\s*Tech\b',h[1],re.I))
                    d=DEPT.search(h[1]); current_dept=d[1].upper() if d else ''
            for line in text.splitlines():
                if detected=='reevaluation':
                    m=REEVAL.search(line)
                    if m:
                        dept,reg,code,grade=m.groups()
                        entries.append(dict(page=n+1,reg=reg.upper(),code=code.upper(),grade=grade.upper(),name='',dept=(dept or '').upper(),semester='',exam=current_exam,raw=line.strip()))
                    elif re.search(r'\bPTU\s+(?:B\.?\s*Tech|M\.?\s*Tech|MCA|MSc|PhD)\b',line,re.I):
                        if re.search(r'\bPTU\s+B\.?\s*Tech\b',line,re.I):
                            raise ImportProblem(f'Unrecognized B.Tech re-evaluation row on page {n+1}. No records written.')
                        ignored+=1
                    continue
                m=ROW.match(line)
                if not m: continue
                if current_btech is False: ignored+=1; continue
                if current_btech is not True: raise ImportProblem(f'Programme not identified on page {n+1}. No records written.')
                reg,tail=m.groups(); pairs=list(PAIR.finditer(tail)); name=tail[:pairs[0].start()].strip() if pairs else re.split(r'R\s*e\s*s\s*u\s*l\s*t\s*W\s*i\s*t\s*h\s*H\s*e\s*l\s*d|-{3,}',tail,flags=re.I)[0].strip()
                common=dict(page=n+1,reg=reg.upper(),name=name,dept=current_dept,semester=current_sem,exam=current_exam,raw=line.strip())
                if not pairs:
                    entries.append(dict(common,code='',grade='WITHHELD' if re.search(r'W\s*i\s*t\s*h\s*H\s*e\s*l\s*d',tail,re.I) else 'NO_GRADE'))
                else:
                    for pair in pairs: entries.append(dict(common,code=pair[1].upper(),grade=pair[2].upper()))
                    # Do not silently drop a malformed code/grade pair.
                    if len(re.findall(rf'\b{CODE}\s*[-–—]',tail,re.I))!=len(pairs):
                        raise ImportProblem(f'Incomplete subject grade on page {n+1}. No records written.')
        pages=len(doc)
    finally: doc.close()
    if missing_text: raise ImportProblem(f'{missing_text} page(s) contain no extractable text. Supply a searchable PDF.')
    if not entries or not detected: raise ImportProblem('No recognizable B.Tech result rows found.')
    if any(not e['exam'] for e in entries): raise ImportProblem('Examination month/year is missing. No records written.')
    if mode=='reevaluation' and detected!='reevaluation': raise ImportProblem('This is a regular result PDF. Use Upload Results instead.')
    if mode=='arrear' and detected!='regular': raise ImportProblem('This is a re-evaluation PDF, not an arrear result PDF.')
    return detected,entries,pages,ignored

DDL = '''CREATE TABLE IF NOT EXISTS result_pdf_entries (
    file_sha TEXT NOT NULL, entry_no INTEGER NOT NULL, filename TEXT NOT NULL,
    kind TEXT NOT NULL, page INTEGER NOT NULL, reg_no TEXT NOT NULL, student_name TEXT,
    department TEXT, subject_code TEXT, raw_grade TEXT, source_semester TEXT,
    exam_session TEXT NOT NULL, raw_text TEXT, status TEXT NOT NULL,
    batch_key TEXT, result_id INTEGER, detail TEXT, updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY(file_sha, entry_no))'''

def exam_sem(batch, exam):
    m=re.fullmatch(r'(20\d{2})-(20\d{2})',batch or '')
    if not m: return ''
    y,month=map(int,exam.split('-')); n=2*(y-int(m[1]))+(1 if month>=7 else 0)
    return ROMAN[n-1] if 1<=n<=len(ROMAN) else ''

def _new_sem(entry, student, prior, fallback):
    source=entry['semester']; inferred=exam_sem(student['batch'],entry['exam'])
    if prior and inferred: return inferred
    return source or (inferred if prior else '') or sem_value(fallback) or inferred

def _history(db, alias, student_id, subject_id, rows):
    # Only invoked when inserting an attempt. Preserve IDs and existing history flags.
    ordered=sorted(rows,key=lambda r:(exam_key(r['year']) or '9999-99',r['attempt'],r['id']))
    had=any(r['had_arrear'] or r['grade_point']==0 for r in rows) or len(rows)>1
    if any(r['attempt']!=i for i,r in enumerate(ordered,1)):
        for i,r in enumerate(ordered,1): db.execute(f'UPDATE {alias}.results SET attempt=? WHERE id=?',(-1000000-i,r['id']))
    for i,r in enumerate(ordered,1):
        if r['attempt']!=i or bool(r['had_arrear'])!=had or any(q['attempt']!=j for j,q in enumerate(ordered,1)):
            db.execute(f'UPDATE {alias}.results SET attempt=?,had_arrear=? WHERE id=?',(i,int(had),r['id']))

def import_pdf(content, filename, data_dir, semester=None, batch=None, mode='auto'):
    with LOCK:
        kind,entries,pages,ignored=parse_pdf(content,filename,semester,mode)
        sha=hashlib.sha256(content).hexdigest(); root=Path(data_dir)
        db=sqlite3.connect(root/'system.db',timeout=30,isolation_level=None); db.row_factory=sqlite3.Row
        stats=Counter(); warning_samples=[]
        try:
            db.execute('PRAGMA foreign_keys=ON'); db.execute('PRAGMA busy_timeout=30000')
            db.execute('ATTACH DATABASE ? AS subj',(str(root/'subjects.db'),))
            aliases={}
            for i,path in enumerate(sorted((root/'batches').glob('batch_*.db'))):
                alias=f'b{i}'; key=path.stem[6:]; db.execute(f'ATTACH DATABASE ? AS {alias}',(str(path),)); aliases[key]=alias
            db.execute('BEGIN IMMEDIATE'); db.execute(DDL)
            db.execute('CREATE INDEX IF NOT EXISTS ix_result_pdf_review ON result_pdf_entries(status,file_sha)')
            students=defaultdict(list); subjects={r['code'].upper():r for r in db.execute('SELECT * FROM subj.subjects')}
            attempts=defaultdict(list)
            for key,alias in aliases.items():
                for s in db.execute(f'SELECT id,reg_no,name,batch,department FROM {alias}.students'): students[s['reg_no'].upper()].append((key,alias,s))
                for r in db.execute(f'SELECT * FROM {alias}.results'): attempts[(key,r['student_id'],r['subject_id'])].append(dict(r))
            # Remove unmatched legacy audit rows from earlier importer versions. Never retain
            # full source lines: a single line can include subject codes absent from the master.
            for old in db.execute('SELECT file_sha,entry_no,reg_no,subject_code FROM result_pdf_entries').fetchall():
                if len(students.get(old['reg_no'].upper(),[]))!=1 or (old['subject_code'] or '').upper() not in subjects:
                    db.execute('DELETE FROM result_pdf_entries WHERE file_sha=? AND entry_no=?',(old['file_sha'],old['entry_no']))
            db.execute("DELETE FROM result_pdf_entries WHERE status IN ('pending_student','pending_subject','pending_attempt','ignored_missing_attempt','no_grade','withheld')")
            db.execute('UPDATE result_pdf_entries SET raw_text=NULL WHERE raw_text IS NOT NULL')
            # Duplicate source files may have different names; never rely on filename for re-evaluation matching.
            for ix,e in enumerate(entries):
                key=None; rid=None; detail=''; status=''; grade=e['grade']; code=e['code']; candidates=students.get(e['reg'],[])
                # The roster and Subject Master are the sole authorities. An unmatched entry
                # is counted in memory only and is never inserted into any database table.
                if len(candidates)!=1:
                    stats['ignored_student' if not candidates else 'ignored_ambiguous_student']+=1
                    continue
                if not code:
                    stats['ignored_no_grade']+=1
                    continue
                if code not in subjects:
                    stats['ignored_subject']+=1
                    continue
                key,alias,stu=candidates[0]
                sub=subjects[code]; aid=(key,stu['id'],sub['id']); prior=attempts[aid]
                same=[r for r in prior if exam_key(r['year'])==e['exam']]
                if kind=='reevaluation' and not same:
                    stats['ignored_missing_attempt']+=1
                    continue
                if grade=='NC' and kind=='reevaluation': status='no_change'
                elif grade not in POINTS: status='pending_grade'; detail='Unrecognized grade; verify university grading rules.'
                else:
                    gp=POINTS[grade]; stored=grade if gp else 'F'
                    if kind=='reevaluation':
                        if len(same)==1:
                            target=same[0]; rid=target['id']
                            if target['grade_point']==gp and target['grade']==stored: status='unchanged'
                            else:
                                had=int(bool(target['had_arrear']) or target['grade_point']==0 or gp==0)
                                db.execute(f'UPDATE {alias}.results SET grade=?,grade_point=?,had_arrear=? WHERE id=?',(stored,gp,had,rid))
                                target.update(grade=stored,grade_point=gp,had_arrear=had); status='updated'
                        else: status='pending_ambiguous'; detail='Multiple existing attempts in the same examination session; review before correction.'
                    else:
                        if same:
                            exact=[r for r in same if r['grade']==stored and r['grade_point']==gp]
                            target=exact[0] if len(exact)==1 else same[0] if len(same)==1 else None
                            if target:
                                rid=target['id']; status='unchanged' if target['grade']==stored and target['grade_point']==gp else 'retained_grade'; detail='' if status=='unchanged' else 'Existing grade retained (may already be re-evaluated); original grade archived.'
                            else: status='pending_ambiguous'; detail='Multiple existing attempts in this exam session; not duplicated or overwritten.'
                        else:
                            sem=_new_sem(e,stu,prior,semester)
                            if not sem: status='pending_semester'; detail='Semester missing; choose a fallback semester and retry.'
                            else:
                                att=max((r['attempt'] for r in prior),default=0)+1; had=int(gp==0 or bool(prior) or mode=='arrear')
                                cur=db.execute(f'INSERT INTO {alias}.results(student_id,subject_id,semester,year,grade,grade_point,batch,attempt,had_arrear) VALUES (?,?,?,?,?,?,?,?,?)',(stu['id'],sub['id'],sem,exam_label(e['exam']),stored,gp,stu['batch'] or key,att,had)); rid=cur.lastrowid
                                prior.append(dict(id=rid,student_id=stu['id'],subject_id=sub['id'],semester=sem,year=exam_label(e['exam']),grade=stored,grade_point=gp,batch=stu['batch'] or key,attempt=att,had_arrear=had))
                                _history(db,alias,stu['id'],sub['id'],prior)
                                # Refresh the small list after any chronological renumbering.
                                attempts[aid]=[dict(r) for r in db.execute(f'SELECT * FROM {alias}.results WHERE student_id=? AND subject_id=? ORDER BY attempt',(stu['id'],sub['id']))] if len(prior)>1 else prior
                                status='created'
                stats[status]+=1
                if status.startswith('ignored'): continue
                if status.startswith('pending') and len(warning_samples)<6: warning_samples.append(f"Page {e['page']}, {e['reg']}/{code or '—'}: {detail}")
                db.execute('''INSERT INTO result_pdf_entries(file_sha,entry_no,filename,kind,page,reg_no,student_name,department,subject_code,raw_grade,source_semester,exam_session,raw_text,status,batch_key,result_id,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(file_sha,entry_no) DO UPDATE SET status=excluded.status,batch_key=excluded.batch_key,result_id=excluded.result_id,detail=excluded.detail,updated_at=CURRENT_TIMESTAMP''',
                    (sha,ix,Path(filename).name,kind,e['page'],stu['reg_no'],stu['name'],stu['department'],code,grade,e['semester'],e['exam'],None,status,key,rid,detail))
            db.commit()
        except Exception:
            db.rollback(); raise
        finally: db.close()
        pending=sum(v for k,v in stats.items() if k.startswith('pending'))
        skipped=sum(v for k,v in stats.items() if k.startswith('ignored_'))
        warnings=[]
        if skipped: warnings.append(f'{skipped} entries ignored (not stored): '+', '.join(f'{k.removeprefix("ignored_")}={v}' for k,v in sorted(stats.items()) if k.startswith('ignored_'))+'.')
        if pending: warnings.append(f'{pending} source entries saved for review (not included in GPA): '+', '.join(f'{k.removeprefix("pending_")}={v}' for k,v in sorted(stats.items()) if k.startswith('pending'))+'.')
        if stats['retained_grade']: warnings.append(f"{stats['retained_grade']} existing grade(s) retained to avoid overwriting prior corrections or higher grades.")
        if ignored: warnings.append(f'{ignored} non-B.Tech student/result rows excluded (portal scope).')
        if batch: warnings.append('Batch selection is a hint only; records were matched to their actual roster batch, including shared exam PDFs.')
        warnings.extend(warning_samples)
        return dict(message=f'{kind.title()} PDF: {pages} pages, {len(entries)} entries. Created {stats["created"]}, updated {stats["updated"]}, unchanged {stats["unchanged"]+stats["no_change"]}, ignored {skipped}, pending review {pending}.',students_added=0,results_added=stats['created'] if kind=='regular' else stats['updated'],errors=[],warnings=warnings,import_type=kind,import_sha=sha,entries_processed=len(entries),pages_processed=pages,results_created=stats['created'],results_updated=stats['updated'],pending_review=pending,ignored_entries=skipped,counts=dict(stats))

def review_entries(data_dir, sha, offset=0, limit=100):
    with sqlite3.connect(Path(data_dir)/'system.db') as db:
        db.row_factory=sqlite3.Row; db.execute(DDL)
        where="file_sha=? AND (status LIKE 'pending_%' OR status IN ('withheld','no_grade','retained_grade'))"
        count=db.execute(f'SELECT count(*) FROM result_pdf_entries WHERE {where}',(sha,)).fetchone()[0]
        rows=[dict(r) for r in db.execute(f'SELECT page,reg_no,student_name,department,subject_code,raw_grade,source_semester,exam_session,status,detail FROM result_pdf_entries WHERE {where} ORDER BY entry_no LIMIT ? OFFSET ?',(sha,limit,offset))]
        return dict(total=count,offset=offset,entries=rows)
