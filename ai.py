"""Talk to the local AI (Ollama on this laptop - nothing leaves the machine)."""
import json
import re
import struct
import time
import urllib.request

from config import OLLAMA, TEXT_MODEL, VISION_MODEL, EMBED_MODEL
from extract import b64

# Small context + short answers keep each call on the 4 GB GPU and fast.
OPTIONS = {'num_ctx': 2048, 'num_predict': 110, 'temperature': 0.2}
VISION_OPTIONS = {'num_ctx': 1280, 'num_predict': 90, 'temperature': 0.2}
# Strict answer shape: Ollama only lets the model produce exactly this JSON (small models otherwise drift)
SCHEMA = {'type': 'object', 'required': ['summary', 'keywords'],
          'properties': {'summary': {'type': 'string', 'maxLength': 240},
                         'keywords': {'type': 'array', 'items': {'type': 'string', 'maxLength': 30}, 'minItems': 3, 'maxItems': 6}}}
KEEP = '15m'   # keep the model loaded between files

PROMPT = '''You write short descriptions for a personal file index on a student's laptop.
File name: {name}
Folder: {folder}
{project}Content (may be partial):
"""
{text}
"""
Reply with JSON only: {{"summary": "<one sentence, max 30 words: what this file is and what it is about>", "keywords": ["<5 short lowercase keywords>"]}}'''

IMAGE_PROMPT = '''You write short descriptions for a personal file index on a student's laptop.
File name: {name}
Folder: {folder}
Text found in the image (may be empty): {text}
Look at the image. Reply with JSON only: {{"summary": "<one sentence, max 30 words: what this image shows>", "keywords": ["<5 short lowercase keywords>"]}}'''


def _post(path, body, timeout=180):
    req = urllib.request.Request(OLLAMA + path, json.dumps(body).encode(), {'Content-Type': 'application/json'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


_up = [0.0, False]


def up():
    """Is Ollama running? (checked at most every 30 s)"""
    if time.time() - _up[0] > 30:
        try:
            urllib.request.urlopen(OLLAMA + '/api/version', timeout=3)
            _up[1] = True
        except OSError:
            _up[1] = False
        _up[0] = time.time()
    return _up[1]


def _parse(reply):
    m = re.search(r'\{.*\}', reply, re.S)
    try:
        d = json.loads(m.group(0)) if m else {}
    except json.JSONDecodeError:
        d = {}
    if not d.get('summary'):   # broken JSON: pull the summary text out directly
        s = re.search(r'"summary"\s*:\s*"([^"]+)"', reply)
        d = {'summary': s.group(1) if s else re.sub(r'[{}"]', '', reply)[:200], 'keywords': re.findall(r'"([a-z][\w .+-]{1,28})"\s*:', reply)[2:7]}
    summary = str(d.get('summary')).strip().replace('\n', ' ')[:300]
    kw = d.get('keywords') or []
    if isinstance(kw, str):
        kw = re.split(r'[,;]', kw)
    kw = [str(k).strip().lower() for k in kw if str(k).strip()][:6]
    return summary, ', '.join(kw)


def describe(name, folder, text, image=None, project=None):
    """Returns (summary, keywords, model_used)."""
    proj = f'Part of project: {project}\n' if project else ''
    _make_room(VISION_MODEL if image is not None else TEXT_MODEL)
    if image is not None:
        body = {'model': VISION_MODEL, 'images': [b64(image)], 'format': SCHEMA, 'stream': False, 'keep_alive': KEEP,
                'prompt': IMAGE_PROMPT.format(name=name, folder=folder, text=(text or '')[:400]), 'options': VISION_OPTIONS}
        model = VISION_MODEL
    else:
        body = {'model': TEXT_MODEL, 'format': SCHEMA, 'stream': False, 'keep_alive': KEEP,
                'prompt': PROMPT.format(name=name, folder=folder, project=proj, text=(text or '(no readable text)')[:4500]),
                'options': OPTIONS}
        model = TEXT_MODEL
    s, k = _parse(_post('/api/generate', body)['response'])
    return s, k, model


_loaded = [None]


def _make_room(model):
    """The 4 GB GPU holds one of the two models fully; unload the other when switching."""
    if _loaded[0] and _loaded[0] != model:
        try:
            _post('/api/generate', {'model': _loaded[0], 'keep_alive': 0}, timeout=30)
        except OSError:
            pass
    _loaded[0] = model


def embed(text):
    """Search vector for a piece of text, packed as float32 bytes. Runs on the CPU (tiny model) to keep the GPU free."""
    v = _post('/api/embed', {'model': EMBED_MODEL, 'input': text[:2000], 'keep_alive': KEEP,
                             'options': {'num_gpu': 0}})['embeddings'][0]
    return struct.pack(f'{len(v)}f', *v)


def embed_query(q):
    # nomic-embed-text works best with these task prefixes
    return embed('search_query: ' + q)


def embed_doc(text):
    return embed('search_document: ' + text)
