"""Split source DOCX files into independent rich cards with deterministic shard output."""
import argparse
from collections import Counter, deque
import json
from concurrent.futures import ProcessPoolExecutor
from functools import partial
from hashlib import sha256
from io import BytesIO
from itertools import islice
import os
from pathlib import Path, PurePosixPath
import posixpath
import re
import shutil
import tempfile
from unicodedata import normalize
from zipfile import BadZipFile, ZipFile

from lxml import etree
from PIL import Image

from init_db import ROOT, config, json_line, resolve_soffice
from card_store import provenance
from formula_media import VECTOR_TYPES, flat_wmf_text, image_size, vector_previews

NS = {
    'w': 'http://schemas.openxmlformats.org/wordprocessingml/2006/main',
    'm': 'http://schemas.openxmlformats.org/officeDocument/2006/math',
    'a': 'http://schemas.openxmlformats.org/drawingml/2006/main',
    'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
    'wp': 'http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing',
    'v': 'urn:schemas-microsoft-com:vml',
    'o': 'urn:schemas-microsoft-com:office:office',
    'mc': 'http://schemas.openxmlformats.org/markup-compatibility/2006',
}
TOKEN = '\ufffc'
HEADER = re.compile(r'^\s*(\d{1,3})\s*(?:[．、]|\.(?!\d)|[)）])\s*')
HEADER_05 = re.compile(r'^\s*(?:(\d{1,3})\s*[.．、]\s*|[.．、]\s*)?[★☆\s]*'
                       r'(?=[（(\[［【]\s*(?:20\d{2}|19\d{2}|网络版))')
SECTION = re.compile(r'^(?:[一二三四五六七八九十]+\s*[、．.]\s*)?(单项选择题|多项选择题|'
                     r'单选题|多选题|选择题[ⅠⅡI]+|选择题|非选择题|实验题|计算题|填空题|解答题|综合题)')
BOOK_HEADING = re.compile(r'^(?:专题[一二三四五六七八九十0-9]|考点\s*\d|考向\s*\d|实验微专题\s*\d|组合创新练\s*\d|限时练|方法技巧)')
NOISE = re.compile(r'^(?:试卷第\s*\d+页|第\s*\d+页.*共\s*\d+页|学科网.*(?:下载|独家)|绝密[★☆].*启用前)$')
PREFACE = re.compile(r'^(?:答卷前|答题前|考生务必|考生必须|选择题每小题|作答选择题时|非选择题请|非选择题必须)')
ANSWER_HEADER = re.compile(r'^.{0,44}?(?:参考(?:答案(?:[及与和]解析)?|解答)(?:[及与和]评分(?:标准|细则|参考))?|'
                           r'答案[及与和](?:解析|详解)|答案解析|评分参考|试题答案)\s*[:：]?\s*$')
ANSWER = re.compile(r'^\s*(?:【(?:参考)?答案】|(?:参考)?答案\s*[:：]?)\s*')
SOLUTION = re.compile(r'【(?:解析|详解|解答)】|^\s*(?:解析|详解|解答|解题指导)(?:[:：\s]|(?=$|[（(\u3400-\u9fff]))\s*')
OPTION = re.compile(r'(?<![A-Za-z])([A-Ea-e])(?:[.．、](?![.．])|(?=[ \t]+[\u4e00-\u9fff]))')
PART = re.compile(r'^\s*[（(](\d{1,2})[）)]\s*')
CITATION_PUNCT = str.maketrans('（）［］【】，', '()[][],')
DEPENDENCY = re.compile(r'(?:根据|利用|由|结合|接着|沿用)\s*(?:上述|前面)?\s*第?\s*[（(](\d{1,2})[）)](?:问|小问|的结果)')
EXPERIMENT_FRAME = re.compile(r'实验|探究|验证|测量装置|测量电路|电阻箱|打点计时器|游标卡尺|螺旋测微器')
EXPERIMENT_TASK = re.compile(r'记录|读数|描点|作图|图线|图像|图象|操作|步骤|接线|连接电路|调节|'
                             r'器材|误差|测得|测定|测量|量程|实验原理|数据')
UNVERIFIED_SOLUTION = re.compile(
    r'AI\s*(?:生成|解析|解答|参考)|机器生成|人工智能生成|模型生成|非官方解析|民间解析|解析待核',
    re.IGNORECASE)
DIGEST = re.compile(r'^[0-9a-f]{64}$')
FAMILY_V2 = 'family-v2'
FAMILY_PUNCT = str.maketrans('，；：．（）［］－−＋％＝＜＞？！', ',;:.()[]--+%=<>?!')
FAMILY_NUMBER = re.compile(r'^\s*(?:第\s*\d{1,3}\s*题\s*[:：]?\s*|'
                           r'\d{1,3}\s*[.．、)）]\s*(?=[\u3400-\u9fff]))')
FAMILY_UNIT_GAP = re.compile(r'(?<=\d)\s+(?=(?:[kmcdμµn]?[ms]|[km]?g|kg|[kM]?Hz|'
                             r'[mk]?[NAVWJ]|Pa|kPa|C|K|T|Ω|eV)(?![^\W\u3400-\u9fff]))')
FAMILY_GENERIC = re.compile(r'(?:如图(?:[甲乙丙丁\d]+)?(?:所示)?|读图(?:判断|作答)?|'
                            r'(?:见|参见)(?:下图|附图|题图|图|原卷|题面|附件)|'
                            r'(?:请)?(?:选出|选择)?(?:下列|以下)(?:说法|选项|判断|叙述|各项)?中?[,]?'
                            r'(?:不?正确|错误|不?合理|不?符合题意)(?:的(?:一项)?(?:是|为)?)?|'
                            r'(?:请|试)?(?:求解|计算|作答|回答下列问题)|'
                            r'请选择(?:正确|错误)(?:答案|选项)|(?:单项|多项)?选择题|题干(?:缺失|待补))')
FAMILY_FIGURE = re.compile(r'如图|读图|(?:见|参见)(?:下图|附图|题图|图)|下图|图[甲乙丙丁\d]*所示')
UNVERIFIED_BODY = {'未适配图形或外链图', 'PDF 公式与图表转写待核'}
IMAGE_TYPES = {'.png','.jpg','.jpeg','.gif','.bmp','.tif','.tiff'}


def tag(prefix, name):
    return '{' + NS[prefix] + '}' + name


def xml(raw):
    return etree.fromstring(raw, parser=etree.XMLParser(resolve_entities=False, no_network=True))


def digest(raw):
    return sha256(raw).hexdigest()


def rich_text(runs, *, projected=False):
    return ''.join(run['value'] if run['kind']=='text' else
                   TOKEN if projected else run.get('text','') for run in runs)


def slice_runs(runs, start, stop=None):
    result = []
    at = 0
    for run in runs:
        length = len(run['value']) if run['kind']=='text' else 1
        left, right = max(start-at,0), min(stop-at,length) if stop is not None else length
        if left < right:
            result.append(dict(run,value=run['value'][left:right]) if run['kind']=='text' else run)
        at += length
    return result


