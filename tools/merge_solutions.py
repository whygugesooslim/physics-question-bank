"""Merge independently verified explanations into eligible answer-only cards."""
import argparse
from decimal import Decimal
import json
from pathlib import Path
import re
from unicodedata import normalize

from lxml import etree

from answer_sections import choice_key
from card_content import (MATH_COMMAND, UNIT_MARKUP, all_runs, block_text, check_formula, has_content,
                          has_prompt, prompt_blocks, run_groups)
from card_store import install_revision, read_card
from ingest_docx import paragraph, raised_unit_stops, shape, xml
from init_db import connect, json_line
from profile_rules import (ProfileError, get_active_rubric_version, get_whole_profiles,
                           require_active_rubric_version, validate_whole_profile)

MATH_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/math'
WORD_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
MISSING_ISSUES = {'解析缺失', '答案或解析缺失'}
ANSWER_WARNINGS = {'原标准答案缺失', '选择题答案键待核', '多选题答案数量待核',
                   '配套标准答案缺小问', '原题内答案与配套答案冲突', '卷后答案存在不同版本，待核'}
QUANTITY = re.compile(r'([+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d{1,3})?)'
                      r'([A-Za-z°Ωμµ℃%][A-Za-z0-9°Ωμµ℃%²³/*·^+-]*)?')


def blocks(value):
    if isinstance(value, str):
        return [paragraph([dict(kind='text', value=value.strip())])] if value.strip() else []
    if not isinstance(value, list) or not value:
        raise ValueError('应提供非空题卡段列表')
    result = []
    for entry in value:
        if isinstance(entry, str):
            result.extend(blocks(entry))
            continue
        if not isinstance(entry, dict) or entry.get('kind') != 'paragraph' or not isinstance(entry.get('runs'),list):
            raise ValueError('解析段只接受字符串或 paragraph/runs')
        runs = []
        for run in entry['runs']:
            if run.get('kind') == 'text' and isinstance(run.get('value'),str):
                if {'original_assets', 'semantic_key'} & run.keys():
                    raise ValueError('补写文本不能引用外部原组件')
                style = run.get('style', {})
                if (not isinstance(style,dict) or set(style) - {'align','underline'}
                        or ('align' in style and style['align'] not in ('subscript','superscript'))
                        or ('underline' in style and type(style['underline']) is not bool)):
                    raise ValueError('文本格式无效')
                runs.append(dict(kind='text',value=run['value'],**({'style':style} if style else {})))
            elif run.get('kind') == 'omml' and isinstance(run.get('xml'),str):
                if len(run['xml']) > 50000:
                    raise ValueError('单个公式超过校验大小')
                tree = xml(run['xml'].encode())
                if (tree.tag not in (f'{{{MATH_NS}}}oMath',f'{{{MATH_NS}}}oMathPara') or
                        not all(isinstance(n.tag,str) and etree.QName(n).namespace in (MATH_NS,WORD_NS) for n in tree.iter()) or
                        tree.xpath('//*[local-name()="drawing" or local-name()="object" or local-name()="pict"]') or
                        any(etree.QName(attr).namespace not in (None,MATH_NS,WORD_NS,'http://www.w3.org/XML/1998/namespace')
                            for node in tree.iter() for attr in node.attrib)):
                    raise ValueError('公式必须是内联 OMML，且不得引用外部文件')
                plain=''.join(tree.xpath('.//m:t/text()',namespaces={'m':MATH_NS}))
                if not plain.strip():
                    raise ValueError('公式无内容')
                runs.append(dict(kind='omml',xml=run['xml'],text=plain))
            else:
                raise ValueError('解析仅接受文本及内联 OMML 公式')
        if runs and any(r.get('value',r.get('text','')).strip() for r in runs):
            result.append(paragraph(runs))
    return result


