"""
File Tracker - records every file you have on C: and D: in an Excel file on your Desktop.

Full scan every 12 hours (Windows Task Scheduler task "Raj File Tracker"); the live service (service.py) keeps it
up to date in between. Each full scan:
  1. scans C: and D: (your files - not Windows, installed programs, app caches or code libraries)
  2. remembers every file in file_tracker.db (next to this script), so it knows what is new
  3. writes  Desktop\\File Tracker.xlsx  with sheets:
       Summary          - totals, what changed since the last run
       New & Changed    - files that appeared or were edited since the last run (clickable links)
       Screenshots      - every screenshot, newest first
       All Files        - every file, with its AI summary and keywords, filters on every column
       Deleted          - files that disappeared in the last 30 days

Run by hand any time:  python "C:\\Raj\\05_Software\\File Tracker\\file_tracker.py"
"""
import datetime as dt
import os
import sys
import time
import winreg

import xlsxwriter

from config import DRIVES, HERE, LOG, CATEGORIES, category, is_screenshot, skip_dir, skip_file
import store


def log(msg):
    line = f'{dt.datetime.now():%Y-%m-%d %H:%M:%S}  {msg}'
    print(line)
    with open(LOG, 'a', encoding='utf-8') as f:
        f.write(line + '\n')


def desktop():
    try:
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r'Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders')
        return os.path.expandvars(winreg.QueryValueEx(k, 'Desktop')[0])
    except OSError:
        return os.path.join(os.path.expanduser('~'), 'Desktop')


def scan():
    """Yield (path, name, folder, size, created, modified) for every file outside the skipped folders."""
    for root in DRIVES:
        if not os.path.exists(root):
            continue
        stack = [root]
        while stack:
            d = stack.pop()
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if not skip_dir(e.path, e.name):
                                stack.append(e.path)
                        elif e.is_file(follow_symlinks=False) and not skip_file(e.name):
                            st = e.stat(follow_symlinks=False)
                            yield e.path, e.name, d, st.st_size, st.st_ctime, st.st_mtime
                    except OSError:
                        pass


def update_db(now):
    con = store.connect()
    first_run = con.execute('SELECT COUNT(*) FROM runs').fetchone()[0] == 0
    old = {p: m for p, m in con.execute('SELECT path, modified FROM files')}
    new = changed = 0
    rows = []
    for path, name, folder, size, created, modified in scan():
        prev = old.pop(path, None)
        if prev is None:
            status = 'Existing (first scan)' if first_run else 'New'
            new += 0 if first_run else 1
        elif abs(prev - modified) > 1:
            status, changed = 'Modified', changed + 1
        else:
            status = ''
        rows.append((path, name, folder, size, created, modified, now, status, now))
        if len(rows) >= 20000:
            con.executemany(store.UPSERT, rows)
            rows.clear()
    con.executemany(store.UPSERT, rows)
    # whatever was not seen this run has been deleted / moved away
    gone = list(old)
    for i in range(0, len(gone), 900):
        mark_deleted(con, gone[i:i + 900], now)
    con.execute('DELETE FROM deleted WHERE deleted_on < ?', (now - 30 * 86400,))
    total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    con.commit()
    return con, first_run, total, new, changed, len(gone)


def mark_deleted(con, paths, now):
    q = ','.join('?' * len(paths))
    con.execute(f'INSERT INTO deleted SELECT path, name, folder, size, modified, first_seen, ? FROM files WHERE path IN ({q})', [now] + list(paths))
    con.execute(f'DELETE FROM files WHERE path IN ({q})', list(paths))


def ts(x):
    return dt.datetime.fromtimestamp(x) if x else None


def file_row(r):
    path, name, folder, size, created, modified, first_seen, status, summary, keywords = r
    ext = os.path.splitext(name)[1].lower()
    parts = folder.split('\\')
    top = '\\'.join(parts[:2]) if len(parts) > 1 and parts[1] else folder
    return [name, summary or '', keywords or '', category(name), ext or '(none)', round(size / 1048576, 3),
            ts(created), ts(modified), ts(first_seen), status or '', 'Yes' if is_screenshot(name, folder) else 'No',
            path[0] + ':', top, folder, path]