def visible(runs):
    return bool(rich_text(runs, projected=True).strip())


class Source:
    def __init__(self, archive, badges, convert_vectors=True, soffice=None):
        self.badge_types = badges
        self.badge_star = None
        self.archive = archive
        self.assets = {}
        self.issues = []
        self.badges = 0
        self.rels = {item.get('Id'): item.get('Target') for item in
                     xml(archive.read('word/_rels/document.xml.rels'))
                     if item.get('TargetMode') != 'External'} if 'word/_rels/document.xml.rels' in archive.namelist() else {}

        self.media_metrics = Counter()
        self.media_meta = {}
        self.convert_vectors = convert_vectors
        self.soffice = soffice
        self.rasters = None

    def relationship(self, relation):
        target = self.rels.get(relation)
        if not target:
            return None
        part = target.lstrip('/') if target.startswith('/') else posixpath.normpath('word/' + target)
        try:
            return part, self.archive.read(part)
        except KeyError:
            return None

    def asset(self, raw, suffix):
        checksum = digest(raw)
        name = checksum[:24] + suffix
        self.assets[name] = raw
        return dict(path='assets/' + name, sha256=checksum)

    def size(self, node):
        extent = node.find('.//wp:extent', NS)
        if extent is not None:
            return int(extent.get('cx', '0')), int(extent.get('cy', '0'))
        shape_node = next(iter(node.xpath('.//v:shape | .//v:rect', namespaces=NS)), node)
        size = {}
        units = {'pt':12700,'in':914400,'cm':360000,'mm':36000,'px':9525}
        for key, value, unit in re.findall(r'(?:^|;)\s*(width|height)\s*:\s*([0-9.]+)\s*(pt|in|cm|mm|px)',
                                           shape_node.get('style','')):
            size[key] = round(float(value) * units[unit])
        return size.get('width', 0), size.get('height', 0)

    def preview(self, part):
        if self.rasters is None:
            media = {name: self.archive.read(name) for name in self.archive.namelist()
                     if name.startswith('word/media/') and PurePosixPath(name).suffix.lower() in VECTOR_TYPES}
            self.rasters = vector_previews(media, self.soffice) if self.convert_vectors else {}
        return self.rasters.get(part)

    def unresolved(self, text, preserved):
        self.issues.append(text)
        return dict(kind='text', value='［原图或公式待复核］', original_assets=preserved,
                    semantic_key=':'.join(entry['sha256'] for entry in preserved))

    def picture(self, node, relation, header, *, equation=False, original=()):
        width, height = self.size(node)
        loaded = self.relationship(relation)
        if not loaded:
            return self.unresolved('图片关系无内嵌文件', list(original))
        part, raw = loaded
        if header and 0 < width <= 230_000 and 0 < height <= 230_000:
            stars = self.badge_types.get(PurePosixPath(part).name)
            if stars:
                self.badges += 1
                self.badge_star = '★' * stars
                return None
        suffix = PurePosixPath(part).suffix.lower()
        retained = list(original)
        if equation or suffix not in IMAGE_TYPES:
            retained.append(self.asset(raw, suffix))
        if suffix == '.wmf' and (flat := flat_wmf_text(raw)):
            if not equation:
                self.media_metrics['vector_text'] += 1
                return dict(kind='text',value=flat,conversion='wmf_flat_text',original_assets=retained)
            math = etree.Element(tag('m','oMath'), nsmap={'m':NS['m']})
            etree.SubElement(etree.SubElement(math,tag('m','r')),tag('m','t')).text = flat
            self.media_metrics['ole_editable'] += 1
            return dict(kind='omml', text=flat, xml=etree.tostring(math,encoding='unicode'),
                        conversion='wmf_flat_text', original_assets=retained)
        source_hash = digest(raw)
        if suffix in VECTOR_TYPES:
            png = self.preview(part)
            if not png:
                self.media_metrics['ole_unresolved' if equation else 'vector_unresolved'] += 1
                return self.unresolved(f'{suffix} 预览转换待复核', retained)
            raw, suffix = png, '.png'
            self.media_metrics['ole_preview' if equation else 'vector_preview'] += 1
        elif suffix not in IMAGE_TYPES:
            return self.unresolved(f'未适配的图片格式 {suffix or part}', retained)
        elif equation:
            self.media_metrics['ole_preview'] += 1
        try:
            px, py = image_size(raw)
        except (OSError, ValueError):
            return self.unresolved('图片或公式预览文件不可读取', retained)
        if not width or not height:
            if width:
                height = round(width * py / px)
            elif height:
                width = round(height * px / py)
            else:
                width = min(round(px * 9525), 2700000 if not equation else 1800000)
                height = round(width * py / px)
        return dict(kind='image', **self.asset(raw, suffix), width_emu=width, height_emu=height,
                    **({'semantic_key':source_hash, 'original_assets':retained,
                        'conversion':'ole_preview' if equation else 'vector_preview'} if retained else {}))

    def object(self, node):
        refs = node.xpath('.//o:OLEObject', namespaces=NS)
        relation = refs[0].get(tag('r','id')) if refs else None
        loaded = self.relationship(relation)
        payload = [self.asset(loaded[1],'.bin')] if loaded else []
        images = node.xpath('.//a:blip/@r:embed | .//v:imagedata/@r:id', namespaces=NS)
        equation = bool(refs and (refs[0].get('ProgID') or '').startswith(('Equation.', 'MathType')))
        self.media_metrics['ole_total'] += int(equation)
        if equation and loaded:
            from mathtype_omml import convert_bin, native_card_run

            native = convert_bin(loaded[1])
            if native.xml:
                self.media_metrics['ole_editable'] += 1
                preview = self.relationship(images[0]) if len(images)==1 else None
                source_key = digest(preview[1]) if preview else payload[0]['sha256']
                return native_card_run(dict(semantic_key=source_key,original_assets=payload),native.xml)
            self.media_metrics['ole_native_fallback'] += 1
            self.media_metrics[f'ole_native_fallback: {native.reason}'] += 1
        if len(images) != 1:
            self.media_metrics['ole_unresolved'] += int(equation)
            return self.unresolved('OLE 公式无可唯一定位的预览', payload)
        return self.picture(node, images[0], False, equation=equation, original=payload)

    def runs(self, element, header=False):
        result = []

        def walk(node, style=None):
            if node.tag == tag('w','r'):
                style = {}
                align = node.find('w:rPr/w:vertAlign',NS)
                underline = node.find('w:rPr/w:u',NS)
                if align is not None and align.get(tag('w','val')) in ('subscript','superscript'):
                    style['align'] = align.get(tag('w','val'))
                if underline is not None and underline.get(tag('w','val')) not in ('none','0'):
                    style['underline'] = True
            if node.tag in (tag('m','oMath'),tag('m','oMathPara')):
                result.append(dict(kind='omml',xml=etree.tostring(node,encoding='unicode',with_tail=False),
                                   text=''.join(node.xpath('.//m:t/text()',namespaces=NS))))
                return
            if node.tag in (tag('w','drawing'),tag('w','pict')):
                refs = node.xpath('.//a:blip/@r:embed | .//v:imagedata/@r:id',namespaces=NS)
                if not refs:
                    boxes=node.findall('.//w:txbxContent',NS)
                    text=''.join(node.xpath('.//w:t/text()',namespaces=NS)).strip()
                    if boxes and (not text or re.fullmatch(r'\d+(?:\.\d+)?分',text)):
                        self.media_metrics['scoring_annotations']+=1
                        return
                    if boxes and text:
                        for box in boxes:
                            walk(box,style)
                        return
                    self.issues.append('未适配图形或外链图')
                for key in refs:
                    image = self.picture(node,key,header)
                    if image:
                        result.append(image)
                return
            if node.tag == tag('w','object'):
                result.append(self.object(node))
                return
            if node.tag == tag('mc','AlternateContent'):
                choices = node.findall('mc:Choice', NS)
                candidates = [c for c in choices if c.xpath('.//m:oMath | .//a:blip | .//w:object', namespaces=NS)]
                selected = candidates[0] if candidates else node.find('mc:Fallback', NS)
                if selected is not None:
                    walk(selected, style)
                return
            if node.tag in (tag('w','t'),tag('w','tab'),tag('w','br'),tag('w','cr')):
                value = node.text or '' if node.tag == tag('w','t') else '\t' if node.tag == tag('w','tab') else '\n'
                style = style or {}
                if result and result[-1]['kind']=='text' and result[-1].get('style',{})==style:
                    result[-1]['value'] += value
                else:
                    result.append(dict(kind='text',value=value,**({'style':style} if style else {})))
                return
            if node.tag in (tag('w','del'),tag('w','instrText')):
                return
            for child in node:
                walk(child,style)
        walk(element)
        return result

    def table(self, table):
        rows = []
        for tr in table.findall('w:tr',NS):
            cells = []
            for tc in tr.findall('w:tc',NS):
                merge = tc.xpath('w:tcPr/w:gridSpan | w:tcPr/w:vMerge | w:tbl',namespaces=NS)
                if merge:
                    self.issues.append('合并单元格或嵌套表格待复核')
                cells.append([self.runs(p) for p in tc.findall('w:p',NS)])
            rows.append(cells)
        return dict(kind='table',rows=rows)


