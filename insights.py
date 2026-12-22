"""Phase 2: duplicates, look-alike pictures, versions, folder suggestions, unsaved work, disk history.

Nothing here moves or deletes on its own - it only fills tables. Moves happen when you approve them on the
search page (and can be undone); extra duplicate copies only go to the Recycle Bin when you press the button.
"""
import datetime as dt
import hashlib
import os
import re
import shutil
import subprocess
import time

import numpy as np

import brain
import sensitive
from config import HOME, category, is_screenshot, never_read

BACKED_UP = [r'D:\02_Documents', os.path.join(HOME, 'OneDrive'), 'G:\\']   # Google Drive backup + OneDrive
ORGANISED = ('d:\\01_projects', 'd:\\02_documents', 'd:\\03_study', 'd:\\04_media', 'c:\\raj\\0')
MESSY = ('\\05_downloads', '\\desktop', '\\_review_later', '\\06_review_later', '\\07_backups', '\\old_')


def _in(path, roots):
    low = path.lower()
    return any(low == r.lower().rstrip('\\') or low.startswith(r.lower().rstrip('\\') + '\\') for r in roots)


# ------------------------------------------------------------------ duplicates
def quick_hash(path, size):
    """Size + first and last 1 MB. For files up to 2 MB that's the whole file."""
    h = hashlib.sha1(str(size).encode())
    with open(path, 'rb') as f:
        h.update(f.read(1 << 20))
        if size > 2 << 20:
            f.seek(-(1 << 20), os.SEEK_END)
            h.update(f.read(1 << 20))
    return h.hexdigest()


def hash_candidates(con, should_stop=lambda: False):
    """Fingerprint files that share their exact size with another file (only those can be duplicates)."""
    rows = con.execute('''SELECT path, size FROM files WHERE dup_hash IS NULL AND size >= 10240 AND size IN
                          (SELECT size FROM files WHERE size >= 10240 GROUP BY size HAVING COUNT(*) > 1)''').fetchall()
    for i, (p, size) in enumerate(rows):
        if should_stop():
            break
        try:
            con.execute('UPDATE files SET dup_hash=? WHERE path=?', (quick_hash(p, size), p))
        except OSError:
            con.execute("UPDATE files SET dup_hash='' WHERE path=?", (p,))
        if i % 500 == 0:
            con.commit()
    con.commit()


_APP_DATA = re.compile(r'(?i)\\data\\db\\|\\journal\\|wiredtiger|\.wt$|\\mlruns\\|\.lock$|\\\.?(git|svn)\\')


def keep_score(path, modified):
    """Which copy to keep: one in an organised folder beats Downloads/Desktop/backups; then the newest."""
    low = path.lower()
    return (low.startswith(ORGANISED) and not any(m in low for m in MESSY), not any(m in low for m in MESSY), modified)


def build_duplicates(con):
    con.execute("DELETE FROM groups WHERE kind='dup'")
    gid = 0
    for (h,) in con.execute('''SELECT dup_hash FROM files WHERE dup_hash IS NOT NULL AND dup_hash != ''
                               GROUP BY dup_hash HAVING COUNT(*) > 1''').fetchall():
        members = con.execute('SELECT path, modified, project FROM files WHERE dup_hash=?', (h,)).fetchall()
        if all(m[2] for m in members):   # copies that only live inside code projects: build output, not your files
            continue
        if any(_APP_DATA.search(m[0]) for m in members) or any(never_read(m[0]) for m in members):
            continue                     # a database's own files (MongoDB journal etc.) must never be touched
        gid += 1
        best = max(members, key=lambda m: keep_score(m[0], m[1]))[0]
        con.executemany('INSERT INTO groups VALUES (?,?,?,?,?)',
                        [('dup', gid, m[0], int(m[0] == best), 'inside a project' if m[2] else '') for m in members])
    con.commit()
    return gid


# ------------------------------------------------------------------ look-alike pictures
def dhash(path):
    from PIL import Image
    with Image.open(path) as im:
        im = im.convert('L').resize((9, 8), Image.BILINEAR)
        px = np.asarray(im, dtype=np.int16)
    bits = (px[:, 1:] > px[:, :-1]).flatten()
    return '%016x' % int(''.join('1' if b else '0' for b in bits), 2)


