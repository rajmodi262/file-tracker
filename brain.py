"""Decide how each file gets described, and describe it.

Cheap first: files inside a code project (libraries, JSON, assets) get a short automatic description that
points at the project's own AI summary. Only files people actually read - screenshots, photos, PDFs, Word,
PowerPoint, notes, sheets - go to the local AI. Identical copies are described once (content hash).
"""
import ctypes
import hashlib
import os
import time

import ai
import extract
import sensitive
from config import category, is_screenshot, never_read

PROJECT_MARKERS = ('.git', 'package.json', 'pyproject.toml', 'requirements.txt', 'pom.xml', 'Cargo.toml', 'setup.py', 'go.mod')
README = ('README.md', 'readme.md', 'README.txt', 'README.rst', 'README')
_project_cache = {}

KIND = {'Code': 'code file', 'Excel / Data': 'data file', 'Image': 'image', 'Text / Notes': 'text file',
        'Archive': 'archive', 'Installer / App': 'program file', 'Video': 'video', 'Audio': 'audio recording',
        'PDF': 'PDF', 'Word': 'Word document', 'PowerPoint': 'PowerPoint deck', 'Other': 'file'}


def find_project(folder):
    """Nearest folder above (or at) `folder` that looks like a code project, else None."""
    chain, d = [], folder
    while True:
        if d in _project_cache:
            root = _project_cache[d]
            break
        chain.append(d)
        if any(os.path.exists(os.path.join(d, m)) for m in PROJECT_MARKERS):
            root = d
            break
        parent = os.path.dirname(d)
        if parent == d:
            root = None
            break
        d = parent
    for c in chain:
        _project_cache[c] = root
    return root


def content_hash(path, size):
    h = hashlib.sha1(str(size).encode())
    with open(path, 'rb') as f:
        h.update(f.read(4 * 1024 * 1024))
    return h.hexdigest()


def project_summary(con, root, use_ai=True):
    """One AI summary per project, from its README (or package.json / pyproject)."""
    row = con.execute('SELECT name, summary FROM projects WHERE root=?', (root,)).fetchone()
    if row and (row[1] or not use_ai):
        return row
    if not use_ai:
        return os.path.basename(root), None
    name = os.path.basename(root)
    text = ''
    for f in README + ('package.json', 'pyproject.toml'):
        p = os.path.join(root, f)
        if os.path.isfile(p):
            text += extract.read_text(p, 3000) + '\n'
    try:
        listing = ', '.join(sorted(os.listdir(root))[:40])
    except OSError:
        listing = ''
    summary, keywords = None, None
    if ai.up():
        try:
            summary, keywords, _ = ai.describe(name, root, f'Code project. Top-level files: {listing}\n{text}')
        except Exception:
            pass
    con.execute('INSERT OR REPLACE INTO projects VALUES (?,?,?,?,?)', (root, name, summary, keywords, time.time()))
    con.commit()
    return name, summary


_siblings = {}


def same_kind_in_folder(con, folder, ext):
    """How many files with this extension sit in the same folder (lots = machine-generated data, logs, frames)."""
    key = (folder, ext)
    if key not in _siblings:
        if len(_siblings) > 50_000:
            _siblings.clear()
        _siblings[key] = con.execute('SELECT COUNT(*) FROM files WHERE folder=? AND lower(name) LIKE ?',
                                     (folder, '%' + ext)).fetchone()[0] if ext else 0
    return _siblings[key]


def is_bulk(cat, ext, siblings):
    """Dozens of same-type files in one folder are generated, not saved by hand. Documents never count."""
    if cat in ('PDF', 'Word', 'PowerPoint'):
        return False
    if cat == 'Image':
        return siblings > 200      # video frames / exports; a normal photo folder still gets described
    return siblings > 25 or (ext in ('.json', '.csv', '.log') and siblings > 5)


def needs_ai(name, folder, size, project, siblings=0):
    cat = category(name)
    ext = os.path.splitext(name)[1].lower()
    if cat in ('Video', 'Audio', 'Installer / App', 'Other') or size == 0 or ext in ('.parquet', '.db', '.sqlite', '.xml'):
        return False
    if is_screenshot(name, folder):
        return True
    if is_bulk(cat, ext, siblings):   # machine-generated data, logs, video frames
        return False
    if project:  # inside a code project only the documents are worth reading
        return cat in ('PDF', 'Word', 'PowerPoint')
    if cat == 'Image':
        return size > 15_000 and not name.lower().endswith(('.svg', '.ico', '.heic'))
    return True


def rule_text(name, folder, project, proj_name, proj_summary, siblings=0):
    kind = KIND[category(name)]
    ext = os.path.splitext(name)[1].lower()
    where = f'the {proj_name} project' if project else (os.path.basename(folder) or folder)
    if is_bulk(category(name), ext, siblings):
        s = f'One of {siblings:,} {ext} files in {os.path.basename(folder)} ({where})'
        if project and proj_summary:
            s += f' - {proj_summary}'
        return s, ', '.join(filter(None, [(proj_name or '').lower(), os.path.basename(folder).lower(), ext.strip('.')]))
    if project:
        s = f'{kind.capitalize()} ({ext or "no extension"}) in the {proj_name} project'
        if proj_summary:
            s += f' - {proj_summary}'
        return s, ', '.join(dict.fromkeys(filter(None, [proj_name.lower(), ext.strip('.'), category(name).lower()])))
    return (f'{kind.capitalize()} in {os.path.basename(folder) or folder}',
            ', '.join(filter(None, [os.path.basename(folder).lower(), ext.strip('.'), category(name).lower()])))


