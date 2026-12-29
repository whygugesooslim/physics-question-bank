"""Permissive-license PDF reading, text extraction, inspection, and rendering helpers."""
from contextlib import contextmanager
from importlib import metadata
from io import BytesIO
from pathlib import Path
import re
from statistics import median

from pdfminer.pdfinterp import PDFPageInterpreter
from pdfminer.pdftypes import resolve1
from pdfminer.utils import decode_text
import pdfplumber
from pdfplumber.page import PDFPageAggregatorWithMarkedContent
import pypdf
from pypdf.errors import PdfReadError
import pypdfium2
from pypdfium2 import PdfiumError


class PdfError(RuntimeError):
    """Normalized PDF parsing or rendering failure."""


class _ActualTextAggregator(PDFPageAggregatorWithMarkedContent):
    """Honor PDF /ActualText marked-content spans when LibreOffice falls back on system fonts."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._actual_stack = []

    def begin_tag(self, tag, props=None):
        super().begin_tag(tag, props)
        actual = None
        resolved = resolve1(props) if props is not None else None
        if isinstance(resolved, dict) and 'ActualText' in resolved:
            raw = resolve1(resolved['ActualText'])
            if isinstance(raw, bytes):
                actual = decode_text(raw)
        self._actual_stack.append([actual, False])

    def end_tag(self):
        super().end_tag()
        if self._actual_stack:
            self._actual_stack.pop()

    def render_char(self, *args, **kwargs):
        adv = super().render_char(*args, **kwargs)
        if self._actual_stack and self.cur_item._objs:
            for entry in reversed(self._actual_stack):
                if entry[0] is not None:
                    cur_obj = self.cur_item._objs[-1]
                    if hasattr(cur_obj, '_text'):
                        cur_obj._text = '' if entry[1] else entry[0]
                        entry[1] = True
                    break
        return adv


def _prepare_page(page):
    if not hasattr(page, '_layout'):
        device = _ActualTextAggregator(
            page.pdf.rsrcmgr,
            pageno=page.page_number,
            laparams=page.pdf.laparams,
        )
        PDFPageInterpreter(page.pdf.rsrcmgr, device).process_page(page.page_obj)
        page._layout = device.get_result()
    return page


def _as_stream_or_path(source):
    if isinstance(source, (bytes, bytearray, memoryview)):
        return BytesIO(bytes(source))
    return Path(source)


def pdf_versions():
    return {
        'pypdf': pypdf.__version__,
        'pdfplumber': pdfplumber.__version__,
        'pypdfium2': metadata.version('pypdfium2'),
    }


def pdf_page_count(source):
    target = _as_stream_or_path(source)
    try:
        reader = pypdf.PdfReader(target)
        if reader.is_encrypted:
            raise PdfError('PDF 已加密无法读取')
        return len(reader.pages)
    except FileNotFoundError:
        raise
    except (PdfReadError, PdfError, OSError, ValueError) as exc:
        raise PdfError(str(exc)) from exc


@contextmanager
def open_pdf_pages(source):
    target = _as_stream_or_path(source)
    try:
        with pdfplumber.open(target) as document:
            yield [_prepare_page(page) for page in document.pages]
    except FileNotFoundError:
        raise
    except Exception as exc:
        raise PdfError(str(exc)) from exc


def pdf_page_texts(source):
    with open_pdf_pages(source) as pages:
        return [page.extract_text() or '' for page in pages]


def pdf_page_texts_and_images(source, *, footer=None):
    """Optionally reject pages with neither body text nor an on-page figure."""
    with open_pdf_pages(source) as pages:
        texts = [page.extract_text() or '' for page in pages]
        images = sum(len(page.images) for page in pages)
        empty = footer is not None and (not pages or any(
            not re.sub(footer, '', text).strip() and not any(
                img['width'] > 0 and img['height'] > 0 and _intersects_page(img, page.width, page.height)
                for img in page.images)
            for text, page in zip(texts, pages)))
    if empty:
        raise ValueError(f'{getattr(source, "name", "PDF")} 有空页')
    return texts, images


def _intersects_page(item, width, height):
    return (item.get('x1', 0) > 0 and item.get('x0', width) < width
            and item.get('bottom', 0) > 0 and item.get('top', height) < height)


def pdf_audit_pages(raw):
    try:
        reader = pypdf.PdfReader(BytesIO(raw))
        if reader.is_encrypted or not reader.pages:
            raise ValueError('PDF 无法读取或为零页')
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f'PDF 无法读取或为零页：{exc}') from exc

    records = []
    with open_pdf_pages(raw) as pages:
        if not pages:
            raise ValueError('PDF 无法读取或为零页')
        for index, page in enumerate(pages):
            width, height = float(page.width), float(page.height)
            raw_lines = page.extract_text_lines(strip=True, return_chars=False)
            raw_lines.sort(key=lambda item: (item['top'], item['x0']))
            line_items = [(float(item['top']), item['text'].strip())
                          for item in raw_lines if item['text'].strip()]
            lines = [text for _, text in line_items]
            image_tops = [float(img['top']) for img in page.images]
            has_marks = (
                any(_intersects_page(ch, width, height) for ch in page.chars if ch.get('text', '').strip())
                or any(_intersects_page(img, width, height) for img in page.images)
                or any(_intersects_page(obj, width, height) for obj in page.lines)
                or any(_intersects_page(obj, width, height) for obj in page.rects)
                or any(_intersects_page(obj, width, height) for obj in page.curves)
            )
            records.append(dict(
                number=index,
                width=width,
                height=height,
                lines=lines,
                line_items=line_items,
                image_tops=image_tops,
                boxes=[(float(b['x0']), float(b['top']), float(b['x1']), float(b['bottom']), b.get('text'))
                       for b in (*raw_lines, *page.images)],
                has_marks=has_marks,
            ))
    return records


def _line_runs(line):
    chars = line.get('chars') or []
    visible = [ch for ch in chars if ch.get('text', '').strip() and ch.get('size', 0) > 0]
    if not visible:
        value = (line.get('text') or '').replace('\u00ad', '')
        return [dict(kind='text', value=value)] if value else []
    sizes = [float(ch['size']) for ch in visible]
    base_size = median(sizes)
    normal = [ch for ch in visible if float(ch['size']) >= base_size * 0.9] or visible
    base_mid = median((float(ch['top']) + float(ch['bottom'])) / 2 for ch in normal)
    runs = []
    for ch in chars:
        text = ch.get('text', '').replace('\u00ad', '')
        if not text:
            continue
        size = float(ch.get('size', base_size))
        mid = (float(ch['top']) + float(ch['bottom'])) / 2
        is_sup = bool(text.strip()) and size < base_size * 0.85 and mid < base_mid - base_size * 0.15
        style = {'align': 'superscript'} if is_sup else None
        if runs and runs[-1].get('style') == style:
            runs[-1]['value'] += text
        else:
            runs.append(dict(kind='text', value=text, **({'style': style} if style else {})))
    return runs


def extract_pdf_lines(path):
    """Return (page_count, pages) with per-line text runs and top-down bboxes."""
    result = []
    with open_pdf_pages(path) as pages:
        for page_no, page in enumerate(pages, 1):
            items = []
            # A numerator can be above its question number. Keep inline math in content-stream order.
            for line in page.extract_text_lines(strip=False, return_chars=True,
                                                use_text_flow=True, keep_blank_chars=True):
                runs = _line_runs(line)
                text = ''.join(r['value'] for r in runs).strip()
                bbox = (float(line['x0']), float(line['top']), float(line['x1']), float(line['bottom']))
                items.append((text, runs, bbox))
            result.append((page_no, float(page.width), float(page.height), items))
    return len(result), result


def pdf_page_elements(path):
    """Return per-page ordered ('image' | 'text', top, value) elements for layout checks."""
    result = []
    with open_pdf_pages(path) as pages:
        for index, page in enumerate(pages, 1):
            events = [('image', float(img['top']), '') for img in page.images]
            for line in page.extract_text_lines(strip=True, return_chars=False):
                value = line['text'].strip()
                if value:
                    events.append(('text', float(line['top']), value))
            events.sort(key=lambda item: (item[1], 0 if item[0] == 'text' else 1))
            result.append((index, events))
    return result


@contextmanager
def open_pdf_render(source):
    target = _as_stream_or_path(source)
    if isinstance(target, Path) and not target.exists():
        raise FileNotFoundError(target)
    try:
        document = pypdfium2.PdfDocument(target)
    except (PdfiumError, OSError, ValueError) as exc:
        raise PdfError(str(exc)) from exc
    try:
        yield document
    finally:
        document.close()


def render_page_image(page, *, scale=None, dpi=None, clip=None):
    """Rasterize a pypdfium2 page to an RGB PIL.Image with an optional top-down clip rect."""
    if scale is None:
        if dpi is None:
            scale = 1.0
        else:
            scale = dpi / 72
    width, height = page.get_size()
    crop = (0.0, 0.0, 0.0, 0.0)
    if clip is not None:
        x0, y0, x1, y1 = clip
        x0 = max(0.0, min(width, float(x0)))
        y0 = max(0.0, min(height, float(y0)))
        x1 = max(0.0, min(width, float(x1)))
        y1 = max(0.0, min(height, float(y1)))
        if x1 <= x0 or y1 <= y0:
            raise ValueError('裁剪区域为空')
        crop = (x0, max(0.0, height - y1), max(0.0, width - x1), y0)
    try:
        bitmap = page.render(scale=scale, crop=crop)
        try:
            return bitmap.to_pil().convert('RGB')
        finally:
            bitmap.close()
    except (PdfiumError, ValueError) as exc:
        raise PdfError(str(exc)) from exc
