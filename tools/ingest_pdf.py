"""Stage verified text-PDF pairs as searchable cards with self-contained source crops."""
import argparse
from io import BytesIO
import json
from pathlib import Path
import re

from ingest_docx import (HEADER, NOISE, PREFACE, SECTION, digest, paragraph, parse_packets,
                         run_shard, write_card)
from init_db import PDF_CONFIG, ROOT, config, json_line
from pdf_io import extract_pdf_lines, open_pdf_render, render_page_image

CHINESE=re.compile(r'[\u3400-\u9fff]')
PAGE_NO=re.compile(r'^(?:(?:学生版|答案版|学生全本|教师全本)\s*·\s*)?(?:第\s*\d+\s*页(?:.*共.*页)?|\d+/\d+)$')
COMPACT_KEY=re.compile(r'^\s*(?:题号|答案)\s*[:：]?\s+(.*)$')


def line_packets(path):
    packets=[]
    page_count,pages=extract_pdf_lines(path)
    for page_no,_width,page_height,items in pages:
        lines=[]
        # Original extraction order is retained. Multicolumn papers need a separate reading-order review.
        for text,runs,bbox in items:
            y=bbox[1]
            if (not text or PAGE_NO.fullmatch(text) or NOISE.fullmatch(text)
                    or text.isdecimal() and (y<33 or y>page_height-32)):
                continue
            lines.append((text,runs,bbox))
        for number,(text,runs,bbox) in enumerate(lines,1):
            packets.append(dict(paragraph(runs),position=page_no*10000+number,plain=text,star=None,
                                issues=[],page=page_no,bbox=bbox))
    return page_count,packets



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


def _crop_start(packets, start):
    """Include raised fragments from the first line on both sides of a crop boundary."""
    first=packets[start]
    top,bottom=first['bbox'][1::2]
    for i in range(start+1,len(packets)):
        item=packets[i]
        y0,y1=item['bbox'][1::2]
        if item['page']!=first['page'] or y0>=bottom or y1<=top:
            break
        top=min(top,y0)
    # End the preceding crop here, before any glyphs from this line.
    return max(0.0,top-3)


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
        try:
            page_width,page_height=page.get_size()
            top=_crop_start(packets,offset) if page_no==first['page'] else 8.0
            if following and following['page']==page_no:
                bottom=max(top+1,_crop_start(packets,end))
            elif page_no==last['page']:
                bottom=min(page_height,max(last['bbox'][3]+8,page_height*.93))
            else:
                bottom=page_height-8.0
            x0,x1=10.0,page_width-10.0
            y0,y1=top,min(page_height,bottom)
            if x1<=x0 or y1<=y0:
                continue
            image=render_page_image(page,dpi=260,clip=(x0,y0,x1,y1))
            stream=BytesIO()
            image.save(stream,format='PNG')
            raw=stream.getvalue()
        finally:
            page.close()
        sha=digest(raw)
        filename=sha[:24]+'.png'
        assets[filename]=raw
        clip_width,clip_height=x1-x0,y1-y0
        width=min(round(clip_width*12700),5400000)
        result.append(paragraph([dict(kind='image',path='assets/'+filename,sha256=sha,
                                      width_emu=width,height_emu=round(width*clip_height/clip_width),
                                      conversion=category)]))
    return result


def parse_pdf(task):
    paper,pool,topic,ref,mapping,pair,expected = task
    answer_path,answer_ref=pair
    assets={}
    question_pages,packets=line_packets(paper)
    answer_pages,answer_packets=line_packets(answer_path)
    with open_pdf_render(paper) as doc, open_pdf_render(answer_path) as answer_doc:
        cards,stats=parse_packets(packets,pool,topic,ref,mapping,
                                  supplement=(fix_pdf_marker_stacks(answer_packets),answer_ref))
        stats.update(question_pages=question_pages,answer_pages=answer_pages,expected=expected)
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
