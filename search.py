"""Local search page at http://localhost:8765 - search by words (name, summary, keywords, text inside screenshots)
and by meaning (AI search vectors). Only reachable from this laptop."""
import io
import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.parse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import numpy as np

import ai
import store
from config import DB, HERE, SEARCH_PORT, category, is_screenshot

PAGE = os.path.join(HERE, 'search.html')
_vec = {'at': 0.0, 'n': -1, 'paths': [], 'm': None}
_lock = threading.Lock()


def _vectors(con):
    """All search vectors as one normalised matrix (reloaded when new ones appear, at most every 60 s)."""
    with _lock:
        n = con.execute('SELECT COUNT(*) FROM files WHERE embedding IS NOT NULL').fetchone()[0]
        if n != _vec['n'] and time.time() - _vec['at'] > 60 or _vec['m'] is None:
            paths, rows = [], []
            for p, e in con.execute('SELECT path, embedding FROM files WHERE embedding IS NOT NULL'):
                paths.append(p)
                rows.append(np.frombuffer(e, dtype=np.float32))
            m = np.vstack(rows) if rows else np.zeros((0, 768), np.float32)
            m /= np.linalg.norm(m, axis=1, keepdims=True) + 1e-9
            _vec.update(at=time.time(), n=n, paths=paths, m=m)
        return _vec['paths'], _vec['m']


FIELDS = 'path, name, folder, size, modified, summary, keywords, ocr, ai_status, project, sensitive'


def _item(r, score, why):
    path, name, folder, size, modified, summary, keywords, ocr, status, project, sens = r
    return {'path': path, 'name': name, 'folder': folder, 'size': size, 'modified': modified, 'summary': summary or '',
            'keywords': keywords or '', 'type': category(name), 'screenshot': is_screenshot(name, folder),
            'project': os.path.basename(project) if project else '', 'score': round(score, 3), 'why': why,
            'ocr': (ocr or '')[:300], 'sensitive': sens or ''}


def search(con, q, kind='', limit=60):
    q = q.strip()
    results = {}
    type_sql, type_args = '', []
    if kind == 'Screenshot':
        type_sql = " AND (lower(name) LIKE '%screenshot%' OR lower(folder) LIKE '%\\screenshots%')"
    elif kind:
        from config import CATEGORIES
        exts = CATEGORIES.get(kind, '').split()
        if exts:
            type_sql = ' AND (' + ' OR '.join('lower(name) LIKE ?' for _ in exts) + ')'
            type_args = ['%' + e for e in exts]
    if not q:
        rows = con.execute(f'SELECT {FIELDS} FROM files WHERE 1=1 {type_sql} ORDER BY modified DESC LIMIT ?', type_args + [limit])
        return [_item(r, 0, 'newest') for r in rows]

    # 1) words: every word must appear somewhere (name counts most, then summary/keywords, then screenshot text)
    words = [w.lower() for w in q.split() if w.strip()][:8]
    where = ' AND '.join("(lower(name) || ' ' || coalesce(lower(summary),'') || ' ' || coalesce(lower(keywords),'') || ' ' "
                         "|| coalesce(lower(ocr),'') || ' ' || lower(folder)) LIKE ?" for _ in words)
    for r in con.execute(f'SELECT {FIELDS} FROM files WHERE {where} {type_sql} ORDER BY modified DESC LIMIT 400',
                         ['%' + w + '%' for w in words] + type_args):
        name, summ, kw, ocr = r[1].lower(), (r[5] or '').lower(), (r[6] or '').lower(), (r[7] or '').lower()
        s = sum(3 * (w in name) + 2 * (w in summ or w in kw) + 1 * (w in ocr) for w in words) / (3 * len(words))
        why = 'name' if all(w in name for w in words) else ('text in image' if any(w in ocr for w in words) and not any(w in summ for w in words) else 'summary')
        results[r[0]] = _item(r, 0.5 + 0.5 * s, why)

    # 2) meaning: closest AI search vectors
    if ai.up():
        try:
            paths, m = _vectors(con)
            if len(paths):
                v = np.frombuffer(ai.embed_query(q), dtype=np.float32)
                v = v / (np.linalg.norm(v) + 1e-9)
                sims = m @ v
                top = np.argsort(-sims)[:limit]
                # keep only matches close to the best one (this model scores even unrelated text around 0.45-0.5)
                floor = max(0.5, float(sims[top[0]]) - 0.06)
                hits = {paths[i]: float(sims[i]) for i in top if sims[i] >= floor}
                if hits:
                    qmarks = ','.join('?' * len(hits))
                    for r in con.execute(f'SELECT {FIELDS} FROM files WHERE path IN ({qmarks}) {type_sql}', list(hits) + type_args):
                        sim = hits[r[0]]
                        if r[0] in results:
                            results[r[0]]['score'] = round(max(results[r[0]]['score'], sim) + 0.1, 3)
                            results[r[0]]['why'] += ' + meaning'
                        else:
                            results[r[0]] = _item(r, sim, 'meaning')
        except Exception:
            pass
    return sorted(results.values(), key=lambda x: (-x['score'], -(x['modified'] or 0)))[:limit]


