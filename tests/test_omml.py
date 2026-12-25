from pathlib import Path
import re
import sys
import tempfile
import unittest

from docx import Document
from docx.oxml import parse_xml
from lxml import etree
import pymupdf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'tools'))
from build_exam import export_pdfs
from omml import omml
from merge_vision_cards import paragraph_runs

NS={'m':'http://schemas.openxmlformats.org/officeDocument/2006/math'}
EXAMPLES=(r'10\%\sim20\%',r'(v/t)^2',r'[v_0+(a t)]^2',
          r'{}^{238}_{94}\mathrm{Pu}',r'{}^4\mathrm I_{11/2}',
          r'\angle ABC\leq\widehat{x}', r'\left\lvert a\right\rvert',
          r'{}^{A}_{Z}\nu',r'\mathord{}^{235}_{92}\mathrm U',r'103\,^\circ\mathrm C',
          r'\overset{\frown}{CDE}',r'\sum F\Delta x',r'A\longrightarrow B')

class FormulaTest(unittest.TestCase):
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
            with pymupdf.open(base/'formulas.pdf') as pdf:
                rendered=''.join(p.get_text() for p in pdf)
                self.assertIn('%',rendered)
                self.assertIn('238',re.sub(r'\s','',rendered))
                self.assertIn('94',re.sub(r'\s','',rendered))
                self.assertIn('Pu',re.sub(r'\s','',rendered))
                self.assertNotRegex(rendered,r'\\|(?:widehat|mathrm|lvert|rvert|sim|angle|leq)')
                self.assertNotIn('\ufffd',rendered)

if __name__=='__main__':
    unittest.main(verbosity=2)