def paragraph(runs):
    return dict(kind='paragraph',runs=runs)


def block_text(block):
    if block['kind']=='paragraph':
        return rich_text(block['runs'])
    return '\n'.join(' | '.join(' '.join(map(rich_text,cell)) for cell in row) for row in block['rows'])


def all_runs(blocks):
    for block in blocks:
        if block['kind']=='paragraph':
            yield from block['runs']
        else:
            for row in block['rows']:
                for cell in row:
                    for runs in cell:
                        yield from runs


def split_blocks(blocks, pattern, first_only=False):
    """Preserve tables and images while moving text marked as options into their own blocks."""
    head, groups = [], []
    target = head
    for block in blocks:
        if block['kind']=='table':
            target.append(block)
            continue
        runs = block['runs']
        text = rich_text(runs,projected=True)
        marks = list(pattern.finditer(text))
        if first_only:
            marks = marks[:1]
        expected = ((ord(groups[-1]['label'])-64) if groups else 0) if not first_only else len(groups)
        accepted = []
        for mark in marks:
            if not first_only and mark[0] == 'A、' and text[mark.end():].startswith('B') and not target:
                # A stem may start with a pair of objects, e.g. “A、B两艘快艇”.
                continue
            label = mark[1].upper()
            if (not first_only and mark[0].endswith('、') and text[:mark.start()].replace(TOKEN,' ').strip()
                    and not text[mark.start()-1].isspace()):
                continue
            if label == (str(expected+1) if first_only else chr(65+expected)):
                accepted.append(mark)
                expected += 1
        start = 0
        for mark in accepted:
            prefix = slice_runs(runs,start,mark.start())
            if visible(prefix):
                target.append(paragraph(prefix))
            target = []
            groups.append(dict(label=mark[1].upper(),blocks=target))
            start = mark.end()
        remainder = slice_runs(runs,start)
        if visible(remainder):
            target.append(paragraph(remainder))
    return head, groups


def clean_text(text):
    punctuation = str.maketrans('，。；：．（）［］－＋％', ',.;:.()[]-+%')
    return re.sub(r'\s+','',normalize('NFC',text).translate(punctuation))


def math_identity(node):
    name = etree.QName(node)
    if name.localname.endswith('Pr'):
        if name.localname in ('chr','begChr','endChr'):
            return name.localname,node.get(tag('m','val'),'')
        return None
    attributes = {etree.QName(k).localname:v for k,v in node.attrib.items()
                  if k != '{http://www.w3.org/XML/1998/namespace}space'}
    children = [item for child in node if (item := math_identity(child)) is not None]
    return name.localname,attributes,clean_text(node.text or ''),children


def shape(blocks):
    normalized = []
    for block in blocks:
        if block['kind']=='table':
            normalized.append(('table',[[shape([paragraph(p) for p in cell]) for cell in row] for row in block['rows']]))
            continue
        for run in block['runs']:
            if run['kind']=='text':
                value = clean_text(run['value'])
                if not value:
                    continue
                if run.get('semantic_key'):
                    normalized.append(('unresolved',run['semantic_key']))
                    continue
                role = run.get('style',{}).get('align','text')
                if normalized and normalized[-1][0]==role:
                    normalized[-1] = (role,normalized[-1][1]+value)
                else:
                    normalized.append((role,value))
            elif run['kind']=='image':
                normalized.append(('image',run.get('semantic_key',run['sha256'])))
            elif run['kind']=='omml' and run.get('conversion')=='mathtype_omml':
                # Preserve the original Word import identity for deduplication.
                normalized.append(('image',run['semantic_key']))
            else:
                normalized.append(('math',math_identity(xml(run['xml'].encode()))))
    return normalized


def family_text(text):
    text = FAMILY_UNIT_GAP.sub('', normalize('NFC', text).translate(FAMILY_PUNCT).strip())

    def gap(match):
        left, right = text[match.start()-1], text[match.end()]
        # Keep token boundaries in units, numbers and Latin text, including m s versus ms.
        if (left.isalnum() and right.isalnum()
                and not any('\u3400' <= char <= '\u9fff' for char in (left, right))):
            return ' '
        if ((left.isdecimal() and right in '.,') or (left in '.,' and right.isdecimal())
                or (left in '<>=+−-*/' and right in '<>=+−-*/')):
            return ' '
        return ''

    return re.sub(r'\s+', gap, text)