def fingerprint_images(con, should_stop=lambda: False):
    rows = con.execute('''SELECT path, name, folder, size FROM files WHERE phash IS NULL AND size > 15000 AND
                          (lower(name) LIKE '%.png' OR lower(name) LIKE '%.jpg' OR lower(name) LIKE '%.jpeg' OR lower(name) LIKE '%.webp')''').fetchall()
    for i, (p, name, folder, size) in enumerate(rows):
        if should_stop():
            break
        sib = brain.same_kind_in_folder(con, folder, os.path.splitext(name)[1].lower())
        try:
            val = '' if sib > 200 else dhash(p)   # video frames / exports: skip
        except Exception:
            val = ''
        con.execute('UPDATE files SET phash=? WHERE path=?', (val, p))
        if i % 300 == 0:
            con.commit()
    con.commit()


_POP = np.array([bin(i).count('1') for i in range(256)], dtype=np.uint8)


def build_lookalikes(con, max_bits=5):
    """Pictures whose fingerprints differ by <= max_bits of 64 (resized, recompressed, near-identical screenshots)."""
    con.execute("DELETE FROM groups WHERE kind='look'")
    rows = con.execute("""SELECT path, phash, dup_hash, modified FROM files WHERE phash IS NOT NULL AND phash != ''""").fetchall()
    if len(rows) < 2:
        con.commit()
        return 0
    v = np.array([int(r[1], 16) for r in rows], dtype=np.uint64).view(np.uint8).reshape(-1, 8)
    parent = list(range(len(rows)))

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    for i in range(len(rows) - 1):
        d = _POP[np.bitwise_xor(v[i + 1:], v[i])].sum(axis=1)
        for j in np.nonzero(d <= max_bits)[0]:
            a, b = find(i), find(i + 1 + int(j))
            if a != b:
                parent[b] = a
    clusters = {}
    for i in range(len(rows)):
        clusters.setdefault(find(i), []).append(i)
    gid = 0
    for members in clusters.values():
        # skip groups that are just exact duplicates of each other (already in the duplicates list)
        if len(members) < 2 or len({rows[m][2] for m in members}) == 1 and rows[members[0]][2]:
            continue
        gid += 1
        best = max(members, key=lambda m: keep_score(rows[m][0], rows[m][3]))
        con.executemany('INSERT INTO groups VALUES (?,?,?,?,?)',
                        [('look', gid, rows[m][0], int(m == best), '') for m in members])
    con.commit()
    return gid


# ------------------------------------------------------------------ versions
_NOISE = re.compile(r'\((\d+)\)|\bcopy\b|\bfinal\b|\bupdated?\b|\bnew\b|\blatest\b|\bv\d+(\.\d+)?\b|\b\d{4}[-_.]\d{2}[-_.]\d{2}\b|'
                    r'\b\d{8}\b|\b(draft|edited|revised|old)\b', re.I)


def version_key(name):
    stem, ext = os.path.splitext(name.lower())
    s = _NOISE.sub(' ', stem.replace('_', ' ').replace('-', ' '))
    s = re.sub(r'[^a-z0-9]+', ' ', s).strip()
    s = re.sub(r'(\s\d{1,2})+$', '', s).strip()
    return s, ext


_GENERIC = {'readme', 'index', 'main', 'notes', 'note', 'requirements', 'license', 'changelog', 'todo', 'output', 'outputs',
             'report', 'document', 'untitled', 'test', 'data', 'sample', 'example', 'template', 'summary', 'instructions',
             'implementation plan', 'plan', 'context', 'agents', 'claude', 'setup', 'install', 'contributing', 'book', 'sheet',
             'unit', 'chapter', 'lecture', 'assignment', 'lab', 'experiment', 'question', 'answer', 'final'}


