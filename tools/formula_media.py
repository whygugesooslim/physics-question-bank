"""Recover a provable flat subset of WMF text, and preserve other vector previews as PNG."""
import hashlib
from io import BytesIO
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import warnings

from PIL import Image, ImageChops
from pdf_io import open_pdf_render, render_page_image

from init_db import ROOT, office_command, office_environment

VECTOR_TYPES = frozenset(('.wmf', '.emf'))
# These records affect the context without painting any stroke, fill or second text run.
CONTEXT = {0x0102, 0x0201, 0x0209, 0x020B, 0x020C, 0x0214, 0x0107,
           0x0108, 0x012E, 0x0103, 0x020D, 0x020E, 0x0104, 0x0106}


def flat_wmf_text(data):
    """Read one flat glyph run with a known font encoding and no other drawing."""
    if len(data) < 46 or data[:4] != bytes.fromhex('d7cdc69a'):
        return None
    try:
        kind, header, version, words, slots, _, _ = struct.unpack_from('<HHHIHIH', data, 22)
        if (kind, header, version) != (1, 9, 0x300) or words*2 != len(data)-22 or not 0 < slots <= 128:
            return None
        objects, font, result = {}, None, None
        i = 40
        while i + 6 <= len(data):
            size, op = struct.unpack_from('<IH', data, i)
            end = i + 2 * size
            if size < 3 or end > len(data):
                return None
            payload = data[i+6:end]
            i = end
            if op == 0:
                return result if not payload and end == len(data) else None
            if op in (0x02FB, 0x02FA, 0x02FC):
                index = next(x for x in range(slots) if x not in objects)
                objects[index] = (op, payload)
            elif op == 0x012D:
                (key,) = struct.unpack('<H', payload)
                active_op, active_value = objects.get(key, (None, None))
                if active_op == 0x02FB:
                    font = active_value
            elif op == 0x01F0:
                (key,) = struct.unpack('<H', payload)
                objects.pop(key, None)
            elif op == 0x0626:
                escape, count = struct.unpack_from('<HH', payload)
                if escape != 15 or len(payload) != 4+count+count%2:
                    return None
            elif op == 0x0A32 and result is None and font:
                _, _, count, flags = struct.unpack_from('<hhHH', payload)
                if flags or len(payload) < 8 + count or not 1 <= count <= 50:
                    return None
                face = font[18:].split(b'\0',1)[0]
                if struct.unpack_from('<hh',font,4)!=(0,0):
                    return None
                raw = payload[8:8+count]
                if font[13]==0x86 and face in ('宋体'.encode('gbk'), b'SimSun'):
                    decoded=raw.decode('gbk')
                    if not re.fullmatch(r'[\u3400-\u9fff，。；：、（）《》？！“”‘’\s]+',decoded) or not decoded.strip():
                        return None
                    result=decoded
                elif font[13]==0 and face in (b'Times New Roman',b'Arial'):
                    if not re.fullmatch(rb'[A-Za-z0-9 .+=*/()%-]+',raw) or not raw.strip():
                        return None
                    result=raw.decode('ascii')
                else:
                    return None
            elif op not in CONTEXT:
                return None
    except (struct.error, IndexError, StopIteration, UnicodeDecodeError):
        pass
    return None


def rasterize(preview_pdf):
    """Find visible ink and render the cropped formula at up to 600 DPI."""
    with open_pdf_render(preview_pdf) as doc:
        if len(doc) != 1:
            return None
        page = doc[0]
        try:
            width, height = page.get_size()
            scale = 120 / 72
            image = render_page_image(page, scale=scale)
            box = ImageChops.difference(image, Image.new('RGB', image.size, 'white')).getbbox()
            if not box:
                return None
            x0 = max(0.0, (box[0] - 2) / scale)
            y0 = max(0.0, (box[1] - 2) / scale)
            x1 = min(width, (box[2] + 2) / scale)
            y1 = min(height, (box[3] + 2) / scale)
            if x1 <= x0 or y1 <= y0:
                return None
            scale = min(600 / 72, 1800 / max(x1 - x0, y1 - y0))
            cropped = render_page_image(page, scale=scale, clip=(x0, y0, x1, y1))
            if cropped.width < 3 or cropped.height < 3:
                return None
            stream = BytesIO()
            cropped.save(stream, format='PNG')
            return stream.getvalue()
        finally:
            page.close()


def conversion_batches(command, paths, limit=30000):
    """Keep the quoted command line below Windows' UTF-16 limit, including spaces."""
    def units(args):
        return len(subprocess.list2cmdline(args).encode('utf-16-le')) // 2

    base = units(command) + 1  # trailing NUL
    used, batch = base, []
    for path in paths:
        cost = units([path]) + 1
        if base + cost > limit:
            raise ValueError('单个公式文件路径过长，请缩短项目目录名')
        if used + cost > limit:
            yield batch
            used, batch = base, []
        batch.append(path)
        used += cost
    if batch:
        yield batch


def vector_previews(media, soffice=None):
    """Convert one DOCX's unique metafiles in an isolated Draw profile."""
    if not media:
        return {}
    cache = ROOT / 'shards/.formula-preview-cache-v2'
    cache.mkdir(parents=True, exist_ok=True)
    output = {}
    missing = {}
    for name, raw in sorted(media.items()):
        key = hashlib.sha256(raw).hexdigest()
        path = cache / (key + '.png')
        if path.is_file():
            output[name] = path.read_bytes()
        else:
            missing.setdefault(key, (Path(name).suffix.lower(), raw, []))[2].append(name)
    if not missing:
        return output
    try:
        command = office_command(soffice)
    except FileNotFoundError:
        if soffice is not None or os.environ.get('SOFFICE_PATH'):
            raise
        return output
    with tempfile.TemporaryDirectory(prefix='draw-', dir=cache) as work:
        work = Path(work)
        target = work / 'pdf'
        target.mkdir()
        files = []
        for key, (ext, raw, _) in missing.items():
            path = work / (key + ext)
            path.write_bytes(raw)
            files.append(str(path))
        prefix = [command, f'-env:UserInstallation={(work/"profile").as_uri()}',
                  '--headless', '--convert-to', 'pdf:draw_pdf_Export', '--outdir', str(target)]
        errors = []
        with office_environment(work) as env:
            for batch in conversion_batches(prefix, files):
                try:
                    result = subprocess.run([*prefix, *batch], env=env, capture_output=True,
                                            timeout=max(90, 2*len(batch)), check=False)
                    if result.returncode:
                        errors.append(f'LibreOffice 返回 {result.returncode}')
                except (OSError, subprocess.TimeoutExpired) as exc:
                    errors.append(f'{type(exc).__name__}（本批 {len(batch)} 个文件）')
        converted = 0
        for key, (_, _, names) in missing.items():
            pdf = target / (key + '.pdf')
            if not pdf.is_file():
                continue
            try:
                png = rasterize(pdf)
            except (RuntimeError, ValueError):
                continue
            if png:
                tmp = work / (key + '.png')
                tmp.write_bytes(png)
                os.replace(tmp, cache / tmp.name)
                output.update((name, png) for name in names)
                converted += 1
        if errors or converted < len(missing):
            reason = '。'.join(dict.fromkeys(errors)) or '未生成有效的预览图片'
            warnings.warn(f'公式预览转换成功 {converted}/{len(missing)}。{reason}', RuntimeWarning)
    return output


def image_size(raw):
    with Image.open(BytesIO(raw)) as image:
        return image.size