def family_math(node):
    """Keep OMML structure and operators while ignoring known layout properties."""
    name = node.tag
    if (not isinstance(name, str) or name in (
            tag('m','ctrlPr'), tag('m','oMathParaPr'), tag('w','rFonts'), tag('w','sz'),
            tag('w','szCs'), tag('w','color'), tag('w','lang'), tag('w','spacing'), tag('w','kern'))):
        return None
    if (name in (tag('w','b'), tag('w','i'), tag('w','bCs'), tag('w','iCs'))
            and node.get(tag('w','val')) in ('0','false','off')):
        return None
    attrs = {key: value for key, value in node.attrib.items()
             if key != '{http://www.w3.org/XML/1998/namespace}space'}
    children = []
    for child in node:
        item = family_math(child)
        if item is None:
            continue
        if item[0] == 'math_text' and children and children[-1][0] == 'math_text':
            children[-1] = ('math_text', children[-1][1] + item[1])
        else:
            children.append(item)
    if name in (tag('w','rPr'), tag('m','rPr')) and not (attrs or children):
        return None
    if name == tag('m','r') and not attrs and len(children) == 1:
        child = children[0]
        if child[0] == tag('m','t') and not child[1]:
            return 'math_text', child[2]
    children = [('math_text', family_text(item[1])) if item[0] == 'math_text' else item
                for item in children]
    if name == tag('m','oMathPara') and not attrs and len(children) == 1 and children[0][0] == tag('m','oMath'):
        return children[0]
    value = node.text or ''
    return name, attrs, value if name == tag('m','t') else family_text(value), children


def family_pixel_hash(raw, checksum):
    """Ignore raster encoding and DPI, preserving dimensions, color and transparency."""
    try:
        with Image.open(BytesIO(raw), formats=('PNG', 'JPEG', 'BMP', 'GIF', 'TIFF')) as image:
            # Never conflate animations, high-depth images or transformed views with a preview.
            if (getattr(image, 'n_frames', 1) != 1 or image.mode not in ('1', 'L', 'LA', 'P', 'RGB', 'RGBA')
                    or image.getexif().get(274, 1) != 1):
                return checksum
            profile = digest(image.info.get('icc_profile') or b'')
            pixels = sha256(json_line(['rgba-v1', image.size, profile]).encode())
            # Bound the extra RGBA allocation for high-resolution scans.
            for y in range(0, image.height, 512):
                strip = image.crop((0, y, image.width, min(y + 512, image.height)))
                pixels.update(strip.convert('RGBA').tobytes())
            return pixels.hexdigest()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        # Opaque formats (including vector originals) retain the verified byte identity.
        return checksum


def family_asset_hash(ref, root, assets=None):
    checksum = ref.get('sha256')
    if not isinstance(checksum, str) or not DIGEST.fullmatch(checksum):
        if root is not None or assets is not None:
            raise ValueError(f"题面素材缺少有效 SHA-256：{ref.get('path')}")
        return None
    if root is None and assets is None:
        return checksum
    rel = Path(ref['path'])
    if len(rel.parts) != 2 or rel.parts[0] != 'assets':
        raise ValueError(f'题面素材路径无效：{rel}')
    if root is not None:
        path = root / rel
        if path.resolve(strict=True) != path:
            raise ValueError(f'题面素材路径无效：{path}')
        raw = path.read_bytes()
    else:
        raw = assets.get(rel.name)
    if not raw or digest(raw) != checksum:
        raise ValueError(f'题面素材校验失败：{rel}')
    return family_pixel_hash(raw, checksum) if ref.get('kind') == 'image' else checksum


def family_blocks(blocks, asset_hash, *, strip_number=False):
    shaped = []
    for block in blocks:
        if block['kind'] == 'table':
            rows = [[family_blocks([paragraph(runs) for runs in cell], asset_hash)
                     for cell in row] for row in block['rows']]
            shaped.append(('table', rows))
            continue
        if block['kind'] != 'paragraph':
            raise ValueError(f"未知题面块：{block['kind']}")
        for index, run in enumerate(block['runs']):
            kind = run['kind']
            originals = tuple(asset_hash(ref) for ref in run.get('original_assets', []))
            if kind == 'image':
                checksum = asset_hash(run)
                shaped.append(('image', checksum, originals) if checksum and None not in originals
                              else ('unresolved',))
            elif kind == 'omml':
                shaped.append(('math', family_math(xml(run['xml'].encode()))))
            elif kind == 'text':
                value, style = run['value'], run.get('style', {})
                role = style.get('align', 'text')
                if run.get('semantic_key') or value.strip() == '［原图或公式待复核］':
                    shaped.append(('unresolved',))
                elif not value.strip() and style.get('underline'):
                    shaped.append(('blank',))
                elif shaped and shaped[-1][:2] == ('text', role):
                    previous = shaped[-1][2]
                    shaped[-1] = ('text', role, previous + (' ' if index == 0 else '') + value)
                else:
                    shaped.append(('text', role, value))
            else:
                raise ValueError(f'未知题面组件：{kind}')
    result = []
    for item in shaped:
        if item[0] != 'text':
            result.append(item)
            continue
        _, role, value = item
        if strip_number and not result and role == 'text':
            value = FAMILY_NUMBER.sub('', value)
        if value := family_text(value):
            result.append(('text', role, value))
    return result


def family_singleton(card):
    """An existing question ID isolates an item when its body supplies too little evidence."""
    ident = card.get('id')
    if not isinstance(ident, str) or not re.fullmatch(r'Q[0-9a-f]{24}', ident):
        raise ValueError('题面信息不足，且缺少可用于单独分族的题目 ID')
    return 'F' + digest(json_line([FAMILY_V2, 'singleton', ident]).encode())[:24]