def groups(con, kind, limit=300):
    """Duplicate / look-alike / version groups, biggest saving first."""
    out = {}
    for gid, path, keep, note, name, size, modified, summary, project in con.execute(
            '''SELECT g.gid, g.path, g.keep, g.note, f.name, f.size, f.modified, f.summary, f.project
               FROM groups g JOIN files f ON f.path=g.path WHERE g.kind=? ORDER BY g.gid, g.keep DESC''', (kind,)):
        grp = out.setdefault(gid, {'gid': gid, 'note': note, 'files': [], 'waste': 0})
        grp['files'].append({'path': path, 'name': name, 'size': size, 'modified': modified, 'keep': bool(keep),
                             'summary': summary or '', 'in_project': bool(project)})
        if not keep:
            grp['waste'] += size
    res = [g for g in out.values() if len(g['files']) > 1]
    res.sort(key=lambda g: (-g['waste'] if kind == 'dup' else -len(g['files'])))
    return {'groups': res[:limit], 'total_groups': len(res), 'total_waste': sum(g['waste'] for g in res)}


def disk(con):
    import shutil
    import report
    now = {d: shutil.disk_usage(d + ':\\') for d in 'CD'}
    hist = con.execute('SELECT day, drive, free FROM disk_history ORDER BY day DESC LIMIT 120').fetchall()
    reports = sorted(os.listdir(report.REPORTS)) if os.path.isdir(report.REPORTS) else []
    return {'drives': {d: {'free': u.free, 'total': u.total} for d, u in now.items()},
            'history': [dict(zip(('day', 'drive', 'free'), r)) for r in reversed(hist)],
            'reports': reports, 'low_limits_gb': {k: v / 2**30 for k, v in report.LOW.items()}}


def stats(con):
    total, ai_done, waiting, rules = con.execute(
        "SELECT COUNT(*), SUM(ai_status IN ('ai','cached')), SUM(ai_status IN ('', 'ai-wait', 'vision-wait')), "
        "SUM(ai_status='rule') FROM files").fetchone()
    return {'total': total, 'ai': ai_done or 0, 'waiting': waiting or 0, 'rule': rules or 0, 'ai_running': ai.up()}


