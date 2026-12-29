"""Render locked packs as editable Word and PDF or explicitly adopt an audited pack."""
import argparse
from contextlib import closing
from copy import deepcopy
from datetime import date, datetime
from functools import lru_cache
from io import BytesIO
import json
from math import ceil
from pathlib import Path
import re
import sqlite3
import subprocess
from unicodedata import category
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor
from docx.text.paragraph import Paragraph
from pdf_io import PdfError, pdf_page_count
from PIL import Image
from lxml import etree

from init_db import ROOT, SAMPLE_ROOT, connect, json_line, office_command, office_environment
from card_store import card_directory, provenance, read_card
from check_pack import build_pack, freeze_manual
from gd_mock import PAPER_TOTAL, SECTIONS, check_types, load_spec
from layout import (LayoutError, check_answer_space, check_header, header_directory, layout,
                    practice_number, resolve_spaces)
from omml import add_rich
from layout import font as layout_font
from pack_lock import PackError, check_delivery_path, delivery_root, read_json, validated_snapshot
from pack_publish import locked_source, publish_render, render_workspace
from paper_structure import check_paper
from profile_rules import ProfileError, get_active_rubric_version, get_whole_profiles, validate_whole_profile
from mathtype_omml import preview_conversion
from student_events import StudentError
from student_performance import resolve_existing_student

# Retain the import used by older callers. None selects LibreOffice at export time.
SOFFICE = None
CHOICE_TYPES = {'单选','多选'}
CALCULATION_SPACE = 'Calculation Space'
PREVIEW_PREFIX = 'MathTypePreview-'
EXAM_EDITIONS = dict(student='学生版', teacher='答案版')


def configure(doc, title, edition, subtitle=None):
    """Set page geometry and styles, then write the two-line header.

    ``title`` is the kind plus number, ``subtitle`` the topic plus date.  The
    edition name stays in the footer only, so the header carries no repeat.
    """
    spec = layout()
    page, sizes, paragraph = spec['page'], spec['sizes_pt'], spec['paragraph']
    header = spec['header']
    math = doc.settings.element.find(qn('m:mathPr'))
    if math is not None:
        font = math.find(qn('m:mathFont'))
        if font is not None:
            font.set(qn('m:val'), layout_font('math'))
    section = doc.sections[0]
    section.page_width,section.page_height = Cm(page['width_cm']),Cm(page['height_cm'])
    section.top_margin = Cm(page['margin_top_cm'])
    section.bottom_margin = Cm(page['margin_bottom_cm'])
    section.footer_distance = Cm(page['footer_distance_cm'])
    section.left_margin = Cm(page['margin_left_cm'])
    section.right_margin = Cm(page['margin_right_cm'])
    for name in ('Normal','Title','Heading 2','Footer'):
        style = doc.styles[name]
        style.font.name = layout_font('latin')
        style.font.size = Pt(sizes['body'])
        style.font.color.rgb = RGBColor(0,0,0)
        properties = style.element.get_or_add_rPr()
        fonts = properties.get_or_add_rFonts()
        for key in ('asciiTheme','hAnsiTheme','eastAsiaTheme','cstheme'):
            fonts.attrib.pop(qn('w:'+key),None)
        fonts.set(qn('w:eastAsia'),layout_font('chinese'))
        lang = OxmlElement('w:lang')
        lang.set(qn('w:eastAsia'),'zh-CN')
        properties.append(lang)
        for border in style.element.xpath('./w:pPr/w:pBdr'):
            border.getparent().remove(border)
        style.paragraph_format.line_spacing = paragraph['line_spacing']
        style.paragraph_format.space_after = Pt(paragraph['space_after_pt'])
    doc.styles['Title'].font.size = Pt(sizes['title'])
    doc.styles['Title'].font.bold = True
    doc.styles['Heading 2'].font.bold = True
    doc.styles['Heading 2'].paragraph_format.space_before = Pt(spec['heading']['space_before_pt'])
    heading = doc.add_paragraph(title,style='Title')
    heading.alignment = 1
    heading.paragraph_format.line_spacing = Pt(header['title_line_pt'])
    heading.paragraph_format.space_after = Pt(header['title_space_after_pt'])
    if subtitle:
        line = doc.add_paragraph(subtitle)
        line.alignment = 1
        line.paragraph_format.line_spacing = header['subtitle_line_spacing']
        line.paragraph_format.space_after = Pt(header['subtitle_space_after_pt'])
    footer = section.footer.paragraphs[0]
    footer.alignment = 1
    footer.add_run(edition+'  ·  第 ').font.size = Pt(sizes['footer'])
    field = OxmlElement('w:fldSimple')
    field.set(qn('w:instr'),'PAGE')
    footer._p.append(field)
    footer.add_run(' 页').font.size = Pt(sizes['footer'])


def fit_image(shape, height):
    if shape.height > height:
        shape.width = round(shape.width * height / shape.height)
        shape.height = height


def render_math(xml):
    """Normalize the base size of native math; retain its operator and script tree."""
    limit = int(round(layout()['sizes_pt']['inline_math']*2))
    face = layout_font('math')
    node = parse_xml(xml)
    for formula in node.iter(qn('m:oMath')):
        for run in formula.iter(qn('m:r')):
            props = run.find(qn('w:rPr'))
            if props is None:
                props = OxmlElement('w:rPr')
                run.insert(1 if run.find(qn('m:rPr')) is not None else 0, props)
            # Previously stored OMML often names a font from the machine that ingested it.
            fonts = props.find(qn('w:rFonts'))
            if fonts is not None:
                for key in ('asciiTheme', 'hAnsiTheme'):
                    fonts.attrib.pop(qn('w:' + key), None)
                for key in ('ascii', 'hAnsi'):
                    fonts.set(qn('w:' + key), face)
            size = props.find(qn('w:sz'))
            if size is None:
                size = OxmlElement('w:sz')
                props.append(size)
            current = size.get(qn('w:val'),'')
            if not current.isdigit() or int(current)>limit:
                size.set(qn('w:val'),str(limit))
    return node


def linear_pdf_runs(formula):
    """Use Writer text metrics for literal inline math in the PDF source only."""
    parts = []
    for math_run in formula:
        if math_run.tag != qn('m:r') or any(
                c.tag not in (qn('m:rPr'),qn('w:rPr'),qn('m:t')) for c in math_run):
            return None
        properties = math_run.find(qn('m:rPr'))
        if properties is not None and any(c.tag!=qn('m:sty') for c in properties):
            return None
        word_properties = math_run.find(qn('w:rPr'))
        if word_properties is not None and any(
                c.tag not in {qn('w:'+name) for name in ('rFonts','sz','szCs','b','i')}
                for c in word_properties):
            return None
        sty = properties.find(qn('m:sty')) if properties is not None else None
        style = sty.get(qn('m:val')) if sty is not None else None
        if style not in (None,'p','i','b','bi'):
            return None
        text = ''.join(t.text or '' for t in math_run.iter(qn('m:t')))
        if not text or any(not (c==' ' or c.isascii() and c.isalnum()
                                or '\u0370'<=c<='\u03ff' and c.isalpha()
                                or c in '+-−=<>≤≥×÷·⋅°±∓≠≈∥⊥∞λπ′″∝.,()[]|/∠')
                           for c in text):
            return None
        for c in text:
            italic = style in ('i','bi') or style is None and category(c).startswith('L')
            key = (italic, style in ('b','bi'))
            if parts and parts[-1][0]==key:
                parts[-1] = (key,parts[-1][1]+c)
            else:
                parts.append((key,c))
    return parts


_INLINE_BODY = 'PhysicsInlineBody'
_INLINE_TIGHT = 'PhysicsInlineTight'


