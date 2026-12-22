"""Shared settings for the File Tracker: which drives/folders to watch, what to skip, file types, models."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DB = os.path.join(HERE, 'file_tracker.db')
LOG = os.path.join(HERE, 'file_tracker.log')
DRIVES = ['C:\\', 'D:\\']
HOME = os.path.expanduser('~')

# Whole folders that are not "your files" (Windows, installed programs, recycle bin, Docker's disk, app data)
SKIP_PATHS = {p.lower() for p in [
    r'C:\Windows', r'C:\Program Files', r'C:\Program Files (x86)', r'C:\ProgramData', r'C:\Recovery',
    r'C:\$Recycle.Bin', r'C:\System Volume Information', r'C:\$WinREAgent', r'C:\$Windows.~WS', r'C:\PerfLogs',
    r'C:\XboxGames', r'D:\$RECYCLE.BIN', r'D:\System Volume Information', r'D:\Config.Msi', r'D:\DockerData',
    # installed tools and app data kept on D: / in your user folder (Chrome profile, VS Code, Node, backup app)
    r'D:\06_Software', r'D:\VS code', r'D:\RajFiles\nodejs', r'D:\MiniTool ShadowMaker',
    os.path.join(HOME, 'Microsoft'),
    HERE,  # the tracker's own folder
]}
# Folder names skipped anywhere: app data, code libraries, caches. Folders starting with "." are skipped too.
SKIP_NAMES = {'appdata', 'node_modules', '__pycache__', 'venv', 'env', 'site-packages', 'cache'}

# Your own "never read" list: files here are still listed, but their content is never opened or summarised.
NEVER_READ = {p.lower() for p in [
    # r'D:\02_Documents\Financial',
]}


def skip_dir(path, name):
    return path.lower() in SKIP_PATHS or name.lower() in SKIP_NAMES or name.startswith('.')


def skip_file(name):
    # hidden config files (.gitconfig, .claude.json ...), Office lock files and the report itself
    return name.startswith('.') or name.startswith('~$') or (name.startswith('File Tracker') and name.endswith('.xlsx'))


def is_skipped_path(path):
    """True if any folder on the way to this path is skipped (used for live events)."""
    p = os.path.normpath(path)
    low = p.lower()
    if any(low.startswith(s + '\\') for s in SKIP_PATHS):
        return True
    parts = p.split(os.sep)
    return any(n.lower() in SKIP_NAMES or n.startswith('.') for n in parts[1:-1]) or skip_file(parts[-1])


def never_read(path):
    low = path.lower()
    return any(low == n or low.startswith(n + '\\') for n in NEVER_READ)


CATEGORIES = {
    'Image': '.png .jpg .jpeg .gif .bmp .webp .svg .heic .ico .tif .tiff',
    'Video': '.mp4 .mkv .mov .avi .wmv .webm .mpeg .mpg .m4v',
    'Audio': '.mp3 .wav .m4a .aac .flac .ogg .opus',
    'PDF': '.pdf',
    'Word': '.doc .docx .odt .rtf',
    'Excel / Data': '.xls .xlsx .xlsm .csv .tsv .json .xml .parquet .db .sqlite',
    'PowerPoint': '.ppt .pptx .odp',
    'Text / Notes': '.txt .md .log',
    'Code': '.py .ipynb .js .ts .tsx .jsx .java .c .cpp .h .cs .go .rs .html .css .sql .sh .bat .ps1 .tex .r .php .kt',
    'Archive': '.zip .rar .7z .tar .gz',
    'Installer / App': '.exe .msi .apk .dll',
}
EXT_CAT = {e: cat for cat, exts in CATEGORIES.items() for e in exts.split()}


def category(name):
    return EXT_CAT.get(os.path.splitext(name)[1].lower(), 'Other')


def is_screenshot(name, folder):
    n, f = name.lower(), folder.lower()
    return category(name) == 'Image' and ('screenshot' in n or 'screen shot' in n or 'snip' in n or '\\screenshots' in f)


# Local AI (Ollama). Text model for anything with readable text, vision model only for pictures without text.
OLLAMA = 'http://127.0.0.1:11434'
TEXT_MODEL = 'qwen2.5:1.5b'
VISION_MODEL = 'qwen2.5vl:3b'
EMBED_MODEL = 'nomic-embed-text'
SEARCH_PORT = 8765
