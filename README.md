<h1 align="center">File Tracker</h1>
<p align="center"><b>Every file on your laptop, in one Excel sheet, with a summary written by a local AI.</b></p>
<p align="center">
<img alt="Python" src="https://img.shields.io/badge/Python-Windows-3776AB?logo=python&logoColor=white">
<img alt="Ollama" src="https://img.shields.io/badge/AI-local%2C%20Ollama-000000">
<img alt="Privacy" src="https://img.shields.io/badge/cloud-none-2ea44f">
</p>

![Search page with demo files](docs/images/01-search.jpg)

*The picture uses made-up demo files.*

Save a file and it appears in the list with its name, place, size, date, a short summary and keywords. You can search by words or by meaning, and even by text inside a screenshot. Nothing leaves the laptop.

## What it does

- **Excel report** on the Desktop: summary, new and changed files, screenshots, all files, and deleted files
- **Live updates:** a small service watches the drives between the 12-hour full scans
- **AI summaries:** Ollama reads documents and pictures, and duplicate files are only read once
- **Search page** at `http://localhost:8765`, reachable only from this laptop
- **Insights:** duplicates, similar files, disk space history and git projects with unsaved work
- **Never-read list:** private folders are listed but never opened

## How it works

```mermaid
flowchart LR
  D["C: and D: drives"] --> S["Full scan"] & W["Live watcher"]
  S & W --> DB[("SQLite")]
  DB --> A["Local AI<br/>summary, keywords, vectors"] --> DB
  DB --> X["Excel on Desktop"]
  DB --> P["Search page"]
  DB --> R["Monthly disk report"]
```

## Database

```mermaid
erDiagram
  FILES }o--o| CONTENT_CACHE : "same content"
  FILES }o--o| PROJECTS : "inside"
  FILES ||--o{ GROUPS : "duplicate or similar"
  PROJECTS ||--o| REPOS : "git state"
  FILES { text path PK
    text name
    text folder
    int size
    real created
    real modified
    text status }
  CONTENT_CACHE { text hash PK
    text summary
    text keywords
    text ocr
    blob embedding }
  PROJECTS { text root PK
    text summary }
  REPOS { text root PK
    int changes
    int unpushed
    text branch }
  RUNS { real run PK
    int files
    int new
    int changed }
```

## Files

| File | Job |
|---|---|
| `file_tracker.py` | Full scan and the Excel file |
| `service.py` | Live watcher and background workers |
| `ai.py`, `brain.py` | Local AI calls, and deciding what needs AI at all |
| `extract.py` | Reads text from documents and pictures |
| `search.py`, `search.html` | Search page |
| `insights.py`, `report.py` | Duplicates, projects and disk reports |
| `sensitive.py` | Spots files that may hold private data |
| `config.py` | Drives, skipped folders and models |

## Run it

You need Windows, Python 3 and [Ollama](https://ollama.com). Set your drives and private folders in `config.py`, then:

```powershell
python file_tracker.py     # one full scan
python service.py          # live updates and the search page
```

## Known limits

Windows only. The first AI pass over many files takes hours and runs while the laptop is idle. The index holds the names of all your files, so keep `file_tracker.db` private.