def build_versions(con):
    """Several saves of the same document under slightly different names; the newest is marked."""
    con.execute("DELETE FROM groups WHERE kind='version'")
    fams = {}
    for path, name, modified, project, dh in con.execute(
            "SELECT path, name, modified, project, dup_hash FROM files WHERE project IS NULL"):
        cat = category(name)
        if cat not in ('PDF', 'Word', 'PowerPoint', 'Excel / Data', 'Text / Notes') or name.lower().endswith(('.json', '.xml', '.log', '.csv')):
            continue
        key, ext = version_key(name)
        if re.search(r'\bresume\b|\bcv\b', key) and cat in ('PDF', 'Word'):
            key = 'your resumes'   # all resume versions together, whatever they're called
        elif len(key) < 4 or key in _GENERIC:
            continue
        fams.setdefault((key, cat), []).append((path, modified, dh))
    gid = 0
    for (key, cat), members in fams.items():
        if len(members) < 2 or len({m[2] or m[0] for m in members}) < 2:
            continue
        gid += 1
        newest = max(members, key=lambda m: m[1])[0]
        con.executemany('INSERT INTO groups VALUES (?,?,?,?,?)',
                        [('version', gid, m[0], int(m[0] == newest), key) for m in members])
    con.commit()
    return gid


# ------------------------------------------------------------------ suggested folders
LANDING = [os.path.join(HOME, 'Desktop'), HOME, 'D:\\', r'D:\05_Downloads', r'D:\05_Downloads\PDFs', r'D:\05_Downloads\Word',
           r'D:\05_Downloads\Slides', r'D:\05_Downloads\Images', r'D:\05_Downloads\Code-Data', r'D:\05_Downloads\_Unsorted',
           r'D:\05_Downloads\Audio-Video', r'D:\05_Downloads\Archives', r'D:\05_Downloads\Installers']
SUBJECTS = {
    'BDT': ('big data', 'bdt', 'hadoop', 'hive', 'hdfs', 'spark', 'mongodb', 'hbase', 'cloudera', 'pig', 'mapreduce', 'couchdb', 'nosql'),
    'DCC': ('dcc', 'cloud computing', 'distributed', 'rpc', 'azure', 'vmware', 'aws', 'virtuali'),
    'NCS': ('ncs', 'network security', 'cryptograph', 'cipher', 'firewall', 'tcp', 'udp', 'socket', 'wireshark'),
    'GEN AI': ('gen ai', 'genai', 'generative ai', 'langflow', 'langchain', 'llm', 'rag', 'prompt engineering'),
}
ACADEMIC = ('assignment', 'lab ', 'lab-', 'lab_', 'experiment', 'practical', 'cca', 'lecture', 'unit ', 'syllabus', 'viva',
            'exam', 'question bank', 'submission', 'course', 'semester')


def suggest(path, name, folder, summary, keywords, ocr):
    """(destination folder, reason) or (None, None)."""
    text = f'{name} {summary or ""} {keywords or ""}'.lower()
    low_name = name.lower()
    cat = category(name)
    if re.search(r'resume|\bcv\b|curriculum vitae', low_name) or (cat in ('PDF', 'Word') and re.match(r'_*raj[_ ]?modi', low_name)
                                                                    and 'resume' in text):
        return r'D:\02_Documents\RESUMES', 'resume'
    if cat in ('PDF', 'Word') and not re.search(r'\breport\b|feedback|certificate|offer letter', text) and \
            re.search(r'\bjd\b|job description|hiring|eligibility criteria|\bnotice\b.*\bbatch\b|stipend|roles? (and|&) responsibilit', text):
        return r'D:\02_Documents\Career\Job Descriptions', 'job description / company notice'
    if is_screenshot(name, folder):
        return r'D:\04_Media\Screenshots', 'screenshot'
    if any(a in text for a in ACADEMIC) or re.search(r'\blab\b', text):
        for subj, words in SUBJECTS.items():
            if any(w in text for w in words):
                return rf'D:\03_Study\Final Year\{subj}', f'{subj} study material'
    if cat == 'Image' and re.match(r'(win|img|dsc|pxl)_?\d', low_name):
        return r'D:\04_Media\Pictures\Camera', 'camera photo'
    if cat == 'Video':
        return r'D:\04_Media\Videos', 'video'
    if cat == 'Installer / App' and folder.lower() == os.path.join(HOME, 'Desktop').lower():
        return r'D:\05_Downloads\Installers', 'installer'
    return None, None


def build_suggestions(con):
    con.execute('UPDATE files SET suggest=NULL, suggest_why=NULL WHERE suggest IS NOT NULL')
    n = 0
    landing = [l.lower() for l in LANDING]
    for path, name, folder, summary, keywords, ocr in con.execute(
            'SELECT path, name, folder, summary, keywords, ocr FROM files').fetchall():
        if folder.lower() not in landing:
            continue
        dest, why = suggest(path, name, folder, summary, keywords, ocr)
        if dest and dest.lower() != folder.lower():
            con.execute('UPDATE files SET suggest=?, suggest_why=? WHERE path=?', (dest, why, path))
            n += 1
    con.commit()
    return n