def family_identity(card, *, asset_root=None, assets=None, db=None) -> str:
    """Use verified pixels when available, falling back to the original v2 byte fingerprint."""
    root = Path(asset_root).resolve(strict=True) if asset_root is not None else None
    uses_pixels = False

    def asset_hash(ref):
        nonlocal uses_pixels
        value = family_asset_hash(ref, root, assets)
        uses_pixels |= value != ref.get('sha256')
        return value

    def options(items):
        return [(item.get('label', '').upper(), family_blocks(item['blocks'], asset_hash))
                for item in items]

    stem = family_blocks(card['stem'], asset_hash, strip_number=True)
    top = options(card.get('options', []))
    parts = [(str(part.get('part_id', '')), family_blocks(part['blocks'], asset_hash),
              options(part.get('options', []))) for part in card.get('parts', [])]
    sections = [stem, *(blocks for _, blocks in top), *(blocks for _, blocks, _ in parts),
                *(blocks for _, _, choices in parts for _, blocks in choices)]

    def tokens(blocks):
        for item in blocks:
            if item[0] == 'table':
                for row in item[1]:
                    for cell in row:
                        yield from tokens(cell)
            else:
                yield item

    components = [item for blocks in sections for item in tokens(blocks)]
    text = ' '.join(item[2] for item in components if item[0] == 'text')
    embedded = any(item[0] == 'image' for item in components)
    substantial = (embedded or any(item[0] == 'math' for item in components)
                   or bool(FAMILY_GENERIC.sub('', text).strip(' \t.。,:;!?()[]【】、_…')))
    visuals = [run for run in all_runs(card.get('source_visual', [])) if run['kind'] == 'image']
    choice_gaps = (card.get('question_type') in ('单选','多选') and not (top or parts or embedded)
                   or any(not list(tokens(blocks))
                          for _, blocks in top + [choice for _, _, choices in parts for choice in choices]))
    needs_visual = (not substantial or any(item[0] == 'unresolved' for item in components)
                    or choice_gaps or (not embedded and FAMILY_FIGURE.search(text))
                    or UNVERIFIED_BODY.intersection(card.get('issues', []))
                    # Text-PDF extraction omits inline vectors and graphical equations.
                    or any(run.get('conversion') == 'pdf_question_region' for run in visuals))
    body = [FAMILY_V2, stem, top, parts]
    if needs_visual:
        visual_hashes = [asset_hash(run) for run in visuals]
        if not visual_hashes or None in visual_hashes:
            return family_singleton(card)
        body.append(visual_hashes)
    fingerprint = 'F' + digest(json_line(body).encode())[:24]
    if db is not None:
        # The offline rebuild maps pixel fingerprints back to established v2 family IDs.
        if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='family_pixel_aliases'").fetchone():
            row = db.execute('SELECT family_id FROM family_pixel_aliases WHERE fingerprint=?',
                             (fingerprint,)).fetchone()
            if row:
                return row[0]
        if uses_pixels:
            # Before a rebuild or after rollback, keep exact byte matches in the existing family.
            original = family_identity(card)
            if db.execute('SELECT 1 FROM questions WHERE family_id=? LIMIT 1', (original,)).fetchone():
                return original
    return fingerprint


def card_identity(stem, parts, options, *, legacy_family=False):
    body = [shape(stem), [[shape(p['blocks']), [shape(o['blocks']) for o in p['options']]]
                          for p in parts]]
    content = digest(json_line([body, [shape(o['blocks']) for o in options]]).encode())
    ident = 'Q'+content[:24]
    family = ('F'+digest(json_line(body).encode())[:24] if legacy_family
              else family_identity(dict(id=ident, stem=stem, parts=parts, options=options)))
    return dict(id=ident, family_id=family, content_hash=content)


def embedded_choice(card):
    """Detect whole-question choices accidentally left in a non-choice stem."""
    from answer_sections import choice_key
    if card['question_type'] in ('单选', '多选') or card['parts'] or card['options']:
        return False
    answer = '\n'.join(map(block_text, card['answer']))
    if not choice_key(answer):
        return False
    text = '\n'.join(map(block_text, card['stem']))
    # A request to order labelled steps or fill several blanks is not a choice item.
    return bool(re.search(r'[（(]\s*[）)]', text) and
                (has_figures(card) or len(set(re.findall(r'[A-D](?=[.．、])', text))) >= 3))


def make_card(item, pool, source_file, topic):
    from answer_sections import choice_key

    section = item['section']
    stem, parts = split_blocks(item['question'], PART, first_only=True)
    options = []
    answer = '\n'.join(map(block_text,item['answer'])).strip()
    key = choice_key(answer)
    # A collection can carry an experiment heading across subsequent exam papers.
    # Require a complete labelled question before overriding that heading.
    if not parts and ('实验' not in section or key):
        potential_stem, potential_options = split_blocks(stem, OPTION)
        whole_choice = len(potential_options) == 4 and re.search(
            r'[（(]\s*[）)]', ''.join(map(block_text, potential_stem)))
        if len(potential_options) >= 2 and ('实验' not in section or whole_choice):
            stem, options = potential_stem, potential_options
    if options:
        kind = '多选' if item['multi'] or '多项选择' in section or section=='多选题' or (key and len(key)>1) else '单选'
    elif '实验' in section or (
            section in ('非选择题','解答题','综合题') and parts
            and is_experiment(item['question'])):
        kind = '实验'
    elif '填空' in section:
        kind = '填空'
    elif (section!='非选择题' and '选择题' in section) or section in ('单选题','多选题'):
        kind = '多选' if ('多项' in section or section=='多选题') else '单选'
    elif parts or re.search(r'求[：:（(]?|计算', ''.join(map(block_text,stem))):
        kind = '计算'
    else:
        kind = '填空'
    issues = list(item['issues'])
    solution = item['solution']
    pending_solution = []
    if solution and (UNVERIFIED_SOLUTION.search(Path(source_file).name)
                     or UNVERIFIED_SOLUTION.search(Path((item.get('paired_source') or {}).get('file','')).name)
                     or UNVERIFIED_SOLUTION.search(block_text(solution[0])[:80])):
        pending_solution, solution = solution, []
        issues.append('解析来源未经核验')
    if topic['code'] is None:
        issues.append('主板块待核')
    if kind in ('单选','多选'):
        if len(options) < 3 or any(not o['blocks'] for o in options):
            issues.append('选项不齐')
        if not key or not set(key).issubset({o['label'] for o in options}):
            issues.append('选择题答案键待核')
        elif kind=='多选' and len(key)<2:
            issues.append('多选题答案数量待核')
    for part in parts:
        head, choices = split_blocks(part['blocks'], OPTION)
        starts = sum(bool(re.match(r'\s*[Aa][.．、]', block_text(block))) for block in part['blocks'])
        written_substeps = len(choices)<3 and any(
            re.match(r'\s*[a-e][.．、]',block_text(block)) for block in part['blocks'])
        if len(choices) >= 2 and starts <= 1 and not written_substeps:
            part['blocks'], part['options'] = head, choices
        else:
            part['options'] = []
        part['part_id'] = part.pop('label')
        text = ''.join(map(block_text,part['blocks']))
        part['depends_on'] = sorted({n for n in DEPENDENCY.findall(text) if int(n)<int(part['part_id'])},key=int)
        points = re.search(r'[（(](\d{1,2})\s*分[）)]',text)
        part['max_points'] = int(points[1]) if points else None
    if not stem and not parts:
        issues.append('题干为空')
    if not item['answer']:
        issues.append('原标准答案缺失')
    if not item['solution']:
        issues.append('解析缺失')
    if item.get('paired_source') and parts and item['answer'] and not item['solution']:
        printed = {n for n in re.findall(r'(?<!\.)[（(](\d{1,2})[）)]', answer)}
        if printed and not {p['part_id'] for p in parts}.issubset(printed):
            issues.append('配套标准答案缺小问')
    return dict(**card_identity(stem,parts,options,legacy_family=True),
                topic_code=topic['code'],topic_name=topic['name'],question_type=kind,
                stem=stem,options=options,parts=parts,answer=item['answer'],solution=solution,
                solution_source='official' if solution else 'missing',
                status='incomplete' if issues else 'ready',issues=sorted(set(issues)),
                **({'pending_solution':pending_solution} if pending_solution else {}),
                **({'answer_source':item['paired_source']} if item.get('paired_source') else {}),
                source=dict(pool=pool,source_file=source_file,source_question_no=item['source_no'],
                            index_position=item['position'],year=item['year'],region=item['region'],
                            legacy_star=item['star']))



