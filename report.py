"""Monthly disk report (HTML in the reports folder), low-space alerts and Windows pop-up notifications."""
import datetime as dt
import html
import os
import shutil
import time

import insights
from config import HERE, SEARCH_PORT
from store import meta_get, meta_set

REPORTS = os.path.join(HERE, 'reports')
LOW = {'C': 20 * 2**30, 'D': 15 * 2**30}   # warn below 20 GB free on C:, 15 GB on D:
# PowerShell's app id lets a plain script show a normal Windows notification
APP_ID = r'{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'


def notify(title, text, url=None):
    """Windows pop-up. Clicking it opens `url` (search page / report) when given."""
    try:
        from winsdk.windows.data.xml.dom import XmlDocument
        from winsdk.windows.ui.notifications import ToastNotification, ToastNotificationManager
        launch = f' activationType="protocol" launch="{html.escape(url)}"' if url else ''
        xml = XmlDocument()
        xml.load_xml(f'<toast{launch}><visual><binding template="ToastGeneric"><text>{html.escape(title)}</text>'
                     f'<text>{html.escape(text)}</text></binding></visual></toast>')
        ToastNotificationManager.create_toast_notifier(APP_ID).show(ToastNotification(xml))
        return True
    except Exception:
        return False


def check_low_space(con):
    for d, limit in LOW.items():
        free = shutil.disk_usage(d + ':\\').free
        key = f'low_space_alert_{d}'
        if free < limit and time.time() - float(meta_get(con, key, 0)) > 86400:
            notify(f'{d}: drive is almost full', f'Only {free / 2**30:.1f} GB free on {d}:. Open the disk report to see what to clean.',
                   f'http://localhost:{SEARCH_PORT}/#disk')
            meta_set(con, key, time.time())
            con.commit()


def _gb(b):
    return f'{b / 2**30:.2f} GB'


def _trend_svg(points):
    """Tiny line chart of free GB per day for C: and D:."""
    if len({p[0] for p in points}) < 2:
        return '<p class="muted">The trend chart appears after a few days of history.</p>'
    w, h, pad = 640, 160, 30
    days = sorted({p[0] for p in points})
    top = max(p[2] for p in points) / 2**30 * 1.1
    x = lambda d: pad + (w - 2 * pad) * days.index(d) / max(1, len(days) - 1)
    y = lambda b: h - pad - (h - 2 * pad) * (b / 2**30) / top
    out = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Free space trend">',
           f'<line x1="{pad}" y1="{h-pad}" x2="{w-pad}" y2="{h-pad}" stroke="currentColor" opacity=".3"/>']
    for drive, color in (('C', '#2457d6'), ('D', '#d97706')):
        pts = [(x(d), y(f)) for d, dr, f in points if dr == drive]
        if pts:
            out.append(f'<polyline fill="none" stroke="{color}" stroke-width="2.5" points="{" ".join(f"{a:.0f},{b:.0f}" for a, b in pts)}"/>')
            out.append(f'<text x="{pts[-1][0]-4:.0f}" y="{pts[-1][1]-6:.0f}" fill="{color}" font-size="12" text-anchor="end">{drive}:</text>')
    out.append(f'<text x="{pad}" y="{h-8}" font-size="11" fill="currentColor" opacity=".6">{days[0]}</text>'
               f'<text x="{w-pad}" y="{h-8}" font-size="11" fill="currentColor" opacity=".6" text-anchor="end">{days[-1]}</text></svg>')
    return ''.join(out)


