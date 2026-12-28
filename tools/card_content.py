"""Pure traversal and minimum content checks for question cards."""
import re

TOKEN = '\ufffc'
FAMILY_FIGURE = re.compile(r'如图|读图|(?:见|参见)(?:下图|附图|题图|图)|下图|图[甲乙丙丁\d]*所示')
UNVERIFIED_BODY = {'未适配图形或外链图', 'PDF 公式与图表转写待核'}


def rich_text(runs, *, projected=False):
    return ''.join(run['value'] if run['kind']=='text' else
                   TOKEN if projected else run.get('text','') for run in runs)


def visible(runs):
    return bool(rich_text(runs, projected=True).strip())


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