def is_experiment(blocks):
    text = '\n'.join(map(block_text,blocks))
    return bool(EXPERIMENT_FRAME.search(text) and len(set(EXPERIMENT_TASK.findall(text)))>=2)


def book_header(runs):
    text = rich_text(runs, projected=True).replace(TOKEN, ' ')
    heading = HEADER_05.match(text)
    if not heading:
        return None
    offset = heading.end()
    year = region = source_no = None
    multi = False
    while offset < len(text):
        offset += len(text[offset:])-len(text[offset:].lstrip())
        if offset == len(text) or text[offset] not in '（([［【':
            break
        opening = text[offset].translate(CITATION_PUNCT)
        closing = ')' if opening == '(' else ']'
        depth = 0
        end = offset
        for i in range(offset, len(text)):
            value = text[i].translate(CITATION_PUNCT)
            if value==opening:
                depth+=1
            if value==closing:
                depth-=1
                if not depth:
                    end=i+1
                    break
        if end==offset:
            break
        value=text[offset+1:end-1].strip()
        if value in ('单选','多选','网络版','多项选择','单项选择'):
            multi |= '多' in value
        elif match:= re.match(r'((?:19|20)\d{2})([^,，]*)',value):
            year = int(match[1])
            region = match[2].strip() or None
            suffix=value[match.end():].lstrip(',， ')
            first=re.split(r'[,，]',suffix,maxsplit=1)[0].strip()
            if first and '分' not in first:
                source_no=first
        elif re.fullmatch(r'\d+(?:\.\d+)?分',value):
            pass
        else:
            break
        offset=end
    if year is None:
        return None
    star_match = re.search(r'[★☆]+',text[:heading.end()])
    return dict(index_no=int(heading[1]) if heading[1] else None, source_no=source_no,
                year=year, region=region, multi=multi, offset=offset, star=star_match[0] if star_match else None)


def source_rules(filename):
    """Optional local corrections for a known edition, keyed by its exact filename."""
    path = ROOT / 'config/docx_local.json'
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding='utf-8')).get(Path(filename).name, {})


def body_packets(path, convert_vectors=True, *, soffice=None):
    """Read the original order and rank, leaving formula fidelity to the media adapter."""
    packets=[]
    with ZipFile(path) as z:
        reader=Source(z,source_rules(path).get('badges', {}),convert_vectors,soffice)
        for position,node in enumerate(xml(z.read('word/document.xml')).find('w:body',NS),1):
            reader.badge_star=None
            reader.issues.clear()
            if node.tag==tag('w','p'):
                plain=''.join(node.xpath('.//w:t/text()',namespaces=NS)).strip()
                runs=reader.runs(node,header=bool(HEADER_05.match(plain)))
                if not visible(runs):
                    continue
                block=paragraph(runs)
            elif node.tag==tag('w','tbl'):
                plain=''
                block=reader.table(node)
            else:
                continue
            packets.append(dict(block,position=position,plain=plain,star=reader.badge_star,
                                issues=list(reader.issues)))
        return packets, reader.assets, dict(reader.media_metrics, ignored_badges=reader.badges)


def parse_packets(packets, pool, topic, source_file, per_number, *, supplement=None):
    from answer_sections import clean_number, inline_markup, pair_answers

    raw_items=[]
    appendix=[]
    current=None
    section=''
    bucket='question'
    saw_section=False
    in_appendix=False
    correction = source_rules(source_file).get('delayed_solution')
    stats=dict(file=source_file, recognized=0, noise_blocks=0, unassigned_content_blocks=0,
               unmapped_topic_questions=[], appendix_blocks=0, paired_answers=0)

    def finish():
        nonlocal current
        if current is not None:
            raw_items.append(current)
            current=None

    for packet in packets:
        plain=packet['plain']
        if in_appendix:
            appendix.append(packet)
            continue
        if pool in ('04','PDF') and ANSWER_HEADER.match(plain) and (current or raw_items):
            finish()
            in_appendix=True
            continue
        if packet['kind']=='table':
            if current is not None:
                current[bucket].append(dict(kind='table',rows=packet['rows']))
                current['issues'].extend(packet['issues'])
            else:
                stats['unassigned_content_blocks']+=1
            continue
        if sec:=SECTION.match(plain):
            finish()
            section=sec[1]
            saw_section=True
            stats['noise_blocks']+=1
            continue
        if BOOK_HEADING.match(plain):
            finish()
            if plain.startswith(('实验微专题','组合创新练')):
                section='实验题'
            elif plain.startswith(('考点','专题')):
                section=''
            stats['noise_blocks']+=1
            continue
        if NOISE.match(plain):
            stats['noise_blocks']+=1
            continue
        runs=packet['runs']
        projected=rich_text(runs,projected=True)
        heading=None
        if pool=='05' and HEADER_05.match(plain):
            heading=book_header(runs)
        elif pool in ('04','PDF'):
            header=HEADER.match(projected.replace(TOKEN, ' '))
            if header and PREFACE.match(projected[header.end():].lstrip()) and not saw_section:
                stats['noise_blocks']+=1
                continue
            previous=current['index_no'] if current else raw_items[-1]['index_no'] if raw_items else 0
            if header:
                n=int(header[1])
                # Require increasing numbering inside a paper. A new section may start at a new index.
                sequential=n==previous+1 or bool(section and current is None and n>previous)
                if sequential and (n==1 or saw_section or previous) and (
                        visible(slice_runs(runs,header.end())) or TOKEN in projected or pool=='PDF'):
                    heading=dict(index_no=n,source_no=clean_number(header[1]),offset=header.end(),
                                 year=packet.get('year'),region=packet.get('region'),multi=False,star=None)
        if heading:
            finish()
            n=heading['index_no'] or (raw_items[-1]['index_no']+1 if raw_items else 1)
            number=heading['source_no'] or str(n)
            if pool=='05' and not heading['source_no']:
                # The book sometimes omits the original exam's number. Preserve the actual in-book locator.
                number='书内'+number
            offset=heading['offset']
            prefix=[run for run in slice_runs(runs,0,offset) if run['kind']!='text' or run.get('semantic_key')]
            content=prefix+slice_runs(runs,offset)
            current=dict(issues=list(packet['issues']),position=packet['position'],index_no=n,source_no=number,
                         year=heading['year'],region=heading['region'],star=heading['star'] or packet['star'],
                         multi=heading['multi'],section=section,question=[],answer=[],solution=[])
            bucket='question'
            if visible(content):
                current[bucket].append(paragraph(content))
            continue
        if current is None:
            stats['unassigned_content_blocks']+=bool(plain)
            continue
        if (correction and pool == correction['pool'] and raw_items and correction['prefix']
                and plain.startswith(correction['prefix'])):
            previous=raw_items[-1]
            if ([previous['year'], previous['region'], previous['source_no']] == correction['previous']
                    and [current['year'], current['region'], current['source_no']] == correction['current']
                    and not previous['solution'] and current['solution']):
                previous['issues'].extend(packet['issues'])
                inline_markup(previous,'answer',runs)
                stats['out_of_order_solutions']=1
                continue
        current['issues'].extend(packet['issues'])
        bucket=inline_markup(current,bucket,runs,allow_inline=pool=='05')
    finish()
    stats['recognized']=len(raw_items)
    if appendix:
        stats['appendix_blocks']=len(appendix)
        stats['paired_answers']+=pair_answers(raw_items,appendix,reference=source_file)
    if supplement is not None:
        blocks, ref=supplement
        stats['paired_answers']+=pair_answers(raw_items,blocks,reference=ref)
        stats['answer_file']=ref
    items=[]
    for current in raw_items:
        assigned=per_number.get(str(current['index_no']),topic)
        if assigned is None:
            stats['unmapped_topic_questions'].append(current['index_no'])
        else:
            items.append(make_card(current,pool,source_file,assigned))
    return items,stats


