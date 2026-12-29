from pathlib import Path
import re
import tempfile
import unittest

from docx import Document
from docx.oxml import parse_xml
from lxml import etree

import _test_setup  # Make sibling tools importable.
from build_exam import export_pdfs
from omml import add_rich, omml, omml_para
from merge_vision_cards import paragraph_runs, text_blocks
from pdf_io import pdf_page_texts

NS={'m':'http://schemas.openxmlformats.org/officeDocument/2006/math'}
EXAMPLES=(r'10\%\sim20\%',r'(v/t)^2',r'[v_0+(a t)]^2',
          r'{}^{238}_{94}\mathrm{Pu}',r'{}^4\mathrm I_{11/2}',
          r'\angle ABC\leq\widehat{x}', r'\left\lvert a\right\rvert',
          r'{}^{A}_{Z}\nu',r'\mathord{}^{235}_{92}\mathrm U',r'103\,^\circ\mathrm C',
          r'\sqrt[3]{\frac25}+\sqrt[4]{a+b}', r'\mathrm{N\cdot m^2/kg^2}',
          r'\overset{\frown}{CDE}',r'\sum F\Delta x',r'A\longrightarrow B')

class FormulaTest(unittest.TestCase):
    def test_plain_tokens_and_delimiters(self):
        for strict in (False, True):
            for src, expected in [('f(x, y)', 'f(x, y)'), ('v_1,v_2', 'v1,v2'),
                                  (r'pi+\pi', 'pi+π'), (r'1\,m,0', '1\u2009m,0')]:
                node = parse_xml(omml(src, strict=strict))
                self.assertEqual(''.join(node.xpath('.//m:t/text()', namespaces=NS)), expected)
        for left, right in [('<', '>'), ('"', '&')]:
            node = parse_xml(omml(r'\left' + left + r'x\right' + right))
            self.assertEqual(node.xpath('.//m:begChr/@m:val', namespaces=NS), [left])
            self.assertEqual(node.xpath('.//m:endChr/@m:val', namespaces=NS), [right])
        with self.assertRaises(ValueError):
            omml(r'\left<x\right>', strict=True)
        self.assertEqual(paragraph_runs('$f(0,L)$')[0]['text'], 'f(0,L)')

    def test_asymmetric_page_and_fonts(self):
        from copy import deepcopy
        from unittest.mock import patch
        from docx.oxml.ns import qn
        import layout
        from build_exam import configure, render_math
        prior = omml("x")
        cfg = deepcopy(layout.layout())
        cfg['page'].update(margin_bottom_cm=3, margin_right_cm=4)
        for key in cfg['fonts']:
            cfg['fonts'][key] = 'Test & ' + key.split('_')[0]
        with patch('layout.layout', return_value=cfg), patch('build_exam.layout', return_value=cfg):
            doc = Document()
            configure(doc, '试卷', '学生版')
            self.assertAlmostEqual(doc.sections[0].bottom_margin.cm, 3, places=2)
            self.assertAlmostEqual(doc.sections[0].right_margin.cm, 4, places=2)
            self.assertEqual(doc.styles['Normal'].element.rPr.rFonts.get(qn('w:eastAsia')), 'Test & chinese')
            self.assertEqual(doc.styles['Normal'].font.name, 'Test & latin')
            self.assertEqual(parse_xml(omml('x')).find('.//' + qn('w:rFonts')).get(qn('w:ascii')), 'Test & math')
            self.assertEqual(render_math(prior).find('.//' + qn('w:rFonts')).get(qn('w:hAnsi')), 'Test & math')

    def test_structure(self):
        for formula in EXAMPLES:
            with self.subTest(formula=formula):
                raw=paragraph_runs('$'+formula+'$')[0]['xml']
                node=etree.fromstring(raw.encode())
                self.assertEqual(etree.QName(node).localname,'oMath')
                self.assertNotRegex(''.join(node.xpath('.//m:t/text()',namespaces=NS)),r'\\[A-Za-z%]')
        node=etree.fromstring(omml(r'(v/t)^2',strict=True).encode())
        self.assertEqual(''.join(node.xpath('.//m:sSup/m:e//m:t/text()',namespaces=NS)),'(v/t)')
        node=etree.fromstring(omml(r'{}^{238}_{94}\mathrm{Pu}',strict=True).encode())
        self.assertEqual([''.join(node.xpath(f'.//m:sPre/m:{k}//m:t/text()',namespaces=NS))
                          for k in ('sub','sup','e')],['94','238','Pu'])

    def test_radical_degree_and_boundaries(self):
        src = r'\sqrt [n_{i+1}] {\sqrt[3]{x+y}}+\sqrt{a}:\sqrt[4]b^2+c'
        node = parse_xml(omml(src, strict=True))
        roots = node.findall('.//m:rad', NS)
        self.assertEqual([(''.join(r.find('m:deg', NS).itertext()),
                           ''.join(r.find('m:e', NS).itertext())) for r in roots],
                         [('ni+1', '3x+y'), ('3', 'x+y'), ('', 'a'), ('4', 'b')])
        self.assertIsNotNone(roots[0].find('m:deg/m:sSub', NS))
        self.assertIsNotNone(roots[0].find('m:e/m:rad', NS))
        self.assertEqual(node.xpath('.//m:degHide/@m:val', namespaces=NS), ['1'])
        self.assertIsNotNone(roots[2].find('m:radPr/m:degHide', NS))
        self.assertIsNotNone(node.find('m:sSup/m:e/m:rad', NS))
        self.assertEqual(''.join(node.itertext()), 'ni+13x+y+a:4b2+c')
        nested = parse_xml(omml(r'\sqrt[\sqrt[3]{n}]{\left[x+1\right]}+z'))
        self.assertIsNotNone(nested.find('m:rad/m:deg/m:rad', NS))
        self.assertEqual(nested.xpath('.//m:dPr/*/@m:val', namespaces=NS), ['[', ']'])
        self.assertEqual(''.join(nested.itertext()), '3nx+1+z')

    def test_radical_short_arguments_in_both_paths(self):
        doc = Document()
        for frac, num, den in ((r'\frac25', '2', '5'), (r'\frac mn', 'm', 'n')):
            with self.subTest(frac=frac):
                src = r'\sqrt[3]{' + frac + r'}+\sqrt{2}v'
                p = doc.add_paragraph()
                add_rich(p, '甲$' + src + '$乙', size=11.5)
                self.assertEqual(p.text, '甲乙')
                node = p._p.find('m:oMath', NS)
                expected = parse_xml(paragraph_runs('$' + src + '$')[0]['xml'])
                for el in (node, expected, parse_xml(omml_para(src)).find('m:oMath', NS)):
                    f = el.find('m:rad/m:e/m:f', NS)
                    self.assertEqual([''.join(f.find('m:' + k, NS).itertext()) for k in ('num', 'den')],
                                     [num, den])
                    self.assertEqual(''.join(el.itertext()), '3' + num + den + '+2v')

    def test_malformed_radical_stays_pending(self):
        for src in (r'\sqrt', r'\sqrt[3]', r'\sqrt[3]{}', r'\sqrt[3]{ }', r'\sqrt[ ]{x}',
                    r'\sqrt[]{x}', r'\sqrt[\,]{x}', r'\sqrt[3]{x', r'\sqrt[3{x}',
                    r'\sqrt[3]^2', r'\sqrt[3]+x', r'\sqrt[3]\right]', r'\sqrt(x+y)',
                    r'\sqrt[3]{\frac{1}}', r'\sqrt[3]{\unknown{x}}', '\\sqrt{x}\\'):
            with self.subTest(src=src):
                with self.assertRaises(ValueError):
                    paragraph_runs('$' + src + '$')
                with self.assertRaises(ValueError):
                    omml(src)
        issues = []
        blocks = text_blocks([r'甲$\sqrt[3]$'], '题干', issues)
        self.assertTrue(issues)
        self.assertEqual([r['kind'] for r in blocks[0]['runs']], ['text'])

    def test_upright_unit_exponents_and_commands(self):
        for body, bases, exponents, text in (
                ('m^3/mol', ['m'], ['3'], 'm3/mol'), ('m^{3}/mol', ['m'], ['3'], 'm3/mol'),
                ('s^{-1}', ['s'], ['-1'], 's-1'), ('m^{1/2}', ['m'], ['1/2'], 'm1/2'),
                (r'N\cdot m^2/kg^2', ['m', 'kg'], ['2', '2'], 'N·m2/kg2'),
                (r'm^2\cdot s^{-2}', ['m', 's'], ['2', '-2'], 'm2·s-2'),
                (r'kg\cdot m/s', [], [], 'kg·m/s'), (r'\mu F', [], [], 'μF'),
                (r'k\Omega', [], [], 'kΩ'),
                (r's^{-1}\cdot kg^{\frac{1}{2}}\cdot m^{-\frac{1}{2}}',
                 ['s', 'kg', 'm'], ['-1', '12', '-12'], 's-1·kg12·m-12')):
            with self.subTest(body=body):
                src = r'\mathrm{' + body + '}'
                self.assertEqual(omml(src), omml(src, strict=True))
                node = parse_xml(omml(src))
                self.assertEqual(''.join(node.itertext()), text)
                for name, expected in (('e', bases), ('sup', exponents)):
                    self.assertEqual([''.join(e.itertext()) for e in
                                      node.findall('m:sSup/m:' + name, NS)], expected)
                self.assertEqual(len(node.findall('m:sSup/m:sup/m:f', NS)), body.count(r'\frac'))
                self.assertEqual(len(node.findall('.//m:sty', NS)), len(node.findall('.//m:r', NS)))
        src = r'F_1t_1+F_2t_2=9\,\mathrm{N\cdot s}'
        self.assertEqual(omml(src), omml(src, strict=True))
        self.assertEqual(parse_xml(omml(src)).xpath('.//m:sub//m:t/text()', namespaces=NS),
                         ['1', '1', '2', '2'])
        with self.assertRaises(ValueError):
            omml(r'\mathrm{kg\unknown m}', strict=True)

    def test_missing_mathrm_backslash(self):
        bad = 'x_{mathrm{pm}}'
        for strict in (False, True):
            with self.assertRaisesRegex(ValueError, '反斜杠'):
                omml(bad, strict=strict)
            for src, expected in ((r'x_{\mathrm{pm}}', 'pm'), ('x_{pm}', 'pm'), (r'x_{\pm}', '±')):
                node = parse_xml(omml(src, strict=strict))
                self.assertEqual(''.join(node.find('.//m:sub', NS).itertext()), expected)
        issues = []
        blocks = text_blocks(['$' + bad + '$'], '小问', issues)
        self.assertEqual(len(issues), 1)
        self.assertIn('公式待核', issues[0])
        self.assertEqual(blocks[0]['runs'][0]['value'], '$' + bad + '$')
        for src in (bad, r'$x_{mathrm\pm}$', r'$\mathrm{m^{3/mol}}$'):
            with self.subTest(src=src), self.assertRaises(ValueError):
                paragraph_runs(src)

    def test_invalid_still_rejected(self):
        for formula in (r'\frac{x}{}',r'\unknown{x}',r'{}^{238}',r'(v/t]^2',r'x^2^3'):
            with self.subTest(formula=formula), self.assertRaises(ValueError):
                paragraph_runs('$'+formula+'$')

    def test_word_and_pdf(self):
        with tempfile.TemporaryDirectory(prefix="physics-formula-") as tmp:
            base=Path(tmp)
            doc=Document()
            for formula in EXAMPLES:
                doc.add_paragraph()._p.append(parse_xml(omml(formula,11.5,strict=True)))
            doc.save(base/'formulas.docx')
            export_pdfs(None,base,base,('formulas',))
            rendered=''.join(pdf_page_texts(base/'formulas.pdf'))
            self.assertIn('%',rendered)
            self.assertIn('238',re.sub(r'\s','',rendered))
            self.assertIn('94',re.sub(r'\s','',rendered))
            self.assertIn('Pu',re.sub(r'\s','',rendered))
            self.assertNotRegex(rendered,r'\\|(?:widehat|mathrm|lvert|rvert|sim|angle|leq)')
            self.assertNotIn('\ufffd',rendered)

if __name__=='__main__':
    unittest.main(verbosity=2)
