"""
File Tracker live service - starts at login (task "Raj File Tracker Live"), runs quietly in the background.

  * notices every file you save / rename / move / delete on C: and D: (same rules as the 12-hour full scan)
  * describes new files with the local AI within seconds (summary + keywords, text inside screenshots)
  * catches up on older files only when the laptop is on charger and you haven't touched it for 3 minutes
  * refreshes Desktop\\File Tracker.xlsx about a minute after changes (waits if the Excel is open)
  * serves the search page at http://localhost:8765
"""
import ctypes
import datetime as dt
import os
import queue
import subprocess
import sys
import threading
import time

from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

import ai
import brain
import search
import store
from config import DRIVES, HOME, LOG, is_skipped_path, skip_dir

events = queue.Queue()          # raw paths from the watcher
ai_now = queue.Queue()          # new / edited files to describe right away
state = {'excel_dirty': 0.0, 'last_change': 0.0, 'excel_at': 0.0, 'summaries_since_excel': 0}


def log(msg):
    with open(LOG, 'a', encoding='utf-8') as f:
        f.write(f'{dt.datetime.now():%Y-%m-%d %H:%M:%S}  [live] {msg}\n')


# ---------------------------------------------------------------- watching
class Handler(FileSystemEventHandler):
    def on_any_event(self, e):
        if e.is_directory and e.event_type != 'moved':
            return
        for p in (e.src_path, getattr(e, 'dest_path', None)):
            if p and not is_skipped_path(p):
                events.put(p)


def _real_dir(e):
    # skip links/junctions such as "My Documents" or "Application Data" (Windows denies watching them)
    return e.is_dir(follow_symlinks=False) and not (e.stat(follow_symlinks=False).st_file_attributes & 0x400)


def watch_roots():
    """Top-level folders of C: and D: that hold your files (watching all of C:\\ would mean constant Windows noise)."""
    roots = []
    for drive in DRIVES:
        for e in os.scandir(drive):
            if _real_dir(e) and not skip_dir(e.path, e.name) and e.path.lower() != r'c:\users':
                roots.append(e.path)
    for e in os.scandir(HOME):   # inside your user folder: everything except AppData and hidden folders
        if _real_dir(e) and not skip_dir(e.path, e.name):
            roots.append(e.path)
    return roots


def start_watching():
    """One watcher per folder, so a folder Windows won't let us watch doesn't stop the others."""
    h = Handler()
    observers = []
    plan = [(r, True) for r in watch_roots()] + [(t, False) for t in DRIVES + [HOME]]   # + loose files at the top
    for path, recursive in plan:
        obs = Observer()
        try:
            obs.schedule(h, path, recursive=recursive)
            obs.start()
            observers.append(obs)
        except OSError as ex:
            log(f'cannot watch {path}: {ex}')
    log(f'watching {len(observers)} folders')
    return observers


def apply_events():
    """Turn watcher events into database rows. Waits 3 s after the last event for a path (file still being written)."""
    con = store.connect()
    pending = {}
    while True:
        try:
            while True:
                pending[events.get(timeout=1)] = time.time()
        except queue.Empty:
            pass
        ready = [p for p, t in pending.items() if time.time() - t > 3]
        if not ready:
            continue
        now = time.time()
        for p in ready:
            pending.pop(p, None)
            try:
                if os.path.isfile(p):
                    st = os.stat(p)
                    old = con.execute('SELECT modified FROM files WHERE path=?', (p,)).fetchone()
                    if old and abs(old[0] - st.st_mtime) <= 1:
                        continue
                    con.execute(store.UPSERT, (p, os.path.basename(p), os.path.dirname(p), st.st_size, st.st_ctime,
                                               st.st_mtime, now, 'Modified' if old else 'New', now))
                    con.execute("UPDATE files SET ai_status='' WHERE path=?", (p,))
                    ai_now.put(p)
                elif os.path.isdir(p):   # a folder moved in: add its files
                    for root, dirs, files in os.walk(p):
                        dirs[:] = [d for d in dirs if not skip_dir(os.path.join(root, d), d)]
                        for f in files:
                            events.put(os.path.join(root, f))
                    continue
                else:
                    gone = [p] if con.execute('SELECT 1 FROM files WHERE path=?', (p,)).fetchone() else \
                        [r for (r,) in con.execute('SELECT path FROM files WHERE path LIKE ?', (p + '\\%',))]
                    for i in range(0, len(gone), 900):
                        q = ','.join('?' * len(gone[i:i + 900]))
                        con.execute(f'INSERT INTO deleted SELECT path, name, folder, size, modified, first_seen, ? FROM files WHERE path IN ({q})', [now] + gone[i:i + 900])
                        con.execute(f'DELETE FROM files WHERE path IN ({q})', gone[i:i + 900])
                    if not gone:
                        continue
                state['excel_dirty'] = state['last_change'] = time.time()
            except Exception as ex:
                log(f'event error {p}: {ex}')
        con.commit()