def _word_math_axis(doc, *, restore=False):
    """Position editable mixed text as a unit. Leave existing formatting alone."""
    spec = layout()
    size = spec['sizes_pt']['body']
    compact = spec['choice']['line_spacing']
    section = doc.sections[-1]
    width = (section.page_width-section.left_margin-section.right_margin)/12700
    for node in doc.element.xpath('.//w:p[m:oMath and w:r/w:t]'):
        p = Paragraph(node,doc)
        style = p.style.style_id
        fmt = p.paragraph_format
        if restore:
            # Only the two styles added below own a shift. Never strip original offsets.
            if style in (_INLINE_BODY,_INLINE_TIGHT):
                for item in node.xpath('./w:r/w:rPr/w:position'):
                    item.getparent().remove(item)
                fmt.line_spacing = compact if style==_INLINE_TIGHT else None
                p.style = None
            continue
        if (style!='Normal' or fmt.line_spacing not in (None,compact)
                or node.xpath('.//w:drawing|./w:r/w:rPr/w:vertAlign|./w:r/w:rPr/w:position')
                or not re.search(r'[一-鿿]',p.text)):
            continue
        # Writer centers the whole equation frame. A fraction stacked above
        # the main bar moves the mathematical axis in the opposite direction.
        upper = node.xpath('.//m:num//m:f') and not node.xpath('.//m:den//m:f')
        short = len(p.text)*size < width
        # Word stores text position in half-points. Keep all prose on one baseline.
        shift = -round(2*size/3) if upper else round(2*size*.20)
        # Automatic leading grows with the shift even on plain continuation lines.
        # A short stacked formula already determines most of the line height.
        growth = abs(shift)/(2*size)
        if short and not node.xpath('./m:oMath[not(m:f)]'):
            growth = 0 if upper else growth/3
        name = _INLINE_BODY if fmt.line_spacing is None else _INLINE_TIGHT
        if name not in doc.styles:
            tag = doc.styles.add_style(name,WD_STYLE_TYPE.PARAGRAPH)
            tag.base_style = doc.styles['Normal']
            tag.hidden = True
        p.style = name
        leading = (fmt.line_spacing or spec['paragraph']['line_spacing'])/(1+growth)
        # Writer flips a lowered run above the fraction below single spacing.
        fmt.line_spacing = max(1.0,leading) if shift<0 else leading
        for run in p.runs:
            if run.text:
                item = OxmlElement('w:position')
                item.set(qn('w:val'),str(shift))
                run._r.get_or_add_rPr().insert_element_before(item,'w:sz','w:szCs','w:u')


def prepare_pdf_sources(word, stage, editions):
    """Preserve editable OMML in the delivered DOCX and align linear PDF tokens."""
    pdf_source = stage/'pdf-source'
    pdf_source.mkdir()
    previews = {}
    sizes = layout()['sizes_pt']
    for edition in editions:
        doc = Document(word/(edition+'.docx'))
        _word_math_axis(doc,restore=True)
        for node in doc.element.xpath('.//w:p/m:oMath'):
            parts = linear_pdf_runs(node)
            if parts:
                p = Paragraph(node.getparent(),doc)
                for (italic,bold),text in parts:
                    run = p.add_run(text)
                    run.font.name = layout_font('latin')
                    run.font.size = Pt(sizes['body'])
                    run.italic,run.bold = italic,bold
                    node.addprevious(run._r)
                node.getparent().remove(node)
        doc.save(pdf_source/(edition+'.docx'))
        names = {p.get('name') for p in doc.element.xpath('.//wp:docPr')
                 if p.get('name','').startswith(PREVIEW_PREFIX)}
        if names or doc.element.xpath('.//w:p[m:oMath and w:r/w:t]'):
            previews[edition] = names
    return pdf_source, previews


def align_odf_math(source, output, expected):
    """Place inline Writer formulas by their own baseline, not their outer rectangle."""
    with ZipFile(source) as archive:
        root = etree.fromstring(archive.read('content.xml'))
        ns = root.nsmap
        def key(prefix, name):
            return f'{{{ns[prefix]}}}{name}'
        seen = set()
        styles = {node.get(key('style','name')):node for node in root.xpath(
            '//office:automatic-styles/style:style',namespaces=ns)}
        adjusted = {}
        members = set(archive.namelist())
        # Writer's BaseLine and SVG lengths use 1/100 mm and cm respectively.
        # In the bundled faces the CJK optical axis sits about .08 em above the math axis.
        spec = layout()
        bundled = layout_font('chinese') == spec['fonts']['chinese']
        lift = spec['sizes_pt']['body'] * 2.54/72 * .08 if bundled else 0
        for frame in root.xpath('//draw:frame[draw:image or draw:object]',namespaces=ns):
            marker = frame.get(key('draw','name'))
            inline = frame.get(key('text','anchor-type'))=='as-char'
            if marker in expected:
                if marker in seen or not inline:
                    raise ValueError(f'公式预览的 ODF 锚点异常：{marker}')
                # Keep the original character anchor. A line-bottom anchor would drop
                # the image to the deepest denominator on the same line.
                seen.add(marker)
            obj = frame.find(key('draw','object'))
            if not inline or obj is None:
                continue
            path = obj.get(key('xlink','href'),'').removeprefix('./')+'/settings.xml'
            if path not in members:
                continue
            info = etree.fromstring(archive.read(path))
            baseline = info.findtext('.//config:config-item[@config:name="BaseLine"]',namespaces=info.nsmap)
            if not baseline or not baseline.isdigit() or not int(baseline):
                continue
            old = frame.get(key('draw','style-name'))
            if old not in adjusted:
                clone = deepcopy(styles[old])
                name = 'PhysicsMathAxis'+str(len(adjusted))
                clone.set(key('style','name'),name)
                props = clone.find(key('style','graphic-properties'))
                props.set(key('style','vertical-pos'),'from-top')
                props.set(key('style','vertical-rel'),'baseline')
                styles[old].addnext(clone)
                adjusted[old] = name
            frame.set(key('draw','style-name'),adjusted[old])
            frame.set(key('svg','y'),f'{-int(baseline)/1000-lift:.5f}cm')
        if seen != expected:
            raise ValueError('LibreOffice 转换未保留全部 MathType 预览标记')
        with ZipFile(output,'w') as result:
            for member in archive.infolist():
                result.writestr(member,etree.tostring(root,encoding='utf-8')
                                if member.filename=='content.xml' else archive.read(member.filename))


@lru_cache(maxsize=512)
def cropped_preview(path):
    """Return a temporary PNG and its proportional crop without touching sources."""
    with Image.open(path) as image:
        rgba = image.convert('RGBA')
        visible = Image.new('RGBA',rgba.size,'white')
        visible.alpha_composite(rgba)
        ink = visible.convert('L').point(lambda value: 255 if value < 250 else 0).getbbox()
        if not ink:
            return None
        x0,y0,x1,y1 = ink
        # Keep a small guard band for antialiasing at the ink perimeter.
        margin = max(2,round(image.height*0.035))
        bounds = (max(0,x0-margin),max(0,y0-margin),min(image.width,x1+margin),min(image.height,y1+margin))
        cropped = image.crop(bounds)
        blob = BytesIO()
        cropped.save(blob,format='PNG')
        return blob.getvalue(), cropped.width/image.width, cropped.height/cropped.width


def write_preview_fallback(p, source, width, inline):
    image = layout()['image']
    cropped = cropped_preview(source)
    if cropped is None:
        return False
    raw, retained, ratio = cropped
    width = width*retained
    height = width*ratio
    # Keep tall inline formulas legible instead of shrinking a stacked fraction to one text line.
    display = inline and height > Pt(image['preview_display_min_pt'])
    if display:
        p.add_run().add_break()
    if inline:
        width = min(width,Pt(image['preview_display_pt'] if display
                             else image['preview_inline_pt'])/ratio)
    shape = p.add_run().add_picture(BytesIO(raw),width=round(width))
    if inline and not display:
        properties = shape._inline.docPr
        properties.set('name',PREVIEW_PREFIX+properties.get('id'))
    if display:
        p.add_run().add_break()
    return True


def _append_formula(p, node, prose):
    # Some MathType objects consist solely of punctuation around a Chinese phrase.
    # Let the word processor wrap those glyphs with their text. Never flatten math structures.
    if prose and node.tag == qn('m:oMath') and all(r.tag == qn('m:r') for r in node):
        text = ''.join(t.text or '' for r in node for t in r.findall(qn('m:t')))
        if re.fullmatch(r'[()（）,，。；;：、？！]+', text):
            p.add_run(text)
            return
    p._p.append(node)


def write_runs(p, runs, folder, *, compact=False):
    spec = layout()
    sizes, image = spec['sizes_pt'], spec['image']
    inline = bool(p.text.strip()) or any(
        r['kind']=='omml' or r['kind']=='text' and r['value'].strip() for r in runs)
    prose = any(r['kind'] == 'text' and re.search(r'[\u3400-\u9fff]', r['value']) for r in runs)
    for run in runs:
        kind = run['kind']
        if kind=='text':
            value = run['value']
            if '$' in value:
                add_rich(p,value,size=sizes['body'])
            else:
                written = p.add_run(value)
                style = run.get('style',{})
                if style.get('align')=='subscript':
                    written.font.subscript = True
                elif style.get('align')=='superscript':
                    written.font.superscript = True
                if style.get('underline'):
                    written.underline = True
        elif kind=='omml':
            _append_formula(p, render_math(run['xml']), prose)
        elif kind=='image':
            source=(folder/run['path']).resolve(strict=True)
            if not source.is_relative_to(folder/'assets'):
                raise ValueError(f'图片路径越出题卡：{source}')
            w,h=run.get('width_emu',0),run.get('height_emu',0)
            args = {}
            if w and h:
                scale=min(1,Cm(image['figure_max_width_cm'])/w,Cm(image['figure_max_height_cm'])/h)
                args['width']=int(w*scale)
            else:
                args['width']=Cm(image['figure_fallback_width_cm'])
            if run.get('conversion')=='ole_preview':
                converted = preview_conversion(run,folder,sizes['inline_math'])
                if converted.xml:
                    _append_formula(p, parse_xml(converted.xml), prose)
                    continue
                if inline and write_preview_fallback(p,source,args['width'],inline):
                    continue
            shape = p.add_run().add_picture(str(source),**args)
            if compact:
                fit_image(shape,Cm(image['option_max_height_cm']))
        else:
            raise ValueError(f'未知题卡节点：{kind}')