def build_monthly(con):
    """Write reports/Disk Report <Month YYYY>.html and return its path."""
    os.makedirs(REPORTS, exist_ok=True)
    today = dt.date.today()
    month = today.strftime('%Y-%m')
    prev = (today.replace(day=1) - dt.timedelta(days=1)).strftime('%Y-%m')
    e = html.escape
    rows = lambda items: ''.join(items) or '<tr><td colspan="9" class="muted">Nothing here.</td></tr>'

    drives = ''.join(f'<div class="stat"><b>{d}:</b> {_gb(u.free)} free of {_gb(u.total)} '
                     f'<span class="bar"><i style="width:{100 * (u.total - u.free) / u.total:.0f}%"></i></span></div>'
                     for d, u in (('C', shutil.disk_usage('C:\\')), ('D', shutil.disk_usage('D:\\'))))
    trend = _trend_svg(con.execute('SELECT day, drive, free FROM disk_history WHERE day >= ? ORDER BY day',
                                   ((today - dt.timedelta(days=120)).isoformat(),)).fetchall())

    big = rows(f'<tr><td>{e(n)}</td><td class="r">{_gb(s)}</td><td>{e(dt.datetime.fromtimestamp(m).strftime("%d %b %Y"))}</td><td class="p">{e(p)}</td></tr>'
               for p, n, s, m in con.execute('SELECT path, name, size, modified FROM files ORDER BY size DESC LIMIT 20'))
    cur = dict(con.execute('SELECT folder, bytes FROM folder_sizes WHERE month=?', (month,)).fetchall())
    old = dict(con.execute('SELECT folder, bytes FROM folder_sizes WHERE month=?', (prev,)).fetchall())
    growth = sorted(((f, b - old.get(f, 0)) for f, b in cur.items()), key=lambda x: -x[1])[:12] if old else []
    grow = rows(f'<tr><td class="p">{e(f)}</td><td class="r">+{_gb(d)}</td></tr>' for f, d in growth if d > 50 * 2**20) if old else \
        '<tr><td colspan="2" class="muted">Growth by folder appears from next month (needs last month\'s snapshot).</td></tr>'

    dup_waste = con.execute('''SELECT COUNT(DISTINCT g.gid), COALESCE(SUM(f.size),0) FROM groups g JOIN files f ON f.path=g.path
                               WHERE g.kind='dup' AND g.keep=0''').fetchone()
    year_ago = time.time() - 365 * 86400
    stale = rows(f'<tr><td>{e(n)}</td><td class="r">{_gb(s)}</td><td>{e(dt.datetime.fromtimestamp(m).strftime("%d %b %Y"))}</td><td class="p">{e(p)}</td></tr>'
                 for p, n, s, m in con.execute('SELECT path, name, size, modified FROM files WHERE size > 100*1048576 AND modified < ? ORDER BY size DESC LIMIT 15', (year_ago,)))
    junk = []
    for label, sql, args in [
        ('Installers in Downloads older than 60 days', "SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE lower(folder) LIKE '%05_downloads%' AND (lower(name) LIKE '%.exe' OR lower(name) LIKE '%.msi') AND modified < ?", (time.time() - 60 * 86400,)),
        ('Review-later folders', "SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE lower(folder) LIKE '%review_later%'", ()),
        ('Unfinished downloads (.crdownload / .part / .tmp)', "SELECT COUNT(*), COALESCE(SUM(size),0) FROM files WHERE lower(name) LIKE '%.crdownload' OR lower(name) LIKE '%.part' OR lower(name) LIKE '%.tmp'", ()),
        ('Extra copies of duplicate files', None, None)]:
        n, b = dup_waste if sql is None else con.execute(sql, args).fetchone()
        junk.append(f'<tr><td>{e(label)}</td><td class="r">{n:,}</td><td class="r">{_gb(b)}</td></tr>')
    un = insights.unsaved_report(con)
    risky = rows(f'<tr><td>{e(r["name"])}</td><td>{e("; ".join(r["problems"]))}</td></tr>' for r in un['repos'] if r['level'] == 'high')

    page = f'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Disk Report {today:%B %Y}</title><style>
:root{{--bg:#f6f7f9;--card:#fff;--text:#1d2330;--muted:#667085;--line:#e3e6eb;--accent:#2457d6}}
@media (prefers-color-scheme: dark){{:root{{--bg:#111418;--card:#1a1f26;--text:#e6e9ee;--muted:#98a2b3;--line:#2a313b;--accent:#7aa2ff}}}}
body{{margin:0;background:var(--bg);color:var(--text);font:15px/1.5 "Segoe UI",system-ui,sans-serif}}
main{{max-width:980px;margin:0 auto;padding:20px 16px 48px}} h1{{font-size:22px;margin:0 0 4px}} h2{{font-size:16px;margin:26px 0 8px}}
.card{{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;overflow-x:auto}}
.muted{{color:var(--muted)}} table{{width:100%;border-collapse:collapse;font-size:13.5px}} td,th{{padding:6px 8px;border-bottom:1px solid var(--line);text-align:left;vertical-align:top}}
.r{{text-align:right;white-space:nowrap}} .p{{color:var(--muted);word-break:break-all;font-size:12.5px}}
.stat{{margin:4px 0}} .bar{{display:inline-block;width:220px;height:9px;background:var(--line);border-radius:6px;margin-left:10px;vertical-align:middle;overflow:hidden}}
.bar i{{display:block;height:100%;background:var(--accent)}}
</style></head><body><main>
<h1>Disk report — {today:%B %Y}</h1><div class="muted">Made {dt.datetime.now():%d %b %Y, %I:%M %p} by File Tracker. Nothing was deleted or moved.</div>
<h2>Free space</h2><div class="card">{drives}{trend}</div>
<h2>What can be cleaned</h2><div class="card"><table><tr><th>Item</th><th class="r">Files</th><th class="r">Size</th></tr>{"".join(junk)}</table>
<p class="muted">Duplicates and folder suggestions can be handled on the <a href="http://localhost:{SEARCH_PORT}/#dups">search page</a>.</p></div>
<h2>Biggest growth since last month</h2><div class="card"><table>{grow}</table></div>
<h2>Biggest files</h2><div class="card"><table><tr><th>File</th><th class="r">Size</th><th>Modified</th><th>Where</th></tr>{big}</table></div>
<h2>Big files not touched for a year (archive candidates)</h2><div class="card"><table><tr><th>File</th><th class="r">Size</th><th>Last modified</th><th>Where</th></tr>{stale}</table></div>
<h2>Work at risk</h2><div class="card"><table>{risky}</table></div>
</main></body></html>'''
    out = os.path.join(REPORTS, f'Disk Report {today:%Y-%m %B}.html')
    with open(out, 'w', encoding='utf-8') as f:
        f.write(page)
    return out


def monthly_if_due(con):
    """Build this month's report once (on or after the 1st) and pop up a notification."""
    month = dt.date.today().strftime('%Y-%m')
    if meta_get(con, 'report_month') == month:
        return None
    out = build_monthly(con)
    meta_set(con, 'report_month', month)
    con.commit()
    notify('Monthly disk report is ready', f'C: {_gb(shutil.disk_usage("C:/").free)} free, D: {_gb(shutil.disk_usage("D:/").free)} free. Click to open.',
           'file:///' + out.replace('\\', '/'))
    return out
