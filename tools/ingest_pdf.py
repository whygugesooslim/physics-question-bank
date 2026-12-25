"""Stage verified text-PDF pairs as searchable cards with self-contained source crops."""
import argparse
import json
from pathlib import Path
import re

import pymupdf

from ingest_docx import (HEADER, NOISE, PREFACE, SECTION, digest, paragraph, parse_packets,
                         run_shard, write_card)
from init_db import PDF_CONFIG, ROOT, config, json_line

CHINESE=re.compile(r'[\u3400-\u9fff]')
PAGE_NO=re.compile(r'^(?:第\s*\d+\s*页(?:.*共.*页)?|\d+/\d+)$')
COMPACT_KEY=re.compile(r'^\s*(?:题号|答案)\s*[:：]?\s+(.*)$')


def line_packets(doc):
    packets=[]
    for page_no,page in enumerate(doc,1):
        lines=[]
        # Original extraction order is retained. Multicolumn papers need a separate reading-order review.
        for block in page.get_text('dict', flags=pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES)['blocks']:
            for line in block.get('lines',[]):
                runs=[]
                for span in line['spans']:
                    value=span['text'].replace('\u00ad','')
                    style={'align':'superscript'} if span['flags'] & 1 else None
                    runs.append(dict(kind='text',value=value,**({'style':style} if style else {})))
                text=''.join(r['value'] for r in runs).strip()
                y=line['bbox'][1]
                if (not text or PAGE_NO.fullmatch(text) or NOISE.fullmatch(text)
                        or text.isdecimal() and (y<33 or y>page.rect.height-32)):
                    continue
                lines.append((text,runs,line['bbox']))
        for number,(text,runs,bbox) in enumerate(lines,1):
            packets.append(dict(paragraph(runs),position=page_no*10000+number,plain=text,star=None,
                                issues=[],page=page_no,bbox=bbox))
    return packets



def fix_pdf_marker_stacks(packets):
    """Recognize consecutive question and answer rows by PDF geometry."""
    by_page={}
    for entry in packets:
        by_page.setdefault(entry['page'],[]).append(entry)
    consumed=set()
    inserts=[]
    for page in by_page.values():
        numbers=[row for row in page if re.fullmatch(r'\d{1,3}',row['plain'])]
        keys=[row for row in page if re.fullmatch(r'[A-E]{1,5}',row['plain'])]
        if len(numbers)<5 or len(keys)<5:
            continue
        for seed in sorted(numbers,key=lambda p:p['bbox'][1]):
            if seed['plain']!='1' or seed['position'] in consumed:
                continue
            row=sorted([n for n in numbers if abs(n['bbox'][1]-seed['bbox'][1])<6],key=lambda n:n['bbox'][0])
            first=next((j for j,n in enumerate(row) if n['position']==seed['position']),0)
            row=row[first:]
            if len(row)<5 or [int(n['plain']) for n in row]!=list(range(1,1+len(row))):
                continue
            for key_seed in keys:
                delta=key_seed['bbox'][1]-seed['bbox'][1]
                if not 6<delta<58:
                    continue
                answers=sorted([a for a in keys if abs(a['bbox'][1]-key_seed['bbox'][1])<7],key=lambda a:a['bbox'][0])
                if len(answers)!=len(row):
                    continue
                xcenter=lambda entry:(entry['bbox'][0]+entry['bbox'][2])/2
                if any(abs(xcenter(n)-xcenter(a))>18 for n,a in zip(row,answers)):
                    continue
                text=[['题号',*(n['plain'] for n in row)],['答案',*(a['plain'] for a in answers)]]
                cells=[[[[dict(kind='text',value=cell)]] for cell in line] for line in text]
                entry=dict(seed,kind='table',rows=cells)
                inserts.append(entry)
                consumed.update(x['position'] for x in row+answers)
                break
    return inserts+[row for row in packets if row['position'] not in consumed]


def source_crop(doc, packets, offset, end, assets, *, category):
    first=packets[offset]
    part=packets[offset:end]
    if not part:
        return []
    last=part[-1]
    following=packets[end] if end<len(packets) else None
    result=[]
    for page_no in range(first['page'],last['page']+1):
        page=doc[page_no-1]
        top=max(0,first['bbox'][1]-3) if page_no==first['page'] else 8
        if following and following['page']==page_no:
            bottom=max(top+1,following['bbox'][1]-0.3)
        elif page_no==last['page']:
            bottom=min(page.rect.height,max(last['bbox'][3]+8,page.rect.height*.93))
        else:
            bottom=page.rect.height-8
        clip=pymupdf.Rect(10,top,page.rect.width-10,min(page.rect.height,bottom))
        if clip.is_empty:
            continue
        bitmap=page.get_pixmap(dpi=260,clip=clip,alpha=False)
        raw=bitmap.tobytes('png')
        sha=digest(raw)
        filename=sha[:24]+'.png'
        assets[filename]=raw
        width=min(round(clip.width*12700),5400000)
        result.append(paragraph([dict(kind='image',path='assets/'+filename,sha256=sha,
                                      width_emu=width,height_emu=round(width*clip.height/clip.width),
                                      conversion=category)]))
    return result


