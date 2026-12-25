from pathlib import Path
import re
import tempfile
import unittest

from docx import Document
from docx.oxml import parse_xml
from lxml import etree

import _test_setup  # Make sibling tools importable.
from build_exam import export_pdfs
from omml import omml
from merge_vision_cards import paragraph_runs
from pdf_io import pdf_page_texts

NS={'m':'http://schemas.openxmlformats.org/officeDocument/2006/math'}
EXAMPLES=(r'10\%\sim20\%',r'(v/t)^2',r'[v_0+(a t)]^2',
          r'{}^{238}_{94}\mathrm{Pu}',r'{}^4\mathrm I_{11/2}',
          r'\angle ABC\leq\widehat{x}', r'\left\lvert a\right\rvert',
          r'{}^{A}_{Z}\nu',r'\mathord{}^{235}_{92}\mathrm U',r'103\,^\circ\mathrm C',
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
