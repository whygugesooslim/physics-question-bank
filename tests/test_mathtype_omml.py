"""Semantic and fail-closed tests for offline MathType conversion."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from lxml import etree
from docx import Document
from docx.oxml import parse_xml
from PIL import Image, ImageDraw

from _test_setup import ROOT
from mathtype_omml import Fallback, MTEF, convert_bin, native_card_run, preview_conversion
from ingest_docx import answer_fingerprint, card_identity, paragraph
from build_exam import linear_pdf_runs, write_runs

NS = {'m':'http://schemas.openxmlformats.org/officeDocument/2006/math'}
HEADER = b'\x05\x01\x00\x07\x00DSMT7\0\1'
FIXTURES = ROOT/'tests'/'fixtures'/'mathtype'


def charset(text, face=3):
    return b''.join(b'\2\0'+bytes([128+face])+ord(c).to_bytes(2,'little') for c in text)


def slot(data):
    return b'\1\0'+data+b'\0' if data else b'\1\1'


def template(which, variant, *children):
    return bytes([3,0,which,variant,0])+b''.join(children)+b'\0'


def parse(payload):
    source = HEADER+slot(payload)+b'\0'
    return etree.fromstring(MTEF(source,11.5).convert().encode())


def text(node):
    return ''.join(node.xpath('.//m:t/text()',namespaces=NS))


class MathTypeConversion(unittest.TestCase):
    def test_fraction_and_scripts(self):
        data = (charset('T')+template(27,0,slot(charset('0',8)),slot(b'')) +
                charset('=')+template(11,0,slot(charset('T')),slot(charset('4',8))) +
                charset('x')+template(28,0,slot(b''),slot(charset('2',8))))
        node = parse(data)
        self.assertEqual(node.xpath('.//m:sSub/m:sub//m:t/text()',namespaces=NS),['0'])
        self.assertEqual(node.xpath('.//m:sSup/m:sup//m:t/text()',namespaces=NS),['2'])
        self.assertEqual(node.xpath('.//m:f/m:num//m:t/text()',namespaces=NS),['T'])
        self.assertEqual(node.xpath('.//m:f/m:den//m:t/text()',namespaces=NS),['4'])

    def test_radical_vector_fence_unit_and_operators(self):
        data = (template(31,2,slot(charset('v')))+charset('≤',6) +
                template(10,1,slot(charset('α×β÷2')),slot(charset('3',8))) +
                template(1,3,slot(charset('m/s',1)),charset('(',6),charset(')',6)))
        node = parse(data)
        self.assertEqual(node.xpath('.//m:accPr/m:chr/@m:val',namespaces=NS),['⃗'])
        self.assertEqual(text(node.xpath('.//m:rad/m:e',namespaces=NS)[0]),'α×β÷2')
        self.assertEqual(text(node.xpath('.//m:rad/m:deg',namespaces=NS)[0]),'3')
        self.assertEqual(node.xpath('.//m:dPr/m:begChr/@m:val',namespaces=NS),['('])
        self.assertEqual(node.xpath('.//m:d//m:sty/@m:val',namespaces=NS),['p','p','p'])
        with self.assertRaisesRegex(Fallback, '根号覆盖空白'):
            parse(template(10,0,slot(charset('['))))
        with self.assertRaisesRegex(Fallback, '根号内末尾有等号'):
            parse(template(10,0,slot(charset('x=')))+charset('5'))

    def test_equation_stack_and_matrix(self):
        pile = bytes([4,0,2,3])+slot(charset('x=1'))+slot(charset('y=2'))+b'\0'
        system = parse(template(2,1,slot(pile),charset('{',6)))
        self.assertEqual([text(x) for x in system.xpath('.//m:eqArr/m:e',namespaces=NS)],['x=1','y=2'])
        matrix = bytes([5,0,3,2,0,2,2,0,0])+b''.join(slot(charset(x,8)) for x in '1234')+b'\0'
        self.assertEqual([text(row) for row in parse(matrix).xpath('.//m:m/m:mr',namespaces=NS)],['12','34'])

    def test_unknown_and_truncation(self):
        for payload, reason in [(bytes([102,2,0,0]),'record 102'),(template(60,0),'TMPL'),
                                (charset('\ue101'),'MTCode'),(b'\2\x20\x83','no MTCode'),
                                (template(27,0,slot(charset('1')),slot(b'')),'missing base')]:
            with self.subTest(reason=reason), self.assertRaisesRegex(Fallback,reason):
                parse(payload)
        self.assertEqual(convert_bin(b'bad').reason,'not OLE2')
        with self.assertRaisesRegex(Fallback,'data after END'):
            MTEF(HEADER+slot(charset('x'))+b'\0\xff',11.5).convert()

    def test_v3_symbol_encoding(self):
        v3 = bytes([3,1,1,3,0,1,2,0x84,ord('q'),0,2,0x86,0xB4,0,2,0x88,ord('2'),0,0,0])
        self.assertEqual(text(etree.fromstring(MTEF(v3,11.5).convert().encode())),'θ×2')

    def test_real_ole_payloads(self):
        cases = {
            'period-fraction.bin':('T4',True),
            'equality.bin':('=',False),
            'field-fraction.bin':('Ev',True),
        }
        for asset,(expected,fraction) in cases.items():
            with self.subTest(asset=asset):
                result = convert_bin((FIXTURES/asset).read_bytes())
                self.assertIsNone(result.reason)
                node = etree.fromstring(result.xml.encode())
                self.assertEqual(text(node),expected)
                self.assertEqual(bool(node.xpath('.//m:f',namespaces=NS)),fraction)

    def test_undocumented_records_remain_fallbacks(self):
        for asset,reason in [('extension-102.bin','MTEF record 102')]:
            with self.subTest(asset=asset):
                result = convert_bin((FIXTURES/asset).read_bytes())
                self.assertIsNone(result.xml)
                self.assertEqual((result.version,result.reason),(5,reason))

    def test_rulers_ratio_and_decimal(self):
        real = convert_bin((FIXTURES/'line-ruler.bin').read_bytes())
        self.assertIsNone(real.reason)
        self.assertEqual(text(etree.fromstring(real.xml.encode())),'Δt')
        for ruler in (b'\x07\x01\x00\xa9\x08', b'\x01\x00\xa9\x08'):
            raw = HEADER+b'\x01\x06\x10\x00'+ruler+charset('2∶1;0．04')+b'\0\0'
            self.assertEqual(text(etree.fromstring(MTEF(raw,11.5).convert().encode())),'2∶1;0.04')
        with self.assertRaisesRegex(Fallback,'LINE ruler type'):
            MTEF(HEADER+b'\x01\x02\x01\xf0\xa9\x08'+charset('2')+b'\0\0',11.5).convert()

    def test_native_card_run_retains_import_identity(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            asset = 'assets/period.bin'
            (folder/'assets').mkdir()
            raw = (FIXTURES/'period-fraction.bin').read_bytes()
            (folder/asset).write_bytes(raw)
            original = dict(kind='image',conversion='ole_preview',path='assets/preview.png',
                            semantic_key='import-key',sha256='preview-hash',
                            original_assets=[dict(path=asset,sha256=sha256(raw).hexdigest())])
            formula = preview_conversion(original,folder)
            converted = native_card_run(original,formula.xml)
            self.assertEqual((converted['kind'],converted['text']),('omml','T4'))
            self.assertNotIn('path',converted)
            self.assertEqual(converted['original_assets'],original['original_assets'])
            original_blocks, native_blocks = [paragraph([original])], [paragraph([converted])]
            self.assertEqual(
                card_identity(original_blocks, [], [], legacy_family=True),
                card_identity(native_blocks, [], [], legacy_family=True),
            )
            fingerprint = lambda blocks: answer_fingerprint(dict(question_type='计算',answer=blocks))
            self.assertEqual(fingerprint(original_blocks),fingerprint(native_blocks))

    def test_pdf_text_never_flattens_fraction(self):
        literal = MTEF(HEADER+slot(charset('λ≤3'))+b'\0',11.5).convert()
        atoms = linear_pdf_runs(parse_xml(literal))
        self.assertEqual(''.join(part for _,part in atoms),'λ≤3')
        stacked = MTEF(HEADER+slot(template(11,0,slot(charset('T')),slot(charset('4'))))+b'\0',11.5).convert()
        self.assertIsNone(linear_pdf_runs(parse_xml(stacked)))

    def test_punctuation_only_objects_wrap_as_prose(self):
        from unittest.mock import patch
        from mathtype_omml import Conversion

        def equation(body):
            return dict(kind='omml', xml=etree.tostring(parse(body), encoding='unicode'))

        doc = Document()
        close = equation(charset(')；', 2))
        image = dict(kind='image', conversion='ole_preview', path='assets/preview.png')
        with TemporaryDirectory() as tmp, patch('build_exam.preview_conversion',
                                                return_value=Conversion(close['xml'], None, 5)):
            folder = Path(tmp).resolve()
            (folder/'assets').mkdir()
            (folder/image['path']).touch()
            p = doc.add_paragraph()
            write_runs(p, [equation(charset('(')), dict(kind='text', value='保留分数'), image], folder)
            self.assertEqual(p.text, '(保留分数)；')
            self.assertFalse(p._p.xpath('.//m:oMath|.//w:drawing'))
            p = doc.add_paragraph()
            write_runs(p, [dict(kind='text', value='代入'), equation(charset('m；')),
                           equation(template(11, 0, slot(charset('(')), slot(charset(')'))))], folder)
            self.assertEqual(len(p._p.xpath('./m:oMath')), 2)
            self.assertTrue(p._p.xpath('.//m:f'))

    def test_only_ole_fallback_is_cropped_and_limited(self):
        with TemporaryDirectory() as temporary:
            folder = Path(temporary).resolve()
            (folder/'assets').mkdir()
            path = folder/'assets/formula.png'
            png = Image.new('RGB',(160,100),'white')
            ImageDraw.Draw(png).rectangle((25,15,135,85),fill='black')
            png.save(path)
            raw = path.read_bytes()
            formula = dict(kind='image',path='assets/formula.png',
                           width_emu=24*12700,height_emu=15*12700)
            doc = Document()
            write_runs(doc.add_paragraph(),[dict(kind='text',value='甲'),
                       dict(formula,conversion='ole_preview')],folder)
            write_runs(doc.add_paragraph(),[dict(kind='text',value='乙'),
                       dict(formula,category='vision_figure')],folder)
            preview,figure = doc.inline_shapes
            self.assertLessEqual(preview.height/12700,11.5)
            self.assertEqual(figure.width/12700,24)
            self.assertEqual(path.read_bytes(),raw)


if __name__=='__main__':
    unittest.main(verbosity=2)