HEAD = ['File Name', 'Summary (AI)', 'Keywords', 'Type', 'Extension', 'Size (MB)', 'Created', 'Last Modified',
        'First Seen by Tracker', 'Status', 'Screenshot?', 'Drive', 'Top Folder', 'Folder', 'Full Path']
WIDTH = [42, 70, 30, 14, 10, 10, 18, 18, 18, 20, 11, 7, 28, 60, 90]
DATES = ('Created', 'Last Modified', 'First Seen by Tracker')
COLS = 'path, name, folder, size, created, modified, first_seen, status, summary, keywords'


def write_sheet(wb, f, title, query, con, links=False, limit=None):
    ws = wb.add_worksheet(title)
    for c, (h, w) in enumerate(zip(HEAD, WIDTH)):
        ws.write(0, c, h, f['head'])
        ws.set_column(c, c, w, f['date'] if h in DATES else None)
    n = 0
    for r in con.execute(query):
        n += 1
        for c, v in enumerate(file_row(r)):
            if v is None or v == '':
                continue
            if isinstance(v, dt.datetime):
                ws.write_datetime(n, c, v, f['date'])
            elif links and c == len(HEAD) - 1 and n < 65000:
                ws.write_url(n, c, 'file:///' + v.replace('\\', '/'), f['link'], v)
            else:
                ws.write(n, c, v)
        if limit and n >= limit:
            break
    ws.autofilter(0, 0, max(n, 1), len(HEAD) - 1)
    ws.freeze_panes(1, 1)
    return n


def last_run(con):
    r = con.execute('SELECT run, files, new, changed, deleted, seconds FROM runs ORDER BY run DESC LIMIT 1').fetchone()
    return r or (time.time(), 0, 0, 0, 0, 0)


def simple_sheet(wb, f, title, head, widths, rows, link_col=None):
    ws = wb.add_worksheet(title)
    for c, (h, w) in enumerate(zip(head, widths)):
        ws.write(0, c, h, f['head'])
        ws.set_column(c, c, w)
    n = 0
    for n, row in enumerate(rows, start=1):
        for c, v in enumerate(row):
            if v is None or v == '':
                continue
            if isinstance(v, dt.datetime):
                ws.write_datetime(n, c, v, f['date'])
            elif c == link_col and n < 65000:
                ws.write_url(n, c, 'file:///' + str(v).replace('\\', '/'), f['link'], str(v))
            else:
                ws.write(n, c, v)
    ws.autofilter(0, 0, max(n, 1), len(head) - 1)
    ws.freeze_panes(1, 1)


def write_phase2_sheets(wb, f, con):
    import insights
    grp = lambda kind: con.execute('''SELECT g.gid, CASE g.keep WHEN 1 THEN 'keep' ELSE 'extra copy' END, f.name,
                                      round(f.size/1048576.0, 3), f.modified, g.note, f.path FROM groups g JOIN files f ON f.path=g.path
                                      WHERE g.kind=? ORDER BY g.gid, g.keep DESC''', (kind,))
    simple_sheet(wb, f, 'Duplicates', ['Group', 'Keep?', 'File Name', 'Size (MB)', 'Last Modified', 'Note', 'Full Path'],
                 [8, 11, 42, 10, 18, 18, 90], ((g, k, n, s, ts(m), note, p) for g, k, n, s, m, note, p in grp('dup')), link_col=6)
    simple_sheet(wb, f, 'Versions', ['Group', 'Newest?', 'File Name', 'Size (MB)', 'Last Modified', 'Document', 'Full Path'],
                 [8, 11, 42, 10, 18, 30, 90],
                 ((g, 'newest' if k == 'keep' else '', n, s, ts(m), note, p) for g, k, n, s, m, note, p in grp('version')), link_col=6)
    simple_sheet(wb, f, 'Suggested Moves', ['File Name', 'Why', 'Suggested Folder', 'Now In', 'Summary (AI)', 'Full Path'],
                 [42, 26, 42, 40, 60, 90],
                 con.execute('SELECT name, suggest_why, suggest, folder, summary, path FROM files WHERE suggest IS NOT NULL ORDER BY suggest'),
                 link_col=5)
    simple_sheet(wb, f, 'Private Info', ['File Name', 'Contains (kind only)', 'Last Modified', 'Summary (AI)', 'Full Path'],
                 [42, 30, 18, 60, 90],
                 ((n, k, ts(m), s, p) for n, k, m, s, p in con.execute(
                     "SELECT name, sensitive, modified, summary, path FROM files WHERE sensitive != '' ORDER BY modified DESC")),
                 link_col=4)
    un = insights.unsaved_report(con)
    simple_sheet(wb, f, 'Unsaved Work', ['Project / Folder', 'Risk', 'Problem', 'Path'], [30, 10, 70, 70],
                 [(r['name'], r['level'], '; '.join(r['problems']), r['root']) for r in un['repos']]
                 + [(os.path.basename(l['folder']) or l['folder'], 'backup', f"{l['files']} documents ({l['mb']} MB) not in Google Drive backup or OneDrive", l['folder'])
                    for l in un['local_only']])