def compact_paragraph(p):
    choice = layout()['choice']
    fmt = p.paragraph_format
    fmt.space_before = Pt(choice['space_before_pt'])
    fmt.space_after = Pt(choice['space_after_pt'])
    fmt.line_spacing = choice['line_spacing']
    snap = OxmlElement('w:snapToGrid')
    snap.set(qn('w:val'),'0')
    p._p.get_or_add_pPr().insert_element_before(snap,'w:spacing','w:ind')
    return p


def compact_text_line(p):
    if not p._p.xpath('.//w:drawing|.//m:oMath|.//m:oMathPara'):
        p.paragraph_format.line_spacing = Pt(layout()['choice']['text_line_pt'])


def _choice_gap(match):
    # A nonbreaking figure space is about half an em, or two ordinary spaces.
    spaces = match[0].replace('\u3000', '    ')
    return '\u2007' * ceil(len(spaces)/2)


def write_blocks(parent, blocks, folder, prefix='', *, compact=False, choice_prompt=False):
    compact = compact or choice_prompt
    if compact:
        blocks = [block for block in blocks if block['kind']!='paragraph' or
                  any(run['kind']!='text' or run['value'].strip() for run in block['runs'])]
    for index,block in enumerate(blocks):
        if block['kind']=='table':
            if not block['rows']:
                continue
            table=parent.add_table(rows=len(block['rows']),cols=max(map(len,block['rows'])))
            table.style='Table Grid'
            for i,row in enumerate(block['rows']):
                tr_pr=table.rows[i]._tr.get_or_add_trPr()
                tr_pr.append(OxmlElement('w:cantSplit'))
                for j,cell in enumerate(row):
                    target=table.cell(i,j)
                    for n,runs in enumerate(cell):
                        p = target.paragraphs[0] if not n else target.add_paragraph()
                        if compact:
                            compact_paragraph(p)
                        write_runs(p,runs,folder,compact=compact)
            continue
        p=parent.add_paragraph()
        if compact:
            compact_paragraph(p)
        runs=block['runs']
        if index==0 and prefix:
            p.add_run(prefix)
        elif runs and all(r['kind']=='image' or r['kind']=='text' and not r['value'].strip() for r in runs):
            p.alignment=1
        write_runs(p,runs,folder,compact=compact)
        if choice_prompt:
            # Change only empty answer parentheses, leaving math, options and the source card intact.
            for node in p._p.xpath('./w:r/w:t'):
                node.text = re.sub(r'(?<=[（(])[ \u3000\u00a0]+(?=[）)])', _choice_gap, node.text or '')
        if compact:
            compact_text_line(p)
        if index+1 < len(blocks) and (blocks[index+1]['kind']=='table' or
                                      re.fullmatch(r'【(?:小问\d+详解|详解|分析)】', p.text.strip())):
            p.paragraph_format.keep_with_next = True


def short_option(option):
    choice = layout()['choice']
    blocks = option['blocks']
    if len(blocks)!=1 or blocks[0]['kind']!='paragraph':
        return False
    runs = blocks[0]['runs']
    if any(run['kind']!='text' or run.get('semantic_key') for run in runs):
        return False
    value = ''.join(run['value'] for run in runs).strip()
    # Leave room for the label and a gutter. Narrow ASCII letters need less than one em.
    width = sum(choice['pair_ascii_width'] if c.isascii() and c not in 'MW@' else 1 for c in value)
    return bool(value) and width<=choice['pair_max_width'] and not re.search(r'[$\r\n\t]',value)


def write_options(doc, options, folder, *, compact):
    if compact and [option['label'] for option in options]==list('ABCD'):
        section = doc.sections[-1]
        column = (section.page_width-section.left_margin-section.right_margin)//2
        for first, second in (options[:2], options[2:]):
            if not (short_option(first) and short_option(second)):
                for option in (first,second):
                    write_blocks(doc,option['blocks'],folder,option['label']+'. ',compact=True)
                continue
            p = compact_paragraph(doc.add_paragraph())
            p.paragraph_format.tab_stops.add_tab_stop(column)
            for i,option in enumerate((first,second)):
                p.add_run(('\t' if i else '')+option['label']+'. ')
                runs = [dict(run) for run in option['blocks'][0]['runs']]
                while runs and not runs[0]['value'].strip():
                    runs.pop(0)
                while runs and not runs[-1]['value'].strip():
                    runs.pop()
                runs[0]['value'] = runs[0]['value'].lstrip()
                runs[-1]['value'] = runs[-1]['value'].rstrip()
                write_runs(p,runs,folder)
            compact_text_line(p)
        return
    for option in options:
        write_blocks(doc,option['blocks'],folder,option['label']+'. ',compact=compact)


def paragraph_height(p, width):
    spec = layout()
    pagination = spec['pagination']
    text = ''.join(p.xpath('.//w:t/text()|.//m:t/text()'))
    text_width = sum(pagination['body_char_pt'] if ord(c)>255 else pagination['ascii_char_pt']
                     for c in text)
    breaks = len(p.xpath('.//w:br'))
    lines = max(1,ceil(text_width/max(width-12,1)))+breaks
    exact = p.xpath('./w:pPr/w:spacing[@w:lineRule="exact"]/@w:line')
    line = int(exact[0])/20 if exact else pagination['line_pt']
    images = sum(int(cy)/12700 for cy in p.xpath('.//wp:extent/@cy'))
    tall_math = {qn('m:f'),qn('m:rad')}
    math = max((sum(node.tag in tall_math for node in formula.iter())
                for formula in p.xpath('.//m:oMath')),default=0)
    after = spec['paragraph']['space_after_pt']
    return lines*line+images+min(math,4)*9+after


def _standalone_figure(p):
    return (p.tag==qn('w:p') and bool(p.xpath('.//w:drawing'))
            and not p.xpath('.//w:t[normalize-space()]|.//m:oMath'))


