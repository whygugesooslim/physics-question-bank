"""Attach confirmed scan matches to existing cards without modifying the cards."""
from collections import Counter
import argparse

from init_db import connect, json_line
from ingest_docx import record_source
from prepare_vision_waves import catalog, scan_arguments, source_record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    scan_arguments(parser, images=False, audit_required=True)
    args = parser.parse_args()
    records, audit = catalog(args.manifest, args.audit)
    confirmed = [row for row in audit if row['match']]
    counts = Counter()
    with connect() as db:
        db.execute('BEGIN IMMEDIATE')
        for row in sorted(confirmed, key=lambda r:r['id']):
            ident = row['match']['question_id']
            source = source_record(records[row['id']], row['match'])
            previous = db.execute('SELECT question_id FROM question_sources WHERE pool=? AND source_file=? AND source_position=?',
                                  (source['pool'],source['source_file'],source['index_position'])).fetchall()
            if previous and {r[0] for r in previous} != {ident}:
                raise ValueError(f"{row['id']} 已关联其他题卡")
            record_source(db,dict(id=ident,source=source))
            counts['already_attached' if previous else 'attached'] += 1
        if db.execute('PRAGMA integrity_check').fetchone()[0] != 'ok' or db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('主库完整性或外键检查失败，本批回滚')
    print(json_line(dict(total=len(confirmed),attached=counts['attached'],
                         already_attached=counts['already_attached'])))


if __name__ == '__main__':
    main()