def write_excel(con, fallback=True):
    """Build Desktop\\File Tracker.xlsx from the database. With fallback=False a locked file raises PermissionError."""
    run, _, new, changed, deleted, secs = last_run(con)
    first_run = con.execute('SELECT COUNT(*) FROM runs').fetchone()[0] <= 1
    now = dt.datetime.now().replace(microsecond=0)
    total = con.execute('SELECT COUNT(*) FROM files').fetchone()[0]
    ai_done, ai_rule = con.execute("SELECT SUM(ai_status IN ('ai','cached')), SUM(ai_status='rule') FROM files").fetchone()
    out = os.path.join(desktop(), 'File Tracker.xlsx')
    tmp = os.path.join(HERE, f'File Tracker.{os.getpid()}.tmp.xlsx')   # per process: the live service and the 12-hour scan may overlap
    wb = xlsxwriter.Workbook(tmp, {'constant_memory': True, 'strings_to_urls': False})
    f = {'head': wb.add_format({'bold': True, 'bg_color': '#1F4E78', 'font_color': 'white', 'border': 1}),
         'date': wb.add_format({'num_format': 'dd-mmm-yyyy hh:mm'}),
         'link': wb.add_format({'font_color': '#0563C1', 'underline': 1}),
         'title': wb.add_format({'bold': True, 'font_size': 16}),
         'bold': wb.add_format({'bold': True}),
         'num': wb.add_format({'num_format': '#,##0'}),
         'gb': wb.add_format({'num_format': '0.00'})}

    s = wb.add_worksheet('Summary')
    s.set_column(0, 0, 44); s.set_column(1, 3, 16)
    s.write(0, 0, 'File Tracker', f['title'])
    info = [('Last updated', now.strftime('%d-%b-%Y %I:%M %p')), ('Files tracked', total),
            ('New since last full scan', 'first scan - everything recorded' if first_run else new),
            ('Modified since last full scan', changed), ('Deleted / moved since last full scan', deleted),
            ('AI summaries written', ai_done or 0), ('Short automatic descriptions', ai_rule or 0),
            ('Duplicate groups (see Duplicates sheet)', con.execute("SELECT COUNT(DISTINCT gid) FROM groups WHERE kind='dup'").fetchone()[0]),
            ('Files with private info (kind only)', con.execute("SELECT COUNT(*) FROM files WHERE sensitive != ''").fetchone()[0]),
            ('Folder suggestions waiting', con.execute('SELECT COUNT(*) FROM files WHERE suggest IS NOT NULL').fetchone()[0]),
            ('Updates', 'live (within a minute) + full scan every 12 hours'),
            ('Search page', 'http://localhost:8765'),
            ('Not included', 'Windows, Program Files, AppData, D:\\06_Software, VS Code, Chrome profile, hidden "." folders, '
                             'node_modules, venv, caches')]
    for i, (k, v) in enumerate(info, start=2):
        s.write(i, 0, k, f['bold']); s.write(i, 1, v, f['num'] if isinstance(v, int) else None)
    r = len(info) + 4
    s.write_row(r, 0, ['Files by type', 'Files', 'Size (GB)'], f['head'])
    by_type = {}
    for name, size in con.execute('SELECT name, size FROM files'):
        cat = category(name)
        n, b = by_type.get(cat, (0, 0)); by_type[cat] = (n + 1, b + size)
    for cat, (n, b) in sorted(by_type.items(), key=lambda x: -x[1][1]):
        r += 1; s.write(r, 0, cat); s.write(r, 1, n, f['num']); s.write(r, 2, b / 2**30, f['gb'])
    r += 2
    s.write_row(r, 0, ['Recent full scans', 'Files', 'New', 'Deleted'], f['head'])
    for run_at, files, nw, dl in con.execute('SELECT run, files, new, deleted FROM runs ORDER BY run DESC LIMIT 15'):
        r += 1; s.write(r, 0, ts(run_at).strftime('%d-%b-%Y %I:%M %p')); s.write(r, 1, files, f['num']); s.write(r, 2, nw); s.write(r, 3, dl)

    write_sheet(wb, f, 'New & Changed', f"SELECT {COLS} FROM files WHERE status IN ('New','Modified') ORDER BY modified DESC", con, links=True)
    shots = [f"lower(name) LIKE '%{k}%'" for k in ('screenshot', 'screen shot', 'snip')] + ["lower(folder) LIKE '%\\screenshots%'"]
    img = ' OR '.join(f"lower(name) LIKE '%{e}'" for e in CATEGORIES['Image'].split())
    write_sheet(wb, f, 'Screenshots', f"SELECT {COLS} FROM files WHERE ({' OR '.join(shots)}) AND ({img}) ORDER BY modified DESC", con, links=True)
    write_sheet(wb, f, 'All Files', f'SELECT {COLS} FROM files ORDER BY modified DESC', con, limit=1_000_000)

    write_phase2_sheets(wb, f, con)

    d = wb.add_worksheet('Deleted')
    dh = ['File Name', 'Size (MB)', 'Last Modified', 'First Seen by Tracker', 'Gone Since', 'Folder', 'Full Path']
    for c, (h, w) in enumerate(zip(dh, [42, 10, 18, 18, 18, 60, 90])):
        d.write(0, c, h, f['head']); d.set_column(c, c, w)
    n = 0
    for path, name, folder, size, modified, first_seen, gone in con.execute('SELECT * FROM deleted ORDER BY deleted_on DESC'):
        n += 1
        d.write_row(n, 0, [name, round(size / 1048576, 3)])
        for c, v in ((2, modified), (3, first_seen), (4, gone)):
            if v:
                d.write_datetime(n, c, ts(v), f['date'])
        d.write_row(n, 5, [folder, path])
    d.autofilter(0, 0, max(n, 1), len(dh) - 1); d.freeze_panes(1, 1)
    wb.close()

    try:
        os.replace(tmp, out)
    except PermissionError:  # Excel has the file open
        if not fallback:
            raise
        out = os.path.join(desktop(), f'File Tracker (updated {now:%d-%b %H%M}).xlsx')
        os.replace(tmp, out)
        log('File Tracker.xlsx was open in Excel, so this update was saved as: ' + out)
    return out


def main():
    t0 = time.time()
    now = dt.datetime.now().replace(microsecond=0).timestamp()
    try:
        con, first_run, total, new, changed, deleted = update_db(now)
        secs = time.time() - t0
        con.execute('INSERT INTO runs VALUES (?,?,?,?,?,?)', (now, total, new, changed, deleted, secs))
        con.commit()
        out = write_excel(con)
        log(f'OK  files={total:,} new={new:,} modified={changed:,} deleted={deleted:,}  scan {secs:.0f}s, total {time.time()-t0:.0f}s  -> {out}')
    except Exception as e:
        log(f'ERROR {type(e).__name__}: {e}')
        raise


if __name__ == '__main__':
    sys.exit(main())