def move_file(con, path, why='approved suggestion'):
    """Move one file to its suggested folder. Logged in the moves table so it can be undone."""
    row = con.execute('SELECT suggest FROM files WHERE path=?', (path,)).fetchone()
    if not row or not row[0] or not os.path.isfile(path):
        raise ValueError('no suggestion for this file')
    os.makedirs(row[0], exist_ok=True)
    base, ext = os.path.splitext(os.path.basename(path))
    dst, k = os.path.join(row[0], base + ext), 2
    while os.path.exists(dst):   # never overwrite
        dst, k = os.path.join(row[0], f'{base} ({k}){ext}'), k + 1
    shutil.move(path, dst)
    con.execute('INSERT INTO moves (at, src, dst, why) VALUES (?,?,?,?)', (time.time(), path, dst, why))
    con.execute('UPDATE files SET suggest=NULL WHERE path=?', (path,))
    con.commit()
    return dst


def undo_move(con, move_id):
    src, dst = con.execute('SELECT src, dst FROM moves WHERE id=? AND undone IS NULL', (move_id,)).fetchone()
    if os.path.exists(src):
        raise ValueError('a file already exists at the original place')
    os.makedirs(os.path.dirname(src), exist_ok=True)
    shutil.move(dst, src)
    con.execute('UPDATE moves SET undone=? WHERE id=?', (time.time(), move_id))
    con.commit()
    return src


def recycle(path):
    """Send to the Recycle Bin (recoverable), never a permanent delete."""
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [('hwnd', wintypes.HWND), ('wFunc', wintypes.UINT), ('pFrom', wintypes.LPCWSTR), ('pTo', wintypes.LPCWSTR),
                    ('fFlags', ctypes.c_ushort), ('fAnyOperationsAborted', wintypes.BOOL), ('hNameMappings', ctypes.c_void_p),
                    ('lpszProgressTitle', wintypes.LPCWSTR)]
    op = SHFILEOPSTRUCTW(None, 3, path + '\0', None, 0x0040 | 0x0010 | 0x0004 | 0x0400, False, None, None)  # FO_DELETE + ALLOWUNDO
    if ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op)) != 0 or os.path.exists(path):
        raise OSError('could not move to Recycle Bin')