def parse_source(task, *, soffice=None):
    path,pool,topic,source_file,per_number,*rest=task
    pair=rest[0] if rest else None
    packets, assets, media=body_packets(path, soffice=soffice)
    supplement=None
    if pair:
        answer_path,answer_ref=pair
        answer_packets, answer_assets, answer_metrics=body_packets(answer_path, soffice=soffice)
        assets.update(answer_assets)
        media=dict(Counter(media)+Counter(answer_metrics))
        supplement=(answer_packets,answer_ref)
    cards, stats=parse_packets(packets,pool,topic,source_file,per_number,supplement=supplement)
    stats.update(media)
    return cards,assets,stats


def write_card(card, assets, root):
    folder = root/card['id']
    if folder.is_dir():
        return
    root.mkdir(parents=True,exist_ok=True)
    stage = Path(tempfile.mkdtemp(dir=root,prefix='.card-'))
    try:
        names = {Path(ref['path']).name for ref in asset_refs(card)}
        if names:
            (stage/'assets').mkdir()
        for name in names:
            (stage/'assets'/name).write_bytes(assets[name])
        (stage/'card.json').write_text(json_line(card)+'\n',encoding='utf-8')
        stage.rename(folder)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def prompt_blocks(card):
    """Student-visible blocks in the same order as write_question, including sub-options."""
    for section in (card, *card['parts']):
        yield from (section['stem'] if section is card else section['blocks'])
        for option in section.get('options', ()):
            yield from option['blocks']


def figures(blocks):
    # OLE formula previews can be replaced by native Word equations during rendering.
    return (run for run in all_runs(blocks)
            if run['kind'] == 'image' and run.get('conversion') != 'ole_preview')


def has_figures(card):
    return any(figures(prompt_blocks(card)))


def missing_figure_reference(card):
    blocks = list(prompt_blocks(card))
    return (not any(figures(blocks)) and not any(b['kind'] == 'table' for b in blocks)
            and bool(FAMILY_FIGURE.search(''.join(map(block_text, blocks)))))


def card_blocks(card):
    return [*prompt_blocks(card), *card['answer'],*card['solution'],
            *card.get('source_visual',[]),*card.get('solution_visual',[]),
            *card.get('pending_solution',[])]


def asset_refs(card):
    for run in all_runs(card_blocks(card)):
        if run['kind']=='image':
            yield run
        yield from run.get('original_assets', [])


def has_family_version(db):
    return any(row[1] == 'family_algo_version' for row in db.execute('PRAGMA table_info(questions)'))


def materialize_family(card, *, versioned, existing=None, asset_root=None, legacy_family=None,
                       assets=None, db=None):
    if existing is not None:
        # The DB value is already materialized, including any reviewed override.
        card['family_id'] = existing['family_id']
        if versioned:
            card['family_algo_version'] = existing['family_algo_version']
    elif versioned:
        card.update(family_id=family_identity(card, asset_root=asset_root, assets=assets, db=db),
                    family_algo_version=FAMILY_V2)
    else:
        identity = legacy_family or card_identity(card['stem'], card['parts'], card['options'],
                                                  legacy_family=True)['family_id']
        card['family_id'] = identity
    if not versioned:
        card.pop('family_algo_version', None)


def insert_card(db, card, *, versioned=None):
    stem = '\n'.join(map(block_text,card['stem']+[
        b for part in card['parts'] for b in part['blocks']]))
    columns = ('id,family_id,content_hash,topic_code,topic_name,question_type,stem_text,'
               'has_images,has_solution,card_relpath,solution_source,status')
    values = (card['id'],card['family_id'],card['content_hash'],card['topic_code'],card['topic_name'],
              card['question_type'],stem,has_figures(card),bool(card['solution']),
              f"cards/{card['id']}/card.json",provenance(card),card['status'])
    if versioned is None:
        versioned = has_family_version(db)
    if versioned:
        columns += ',family_algo_version'
        values += (card['family_algo_version'],)
    db.execute(f"INSERT INTO questions ({columns}) VALUES ({','.join('?' for _ in values)})", values)
    db.executemany('INSERT INTO question_parts VALUES (?,?,?,?,?)',
                   ((card['id'],p['part_id'],json_line(p['depends_on']),p['max_points'],
                     '\n'.join(map(block_text,p['blocks']))) for p in card['parts']))