# ---------------------------------------------------------------- describing
def ai_worker():
    con = store.connect()
    ensure_ollama()
    stop_backfill = lambda: not ai_now.empty() or not brain.backfill_allowed(60)
    while True:
        try:
            # 1) new files first, always (a few seconds each)
            try:
                p = ai_now.get(timeout=2)
                brain.process(con, p, use_ai=True, allow_vision=True)
                con.commit()
                state['excel_dirty'] = time.time()
                continue
            except queue.Empty:
                pass
            # 2) sort waiting files (cheap, no AI) - a batch at a time, any time
            rows = [r for (r,) in con.execute("SELECT path FROM files WHERE ai_status='' OR ai_status IS NULL LIMIT 500")]
            if rows:
                for p in rows:
                    brain.process(con, p, use_ai=False)
                con.commit()
                time.sleep(0.2)
                continue
            # 3) the one-time catch-up with AI: only on charger and while you are away
            if not brain.backfill_allowed() or not ai.up():
                time.sleep(20)
                continue
            if not brain.summarise_projects(con, stop_backfill):
                continue
            for status, vision in (('ai-wait', False), ('vision-wait', True)):
                rows = [r for (r,) in con.execute(
                    f"""SELECT path FROM files WHERE ai_status='{status}'
                        ORDER BY (lower(name) LIKE '%screenshot%') DESC, modified DESC LIMIT 50""")]
                if rows:
                    break
            if not rows:
                time.sleep(60)
                continue
            for p in rows:
                if stop_backfill():
                    break
                brain.process(con, p, use_ai=True, allow_vision=vision)
                con.commit()
                state['summaries_since_excel'] += 1
        except Exception as ex:
            log(f'ai worker error: {ex}')
            time.sleep(30)


def ensure_ollama():
    if ai.up():
        return
    exe = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'Programs', 'Ollama', 'ollama.exe')
    if os.path.exists(exe):
        subprocess.Popen([exe, 'serve'], creationflags=subprocess.CREATE_NO_WINDOW)
        time.sleep(5)
        ai._up[0] = 0   # re-check now


# ---------------------------------------------------------------- Phase 2: insights, alerts, monthly report
def insights_worker():
    import insights
    import report
    con = store.connect()
    time.sleep(120)   # let the laptop settle after login
    last_space = 0
    while True:
        try:
            if time.time() - last_space > 1800:          # every 30 min: free space
                insights.snapshot_disk(con)
                report.check_low_space(con)
                last_space = time.time()
            if insights.sensitive_pass(con, 300):        # quick private-info check of files sorted earlier
                continue
            last = float(store.meta_get(con, 'insights_at', 0))
            # duplicates / versions / suggestions / git check: once a day, preferably while you're away
            if time.time() - last > 86400 and (brain.backfill_allowed(120) or time.time() - last > 2 * 86400):
                insights.run_all(con, should_stop=lambda: not brain.backfill_allowed(30) and time.time() - last < 2 * 86400, log=log)
                state['excel_dirty'] = time.time()
                week = float(store.meta_get(con, 'unsaved_alert_at', 0))
                risky = [r for r in insights.unsaved_report(con)['repos'] if r['level'] == 'high']
                if risky and time.time() - week > 7 * 86400:
                    report.notify(f'{len(risky)} project(s) have work that is not safe',
                                  ', '.join(r['name'] for r in risky[:4]) + ' - uncommitted, unpushed or no GitHub copy.',
                                  f'http://localhost:{search.SEARCH_PORT}/#unsaved')
                    store.meta_set(con, 'unsaved_alert_at', time.time())
                    con.commit()
            report.monthly_if_due(con)
        except Exception as ex:
            log(f'insights error: {ex}')
        time.sleep(60)


# ---------------------------------------------------------------- Excel
def excel_worker():
    import file_tracker
    con = store.connect()
    while True:
        time.sleep(15)
        quiet = time.time() - max(state['excel_dirty'], state['last_change']) > 60
        live_change = state['excel_dirty'] > state['excel_at'] and quiet
        catch_up = state['summaries_since_excel'] >= 1 and time.time() - state['excel_at'] > 1800
        if not (live_change or catch_up):
            continue
        try:
            file_tracker.write_excel(con, fallback=False)
            state['excel_at'] = time.time()
            state['summaries_since_excel'] = 0
        except PermissionError:
            pass   # open in Excel: try again in 15 s, until it's closed
        except Exception as ex:
            log(f'excel error: {ex}')
            time.sleep(60)


def single_instance():
    ctypes.windll.kernel32.CreateMutexW(None, False, 'RajFileTrackerLive')
    return ctypes.windll.kernel32.GetLastError() != 183   # ERROR_ALREADY_EXISTS


def main():
    if not single_instance():
        return
    ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x4000)   # below normal
    log('started')
    observers = start_watching()
    for target in (apply_events, ai_worker, excel_worker, insights_worker, search.serve):
        threading.Thread(target=target, daemon=True, name=target.__name__).start()
    try:
        while any(o.is_alive() for o in observers):
            time.sleep(5)
    finally:
        log('stopped')


if __name__ == '__main__':
    sys.exit(main())