# ------------------------------------------------------------------ unsaved work
def _git(root, *args):
    r = subprocess.run(['git', '-C', root, *args], capture_output=True, text=True, timeout=60,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    return r.stdout if r.returncode == 0 else None


def check_repos(con):
    roots = {r for (r,) in con.execute('SELECT DISTINCT project FROM files WHERE project IS NOT NULL')}
    con.execute('DELETE FROM repos')
    for root in sorted(roots):
        if not os.path.isdir(os.path.join(root, '.git')) or never_read(root):
            continue
        status = _git(root, 'status', '--porcelain')
        if status is None:
            continue
        changed = [l[3:].strip().strip('"') for l in status.splitlines() if l.strip()]
        oldest = None
        for rel in changed[:300]:
            p = os.path.join(root, rel.split(' -> ')[-1])
            try:
                m = os.path.getmtime(p)
                oldest = m if oldest is None else min(oldest, m)
            except OSError:
                pass
        unpushed = len((_git(root, 'log', '--branches', '--not', '--remotes', '--oneline') or '').splitlines())
        remote = bool((_git(root, 'remote') or '').strip())
        branch = (_git(root, 'branch', '--show-current') or '').strip()
        con.execute('INSERT INTO repos VALUES (?,?,?,?,?,?,?)', (root, len(changed), oldest, unpushed, int(remote), branch, time.time()))
    con.commit()


def unsaved_report(con):
    """Repos at risk + important files that exist only on this laptop."""
    now = time.time()
    repos = []
    for root, changes, oldest, unpushed, remote, branch, _ in con.execute('SELECT * FROM repos ORDER BY changes DESC'):
        days = (now - oldest) / 86400 if oldest else 0
        problems = []
        if not remote:
            problems.append('no GitHub/remote - exists only on this laptop')
        if changes:
            problems.append(f'{changes} uncommitted changes' + (f', oldest {days:.0f} days old' if days >= 1 else ''))
        if unpushed:
            problems.append(f'{unpushed} commits not pushed')
        if problems:
            level = 'high' if (not remote or unpushed or days >= 3) else 'medium'
            repos.append({'root': root, 'name': os.path.basename(root), 'branch': branch, 'problems': problems, 'level': level,
                          'changes': changes, 'days': round(days, 1), 'unpushed': unpushed, 'remote': bool(remote)})
    # documents outside Google Drive backup / OneDrive and not inside a pushed git repo
    safe_repos = {r for (r,) in con.execute('SELECT root FROM repos WHERE has_remote=1 AND changes=0 AND unpushed=0')}
    by_folder = {}
    for path, name, folder, size, project in con.execute('SELECT path, name, folder, size, project FROM files'):
        if category(name) not in ('PDF', 'Word', 'PowerPoint') and not (category(name) == 'Excel / Data' and name.lower().endswith(('.xlsx', '.xls'))):
            continue
        if _in(path, BACKED_UP) or (project and project in safe_repos):
            continue
        parts = folder.split('\\')
        key = '\\'.join(parts[:3]) if len(parts) > 2 else folder
        n, b = by_folder.get(key, (0, 0))
        by_folder[key] = (n + 1, b + size)
    local_only = [{'folder': k, 'files': n, 'mb': round(b / 1048576, 1)} for k, (n, b) in sorted(by_folder.items(), key=lambda x: -x[1][0])]
    return {'repos': repos, 'local_only': local_only, 'backed_up_roots': BACKED_UP}


# ------------------------------------------------------------------ sensitive backfill + disk history
def sensitive_pass(con, limit=2000):
    """Check files sorted before the detector existed (no AI needed). Returns how many were checked."""
    rows = con.execute("""SELECT path, name, size, ocr, ai_status FROM files WHERE sensitive IS NULL
                          AND ai_status IN ('rule','ai','cached','never-read') LIMIT ?""", (limit,)).fetchall()
    for path, name, size, ocr, status in rows:
        if status == 'never-read':
            val = ', '.join(sensitive.from_name(name))
        elif ocr:
            val = sensitive.check_file(path, name, size, ocr)
        elif status in ('ai', 'cached') and os.path.isfile(path):
            try:
                import extract
                c = extract.content(path) if category(name) != 'Image' else None
                val = sensitive.check_file(path, name, size, (c or {}).get('text') or '')
            except Exception:
                val = sensitive.check_file(path, name, size)
        else:
            val = sensitive.check_file(path, name, size) if os.path.isfile(path) else ''
        con.execute('UPDATE files SET sensitive=? WHERE path=?', (val, path))
    con.commit()
    return len(rows)


def snapshot_disk(con):
    day = dt.date.today().isoformat()
    for d in ('C:\\', 'D:\\'):
        u = shutil.disk_usage(d)
        con.execute('INSERT OR REPLACE INTO disk_history VALUES (?,?,?,?)', (day, d[0], u.free, u.total))
    month = day[:7]
    if not con.execute('SELECT 1 FROM folder_sizes WHERE month=? LIMIT 1', (month,)).fetchone():
        sizes = {}
        for folder, size in con.execute('SELECT folder, size FROM files'):
            parts = folder.split('\\')
            key = '\\'.join(parts[:3]) if len(parts) > 2 else folder
            n, b = sizes.get(key, (0, 0))
            sizes[key] = (n + 1, b + size)
        con.executemany('INSERT INTO folder_sizes VALUES (?,?,?,?)', [(month, k, b, n) for k, (n, b) in sizes.items()])
    con.commit()


def run_all(con, should_stop=lambda: False, log=print):
    t = time.time()
    snapshot_disk(con)
    hash_candidates(con, should_stop)
    fingerprint_images(con, should_stop)
    n_dup = build_duplicates(con)
    n_look = build_lookalikes(con)
    n_ver = build_versions(con)
    n_sug = build_suggestions(con)
    check_repos(con)
    from store import meta_set
    meta_set(con, 'insights_at', time.time())
    con.commit()
    log(f'insights: {n_dup} duplicate groups, {n_look} look-alike groups, {n_ver} version groups, {n_sug} suggestions '
        f'({time.time() - t:.0f}s)')