def record_source(db, card):
    s = card['source']
    db.execute('INSERT OR IGNORE INTO question_sources VALUES (?,?,?,?,?,?,?,?)',
               (card['id'],s['pool'],s['source_file'],s['source_question_no'],
                s['year'],s['region'],s['legacy_star'],s['index_position']))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('files',nargs='+',type=Path)
    ap.add_argument('--pool',required=True,choices=('04','05'))
    ap.add_argument('--answer-file',type=Path,help='仅单卷输入，与其明确配对的独立答案 DOCX')
    ap.add_argument('--topic',help='显式统一板块码；05 可使用专题文件名推断')
    ap.add_argument('--topic-map',type=Path,help='按相对文件路径及原题号定位统一板块的 JSON')
    ap.add_argument('--jobs',type=int,default=2)
    ap.add_argument('--source-root',required=True,type=Path,help='记录相对出处的根目录')
    ap.add_argument('--shard',required=True,type=Path,help='v2/shards 下的新分片目录')
    ap.add_argument('--shard-only',action='store_true',help=argparse.SUPPRESS)
    ap.add_argument('--allow-pending-topics',action='store_true',help='仅拆分片，未判板块的题保留供复核')
    ap.add_argument('--soffice',type=Path,help='LibreOffice 可执行文件路径，用于转录向量公式')
    a=ap.parse_args()
    try:
        soffice = resolve_soffice(a.soffice) if a.soffice is not None else None
    except FileNotFoundError as exc:
        ap.error(str(exc))
    if a.jobs<1:
        ap.error('jobs 须为正数')
    if a.answer_file and (len(a.files)!=1 or a.pool!='04'):
        ap.error('--answer-file 须与一份 04 试卷配对')
    out=a.shard.resolve()
    if not out.is_relative_to(ROOT/'shards') or out==ROOT/'shards':
        ap.error('分片目录须在 v2/shards 内')
    out.mkdir(parents=True,exist_ok=False)
    topics=config()['topics']
    by_code={t['code']:t for t in topics}
    tasks=[]
    pair = None
    if a.answer_file:
        answer_path = a.answer_file.resolve(strict=True)
        if (answer_path.suffix.lower()!='.docx' or not answer_path.is_relative_to(a.source_root.resolve())
                or answer_path==a.files[0].resolve(strict=True)):
            ap.error('独立答案须为同题源根目录内的另一份 DOCX')
        pair=(answer_path,answer_path.relative_to(a.source_root.resolve()).as_posix())
    map_files=json.loads(a.topic_map.read_text(encoding='utf-8'))['files'] if a.topic_map else {}
    for file in sorted({p.resolve() for p in a.files}):
        if not file.is_relative_to(a.source_root.resolve()) or file.suffix.lower()!='.docx':
            ap.error(f'输入须为题源根目录内的 DOCX：{file}')
        rel=file.relative_to(a.source_root.resolve()).as_posix()
        possible=[(len(label),t['code']) for t in topics for label in (t['name'],*t['aliases'])
                  if label in file.stem] if a.pool=='05' else []
        code=a.topic or (max(possible)[1] if possible else None)
        topic=by_code.get(code)
        if a.topic and topic is None:
            ap.error(f'未知板块码：{a.topic}')
        mapping={str(no):by_code[name] for no,name in map_files.get(rel,{}).items()}
        if topic is None and a.allow_pending_topics:
            topic={'code':None,'name':'待分类'}
        if topic is None and not mapping:
            ap.error(f'无法确定 {file.name} 的统一主板块，请提供 --topic 或 --topic-map')
        tasks.append((file,a.pool,topic,rel,mapping,pair))
    print(json_line(run_shard(tasks, partial(parse_source, soffice=soffice), out, a.jobs)))


def ordered_workers(executor, worker, tasks, window):
    """Bound retained package bytes while consuming results in source order."""
    pending=iter(tasks)
    queue=deque((task,executor.submit(worker,task)) for task in islice(pending,window))
    while queue:
        yield queue.popleft()
        if task:=next(pending,None):
            queue.append((task,executor.submit(worker,task)))


def run_shard(tasks, worker, out, jobs):
    seen=set()
    report=dict(files=[],ready=0,incomplete=0,duplicates=0,answer_conflicts=0,skipped_files=0,
                images=0,omml=0,tables=0)
    issue_counts=Counter()
    with (ProcessPoolExecutor(max_workers=jobs) as executor,
          (out/'cards.jsonl').open('w',encoding='utf-8') as rows,
          (out/'profile_tasks.jsonl').open('w',encoding='utf-8') as profile_rows,
          (out/'solution_tasks.jsonl').open('w',encoding='utf-8') as solution_rows):
        for task,future in ordered_workers(executor,worker,tasks,2*jobs):
            try:
                cards, assets, stats=future.result()
            except (OSError,ValueError,KeyError,etree.XMLSyntaxError, BadZipFile) as exc:
                report['skipped_files']+=1
                report['files'].append(dict(file=task[3],error=str(exc)))
                continue
            report['files'].append(stats)
            if not cards:
                report['skipped_files']+=1
            for card in cards:
                key=card['id']
                version = digest(json_line(card).encode())[:24]
                variant = f'variants/{version}/cards'
                write_card(card,assets,out/variant)
                if key not in seen:
                    seen.add(key)
                    profile_rows.write(json_line(dict(question_id=key,topic=card['topic_name'],type=card['question_type'],
                        status=card['status'],card_relpath=f'{variant}/{key}/card.json',
                        stem='\n'.join(map(block_text,card['stem'])),parts=[
                            dict(part_id=p['part_id'],stem='\n'.join(map(block_text,p['blocks']))) for p in card['parts']]))+'\n')
                    if card['solution_source']=='missing' and card['answer'] and set(card['issues'])=={'解析缺失'}:
                        solution_rows.write(json_line(dict(question_id=key,card_relpath=f'{variant}/{key}/card.json',
                                                           standard_answer=card['answer']))+'\n')
                rows.write(json_line(dict(question_id=key,source=card['source'],status=card['status'],
                    card_relpath=f'{variant}/{key}/card.json',answer_fingerprint=answer_fingerprint(card)))+'\n')
                report[card['status']]+=1
                issue_counts.update(card['issues'])
                blocks=card_blocks(card)
                generated=list(all_runs(blocks))
                report['images']+=sum(r['kind']=='image' for r in generated)
                report['omml']+=sum(r['kind']=='omml' for r in generated)
                report['tables']+=sum(b['kind']=='table' for b in blocks)
    report['duplicates']=report['ready']+report['incomplete']-len(seen)
    report['issues']=dict(issue_counts)
    (out/'report.json').write_text(json_line(report)+'\n',encoding='utf-8')
    return report


def answer_fingerprint(card):
    from answer_sections import choice_key

    if not card['answer']:
        return None
    text = '\n'.join(map(block_text,card['answer'])).strip()
    if text.startswith(('见解析','见原卷评分解答','略')):
        return None
    if card['question_type'] in ('单选','多选'):
        return choice_key(text)
    return digest(json_line(shape(card['answer'])).encode())


def load_staged(shard, record):
    key=record['question_id']
    incoming=(shard/record['card_relpath']).resolve(strict=True)
    if not incoming.is_relative_to(shard.resolve()) or incoming.parent.name!=key or incoming.name!='card.json':
        raise ValueError(f'无效的分片题卡地址：{incoming}')
    card=json.loads(incoming.read_text(encoding='utf-8'))
    if key!=card['id'] or not DIGEST.fullmatch(card['content_hash']) or key!='Q'+card['content_hash'][:24]:
        raise ValueError(f'分片题卡 ID 不一致：{key}')
    card['solution_source']=provenance(card)
    return incoming,card


def copy_assets(card, source, destination):
    refs={entry['path']:entry['sha256'] for entry in asset_refs(card)}
    if refs:
        (destination/'assets').mkdir(parents=True,exist_ok=True)
    for name,checksum in refs.items():
        rel=Path(name)
        if len(rel.parts)!=2 or rel.parts[0]!='assets':
            raise ValueError(f'题卡图片或原组件路径无效：{name}')
        target=destination/rel
        raw=(source/rel).read_bytes()
        if digest(raw)!=checksum:
            raise ValueError(f'分片素材校验值不一致：{name}')
        if target.is_file():
            if digest(target.read_bytes())!=checksum:
                raise ValueError(f'题卡已有同名不同内容的素材：{name}')
            continue
        with tempfile.NamedTemporaryFile(dir=target.parent,delete=False) as handle:
            handle.write(raw)
            partial=Path(handle.name)
        try:
            os.replace(partial,target)
        finally:
            partial.unlink(missing_ok=True)


if __name__=='__main__':
    main()
