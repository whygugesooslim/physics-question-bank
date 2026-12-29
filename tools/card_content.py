"""Pure traversal and minimum content checks for question cards."""
import re

TOKEN = '\ufffc'
FAMILY_FIGURE = re.compile(r'如图|读图|(?:见|参见)(?:下图|附图|题图|图)|下图|图[甲乙丙丁\d]*所示')
UNVERIFIED_BODY = {'未适配图形或外链图', 'PDF 公式与图表转写待核'}
_M = '{http://schemas.openxmlformats.org/officeDocument/2006/math}'
_W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
_ROOT = re.compile(r'\\sqrt(?![a-z])\s*(\[)?', re.ASCII | re.IGNORECASE)
MATH_COMMAND = re.compile(r'\\(?:sqrt|frac|cdot|Omega|mu)(?![a-z])', re.ASCII | re.IGNORECASE)
UNIT_MARKUP = re.compile(r'\\(?:mathrm|rm|text)(?![A-Za-z])|(?<![\\A-Za-z])mathrm\s*\{')


def _operand(arg):
    if arg is None:
        return ''
    if next(arg.iter(_W+'drawing', _W+'pict', _W+'sym'), None) is not None:
        return TOKEN
    text = ''.join(t.text or '' for t in arg.iter(_M+'t', _W+'t'))
    return re.sub(r'[\s\u200b\u2060\ufeff]', '', text)


def formula_issues(node):
    """Inspect actual OMML arguments. The degree and following runs are outside the radicand."""
    for radical in node.iter(_M+'rad'):
        base = radical.find(_M+'e')
        value = _operand(base)
        if value in ('', '[', '(', '{', '［', '（', '｛', '【'):
            yield '根号覆盖空白或仅左定界符'
        elif value.endswith(('=', '＝')):
            # Ignore equalities in subscripts (e.g. a summation limit).
            last = next((t for t in reversed(base.findall('.//'+_M+'t')) if (t.text or '').strip()), None)
            if last is not None and last.getparent().getparent() is base:
                yield '根号内末尾有等号'
    for fraction in node.iter(_M+'f'):
        if not _operand(fraction.find(_M+'num')) or not _operand(fraction.find(_M+'den')):
            yield '分式缺少分子或分母'
    for text in node.iter(_M+'t'):
        if MATH_COMMAND.search(text.text or ''):
            yield '原生公式中残留转写命令'


def check_formula(node, source=None):
    if issue := next(formula_issues(node), None):
        raise ValueError(issue)
    # Check incoming material only. A retained OLE preview in an old lock must
    # still be rendered by the same conversion path as before.
    visible_math = ''.join(t.text or '' for t in node.iter(_M+'t'))
    if re.search(r'\\[A-Za-z]+|[A-Za-z]\^\{?[+\-−]?\d', visible_math):
        raise ValueError('原生公式中残留命令或字面上标')
    for sub in node.iter(_M+'sub'):
        if 'mathrm' in _operand(sub):
            raise ValueError('下标中残留 mathrm，请核对原字母')
    for sup in node.iter(_M+'sup'):
        # The defective unit converter used upright text. Do not infer
        # units in variable powers such as m^(2/s) or in actual fractions.
        if (sup.find('.//'+_M+'f') is not None or
                not re.match(r'\d+(?:\)|/(?:s|kg|mol|C|N|k?Hz)(?![A-Za-z]))', _operand(sup))):
            continue
        base = sup.getparent().find(_M+'e')
        if (_operand(base).endswith(('m', 's')) and
                any(t.get(_M+'val') == 'p' for t in base.iter(_M+'sty'))):
            raise ValueError('上标疑似包含单位分母或后续算式')
    for radical in node.iter(_M+'rad'):
        for fence in radical.iter(_M+'d'):
            end = fence.find(_M+'dPr/'+_M+'endChr')
            if end is None or end.get(_M+'val') != '':
                continue
            # A one-sided fence closes inside its argument. The closing
            # glyph alone carries a power immediately followed by another.
            for power in fence.findall(_M+'e/'+_M+'sSup'):
                following = power.getnext()
                if (following is not None and following.tag == _M+'sSup'
                        and _operand(power.find(_M+'e')) in (')', '）', ']', '］')):
                    raise ValueError('根号内单边括号的右括号单独作幂底，须核对两幂间的运算符')
    if source and (commands := _ROOT.findall(source)):
        roots = list(node.iter(_M+'rad'))
        degrees = sum(bool(''.join(d.itertext()).strip()) for root in roots for d in root.findall(_M+'deg'))
        if len(roots) != len(commands) or degrees != commands.count('['):
            raise ValueError('根式或根指数未完整转为公式')


def rich_text(runs, *, projected=False):
    return ''.join(run['value'] if run['kind']=='text' else
                   TOKEN if projected else run.get('text','') for run in runs)


def visible(runs):
    return bool(rich_text(runs, projected=True).strip())


def block_text(block):
    if block['kind']=='paragraph':
        return rich_text(block['runs'])
    return '\n'.join(' | '.join(' '.join(map(rich_text,cell)) for cell in row) for row in block['rows'])


def run_groups(blocks):
    """Paragraph boundaries matter for adjacent runs, also inside tables."""
    for block in blocks:
        if block['kind']=='paragraph':
            yield block['runs']
        else:
            for row in block['rows']:
                for cell in row:
                    yield from cell


def all_runs(blocks):
    for runs in run_groups(blocks):
        yield from runs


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


_PLACEHOLDERS = {'略', '见解析', '见原卷', '见原卷评分解答', '待补', '待核'}


def has_content(blocks, *, option=False):
    """Count rendered math and images, but reject explicit placeholder paragraphs."""
    def placeholder(text):
        value = ''.join(text.split()).rstrip('。.;；')
        return value in _PLACEHOLDERS or (value == '无' and not option)

    paragraphs = []
    for block in blocks:
        runs = list(all_runs([block]))
        if not visible(runs):
            continue
        # A formula's text projection or a diagram must not mask a pending transcription.
        plain = ''.join(run['value'] for run in runs if run['kind'] == 'text')
        if placeholder(plain) or placeholder(rich_text(runs)):
            return False
        paragraphs.append(plain)
    return bool(paragraphs) and not placeholder(''.join(paragraphs))


def has_prompt(stem, parts, options=()):
    # Choices, archived scans and solution illustrations cannot supply a missing question.
    if (not parts or visible(all_runs(stem))) and not has_content(stem):
        return False
    if any(not has_content(part['blocks']) for part in parts):
        return False
    choices = [*options, *(choice for part in parts for choice in part.get('options', ()))]
    return all(has_content(choice['blocks'], option=True) for choice in choices)