class Handler(BaseHTTPRequestHandler):
    @property
    def con(self):
        # one connection per request: the server answers several requests at once
        if not hasattr(self, '_con'):
            self._con = sqlite3.connect(DB, timeout=30)
        return self._con

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype='application/json'):
        b = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _known(self, path):
        return path and self.con.execute('SELECT 1 FROM files WHERE path=?', (path,)).fetchone()

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        a = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path == '/':
            with open(PAGE, 'rb') as f:
                return self._send(200, f.read(), 'text/html; charset=utf-8')
        if u.path == '/api/search':
            return self._send(200, search(self.con, a.get('q', ''), a.get('type', '')))
        if u.path == '/api/stats':
            return self._send(200, stats(self.con))
        if u.path == '/api/groups':
            return self._send(200, groups(self.con, a.get('kind', 'dup')))
        if u.path == '/api/suggestions':
            rows = self.con.execute('''SELECT path, name, folder, size, modified, summary, suggest, suggest_why FROM files
                                       WHERE suggest IS NOT NULL ORDER BY suggest, modified DESC''').fetchall()
            moves = self.con.execute('SELECT id, at, src, dst FROM moves WHERE undone IS NULL ORDER BY id DESC LIMIT 100').fetchall()
            return self._send(200, {'items': [dict(zip(('path', 'name', 'folder', 'size', 'modified', 'summary', 'dest', 'why'), r)) for r in rows],
                                    'moves': [dict(zip(('id', 'at', 'src', 'dst'), r)) for r in moves]})
        if u.path == '/api/sensitive':
            rows = self.con.execute('''SELECT path, name, folder, size, modified, summary, sensitive FROM files
                                       WHERE sensitive IS NOT NULL AND sensitive != '' ORDER BY modified DESC''').fetchall()
            return self._send(200, [dict(zip(('path', 'name', 'folder', 'size', 'modified', 'summary', 'kinds'), r)) for r in rows])
        if u.path == '/api/unsaved':
            import insights
            return self._send(200, insights.unsaved_report(self.con))
        if u.path == '/api/disk':
            return self._send(200, disk(self.con))
        if u.path == '/report':   # newest monthly report
            import report
            files = sorted(f for f in os.listdir(report.REPORTS) if f.endswith('.html')) if os.path.isdir(report.REPORTS) else []
            if files:
                with open(os.path.join(report.REPORTS, files[-1]), 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            return self._send(404, b'No report yet', 'text/plain')
        if u.path == '/api/thumb' and self._known(a.get('path')):
            try:
                from PIL import Image
                with Image.open(a['path']) as im:
                    im = im.convert('RGB')
                    im.thumbnail((360, 240))
                    buf = io.BytesIO()
                    im.save(buf, 'JPEG', quality=80)
                return self._send(200, buf.getvalue(), 'image/jpeg')
            except Exception:
                return self._send(404, {'error': 'no preview'})
        self._send(404, {'error': 'not found'})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0)) or 0) or b'{}')
        if self.headers.get('Origin', f'http://localhost:{SEARCH_PORT}') not in (f'http://localhost:{SEARCH_PORT}', f'http://127.0.0.1:{SEARCH_PORT}'):
            return self._send(403, {'error': 'forbidden'})
        try:
            return self._send(200, self._post(self.path, body))
        except (ValueError, OSError, TypeError) as ex:
            return self._send(400, {'error': str(ex)})

    def _post(self, route, body):
        import insights
        p = body.get('path')
        if route == '/api/reveal' and self.con.execute('SELECT 1 FROM repos WHERE root=?', (p,)).fetchone():
            subprocess.Popen(['explorer', p])   # a project folder from the Unsaved work tab
            return {'ok': True}
        if route in ('/api/open', '/api/reveal'):   # only files that are in the tracker's own list
            if not self._known(p) or not os.path.exists(p):
                raise ValueError('unknown file')
            os.startfile(p) if route == '/api/open' else subprocess.Popen(['explorer', '/select,', p])
            return {'ok': True}
        if route == '/api/move':                     # approved folder suggestions (one or many)
            done, failed = [], []
            for q in body.get('paths') or [p]:
                try:
                    done.append(insights.move_file(self.con, q))
                except (ValueError, OSError) as ex:
                    failed.append(f'{os.path.basename(q or "")}: {ex}')
            return {'moved': len(done), 'failed': failed}
        if route == '/api/undo':
            return {'restored': insights.undo_move(self.con, int(body['id']))}
        if route == '/api/recycle':                  # only an extra copy of a duplicate, never the kept one
            ok = self.con.execute("""SELECT 1 FROM groups g JOIN files f ON f.path=g.path WHERE g.kind='dup' AND g.keep=0
                                     AND g.path=? AND f.project IS NULL""", (p,)).fetchone()
            if not ok or not os.path.isfile(p):
                raise ValueError('only extra duplicate copies outside code projects can be recycled here')
            insights.recycle(p)
            self.con.execute('DELETE FROM groups WHERE path=?', (p,))
            self.con.commit()
            return {'recycled': p}
        if route == '/api/refresh':
            threading.Thread(target=lambda: insights.run_all(store.connect()), daemon=True).start()
            return {'started': True}
        raise ValueError('unknown action')


def serve():
    store.connect().close()   # make sure the tables exist
    httpd = ThreadingHTTPServer(('127.0.0.1', SEARCH_PORT), Handler)
    httpd.serve_forever()


if __name__ == '__main__':
    print(f'Search page: http://localhost:{SEARCH_PORT}')
    serve()