def text_for(items):
    text='\n'.join(map(block_text,items))
    # Preserve superscripts and case, and normalize incidental Chinese punctuation and whitespace.
    text=normalize('NFC',text).translate(str.maketrans('（）［］：；，。－−＋＝％', '()[]:;,.--+=%'))
    return re.sub(r'\s+','',text).rstrip(';.')


def formula_issue(card):
    """Inspect only publishable content, including table cells and deferred inline math."""
    for section, items in (('题面', prompt_blocks(card)), ('答案', card['answer']), ('解析', card['solution'])):
        try:
            for runs in run_groups(items):
                if any(raised_unit_stops(runs)):
                    raise ValueError('单位平方上标含句点，请核对原标点')
                for i, run in enumerate(runs):
                    if run['kind'] == 'omml':
                        check_formula(xml(run['xml'].encode()))
                    elif run['kind'] == 'text':
                        value = run['value']
                        if (section == '答案' and i+1 < len(runs) and runs[i+1]['kind'] == 'image'
                                and re.fullmatch(r'\s*(?:[（(]\d+[）)])?\s*\\\s*', value)):
                            raise ValueError('答案图前有孤立反斜线，请核对原图')
                        if '$' in value or '\\' in value or 'mathrm' in value:
                            _check_inline_math(value)
        except (AssertionError, ValueError, etree.XMLSyntaxError, RecursionError) as exc:
            return f'{section}公式待核：{exc or "公式参数无效"}'


def _check_inline_math(value):
    from omml import omml

    parts = value.split('$')
    for i, piece in enumerate(parts):
        if i % 2 == 0 or i == len(parts)-1:
            if MATH_COMMAND.search(piece) or UNIT_MARKUP.search(piece):
                raise ValueError('公式命令须置于成对的美元符号内')
            continue
        if not re.search(r'[\\^_]', piece):
            continue
        # Check both strict intake syntax and the conversion used by add_rich when printing.
        scripts = []
        for strict in (True, False):
            node = xml(omml(piece, strict=strict).encode())
            check_formula(node, piece)
            scripts.append([(s.tag, ''.join(''.join(s.itertext()).split())) for s in
                            node.iter(f'{{{MATH_NS}}}sub', f'{{{MATH_NS}}}sup')])
        if scripts[0] != scripts[1]:
            raise ValueError('上下标在出稿时覆盖范围会改变，请用花括号标明范围')


def compare_answer(card, derived):
    original=card['answer']
    if card['question_type'] in ('单选','多选'):
        standard=choice_key('\n'.join(map(block_text,original)))
        result=choice_key('\n'.join(map(block_text,derived)))
        return None if not standard or not result else standard==result
    if shape(original)==shape(derived):
        return True
    if any(run['kind']!='text' or run.get('style',{}).get('align') for run in all_runs(original+derived)):
        # Flattened formulas can conflate fractions, exponents, and terms.
        return None
    source_text, derived_text = text_for(original), text_for(derived)
    if source_text == derived_text:
        return True
    source_value, derived_value = QUANTITY.fullmatch(source_text), QUANTITY.fullmatch(derived_text)
    if source_value and derived_value and source_value[2] == derived_value[2]:
        return Decimal(source_value[1]) == Decimal(derived_value[1])
    return None


def load_inputs(paths):
    entries={}
    for path in sorted(paths):
        with path.open(encoding='utf-8') as source:
            for line_no,line in enumerate(source,1):
                if not line.strip():
                    continue
                try:
                    raw=json.loads(line)
                    ident=raw['question_id']
                    matched=raw['answer_matched']
                    if not isinstance(ident,str) or type(matched) is not bool:
                        raise ValueError('question_id 须为文本且 answer_matched 须为布尔值')
                    answer=blocks(raw['derived_answer'])
                    solution=blocks(raw['solution_blocks'])
                    body=text_for(solution)
                    if not answer or not solution or not re.search(r'[\w\u4e00-\u9fff]',body):
                        raise ValueError('独立推演答案和解析内容均须非空')
                    key=(ident, json_line(dict(answer=answer, solution=solution, matched=matched)))
                    entries[key]=(answer,solution,matched)
                except (KeyError,TypeError,AttributeError,ValueError,etree.XMLSyntaxError) as exc:
                    raise ValueError(f'{path}:{line_no}: {exc}') from None
    grouped={}
    for (ident,_),entry in sorted(entries.items()):
        grouped.setdefault(ident,[]).append(entry)
    return grouped