def parse_pdf(task):
    paper,pool,topic,ref,mapping,pair,expected = task
    answer_path,answer_ref=pair
    assets={}
    with pymupdf.open(paper) as doc, pymupdf.open(answer_path) as answer_doc:
        packets=line_packets(doc)
        answer_packets=line_packets(answer_doc)
        cards,stats=parse_packets(packets,pool,topic,ref,mapping,
                                  supplement=(fix_pdf_marker_stacks(answer_packets),answer_ref))
        stats.update(question_pages=len(doc),answer_pages=len(answer_doc),expected=expected)
        if stats['recognized'] != expected:
            stats['sequence_mismatch']=True
        positions={p['position']:i for i,p in enumerate(packets)}
        apositions={p['position']:i for i,p in enumerate(answer_packets)}
        anchors=[positions[c['source']['index_position']] for c in cards]+[len(packets)]
        answer_anchors=sorted({apositions[c['answer_source']['position']] for c in cards
                                if c.get('answer_source',{}).get('position') in apositions})
        answer_ends={start:end for start,end in zip(answer_anchors,answer_anchors[1:]+[len(answer_packets)])}
        for i,card in enumerate(cards):
            end=anchors[i+1]
            # Do not fold the next true section heading into the previous question.
            end=next((k for k in range(anchors[i]+1,end) if SECTION.match(packets[k]['plain'])),end)
            card['source_visual']=source_crop(doc,packets,anchors[i],end,assets,category='pdf_question_region')
            answer_index=apositions.get(card.get('answer_source',{}).get('position'))
            if answer_index is not None:
                card['solution_visual']=source_crop(answer_doc,answer_packets,answer_index,
                                                     answer_ends[answer_index],assets,category='pdf_answer_region')
            card['issues']=sorted(set(card['issues']+['PDF 公式与图表转写待核']+
                                      (['PDF 题序与登记题数不符'] if stats.get('sequence_mismatch') else [])))
            card['status']='incomplete'
    return cards,assets,stats


def groups():
    data=json.loads(PDF_CONFIG.read_text(encoding='utf-8'))
    return {g['id']:g for g in data['groups'] if g['decision']=='单栏配套可拆'}


def group_task(group, legacy, topic, mapping=None):
    path=legacy/group['question']
    answer=legacy/group['answer']
    if not (path.is_file() and answer.is_file() and path.resolve().is_relative_to(legacy.resolve())
            and answer.resolve().is_relative_to(legacy.resolve())):
        raise ValueError('PDF 题卷或配套答案不在题源根目录下')
    return (path,'PDF',topic,group['question'],mapping or {},(answer,group['answer']),group['expected'])


def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('legacy',type=Path)
    ap.add_argument('--group',nargs='+',required=True,help='config/pdf_sources.json 中已核单栏卷组 ID')
    ap.add_argument('--topic',help='确认确属同板块时可传现行板块码')
    ap.add_argument('--topic-map',type=Path,help='按源文件相对路径及题号登记板块')
    ap.add_argument('--jobs',type=int,default=2)
    ap.add_argument('--shard',required=True,type=Path)
    args=ap.parse_args()
    out=args.shard.resolve()
    if args.jobs<1 or not out.is_relative_to(ROOT/'shards') or out==ROOT/'shards':
        ap.error('jobs 须为正数且分片路径须在 v2/shards 下')
    collection=groups()
    by_code={t['code']:t for t in config()['topics']}
    topics=json.loads(args.topic_map.read_text(encoding='utf-8'))['files'] if args.topic_map else {}
    fallback=by_code.get(args.topic) if args.topic else dict(code=None,name='待分类')
    if fallback is None:
        ap.error('未知统一板块码')
    tasks=[]
    for group_name in sorted(set(args.group)):
        if group_name not in collection:
            ap.error(f'卷组尚未通过文本型 PDF 初筛：{group_name}')
        group=collection[group_name]
        mapping={k:by_code[v] for k,v in topics.get(group['question'],{}).items()}
        tasks.append(group_task(group,args.legacy.resolve(),fallback,mapping))
    out.mkdir(parents=True,exist_ok=False)
    print(json_line(run_shard(tasks,parse_pdf,out,args.jobs)))


if __name__=='__main__':
    main()
