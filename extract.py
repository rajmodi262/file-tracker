"""Read what is inside a file: text from documents, OCR text from images, or a small picture for the vision model."""
import asyncio
import base64
import io
import os
import tempfile
import zipfile

MAX_CHARS = 6000          # only the start of long documents goes to the AI
IMG_SIDE = 768            # pictures are shrunk to this before the vision model sees them
TEXT_EXT = {'.txt', '.md', '.log', '.py', '.js', '.ts', '.tsx', '.jsx', '.java', '.c', '.cpp', '.h', '.cs', '.go', '.rs',
            '.html', '.css', '.sql', '.sh', '.bat', '.ps1', '.tex', '.r', '.php', '.kt', '.json', '.xml', '.yaml', '.yml',
            '.toml', '.ini', '.cfg', '.csv', '.tsv', '.svg'}
IMAGE_EXT = {'.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp', '.tif', '.tiff'}


def read_text(path, limit=MAX_CHARS):
    with open(path, 'rb') as f:
        raw = f.read(limit * 2)
    for enc in ('utf-8', 'utf-16', 'cp1252'):
        try:
            return raw.decode(enc)[:limit]
        except UnicodeDecodeError:
            pass
    return raw.decode('utf-8', 'ignore')[:limit]


def pdf_text(path):
    import fitz
    with fitz.open(path) as doc:
        out, pages = [], doc.page_count
        for i, page in enumerate(doc):
            out.append(page.get_text())
            if sum(map(len, out)) > MAX_CHARS or i >= 4:
                break
        text = '\n'.join(out).strip()
        first_page_png = None
        if len(text) < 80 and pages:  # scanned PDF: give the first page to OCR / vision instead
            first_page_png = doc[0].get_pixmap(dpi=110).tobytes('png')
        return f'[{pages} pages]\n{text}'[:MAX_CHARS], first_page_png


def docx_text(path):
    import docx
    d = docx.Document(path)
    parts = [p.text for p in d.paragraphs if p.text.strip()]
    for t in d.tables[:3]:
        for row in t.rows[:5]:
            parts.append(' | '.join(c.text.strip() for c in row.cells))
    return '\n'.join(parts)[:MAX_CHARS]


def pptx_text(path):
    from pptx import Presentation
    prs = Presentation(path)
    out = [f'[{len(prs.slides)} slides]']
    for i, slide in enumerate(prs.slides, 1):
        texts = [sh.text_frame.text for sh in slide.shapes if sh.has_text_frame and sh.text_frame.text.strip()]
        if texts:
            out.append(f'Slide {i}: ' + ' / '.join(texts))
        if sum(map(len, out)) > MAX_CHARS:
            break
    return '\n'.join(out)[:MAX_CHARS]


def xlsx_text(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    out = []
    for ws in wb.worksheets[:5]:
        out.append(f'Sheet "{ws.title}":')
        for row in ws.iter_rows(max_row=6, values_only=True):
            cells = [str(c) for c in row[:15] if c is not None]
            if cells:
                out.append(' | '.join(cells))
    wb.close()
    return '\n'.join(out)[:MAX_CHARS]


def zip_text(path):
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
    return f'[zip with {len(names)} files]\n' + '\n'.join(names[:80])


def shrink(img_bytes_or_path):
    """Return PNG bytes no bigger than IMG_SIDE on the long side."""
    from PIL import Image
    src = io.BytesIO(img_bytes_or_path) if isinstance(img_bytes_or_path, bytes) else img_bytes_or_path
    with Image.open(src) as im:
        im = im.convert('RGB')
        im.thumbnail((IMG_SIDE, IMG_SIDE))
        buf = io.BytesIO()
        im.save(buf, 'PNG')
        return buf.getvalue()


async def _ocr_async(png_path):
    from winsdk.windows.graphics.imaging import BitmapDecoder
    from winsdk.windows.media.ocr import OcrEngine
    from winsdk.windows.storage import StorageFile, FileAccessMode
    f = await StorageFile.get_file_from_path_async(png_path)
    stream = await f.open_async(FileAccessMode.READ)
    bmp = await (await BitmapDecoder.create_async(stream)).get_software_bitmap_async()
    engine = OcrEngine.try_create_from_user_profile_languages()
    result = await engine.recognize_async(bmp)
    return '\n'.join(line.text for line in result.lines)


def ocr(img):
    """Windows' built-in OCR (offline). img = path or PNG bytes. Big images are shrunk to what the engine accepts."""
    from PIL import Image
    src = io.BytesIO(img) if isinstance(img, bytes) else img
    with Image.open(src) as im:
        im = im.convert('RGB')
        im.thumbnail((2400, 2400))
        fd, tmp = tempfile.mkstemp(suffix='.png')
        os.close(fd)
        im.save(tmp, 'PNG')
    try:
        return asyncio.run(_ocr_async(tmp)).strip()
    finally:
        os.remove(tmp)


def content(path):
    """What the AI should look at. Returns dict(text=..., image=png bytes or None, ocr=...)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in IMAGE_EXT:
        text = ocr(path)
        # enough readable text (code, docs, websites): the fast text model is enough; otherwise show the picture
        return {'text': text, 'ocr': text, 'image': None if len(text.split()) >= 15 else shrink(path)}
    if ext == '.pdf':
        text, page_png = pdf_text(path)
        if page_png:
            o = ocr(page_png)
            return {'text': text + '\n' + o, 'ocr': o, 'image': None if len(o.split()) >= 15 else shrink(page_png)}
        return {'text': text, 'ocr': None, 'image': None}
    readers = {'.docx': docx_text, '.pptx': pptx_text, '.xlsx': xlsx_text, '.xlsm': xlsx_text, '.zip': zip_text}
    if ext in readers:
        return {'text': readers[ext](path), 'ocr': None, 'image': None}
    if ext in TEXT_EXT:
        return {'text': read_text(path), 'ocr': None, 'image': None}
    return None  # nothing readable (video, audio, exe, old .doc ...): described from name and folder only


def b64(png):
    return base64.b64encode(png).decode()