def update(db, card):
    pointer=install_revision(card)
    db.execute('UPDATE questions SET card_relpath=?,has_solution=?,solution_source=?,status=? WHERE id=?',
               (pointer,bool(card['solution']),card['solution_source'],card['status'],card['id']))


def prepare_solution(card, submitted):
    """Apply the answer and explanation checks in memory."""
    if (not has_content(card['answer']) or set(card.get('issues',[])) & ANSWER_WARNINGS or
            text_for(card['answer']).startswith(('见解析','见原卷','略'))):
        return 'no_verifiable_standard'
    comparisons=[compare_answer(card,answer) for answer,_,_ in submitted]
    if False in comparisons:
        card['status']='solution_conflict'
        card['solution_review']={'state':'conflict', 'derived_answers':[
            answer for (answer,_,_),result in zip(submitted,comparisons) if result is False]}
        return 'solution_conflict'
    accepted=[solution for (answer,solution,proof),result in zip(submitted,comparisons)
              if result is True and proof is True and has_content(answer) and has_content(solution)]
    if not accepted or not has_prompt(card.get('stem', []), card.get('parts', []), card.get('options', [])):
        return 'not_verified'
    # Prefer the shortest among independently verified explanations.
    card['solution']=min(accepted,key=lambda items:(len(text_for(items)),json_line(items)))
    card['solution_source']='ai_verified'
    card['issues']=sorted(set(card.get('issues',[]))-MISSING_ISSUES)
    card['status']='incomplete' if card['issues'] else 'ready'
    card['solution_review']={'state':'matched_standard','style_version':1}
    return card['status']


def merge(db, submissions, version):
    results=[]
    profiles = get_whole_profiles(db, submissions, rubric_version=version, include_unrated=True)
    for ident, submitted in submissions.items():
        row=db.execute('SELECT id,card_relpath,solution_source,status FROM questions WHERE id=?',(ident,)).fetchone()
        if row is None:
            raise ValueError(f'未登记的题卡 ID：{ident}，本批未提交')
        card=read_card(ident,row['card_relpath'])
        if row['status']=='solution_conflict':
            outcome='isolated'
        elif row['status']=='duplicate':
            outcome='duplicate'
        elif row['solution_source']!='missing':
            outcome='already_has_solution'
        else:
            outcome=prepare_solution(card,submitted)
            if outcome in ('ready','incomplete') and (issue := formula_issue(card)):
                results.append(dict(question_id=ident, outcome='needs_review', issues=[issue]))
                continue
            if outcome == 'ready':
                try:
                    validate_whole_profile(profiles[ident], expected_version=version)
                except ProfileError as exc:
                    results.append(dict(question_id=ident, outcome='needs_review', issues=[str(exc)]))
                    continue
            if outcome in ('ready','incomplete','solution_conflict'):
                update(db,card)
        results.append(dict(question_id=ident,outcome=outcome))
    return results


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('jsonl',nargs='+',type=Path)
    args=parser.parse_args()
    try:
        with connect() as db:
            version = get_active_rubric_version(db)
            entries=load_inputs(args.jsonl)
            db.execute('BEGIN IMMEDIATE')
            require_active_rubric_version(db, version)
            results=merge(db,entries,version)
    except (ValueError,OSError) as exc:
        parser.exit(1,f'{exc}\n')
    print(json_line(results))


if __name__=='__main__':
    main()