def process(con, path, use_ai=True, allow_vision=True):
    """Describe one file and store the result. Returns the status written.

    use_ai=False only sorts the file: done with a short automatic description, or 'ai-wait' for the AI pass.
    allow_vision=False leaves pictures without readable text as 'vision-wait' (done later in one batch,
    so the GPU doesn't keep swapping between the text and the vision model)."""
    row = con.execute('SELECT name, folder, size FROM files WHERE path=?', (path,)).fetchone()
    if not row:
        return None
    if not os.path.isfile(path):   # gone since the last scan; the next scan removes it from the list
        con.execute("UPDATE files SET ai_status='missing' WHERE path=?", (path,))
        return 'missing'
    name, folder, size = row
    project = find_project(folder)
    proj_name, proj_summary = (project_summary(con, project, use_ai) if project else (None, None))
    sib = same_kind_in_folder(con, folder, os.path.splitext(name)[1].lower())
    upd = dict(summary=None, keywords=None, ocr=None, ai_status='rule', ai_model=None, hash=None,
               project=project, embedding=None, sensitive=None)
    upd['summary'], upd['keywords'] = rule_text(name, folder, project, proj_name, proj_summary, sib)

    if never_read(path):
        upd['ai_status'] = 'never-read'
        upd['sensitive'] = ', '.join(sensitive.from_name(name))
    elif not needs_ai(name, folder, size, project, sib):
        upd['sensitive'] = sensitive.check_file(path, name, size)
    elif not use_ai or not ai.up():
        upd['ai_status'] = 'ai-wait'   # described properly in the AI pass (sensitive check happens there)
    else:
        try:
            h = content_hash(path, size)
            upd['hash'] = h
            hit = con.execute('SELECT summary, keywords, ocr, ai_model, embedding FROM content_cache WHERE hash=?', (h,)).fetchone()
            if hit:
                upd.update(summary=hit[0], keywords=hit[1], ocr=hit[2], ai_model=hit[3], embedding=hit[4], ai_status='cached')
                upd['sensitive'] = sensitive.check_file(path, name, size, hit[2] or '')
            else:
                c = extract.content(path)
                upd['sensitive'] = sensitive.check_file(path, name, size, ((c or {}).get('text') or '') + '\n' + ((c or {}).get('ocr') or ''))
                if c and c['image'] is not None and not allow_vision:
                    upd.update(ocr=c['ocr'], ai_status='vision-wait')
                else:
                    text = c['text'] if c else None
                    s, k, model = ai.describe(name, folder, text, c['image'] if c else None, proj_name)
                    emb = ai.embed_doc(f'{name}. {s}. {k}. {(c or {}).get("ocr") or ""}'[:1500])
                    upd.update(summary=s, keywords=k, ocr=c['ocr'] if c else None, ai_model=model, embedding=emb, ai_status='ai')
                    con.execute('INSERT OR REPLACE INTO content_cache VALUES (?,?,?,?,?,?)', (h, s, k, upd['ocr'], model, emb))
        except Exception as e:
            upd['ai_status'] = 'error'
            upd['ai_model'] = f'{type(e).__name__}: {e}'[:200]
    con.execute('''UPDATE files SET summary=?, keywords=?, ocr=?, ai_status=?, ai_model=?, ai_at=?, hash=?, project=?,
                   embedding=?, sensitive=coalesce(?, sensitive) WHERE path=?''',
                (upd['summary'], upd['keywords'], upd['ocr'], upd['ai_status'], upd['ai_model'], time.time(),
                 upd['hash'], upd['project'], upd['embedding'], upd['sensitive'], path))
    return upd['ai_status']   # caller commits (so bulk passes can commit in batches)


def summarise_projects(con, should_stop):
    """AI-summarise projects that have none yet, then refresh their files' automatic descriptions."""
    roots = [r for (r,) in con.execute('''SELECT DISTINCT f.project FROM files f LEFT JOIN projects p ON p.root=f.project
                                          WHERE f.project IS NOT NULL AND p.summary IS NULL''')]
    for root in roots:
        if should_stop():
            return False
        if not os.path.isdir(root):
            continue
        _, summary = project_summary(con, root, use_ai=True)
        if summary:
            paths = [p for (p,) in con.execute("SELECT path FROM files WHERE project=? AND ai_status='rule'", (root,))]
            for p in paths:
                process(con, p, use_ai=False)
            con.commit()
    return True


# ---- when is it OK to do the big one-time catch-up? only on charger and when you are not using the laptop
class _LII(ctypes.Structure):
    _fields_ = [('cbSize', ctypes.c_uint), ('dwTime', ctypes.c_uint)]


class _SPS(ctypes.Structure):
    _fields_ = [('ACLineStatus', ctypes.c_byte), ('BatteryFlag', ctypes.c_byte), ('BatteryLifePercent', ctypes.c_byte),
                ('SystemStatusFlag', ctypes.c_byte), ('BatteryLifeTime', ctypes.c_ulong), ('BatteryFullLifeTime', ctypes.c_ulong)]


def idle_seconds():
    lii = _LII(ctypes.sizeof(_LII), 0)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii))
    return (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000


def on_charger():
    s = _SPS()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s))
    return s.ACLineStatus != 0


def backfill_allowed(idle_needed=180):
    return on_charger() and idle_seconds() >= idle_needed