def _split_answer_tail(p, width):
    """Writer can move a whole paragraph kept with the blank, even if it can wrap.
    Move a short final clause with the blank. Never split math, pictures or words.
    """
    runs = p.xpath('./w:r[w:t]')
    text = ''.join(run.text for run in runs)
    line = max(1,int(width/layout()['pagination']['body_char_pt']))
    cuts = []
    for mark in re.finditer(r'[。；！？，]',text):
        tail = text[mark.end():].strip()
        if (2 <= len(tail) <= 3*line and
                all(tail.count(a)==tail.count(b) for a,b in ('（）','()','【】','[]'))):
            cuts.append((mark[0]!='，',mark.end()))
    if cuts:
        _, cut = max(cuts)
    elif len(text)>3*line and re.fullmatch(r'[一-龥]+[。？！]?',text) and not p.xpath('.//w:drawing|.//m:oMath'):
        # Unpunctuated Chinese prose: use a normal line boundary before the final line.
        cut = (len(text)//line-1)*line
    else:
        return
    for run in runs:
        if cut > len(run.text):
            cut -= len(run.text)
            continue
        if cut < len(run.text):
            if len(run.xpath('./w:t'))!=1 or run.xpath('./*[not(self::w:t or self::w:rPr)]'):
                return
            rest = deepcopy(run)
            run.text, rest.text = run.text[:cut], run.text[cut:]
            run.addnext(rest)
        tail = OxmlElement('w:p')
        p.addnext(tail)
        for item in list(run.itersiblings()):
            tail.append(item)
        return tail


def _keep_answer_tail(doc, blocks, heights, width, room):
    # A calculation may end in several diagrams. Reserve the blank first, then
    # keep the final diagram with it and allow a break between consecutive figures.
    figure = False
    for block,height in zip(reversed(blocks),reversed(heights)):
        if block.tag!=qn('w:p'):
            break
        p = Paragraph(block,doc)
        if (p.text.strip() and not p.text.startswith('出处：')) or block.xpath('.//m:oMath'):
            if height>room*2/3:
                tail = _split_answer_tail(block,width)
                if tail is not None:
                    p.paragraph_format.keep_with_next = False
                    p = Paragraph(tail,doc)
            p.paragraph_format.keep_with_next = True
            break
        if height>room or figure and _standalone_figure(block):
            p.paragraph_format.keep_with_next = False
            break
        p.paragraph_format.keep_with_next = True
        figure = figure or _standalone_figure(block)
        room -= height


def _pair_end_figures(doc, blocks, heights, width, room):
    """Center exactly two trailing drawings at their existing size when the row fits."""
    i = len(blocks)-1
    if blocks[i].xpath('./w:r/w:t[starts-with(.,"出处：")]'):
        i -= 1
    if i<3 or _standalone_figure(blocks[i-2]):
        return
    left, right = blocks[i-1:i+1]
    if not all(_standalone_figure(p) and len(p.xpath('./w:r/w:drawing/wp:inline'))==1
               and len(p.xpath('./w:r'))==1 and not any(name.startswith(PREVIEW_PREFIX)
               for name in p.xpath('.//wp:docPr/@name')) for p in (left,right)):
        return
    text = ''.join(t for p in blocks[1:i-1] for t in p.xpath('.//w:t/text()'))
    if re.search(r'上[、和与]?下|[上下](?:[面方]的?)?图|图的?[上下]方',text):
        return
    gap = '　　'
    pictures = sum(int(p.xpath('.//wp:extent/@cx')[0])/12700 for p in (left,right))
    # Writer can widen the two ideographic spaces. Allow two em for each.
    if pictures+2*len(gap)*layout()['sizes_pt']['body']>width:
        return
    # Count the preceding unbroken block (e.g. a short question) before joining.
    previous = blocks[0].getprevious()
    while previous is not None and previous.tag==qn('w:p'):
        room -= paragraph_height(previous,width)
        previous = previous.getprevious()
        if previous is None or not previous.xpath('./w:pPr/w:keepNext[not(@w:val="0")]'):
            break
    if sum(heights)-min(heights[i-1:i+1])>room:
        return
    Paragraph(left,doc).add_run(gap)
    left.append(right.xpath('./w:r')[0])
    right.getparent().remove(right)
    del blocks[i]
    heights[i-1] = max(heights[i-1],heights.pop(i))


def keep_question(doc, heading, space_cm, *, pair_figures=False):
    spec = layout()
    section = doc.sections[-1]
    width = (section.page_width-section.left_margin-section.right_margin)/12700
    budget = (section.page_height-section.top_margin-section.bottom_margin)/12700 \
        - spec['pagination']['page_reserve_pt']
    blocks = [p for p in (heading._p,*heading._p.itersiblings())
              if p.tag in (qn('w:p'),qn('w:tbl'))]
    heights = []
    for block in blocks:
        if block.tag == qn('w:p'):
            heights.append(paragraph_height(block,width))
            continue
        height = 0
        for row in block.xpath('./w:tr'):
            cells = row.xpath('./w:tc')
            row_height = max((sum(paragraph_height(p,width/max(len(cells),1))
                                  for p in cell.xpath('.//w:p')) for cell in cells),default=0)+6
            if row_height>budget:
                for node in row.xpath('./w:trPr/w:cantSplit'):
                    node.getparent().remove(node)
            height += row_height
        heights.append(height)
    space = (space_cm or 0)*72/2.54
    if pair_figures:
        _pair_end_figures(doc,blocks,heights,width,budget-space)
    if space_cm:
        # Break the question before sacrificing any of the requested working space.
        write_answer_space(doc,space_cm)
        blocks.append(doc.element.body[-2])
        heights.append(space)
    # Keeping a full page together can push every paragraph past a preceding title.
    # Limit the chain to half a page, including short options and nearby figures.
    limit = budget/2
    if sum(heights)>limit:
        heading.paragraph_format.keep_with_next = True
        previous = None
        group = 0
        leading = True
        intro = False
        line = spec['pagination']['line_pt']+spec['paragraph']['space_after_pt']
        for i,(block,height) in enumerate(zip(blocks,heights)):
            if block.tag != qn('w:p'):
                previous = None
                continue
            p = Paragraph(block,doc)
            if height<=limit:
                p.paragraph_format.keep_together = True
            else:
                p.paragraph_format.widow_control = True
            text = p.text.strip()
            first_part = intro and text.startswith(('（1）','(1)'))
            intro = False
            if leading and block is not heading._p:
                # A short introductory label or attribution is not the start of the prompt.
                leading = text.startswith('难度 ') or (
                    height<=line
                    and re.match(r'^(?:[^：:。！？]{1,8}[：:]|【.+】$|[（(].+[)）]$)',text))
                # Keep a one-line introduction with the first part, within the same
                # limit as its accompanying diagram. Later parts remain independent.
                intro = not leading and height<=line
                if leading and block is not blocks[-1]:
                    p.paragraph_format.keep_with_next = True
            option = re.match(r'[A-H][.．、]',text)
            # Reserve space for a paired diagram before joining the preceding block.
            paired = (option or first_part) and i+1<len(blocks) and _standalone_figure(blocks[i+1])
            required = height + (heights[i+1] if paired else 0)
            if (previous is not None and group+required<=limit and
                    (option or first_part or text.startswith('出处：') or _standalone_figure(block))):
                previous.paragraph_format.keep_with_next = True
                group += height
            else:
                group = height
            previous = p
        if space_cm:
            _keep_answer_tail(doc,blocks[1:-1],heights[1:-1],width,budget-space)
        return
    for i,block in enumerate(blocks):
        last = i==len(blocks)-1
        paragraphs = [block] if block.tag==qn('w:p') else block.xpath('.//w:p')
        for j,p in enumerate(paragraphs):
            fmt = Paragraph(p,doc).paragraph_format
            fmt.keep_together = True
            fmt.keep_with_next = not last or j<len(paragraphs)-1
            # A trailing figure with no text of its own has nothing to keep it with.
            # Pinned to the previous paragraph it can still be stranded on a page of
            # its own when the prose above it ends near the page bottom.
            if (last and j==len(paragraphs)-1 and p.xpath('.//w:drawing')
                    and not p.xpath('.//w:t[normalize-space()]')):
                fmt.keep_together = False
                fmt.keep_with_next = False


def write_difficulty(doc, profile):
    spec = layout()
    label = (f'难度 {profile["overall_level"]} ｜ 提取 {profile["info"]} · 破题 {profile["insight"]}'
             f' · 整合 {profile["integration"]} · 执行 {profile["execution"]}')
    tags = json.loads(profile['derived_tags_json'])
    if tags:
        label += ' ｜ ' + '、'.join(tags)
    p = compact_paragraph(doc.add_paragraph())
    run = p.add_run(label)
    run.font.size = Pt(spec['sizes_pt']['badge'])
    run.font.color.rgb = RGBColor.from_string(spec['colors']['badge'])
    p.paragraph_format.keep_with_next = True
    p.paragraph_format.keep_together = True


def short_source(source, max_chars=26):
    """Condense a stored source path into a readable attribution line."""
    if not isinstance(source, dict):
        return ''
    path = str(source.get('source_file') or '').replace('\\', '/')
    if ' ! ' in path:
        path = path.split(' ! ')[-1]
    name = re.sub(r'\.(docx?|pdf|rar|zip)$', '', path.split('/')[-1], flags=re.I)
    name = re.sub(r'（解析版）|\(解析版\)|精品解析：', '', name)
    name = re.sub(r'20\d\d-\d{4}学年', '', name)
    name = re.sub(r'物理(试题|试卷|考试)?$', '', name)
    name = re.sub(r'(试卷|试题|考试)$', '', name).strip(' ·_-　')
    if len(name) > max_chars:
        name = name[:max_chars] + '…'
    number = str(source.get('source_question_no') or '').strip()
    parts = [str(source.get('year') or '').strip(), str(source.get('region') or '').strip(),
             name, f'第{number}题' if number else '']
    return ' · '.join(part for part in parts if part).replace('  ', ' ')


def _paper_title(title):
    """Shorten the paper name without losing the exam at the end of a long filename."""
    title = re.sub(r'^\d{1,3}[:：]\s*', '', title.strip())
    title = re.sub(r'(\d{4})\s+届', r'\1届', title)
    title = re.sub(r'（网络\s*收集版）$', '', title)
    title = re.sub(r'^(20\d\d年)高考(广东卷)物理(?:高考)?真题$', r'\1高考\2', title)
    title = re.sub(r'度?第([一二])学期', lambda m: '上学期' if m[1] == '一' else '下学期', title)
    title = re.sub(r'物理(?:试卷|试题)?(?=[（(]|$)', '', title)
    title = re.sub(r'([上下])学期(高[一二三])(?:年级)?', r'\2\1', title)
    title = re.sub(r'(第[一二三四五六七八九十]+次月考)[（(](\d{1,2}月)[）)]', r'\2\1', title)
    title = re.sub(r'第一次模拟考(?:试)?[（(]一模[）)]', '一模', title)
    title = re.sub(r'\s+(?=[（(])', '', title)
    title = re.sub(r'(期[中末])(?:考试|考|测试)(?=[（(]|$)', r'\1', title)
    title = re.sub(r'(高[一二三])(?:年级)?([上下])学期', r'\1\2', title)
    title = re.sub(r'^(20\d\d[年届])?广东省(?:[\u4e00-\u9fff]{2,3}市)?(?=广东)', r'\1', title)
    title = re.sub(r'^(20\d\d[年届])?广东省', r'\1广东', title)
    title = re.sub(r'(高[一二三])年级', r'\1', title)
    # A list of participating schools often accounts for most of the line.
    if len(title) > 23:
        title = re.sub(r'(校(?:联考)?)[（(][^()（）]*[、，][^()（）]*[）)]', r'\1', title)
        title = re.sub(r'[（(][^()（）]*、[^()（）]*[）)](?=[一二三四五六七八九十]+校)', '', title)
    if len(title) > 23:
        title = re.sub(r'[（(]([^()（）、]+)、[^()（）]+[）)](?=高[一二三])', r'\1等校', title)
        title = re.sub(r'、[^()（）]+?(?:[（(]高中部[）)])?(?=(?:[一二三四五六七八九十]+校)?(?:联考|高[一二三]))',
                       '等', title, count=1)
        title = re.sub(r'高中部(?=等\d+校)', '', title)
    # The year, when already in the title, need not be budgeted twice.
    limit = 32 if re.search(r'20\d\d[年届]', title) else 27
    if len(title) > limit:
        title = title.replace('师范大学', '师大').replace('阶段性质量检测', '阶段检测')
    if len(title) <= limit or sum(1 if c.isascii() else 2 for c in title) <= 2*limit:
        return title
    title = re.sub(r'（([^（）]+)）', r'\1', title)
    if len(title) <= limit:
        return title
    grade = re.search(r'高[一二三]', title)
    tail = title[grade.start():] if grade and 8 <= len(title) - grade.start() <= 16 else title[-13:]
    return title[:limit-len(tail)-1] + '…' + tail


# Only self-contained printed citations. A scan's manifest position is not the exam number.
_PAPER_AREAS = (r'北京|天津|上海|重庆|河北|河南|山东|山西|陕西|江苏|浙江|安徽|湖北|湖南|广东|广西|江西|福建|'
                r'贵州|云南|四川|辽宁|吉林|黑龙江|海南|青海|宁夏|甘肃|新疆|西藏|内蒙古|陕晋宁青|黑吉辽|'
                r'东北三省一区|新?课标[ⅠⅡⅢ]?|全国[甲乙]')
_PRINTED_NUMBER = r'\d{1,2}(?:[A-D]|-?[ⅠⅡⅢ])?(?:（\d+）|\(\d+\))?'
_PRINTED_SOURCE = re.compile(
    r'^\s*[（(【\[［]\s*((?:19|20)\d{2})年?\s*((?!届)[\u4e00-\u9fffⅠⅡⅢ]{2,10}(?:\s*\d{1,2}\s*月(?:选考)?)?)'
    rf'\s*[,，]\s*({_PRINTED_NUMBER})(?:\s*[,，]\s*(\d{{1,2}}(?:\.\d+)?)\s*分)?\s*[）)】\]］]\s*')
_PRINTED_PAPER = re.compile(
    r'^\s*[（(【\[［]\s*((?=[^）)】\]］]{0,16}(?:19|20)\d{2})'
    r'[\w ·、]{3,24}(?:[零一二三四五六七八九][模调联诊检测]|期[中末]|联考|月考|开学考|摸底考?|调研|诊断|'
    r'适应性训练|适应考|模拟(?:预测)?|质[检监]|检测|测试|统考|考试|考题|卷|调考|阶段考|期初|模考|期末反馈|统练|质量监测|阶段冲刺)'
    r'[一二三四五六七八九]?(?:改编|节选)?)'
    r'(?:\s*[,，]\s*(\d{1,2}))?\s*[）)】\]］]\s*')
_PRINTED_REGION = re.compile(
    rf'^\s*[［\[]\s*({_PAPER_AREAS})\s*((?:19|20)\d{{2}})(年\d{{1,2}}月)?'
    rf'\s*·\s*({_PRINTED_NUMBER})\s*[\]］]\s*')


def source_heading(card):
    """Return the visible credit and a render-only view of the stem."""
    stem = card['stem']
    src = card.get('source')
    src = src if isinstance(src, dict) else {}
    path = str(src.get('source_file') or '')
    pool = src.get('pool')
    scan = pool in ('03', '06', '07', '08') or '.json#' in path.lower()
    year = str(src.get('year') or '')
    region = str(src.get('region') or '').strip()
    number = str(src.get('source_question_no') or '').strip()
    # Only use a paper title, never a folder, a collection topic or its internal numbering.
    name = ''
    if not scan and pool != '05' and re.search(r'\.(?:docx?|pdf)$', path, re.I):
        title = short_source({'source_file': path}, max_chars=len(path))
        if (re.search(r'考|联测|月测|试|卷|校|中学|期末|期中|模|检测|调研', title)
                and not re.search(r'专题|汇编|分类|题型|技巧|模型|解题|考点|教师|学生版|答案|解析|学案|教辅|同步训练|私有|内部|[_#【】]', title)):
            if title.endswith('阶段性') and '阶段性考试' in path:
                title += '考试'
            name = _paper_title(title)

    # Move only a self-contained citation. Keep the score and all question content.
    if not name and pool != '05':
        runs = stem[0].get('runs', []) if stem else []
        text = runs[0]['value'] if runs and runs[0].get('kind') == 'text' else ''
        citation = _PRINTED_PAPER.match(text) or _PRINTED_SOURCE.match(text) or _PRINTED_REGION.match(text)
        if (citation and text[citation.end():].strip()
                and not re.search(r'专题|题型|考点|解析|答案|教师|私有|_|进行|测量', citation[0])
                and (citation.re is not _PRINTED_PAPER or
                     re.search(rf'{_PAPER_AREAS}|校|中学|附中|[一二三四五六七八九]中|联考|省|市|区|县|卷|届|[一二三四]模', citation[1]))):
            if citation.re is _PRINTED_SOURCE:
                year, region, n, score = citation.groups()
                if not score and not re.fullmatch(rf'(?:{_PAPER_AREAS})(?:单科|\s*\d{{1,2}}\s*月(?:选考)?)?', region):
                    return '', stem
                label = f'{year}年{region} · 第{n}题' + (f'（原题{score}分）' if score else '')
            elif citation.re is _PRINTED_REGION:
                region, year, month, n = citation.groups()
                label = f"{year}{month or '年'}{region} · 第{n}题"
            else:
                label = citation[1] + (f' · 第{citation[2]}题' if citation[2] else '')
            run = dict(runs[0], value=text[citation.end():])
            return label, [dict(stem[0], runs=[run, *runs[1:]]), *stem[1:]]

    year = year + '年' if re.fullmatch(r'(?:19|20)\d{2}', year) and year not in name else ''
    region = region if region not in name and len(region) <= 16 else ''
    if not region and not name:
        return '', stem
    if pool == '05' and region.endswith(('单科', '理综')):
        year += '高考'
    label = ' · '.join(part for part in (year + region, name) if part)
    if not label or re.search(r'[/\\#【】\x00-\x1f]|答案|解析|教学提示|\.json', label):
        return '', stem
    if (name or pool == '05') and re.fullmatch(r'\d{1,3}[A-D]?(?:[（(]\d+[）)]){0,2}', number):
        label += f' · 第{number}题'
    return label, stem


def write_source(doc, card):
    source = card.get('source') or {}
    label = short_source(source)
    if not label:
        return
    if card.get('adapted') is True:
        label += '（改编）'
    spec = layout()
    p = compact_paragraph(doc.add_paragraph())
    run = p.add_run('出处：' + label)
    run.font.size = Pt(spec['sizes_pt']['badge'])
    run.font.color.rgb = RGBColor.from_string(spec['colors']['badge'])
    p.paragraph_format.keep_together = True


def write_question(doc, card, folder, title, *, answer_space_cm=None, show_difficulty=False,
                   show_source=True, source_below=False):
    choice = card['question_type'] in CHOICE_TYPES
    heading = doc.add_paragraph(title,style='Heading 2')
    if choice:
        compact_paragraph(heading).paragraph_format.space_before = \
            Pt(layout()['choice']['heading_space_before_pt'])
        compact_text_line(heading)
    stem = card['stem']
    if show_source:
        label, stem = source_heading(card)
        if label:
            if card.get('adapted') is True:
                label += '（改编）'
            run = heading.add_run('　' + label)
            run.bold = False
            run.font.size = Pt(layout()['sizes_pt']['badge'])
            run.font.color.rgb = RGBColor.from_string(layout()['colors']['badge'])
    if show_difficulty and 'difficulty' in card:
        write_difficulty(doc,card['difficulty'])
    write_blocks(doc,stem,folder,choice_prompt=choice)
    write_options(doc,card['options'],folder,compact=choice)
    for part in card['parts']:
        write_blocks(doc,part['blocks'],folder,f"（{part['part_id']}）",choice_prompt=choice)
        write_options(doc,part.get('options',[]),folder,compact=choice)
    if source_below:
        write_source(doc,card)
    calculation = card['question_type']=='计算'
    keep_question(doc,heading,answer_space_cm if calculation else None,
                  pair_figures=calculation and not card['parts'] and not card['options'])


def write_answer(doc, card, folder):
    choice = card['question_type'] in CHOICE_TYPES
    section = doc.sections[-1]
    width = (section.page_width-section.left_margin-section.right_margin)/12700
    for label, key in (('【答案】','answer'), ('【解析】','solution')):
        heading = doc.add_paragraph()
        if choice:
            compact_paragraph(heading)
            compact_text_line(heading)
        heading.paragraph_format.keep_with_next = True
        heading.add_run(label).bold = True
        write_blocks(doc,card[key],folder,compact=choice)
        # A short answer may cite its diagram before the last numbered line.
        # Stop at a table, another figure, or three lines of text.
        for figure in heading._p.itersiblings():
            if not _standalone_figure(figure):
                continue
            room = 3*layout()['pagination']['line_pt']
            captions = []
            for block in figure.itersiblings(preceding=True):
                if block is heading._p or block.tag!=qn('w:p'):
                    break
                caption = Paragraph(block,doc)
                text = caption.text.strip()
                room -= paragraph_height(block,width)
                if not text or room<0:
                    break
                captions.append(caption)
                if re.search(r'如图|见图|下图',text) or (key=='solution' and figure is doc.element.body[-2]):
                    for item in captions:
                        item.paragraph_format.keep_with_next = True
                    break
                if key=='solution':
                    break


def render_word(items, theme, path, answer, *, spaces=None, emitted=None, kind='刷题包',
                number=None, today=None, warnings=None, show_source=True):
    doc=Document()
    _,_,title,subtitle,notes = check_header(kind, theme, number, today=today)
    if warnings is not None:
        warnings.extend(note for note in notes if note not in warnings)
    configure(doc,title,'答案版' if answer else '学生版',subtitle)
    gaps = resolve_spaces(None, len(items)) if spaces is None else spaces
    for n,(card,folder) in enumerate(items,1):
        write_question(doc,card,folder,f"第 {n} 题  {card['question_type']}",
                       answer_space_cm=None if answer else gaps[n-1],show_difficulty=answer,
                       show_source=show_source)
        if answer:
            write_answer(doc,card,folder)
        if emitted is not None:
            emitted.append(card['id'])
    fit_inline_images(doc)
    doc.save(path)


def write_answer_space(doc, height):
    if CALCULATION_SPACE not in doc.styles:
        doc.styles.add_style(CALCULATION_SPACE,WD_STYLE_TYPE.PARAGRAPH)
    p = doc.add_paragraph(style=CALCULATION_SPACE)
    fmt = p.paragraph_format
    compact_paragraph(p)
    fmt.space_after = Pt(0)
    fmt.line_spacing = Cm(height)


def fit_inline_images(doc):
    """Clamp every picture to the configured figure height, including rounding overshoot."""
    height = Cm(layout()['image']['figure_max_height_cm'])
    _word_math_axis(doc)
    for shape in doc.inline_shapes:
        fit_image(shape,height)


def render_gd_mock(items, subtitle, points, spaces, path, answer, *, emitted=None,
                   kind='模拟卷', number=None, today=None, warnings=None, show_source=True, source_below=False):
    spec = layout()
    doc = Document()
    edition = '答案版' if answer else '学生版'
    _,_,heading_text,subtitle_text,notes = check_header(kind, subtitle, number, today=today)
    if warnings is not None:
        warnings.extend(note for note in notes if note not in warnings)
    configure(doc,heading_text,edition,subtitle_text)
    intro = compact_paragraph(doc.add_paragraph('本试卷共 '))
    field = OxmlElement('w:fldSimple')
    field.set(qn('w:instr'), 'NUMPAGES')
    cache = OxmlElement('w:r')
    cache.append(OxmlElement('w:t'))
    cache[0].text = '1'
    field.append(cache)
    intro._p.append(field)
    intro.add_run(' '+PAPER_TOTAL)
    if not answer:
        compact_paragraph(doc.add_paragraph('姓名_______________　班级_______________　考号_______________'))
    heading = compact_paragraph(doc.add_paragraph())
    heading.add_run('注意事项').bold = True
    heading.paragraph_format.keep_with_next = True
    for note in (
        '1．答题前，请填写姓名、班级和考号。',
        '2．选择题将选项字母填写在题号旁。实验题和填空题将答案填在题目横线上。',
        '3．计算题须写出必要的文字说明、方程式和演算步骤。涉及数值计算的结果须写明单位。',
    ):
        compact_paragraph(doc.add_paragraph(note))
    for n, ((card, folder), score, space) in enumerate(zip(items, points, spaces), 1):
        section = {1:0, 8:1, 11:2}.get(n)
        if section is not None:
            name, scoring = SECTIONS[section]
            p = doc.add_paragraph(name,style='Heading 2')
            p.runs[0].bold = True
            p.runs[0].font.size = Pt(spec['sizes_pt']['section'])
            compact_paragraph(doc.add_paragraph(scoring)).paragraph_format.keep_with_next = True
        write_question(doc,card,folder,f'第 {n} 题（{score}分）',
                       answer_space_cm=None if answer else space,show_difficulty=answer,
                       show_source=show_source, source_below=source_below and not answer)
        if answer:
            write_answer(doc,card,folder)
        if emitted is not None:
            emitted.append(card['id'])
    fit_inline_images(doc)
    doc.save(path)


def cache_page_count(path, pages):
    doc = Document(path)
    for text in doc.element.xpath('.//w:fldSimple[@w:instr="NUMPAGES"]/w:r/w:t'):
        text.text = str(pages)
    doc.save(path)


def safe_name(s, label='学生和专题'):
    if not isinstance(s, str) or not s.strip() or s!=s.strip() or s in ('.','..') or re.search(r'[/\\:\x00-\x1f]',s):
        raise ValueError(f'{label}须为有效的单个目录名')
    return s


def load_items(db, ids, seen, *, rubric_version=None):
    from card_store import ROOT as card_root
    from init_db import bank_root
    root = bank_root(db, flat_root=card_root)
    if root is None:
        raise ValueError('无法从当前数据库确定题卡目录，不能读取出卷素材')
    version = get_active_rubric_version(db) if rubric_version is None else rubric_version
    profiles = get_whole_profiles(db, ids, rubric_version=version, include_unrated=True)
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    items=[]
    for ident in ids:
        row=cursor.execute("SELECT * FROM questions WHERE id=? AND status='ready'",(ident,)).fetchone()
        if row is None:
            raise ValueError(f'题卡不可出卷：{ident}')
        if row['family_id'] in seen:
            raise ValueError(f'同卷或本生历史有同族题：{ident}')
        seen.add(row['family_id'])
        card=read_card(ident,row['card_relpath'],root=root)
        if provenance(card)!=row['solution_source'] or card['status']!='ready' or not card['answer']:
            raise ValueError(f'题卡与索引不符：{ident}')
        profile = profiles[ident]
        try:
            validate_whole_profile(profile, expected_version=version)
        except ValueError as exc:
            raise ValueError(f'{exc}（{ident}）') from exc
        card['difficulty'] = profile
        items.append((card,card_directory(ident,root=root)))
    return items


def export_pdfs(soffice, stage, word, editions, *, audit=False):
    # Audited callers let the shared audit diagnose missing PDF files.
    stage, word = stage.resolve(), word.resolve()
    source_dir, previews = prepare_pdf_sources(word,stage,editions)
    sources = {e:source_dir/(e+'.docx') for e in editions}
    command = office_command(soffice)
    main_args = [command,f'-env:UserInstallation={(stage/"lo").as_uri()}','--headless']
    with office_environment(stage) as env:
        def convert(kind, directory, files):
            return subprocess.run([*main_args,'--convert-to',kind,'--outdir',str(directory),
                                   *map(str,files)],env=env,text=True,errors='replace',
                                  capture_output=True,check=True,timeout=240)
        if previews:
            originals, adjusted = stage/'odf-original',stage/'odf-aligned'
            originals.mkdir()
            adjusted.mkdir()
            proc = convert('odt',originals,(sources[e] for e in previews))
            for e, markers in previews.items():
                original = originals/(e+'.odt')
                if not original.is_file():
                    raise ValueError(f'公式预览 ODF 转换失败：{proc.stdout} {proc.stderr}')
                align_odf_math(original,adjusted/original.name,markers)
                sources[e] = adjusted/original.name
        proc = convert('pdf',word,sources.values())
        if audit:
            try:
                version = subprocess.run([*main_args, '--version'], env=env, text=True, errors='replace',
                                         capture_output=True, check=True, timeout=15)
                return {'libreoffice': version.stdout.strip() or None}
            except subprocess.SubprocessError:
                return {'libreoffice': None}
    for edition in editions:
        if not (word/(edition+'.pdf')).is_file():
            raise ValueError(f'PDF 导出失败：{proc.stdout} {proc.stderr}')


def scope_arguments(parser):
    from query_bank import add_teaching_scope_argument

    add_teaching_scope_argument(parser)
    parser.add_argument('--allowed-topic', action='append', help='已授板块，可重复指定')
    parser.add_argument('--up-to', help='按教材顺序学到的板块')
    parser.add_argument('--scope-mode', choices=('strict', 'best-effort'))
    parser.add_argument('--history-policy', choices=('strict', 'known-only'))


def selected_scope(args):
    return {key: value for key, value in (('allowed_topics', args.allowed_topic), ('up_to', args.up_to),
                                           ('teaching_scope', args.teaching_scope),
                                           ('scope_mode', args.scope_mode), ('history_policy', args.history_policy))
            if value is not None}


def freeze_draft(ids, out, *, spaces=None, kind='刷题包', root=None, **options):
    with closing(connect(readonly=True, root=root)) as db:
        db.execute('BEGIN')
        freeze_manual(db, ids, out, spaces=spaces, kind=kind, **options)
    return out / 'pack_lock.json'


def draft_output(student, directory):
    delivery = delivery_root(ROOT)
    output = delivery / safe_name(student or '通用', '学生') / directory
    if not output.resolve().is_relative_to(delivery):
        raise ValueError(f'默认工作目录越出交付目录：{output}')
    return output


def paper_date(path, today):
    # Keep the printed date and file names stable on later reprints of a saved lock.
    if today is None and ((path.parent / 'layout_audit.json').is_file()
                          or path.resolve().parent.is_relative_to(delivery_root(ROOT))):
        stamp = path.parent.name.rsplit('_', 1)[-1]
        if re.fullmatch(r'[0-9]{8}', stamp):
            try:
                return datetime.strptime(stamp, '%Y%m%d').date()
            except ValueError:
                pass
    return today or date.today()


def reprint_output(path, student, directory):
    """Keep the owner of archived common papers and refile old work drafts by printed title."""
    delivery = delivery_root(ROOT)
    folder = path.resolve().parent
    if folder.is_relative_to(delivery):
        parts = folder.relative_to(delivery).parts
        if student is None:
            if len(parts) == 2 and parts[0] != '_出卷工作稿':
                student = parts[0]
            elif len(parts) == 3 and parts[0] == '_出卷工作稿':
                student = parts[1]
    elif delivery == ROOT / '交付' or not folder.is_relative_to(ROOT):
        return folder
    return draft_output(student, directory)


def build_spec_draft(path, output, soffice, *, history_policy=None, today=None):
    spec = read_json(path)
    if not isinstance(spec, dict):
        raise PackError('SPEC_INVALID', 'pack_spec 须为 JSON 对象')
    if history_policy is not None:
        spec['history_policy'] = history_policy
    today = today or date.today()
    with closing(connect(readonly=True)) as db:
        db.execute('BEGIN')
        if output is None:
            student = resolve_existing_student(db, safe_name(spec.get('student'), '学生'))
            number = practice_number(safe_name(spec.get('pack_number'), '包号'), spec.get('number'))
            if not isinstance(spec.get('theme'), str):
                raise PackError('SPEC_INVALID', 'theme 须为专题文本')
            directory = header_directory(safe_name(spec.get('kind', '刷题包'), '卷种'), number,
                                         spec['theme'], today=today)
            output = draft_output(student, directory)
        build_pack(db, spec, output, today=today)
    return render_exam_lock(output / 'pack_lock.json', output, soffice, today=today)


def render_locked(path, snapshot, output, soffice, labels, render, *, directory, rendering, finalize=None,
                  naming=None, input_spec=None):
    """Render and audit in a staging directory, then publish to a work directory."""
    from pack_audit import AUDIT_NAME, write_layout_audit
    from question_qa import pack_summary

    path = path.resolve()
    lock, items = snapshot
    if output is None:
        output = draft_output(lock['student'], directory)
    output = check_delivery_path(output, lock['student'], directory=directory)
    editions = {role: f'{directory}_{label}' for role, label in labels.items()}
    target_lock = output / 'pack_lock.json'
    names = [f'{edition}.{ext}' for edition in editions.values() for ext in ('docx', 'pdf')]
    with render_workspace(path, snapshot, output, names, input_spec) as stage:
        work = stage / 'work'
        work.mkdir()
        emitted = {role: [] for role in editions}
        for role, edition in editions.items():
            render(items, work / (edition + '.docx'), role == 'teacher', emitted[role])
        versions = export_pdfs(soffice, stage, work, editions.values(), audit=True)
        if finalize is not None:
            finalize(work, editions)
        audit = write_layout_audit(work, lock, editions, emitted, rendering=rendering, snapshot_items=items,
                                   tool_versions=versions, extra_warnings=naming or [])
        previous = publish_render(stage, output, lock, names, audit)
    coverage = lock['history_coverage']
    report = dict(output=str(output), lock=str(target_lock), audit=str(output / AUDIT_NAME),
                  recorded=False, pack_id=lock['pack_id'], lock_hash=lock['lock_hash'],
                  rubric_version=lock['rubric_version'], warnings=audit['warnings'], family_reuse=lock['family_reuse'],
                  files=audit['artifacts'],
                  editions={label: audit['checks'][role]['pdf'] for role, label in labels.items()})
    report['question_qa'] = pack_summary(lock)
    try:
        from selection_review import selection_review

        report['selection_review'] = selection_review(lock, items)
    except (ImportError, KeyError, ValueError, TypeError, AttributeError, IndexError) as exc:
        # Optional evidence in old snapshots must not invalidate a published reprint.
        report['selection_review'] = dict(status='unknown', reason=str(exc))
    if previous:
        report['previous'] = str(previous)
    if lock['student'] is not None:
        report['history_coverage'] = coverage
    if coverage['policy'] == 'known-only' or lock['student'] is not None and coverage['status'] != 'complete':
        report['history_note'] = '仅排除已知历史'
    return report


@locked_source
def render_exam_lock(path, output, soffice, *, today=None, new_draft=False, input_spec=None):
    today = paper_date(path, today)
    snapshot = validated_snapshot(path)
    lock, items = snapshot
    configuration = lock['resolved_spec'].get('rendering', {})
    template = configuration.get('template')
    naming = []
    number = lock['pack_number'] or None
    if template == 'gd-mock':
        number = configuration.get('number', number)
        kind = configuration.get('kind', '诊断卷' if lock['theme'].endswith('诊断卷') else '模拟卷')
        topic = configuration['subtitle']
        check_types(items)
        # Only the Guangdong mock follows the paper structure; other templates stay free-form.
        scopes = [item.get('scope_snapshot') or {} for item in lock['ordered_items']]
        structure_warnings, structure_report = check_paper(items, configuration['points'], scopes=scopes)
        naming.extend(structure_warnings)

        # Original GD locks printed an optional student-only line after the question.
        source_below = bool(configuration.get('show_source') and
                            'source_snapshot' not in lock['ordered_items'][0])

        def render(items, path, teacher, emitted):
            if source_below and not teacher:
                sources = configuration.get('source_snapshot') or {}
                items = [(dict(card, source=sources.get(card['id']) or card.get('source')), folder)
                         for card, folder in items]
            render_gd_mock(items, configuration['subtitle'], configuration['points'],
                           configuration['spaces'], path, teacher, emitted=emitted,
                           kind=kind,
                           number=number,
                           today=today, warnings=naming,
                           show_source=bool(configuration.get('show_source')) and not source_below,
                           source_below=source_below)

        def finalize(work, editions):
            for edition in editions.values():
                pdf = work / (edition + '.pdf')
                try:
                    pages = pdf_page_count(pdf)
                except (PdfError, FileNotFoundError):
                    continue  # The layout audit records the failed artifact.
                cache_page_count(work / (edition + '.docx'), pages)
    elif template == 'lesson':
        raise PackError('TEMPLATE_MISMATCH', '教案锁请用 build_lesson.py --lock 重渲染')
    else:
        # Locks frozen before answer space became configurable carry no list.
        spaces = configuration.get('spaces') or resolve_spaces(None, len(items))
        number = practice_number(lock['pack_number'], configuration.get('number'))
        kind = configuration.get('kind', '刷题包')
        topic = lock['theme']
        # Early locks predate structured headers. Reuse the archived title when available.
        if not configuration:
            archived = re.fullmatch(r'([^_0-9]+)([0-9]+)_(.+)_[0-9]{8}', path.parent.name)
            if archived and archived[1] in layout()['header']['kinds'] and archived[1] in topic:
                kind, number, topic = archived.groups()

        def render(items, path, teacher, emitted):
            render_word(items, topic, path, teacher, spaces=spaces, emitted=emitted,
                        kind=kind, number=number, show_source=configuration['show_source'],
                        today=today, warnings=naming)

        configuration = dict(template='practice', spaces=spaces, number=number, kind=kind,
                             show_source=configuration.get('show_source', False))
        finalize = None

    directory = header_directory(kind, number, topic, today=today)
    if not new_draft and output is None:
        output = reprint_output(path, lock['student'], directory)
    report = render_locked(path, snapshot, output, soffice, EXAM_EDITIONS, render, directory=directory,
                           rendering=configuration, finalize=finalize, naming=naming, input_spec=input_spec)
    report.update(student=lock['student'], number=number, pack_number=lock['pack_number'], theme=lock['theme'],
                  ids=[item['question_id'] for item in lock['ordered_items']])
    omitted = lock['resolved_spec'].get('scope_basis', {}).get('not_taught')
    if omitted:
        report['excluded_not_taught'] = omitted
    if template == 'gd-mock':
        report.update(template=template, points=configuration['points'],
                      answer_space_cm=configuration['spaces'][10:],
                      structure=structure_report)
        if lock['student'] is not None:
            spec = lock['resolved_spec']
            report.update(allowed_topics=spec.get('allowed_topics'), scope_mode=spec.get('scope_mode'),
                          scope_source=spec.get('scope_basis', {}).get('source'), family_policy=spec.get('family_policy'))
    else:
        report.update(template='practice', answer_space_cm=configuration['spaces'])
    return report


def build_gd_mock(spec, output, soffice, *, today=None, student=None, pack_number=None, scope=None):
    paper = load_spec(spec, student=student, pack_number=pack_number, scope=scope)
    student = paper.get('student')
    pack_number = paper.get('pack_number', '')
    if student is not None:
        safe_name(student, '学生')
        safe_name(pack_number, '包号')
    elif output is not None:
        # An archive folder alone cannot bind a new paper to a student.
        check_delivery_path(output, '通用')
    configuration = dict(template='gd-mock', subtitle=paper['subtitle'], kind=paper['kind'],
                         number=practice_number(pack_number, paper['number']), points=paper['points'],
                         spaces=paper['spaces'], show_source=paper['show_source'])
    with TemporaryDirectory(prefix='gd-mock-lock-') as temp:
        path = freeze_draft(paper['ids'], Path(temp) / 'pack', theme=paper['title'],
                            student=student, pack_number=pack_number, scope=paper.get('scope'),
                            rendering=configuration, family_policy='strict')
        return render_exam_lock(path, output, soffice, today=today, new_draft=True, input_spec=spec)


def parse_spaces(values, count, label='--answer-space'):
    """Parse repeated ``位置=厘米`` options into a per-question list."""
    if not values:
        return None
    spaces = {}
    for value in values:
        position, sep, amount = value.partition('=')
        if not sep or not position.isascii() or not position.isdecimal() or not amount.strip():
            raise ValueError(f'{label} 须使用 位置=厘米')
        index = int(position)
        if not 1 <= index <= count:
            raise ValueError(f'{label} 位置超出题序 1–{count}')
        if index in spaces:
            raise ValueError(f'{label} 同一题位重复指定')
        try:
            spaces[index] = check_answer_space(float(amount), f'{label} 的厘米数')
        except (LayoutError, ValueError) as exc:
            raise ValueError(f'{label}：{exc}') from exc
    default = layout()['answer_space']['default_cm']
    return [spaces.get(n, default) for n in range(1, count + 1)]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument('--spec', type=Path, help='按卷单选题、冻结并生成双版草稿')
    mode.add_argument('--lock', type=Path, help='从固定锁和素材快照重渲染')
    mode.add_argument('--ids', nargs='+', help='按输入顺序冻结并渲染真实题卡 ID')
    mode.add_argument('--gd-mock', type=Path, metavar='SPEC', help='广东模拟卷卷单 JSON，按主库冻结')
    mode.add_argument('--adopt', type=Path, metavar='PATH', help='正式采用已通过审计的工作目录或锁')
    ap.add_argument('--output-dir', type=Path, help='默认按学生和卷次放入交付目录，重导默认在锁旁更新')
    ap.add_argument('--sample', action='store_true', help='从内置高考真题中手选 --ids，生成通用草稿')
    ap.add_argument('--student', action='append')
    ap.add_argument('--pack-number', action='append', help='个人广东模拟卷的记账包号，卷面编号在卷单中用 number 指定')
    ap.add_argument('--number')
    ap.add_argument('--theme', help='专题，2–12 字，写在卷头副标题')
    ap.add_argument('--kind', help=f'卷种，须在 {layout()["header"]["kinds"]} 内')
    ap.add_argument('--hide-source', action='store_true', help='手选时隐藏题号后的出处，默认显示')
    ap.add_argument('--answer-space', action='append', default=[], metavar='位置=厘米',
                    help='手选时逐题指定计算题作答留白，可重复；未指定的题位用默认值')
    scope_arguments(ap)
    ap.add_argument('--no-record', action='store_true', help='兼容旧命令，渲染始终为只读草稿')
    ap.add_argument('--soffice', type=Path, help='LibreOffice 可执行文件路径')
    args = ap.parse_args()
    if args.gd_mock is not None:
        for option, values in (('--student', args.student), ('--pack-number', args.pack_number)):
            if values and len(set(values)) > 1:
                ap.error(f'{option} 重复指定且值冲突')
    if args.student:
        args.student = args.student[-1]
    if args.pack_number:
        args.pack_number = args.pack_number[-1]
    if args.sample and (not args.ids or args.student is not None):
        ap.error('--sample 仅适用于不带 --student 的手选题单 --ids')
    scope = selected_scope(args)
    history_policy = args.history_policy
    if args.gd_mock is None and args.pack_number is not None:
        ap.error('--pack-number 仅适用于 --gd-mock')
    if args.hide_source and args.ids is None:
        ap.error('--hide-source 仅适用于 --ids，其他卷单请指定 show_source')
    if args.ids is None and (args.answer_space or any(v is not None for v in (args.number, args.theme, args.kind))):
        ap.error('卷号、专题、卷种和留白参数仅适用于 --ids，广东卷请在卷单中指定')
    if args.ids is None and args.gd_mock is None and (args.student is not None or scope.keys() - {'history_policy'}):
        ap.error('学生和选题范围参数仅适用于 --ids 或 --gd-mock')
    if history_policy is not None and args.lock is not None:
        ap.error('--history-policy 仅适用于 --ids、--gd-mock、--spec 或 --adopt')
    if args.adopt is not None and (args.output_dir or args.soffice or args.no_record):
        ap.error('采用只接收工作目录或锁文件及可选的历史策略')
    try:
        if args.adopt is not None:
            from pack_adoption import adopt_pack

            result = adopt_pack(args.adopt, history_policy=history_policy)
        elif args.spec is not None:
            result = build_spec_draft(args.spec, args.output_dir, args.soffice, history_policy=history_policy)
        elif args.lock is not None:
            result = render_exam_lock(args.lock, args.output_dir, args.soffice)
        elif args.gd_mock is not None:
            result = build_gd_mock(args.gd_mock, args.output_dir, args.soffice,
                                   student=args.student, pack_number=args.pack_number, scope=scope)
        else:
            if args.theme is None or (args.student is not None and args.number is None):
                ap.error('--ids 须指定 --theme，带 --student 时还须指定 --number')
            theme = safe_name(args.theme)
            student = safe_name(args.student) if args.student is not None else None
            kind = safe_name(args.kind or '刷题包', '卷种')
            if args.number is not None and not re.fullmatch(r'[0-9]{1,3}', args.number):
                raise ValueError('卷号须为 1 至 999')
            number = f'{int(args.number):02}' if args.number is not None else ''
            if number == '00':
                raise ValueError('卷号须为 1 至 999')
            spaces = parse_spaces(args.answer_space, len(args.ids))
            with TemporaryDirectory(prefix='exam-lock-') as temp:
                path = freeze_draft(args.ids, Path(temp) / 'pack', spaces=spaces, kind=kind,
                                    root=SAMPLE_ROOT if args.sample else None, show_source=not args.hide_source,
                                    theme=theme, student=student, pack_number=number, scope=scope)
                result = render_exam_lock(path, args.output_dir, args.soffice, new_draft=True)
        print(json_line(result))
    except PackError as exc:
        ap.exit(1, json_line(exc.details) + '\n')
    except StudentError as exc:
        ap.exit(1, json_line(exc.details) + '\n')
    except ProfileError as exc:
        ap.exit(1, json_line(dict(code=exc.code, message=str(exc))) + '\n')
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        ap.exit(1, f'{exc}\n')


if __name__ == '__main__':
    main()
