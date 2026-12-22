"""The tracker's database (file_tracker.db): every file, its AI summary, keywords, OCR text and search vector."""
import sqlite3

from config import DB

AI_COLUMNS = {
    'summary': 'TEXT', 'keywords': 'TEXT', 'ocr': 'TEXT',
    'ai_status': "TEXT DEFAULT ''",   # '' = waiting, 'ai', 'rule', 'cached', 'error', 'never-read'
    'ai_model': 'TEXT', 'ai_at': 'REAL', 'hash': 'TEXT', 'project': 'TEXT', 'embedding': 'BLOB',
    # Phase 2
    'dup_hash': 'TEXT',      # size + first/last 1 MB: equal = same file content
    'phash': 'TEXT',         # picture fingerprint: close = looks the same
    'sensitive': 'TEXT',     # kinds of private info found (never the values themselves); '' = checked, nothing
    'suggest': 'TEXT',       # suggested folder for a loose file
    'suggest_why': 'TEXT',
}


def connect():
    con = sqlite3.connect(DB, timeout=60, check_same_thread=False)
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('PRAGMA journal_size_limit=67108864')   # else the -wal file stays at its largest size
    con.executescript('''
        CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, name TEXT, folder TEXT, size INTEGER,
            created REAL, modified REAL, first_seen REAL, status TEXT, run REAL);
        CREATE TABLE IF NOT EXISTS deleted (path TEXT, name TEXT, folder TEXT, size INTEGER, modified REAL,
            first_seen REAL, deleted_on REAL);
        CREATE TABLE IF NOT EXISTS runs (run REAL PRIMARY KEY, files INTEGER, new INTEGER, changed INTEGER,
            deleted INTEGER, seconds REAL);
        -- one AI result per file content, so duplicate copies are summarised once
        CREATE TABLE IF NOT EXISTS content_cache (hash TEXT PRIMARY KEY, summary TEXT, keywords TEXT, ocr TEXT,
            ai_model TEXT, embedding BLOB);
        -- one summary per project folder (from its README), shared by all files inside it
        CREATE TABLE IF NOT EXISTS projects (root TEXT PRIMARY KEY, name TEXT, summary TEXT, keywords TEXT, at REAL);
        -- Phase 2
        CREATE TABLE IF NOT EXISTS repos (root TEXT PRIMARY KEY, changes INTEGER, oldest_change REAL, unpushed INTEGER,
            has_remote INTEGER, branch TEXT, checked REAL);
        CREATE TABLE IF NOT EXISTS disk_history (day TEXT, drive TEXT, free INTEGER, total INTEGER, PRIMARY KEY (day, drive));
        CREATE TABLE IF NOT EXISTS folder_sizes (month TEXT, folder TEXT, bytes INTEGER, files INTEGER, PRIMARY KEY (month, folder));
        CREATE TABLE IF NOT EXISTS moves (id INTEGER PRIMARY KEY, at REAL, src TEXT, dst TEXT, why TEXT, undone REAL);
        CREATE TABLE IF NOT EXISTS groups (kind TEXT, gid INTEGER, path TEXT, keep INTEGER, note TEXT);
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);''')
    have = {r[1] for r in con.execute('PRAGMA table_info(files)')}
    for col, typ in AI_COLUMNS.items():
        if col not in have:
            con.execute(f'ALTER TABLE files ADD COLUMN {col} {typ}')
    con.execute('CREATE INDEX IF NOT EXISTS files_ai ON files(ai_status)')
    con.execute('CREATE INDEX IF NOT EXISTS files_folder ON files(folder)')
    con.execute('CREATE INDEX IF NOT EXISTS files_dup ON files(dup_hash)')
    con.execute('CREATE INDEX IF NOT EXISTS groups_kind ON groups(kind, gid)')
    con.commit()
    return con


UPSERT = '''INSERT INTO files (path, name, folder, size, created, modified, first_seen, status, run)
    VALUES (?,?,?,?,?,?,?,?,?)
    ON CONFLICT(path) DO UPDATE SET size=excluded.size, created=excluded.created, status=excluded.status,
        run=excluded.run, modified=excluded.modified,
        -- an edited file gets summarised / fingerprinted / checked again
        ai_status=CASE WHEN abs(files.modified - excluded.modified) > 1 THEN '' ELSE files.ai_status END,
        dup_hash=CASE WHEN abs(files.modified - excluded.modified) > 1 THEN NULL ELSE files.dup_hash END,
        phash=CASE WHEN abs(files.modified - excluded.modified) > 1 THEN NULL ELSE files.phash END,
        sensitive=CASE WHEN abs(files.modified - excluded.modified) > 1 THEN NULL ELSE files.sensitive END'''


def meta_get(con, key, default=None):
    r = con.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return r[0] if r else default


def meta_set(con, key, value):
    con.execute('INSERT OR REPLACE INTO meta VALUES (?,?)', (key, str(value)))
