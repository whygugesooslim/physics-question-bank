# -*- coding: utf-8 -*-
"""OMML 公式引擎 + 刷题包版式辅助（B 线：python-docx 从零重建）

设计要点（对着 physics-drillpack-spec 的第七节踩坑清单写）：
1. 公式一律原生 OMML，禁止线性文本；全卷（题干/选项/解析）都要过。
2. 不传空的 base/sub/sup —— 否则根号只盖住第一个字符。
3. 同时带上下标用 m:sSubSup，不嵌套 msup(msub)。
4. para 的 parts 必须是 ('t'|'m', value) 元组列表。
5. docDefaults 的 rFonts 必须去掉 *Theme、spacing 改单倍，否则换机器就变样。
6. 负号用 ASCII '-'，SimSun 没有 U+2212 字形。
"""
import re
from xml.sax.saxutils import quoteattr

from layout import font as layout_font

from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor

M_NS = ('xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math" '
        'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"')

# ---------------------------------------------------------------- 符号表
SYM = {
    'mu': 'μ', 'Delta': 'Δ', 'delta': 'δ', 'theta': 'θ', 'alpha': 'α',
    'beta': 'β', 'omega': 'ω', 'pi': 'π', 'eta': 'η', 'lambda': 'λ',
    'nu': 'ν', 'rho': 'ρ', 'gamma': 'γ', 'epsilon': 'ε', 'varepsilon': 'ϵ',
    'phi': 'φ', 'varphi': 'ϕ', 'tau': 'τ', 'sigma': 'σ', 'kappa': 'κ',
    'xi': 'ξ', 'zeta': 'ζ', 'psi': 'ψ', 'chi': 'χ', 'upsilon': 'υ',
    'Gamma': 'Γ', 'Theta': 'Θ', 'Lambda': 'Λ', 'Xi': 'Ξ', 'Pi': 'Π',
    'Sigma': 'Σ', 'Phi': 'Φ', 'Psi': 'Ψ', 'Omega': 'Ω',
    'times': '×', 'div': '÷', 'cdot': '·', 'pm': '±',
    'le': '≤', 'ge': '≥', 'ne': '≠', 'approx': '≈', 'propto': '∝',
    'sum': '∑', 'longrightarrow': '⟶', 'frown': '⌢',
    'sim': '∼', '%': '%', 'angle': '∠', 'triangle': '△',
    'll': '≪', 'gg': '≫', 'leq': '≤', 'geq': '≥', 'neq': '≠',
    'lvert': '|', 'rvert': '|', 'perp': '⊥', 'parallel': '∥',
    'to': '→', 'degree': '°', 'circ': '°',
    'because': '因为', 'therefore': '所以', 'infty': '∞',
    'cdots': '⋯', 'ldots': '…', 'dots': '…',
    'quad': '\u2003', 'qquad': '\u2003\u2003', ',': '\u2009', ' ': ' ',
}
SUP_MAP = {'0': '⁰', '1': '¹', '2': '²', '3': '³', '4': '⁴',
           '5': '⁵', '6': '⁶', '7': '⁷', '8': '⁸', '9': '⁹',
           '-': '⁻', '+': '⁺', 'n': 'ⁿ'}


def _esc(s):
    return (s.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;'))


def mr(text, size=10.5, upright=False):
    """一个 OMML run。upright=True 用正体（单位、文字）。"""
    face = quoteattr(layout_font('math'))
    sty = '<m:rPr><m:sty m:val="p"/></m:rPr>' if upright else ''
    return (f'<m:r>{sty}<w:rPr><w:rFonts w:ascii={face} '
            f'w:hAnsi={face}/><w:b w:val="0"/><w:i w:val="0"/>'
            f'<w:sz w:val="{int(round(size*2))}"/>'
            f'</w:rPr><m:t xml:space="preserve">{_esc(text)}</m:t></m:r>')


def msub(base, sub, size=10.5):
    assert base and sub, '禁止空 base/sub'
    return f'<m:sSub><m:e>{base}</m:e><m:sub>{sub}</m:sub></m:sSub>'


def msup(base, sup, size=10.5):
    assert base and sup, '禁止空 base/sup'
    return f'<m:sSup><m:e>{base}</m:e><m:sup>{sup}</m:sup></m:sSup>'


def msubsup(base, sub, sup, size=10.5):
    assert base and sub and sup, '禁止空 base/sub/sup'
    return (f'<m:sSubSup><m:e>{base}</m:e><m:sub>{sub}</m:sub>'
            f'<m:sup>{sup}</m:sup></m:sSubSup>')


def mfrac(num, den, size=10.5):
    assert num and den
    return f'<m:f><m:num>{num}</m:num><m:den>{den}</m:den></m:f>'


def mrad(e, size=10.5, *, degree=None):
    assert e
    if degree is not None:
        return f'<m:rad><m:deg>{degree}</m:deg><m:e>{e}</m:e></m:rad>'
    return (f'<m:rad><m:radPr><m:degHide m:val="1"/></m:radPr>'
            f'<m:deg/><m:e>{e}</m:e></m:rad>')


def mdelim(e, beg='(', end=')', size=10.5):
    return (f'<m:d><m:dPr><m:begChr m:val={quoteattr(beg)}/><m:endChr m:val={quoteattr(end)}/>'
            f'</m:dPr><m:e>{e}</m:e></m:d>')


# ---------------------------------------------------------------- LaTeX 子集解析
_TOKEN = re.compile(r'\\[A-Za-z]+|\\.|\{|\}|\^|_|[-+=/<>|,;:]|[^{}\^_\\\-+=/<>|,;:]+')


def _unit(raw, size):
    """正体单位。单个尾部上标沿用原结构，复合单位逐个解析幂的作用域。"""
    if '^' not in raw and '\\' not in raw:
        return mr(raw, size, upright=True)
    m = re.fullmatch(r'([^^{}\\]+)\^(?:\{([^{}\\^]+)\}|([+-]?\d+|[a-zA-Z]))', raw)
    if m:
        return msup(mr(m[1], size, upright=True), mr(m[2] or m[3], size, upright=True), size)
    return _P(raw, size, strict=True, upright=True).seq()


def _scripted_brackets(tokens):
    # Preserve ordinary delimiters and group only balanced plain pairs followed by a script.
    pieces = [part for token in tokens for part in
              ([token] if token.startswith('\\') else re.split(r'([()\[\]])', token)) if part]
    output, stack = [], []
    for index, token in enumerate(pieces):
        previous = pieces[index-1].strip() if index else ''
        if token in ('(', '[') and previous != r'\left':
            stack.append((token, len(output)))
        elif token in (')', ']') and previous != r'\right' and stack:
            opening, start = stack.pop()
            if (opening, token) in (('(', ')'), ('[', ']')):
                following = next((t for t in pieces[index+1:] if t.strip()), None)
                if following in ('^', '_'):
                    # 禁止将缺少被开方数的根指数误分组为带上下标的底数。
                    if opening == '[' and next((t for t in reversed(output[:start]) if t.strip()), '') == r'\sqrt':
                        raise ValueError('根指数后缺少被开方数')
                    output.insert(start, '{')
                    output.extend((token, '}'))
                    continue
        output.append(token)
    return output


class _P:
    def __init__(self, s, size, strict=False, *, upright=False):
        self.t = _TOKEN.findall(s)
        self.i = 0
        self.size = size
        self.strict = strict
        self.upright = upright
        if strict:
            if ''.join(self.t) != s:
                raise ValueError('公式含无法识别的字符')
            self.t = _scripted_brackets(self.t)

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else None

    def next(self):
        v = self.peek()
        self.i += 1
        return v

    def group(self):
        """读一个 {..} 组或单个原子，返回 xml。"""
        tok = self.peek()
        if self.strict:
            while tok is not None and not tok.strip():
                self.next()
                tok = self.peek()
            if tok is None or tok in ('}', '^', '_', r'\right'):
                raise ValueError('公式参数缺失')
        if tok == '{':
            self.next()
            out = self.seq(stop='}')
            if self.strict and (self.peek() != '}' or not out):
                raise ValueError('公式分组未闭合或为空')
            self.next()
            return out
        if self.strict and tok == r'\left':
            return self._delim()
        if self.strict and not tok.startswith('\\') and len(tok) > 1:
            tok = tok.lstrip()
            self.t[self.i:self.i+1] = [tok[0]] + ([tok[1:]] if tok[1:] else [])
        return self.atom()

    def _take_chr(self):
        """吃掉一个 token，取它的首字符当定界符，剩余部分放回队列。

        `\\left(` 里的 `(` 会被分词器粘到后面的内容上（"(20"），所以要拆开。
        `\\left.` / `\\right.` 是「这一侧不要定界符」，用 \\\\. 的形式进来，返回空串。
        """
        tok = self.peek()
        if tok is None:
            return ''
        self.next()
        if self.strict and tok in (r'\lvert', r'\rvert', r'\vert'):
            return '|'
        if tok.startswith('\\') and len(tok) > 1:
            ch, rest = tok[1], tok[2:]
        else:
            ch, rest = tok[0], tok[1:]
        if rest:
            self.t.insert(self.i, rest)
        return '' if ch == '.' else ch

    def _render(self, tokens):
        sub = _P('', self.size, self.strict, upright=self.upright)
        sub.t, sub.i = tokens, 0
        return sub.seq()

    def _delim(self):
        """\\left( … \\right) → OMML 定界符对象（m:d）。

        为什么不能让 `\\left`/`\\right` 落到 atom() 的兜底分支：那里会把它当成
        未知命令吐成正体文本，答案册上就会出现「=left(F cos 30 right)²」这种鬼东西
        （张涵钰 02 第 2、5 题解析实测）。做成 m:d 还顺带解决上标问题——
        seq() 的 `^` 分支会把整个定界符当 base 包进 m:sSup，于是 `(...)^{2}`
        的上标正好挂在右括号上，而不是挂在某一个字符上。
        """
        self.next()                                     # 吃掉 \left
        beg = self._take_chr()
        if self.strict and beg not in ('(', '[', '{', '|', ''):
            raise ValueError('公式左定界符无效')
        inner, depth = [], 0
        while True:
            tok = self.peek()
            if tok is None:
                if self.strict:
                    raise ValueError('公式缺少右定界符')
                return mdelim(self._render(inner), beg, '', self.size)
            if tok == '{':
                depth += 1
            elif tok == '}':
                depth -= 1
            elif tok == '\\left':
                depth += 1
            elif tok == '\\right':
                if depth == 0:
                    self.next()                         # 吃掉 \right
                    if self.strict and self.peek() is None:
                        raise ValueError('公式缺少右定界符字符')
                    end = self._take_chr()
                    if self.strict and end not in (')', ']', '}', '|', ''):
                        raise ValueError('公式右定界符无效')
                    return mdelim(self._render(inner), beg, end, self.size)
                depth -= 1
            inner.append(self.next())

    def _radical(self):
        # 根指数与被开方数使用同一语法，嵌套根式自行读完各自的方括号。
        def check(xml, name):
            text = re.sub(r'<[^>]*>', '', xml)
            if not re.search(r'[^\s()[\]{}+\-−×÷·/=:;,±≤≥≠]', text.replace('&lt;', '').replace('&gt;', '')):
                raise ValueError(f'{name}为空或缺少操作数，请用花括号分组')
            return xml

        while self.peek() is not None and not self.peek().strip():
            self.next()
        degree = None
        if self.peek() == '[':
            self.next()
            degree = check(self.seq(stop=']'), '根指数')
            if self.peek() != ']':
                raise ValueError('根指数的方括号未闭合')
            self.next()
        body = check(self.group(), '被开方数')
        return mrad(body, self.size, degree=degree)

    def atom(self):
        tok = self.next()
        if tok is None:
            return mr('', self.size)
        if tok.startswith('\\'):
            cmd = tok[1:]
            if cmd == 'frac':
                a = self.group()
                b = self.group()
                return mfrac(a, b, self.size)
            if cmd == 'sqrt':
                return self._radical()
            if cmd == 'overset':
                mark, base = self.group(), self.group()
                return f'<m:limUpp><m:e>{base}</m:e><m:lim>{mark}</m:lim></m:limUpp>'
            if cmd == 'mathord':
                return self.group()
            if cmd in ('hat', 'widehat'):
                return ('<m:acc><m:accPr><m:chr m:val="̂"/></m:accPr>'
                        f'<m:e>{self.group()}</m:e></m:acc>')
            if cmd in ('bar', 'overline'):
                return (f'<m:bar><m:barPr><m:pos m:val="top"/></m:barPr>'
                        f'<m:e>{self.group()}</m:e></m:bar>')
            if cmd in ('text', 'mathrm', 'rm'):
                tok2 = self.peek()
                if tok2 == '{':
                    self.next()
                    buf = []
                    depth = 1
                    while self.peek() is not None and depth:
                        token = self.next()
                        if token == '{':
                            depth += 1
                        elif token == '}':
                            depth -= 1
                            if not depth:
                                break
                        buf.append(token)
                    if depth:
                        raise ValueError('文字或单位的花括号未闭合')
                    return _unit(''.join(buf), self.size)
                return _unit(self.next() or '', self.size)
            if cmd in SYM:
                return mr(SYM[cmd], self.size, upright=True)
            if cmd in ('sin', 'cos', 'tan', 'cot', 'arcsin', 'arccos', 'arctan',
                       'ln', 'log', 'exp', 'lim', 'max', 'min'):
                return mr(cmd, self.size, upright=True)
            raise ValueError(f'不支持的公式命令 \\{cmd}；请补充支持后再生成，不能把命令名印进试卷')
        # 普通文本片段
        if self.upright:
            tok = tok.strip()
        return mr(tok, self.size, upright=self.upright)

    def prescript(self):
        self.i += 2
        scripts = {}
        while self.peek() in ('^', '_') and self.peek() not in scripts:
            marker = self.next()
            scripts[marker] = self.group()
            while self.peek() is not None and not self.peek().strip():
                self.next()
        if self.peek() not in (r'\mathrm', r'\rm', r'\nu') and not re.match(r'[A-Za-z]', self.peek() or ''):
            raise ValueError('前置上下标缺少明确的元素符号')
        if self.peek() in (r'\mathrm', r'\rm', r'\nu'):
            base = self.atom()
        else:
            token = self.next()
            symbol = re.match(r'[A-Z][a-z]?|[a-z]', token)[0]
            if len(token) > len(symbol):
                self.t.insert(self.i, token[len(symbol):])
            base = mr(symbol, self.size)
        return (f'<m:sPre><m:sub>{scripts.get("_", "")}</m:sub>'
                f'<m:sup>{scripts.get("^", "")}</m:sup><m:e>{base}</m:e></m:sPre>')

    def seq(self, stop=None):
        out = []
        while True:
            tok = self.peek()
            if tok is None or tok == stop:
                break
            if tok == '\\' :
                if self.strict:
                    raise ValueError('公式出现未完成命令')
                self.next()
                continue
            if tok == '\\left':
                out.append(self._delim())
                continue
            if tok == '\\right':
                if self.strict:
                    raise ValueError('公式出现孤立右定界符')
                # 落单的 \right（没有配对的 \left）当普通字符跳过，不让它变成文本
                self.next()
                continue
            if tok in ('^', '_'):
                if self.strict and not out:
                    raise ValueError('上下标缺少底数')
                base = out.pop() if out else mr('', self.size)
                self.next()
                s1 = self.group()
                if self.strict:
                    while self.peek() is not None and not self.peek().strip():
                        self.next()
                if self.strict and self.peek() == tok:
                    raise ValueError('公式连续出现同类上下标')
                if self.peek() == '^':
                    self.next()
                    s2 = self.group()
                    out.append(msubsup(base, s1, s2, self.size))
                elif self.peek() == '_':
                    self.next()
                    s2 = self.group()
                    out.append(msubsup(base, s2, s1, self.size))
                else:
                    key = 'sub' if tok == '_' else 'sup'
                    out.append(msub(base, s1, self.size) if key == 'sub'
                               else msup(base, s1, self.size))
                continue
            if (self.strict and tok == '{' and self.t[self.i+1:self.i+2] == ['}']
                    and self.t[self.i+2:self.i+3] in (['^'], ['_'])):
                out.append(self.prescript())
                continue
            if self.strict and tok == '{':
                out.append(self.group())
                continue
            if self.strict and tok == '}':
                raise ValueError('公式出现孤立右花括号')
            if self.strict and not tok.startswith('\\'):
                following = self.t[self.i+1] if self.i+1 < len(self.t) else None
                if not tok.strip():
                    self.next()
                    continue
                # kg、mol 等单位整体作底数，不能只给末字母加上标。
                if not self.upright and following in ('^', '_'):
                    plain = tok.rstrip()
                    if plain.endswith((')', ']')):
                        raise ValueError('带上下标的括号表达式请用花括号分组')
                    atom = re.fullmatch(r'(.+?)([A-Za-z\u0370-\u03ff]|\d+(?:\.\d+)?)', plain)
                    if atom:
                        self.t[self.i:self.i+1] = list(atom.groups())
            out.append(self.atom())
        return ''.join(out)


def _math(latex, size, strict=False):
    if re.search(r'(?<![\\A-Za-z])mathrm\s*\{', latex):
        raise ValueError(r'\mathrm 疑似缺少反斜杠，请核对原转写')
    # 根式和复合单位所在公式的简写参数不得黏连。补写解析与入库共用严格分词。
    if re.search(r'\\(?:sqrt(?![A-Za-z])|(?:mathrm|rm|text)\s*\{[^{}]*[\\^])', latex):
        strict = True
    if strict:
        # A former TeX spacing idiom for °C should become a visible degree sign.
        latex = re.sub(r'(?:\\,)?\^\s*(?:\\circ|\{\\circ\})(?=\s*\\(?:mathrm|rm)\s*(?:\{C\}|C\b))',
                       '°', latex)
        latex = re.sub(r'\\mathord\{\}(?=[_^])', '{}', latex)
    return _P(latex, size, strict).seq()


def omml(latex, size=10.5, *, strict=False):
    """把 LaTeX 子集转成 <m:oMath>，供段落内联使用。"""
    inner = _math(latex, size, strict)
    return f'<m:oMath {M_NS}>{inner}</m:oMath>'


def omml_para(latex, size=10.5):
    """独立成行的公式块：用 m:oMathPara 并强制左对齐
    （只设 w:pPr 的 jc 无效，WPS 会把纯公式段落自动居中）。"""
    inner = _math(latex, size)
    return (f'<m:oMathPara {M_NS}><m:oMathParaPr><m:jc m:val="left"/>'
            f'</m:oMathParaPr><m:oMath>{inner}</m:oMath></m:oMathPara>')


# ---------------------------------------------------------------- 段落构造
def _add_omml(p, latex, size):
    p._p.append(parse_xml(omml(latex, size)))


def add_rich(p, markup, size=10.5):
    """$..$ 包住的是公式，其余是文字。"""
    for i, seg in enumerate(re.split(r'\$([^$]*)\$', markup)):
        if i % 2 == 1:
            if seg.strip():
                _add_omml(p, seg, size)
        elif seg:
            r = p.add_run(seg)
            r.font.size = Pt(size)


def money(s):
    """$..$ 里如果有 \\, 之类，保持原样即可。"""
    return s


def para(doc, markup='', size=10.5, bold=False, align=None, after=3, before=0,
         indent=0, color=None, line_single=True, keep=False):
    p = doc.add_paragraph()
    pf = p.paragraph_format
    pf.space_after = Pt(after)
    pf.space_before = Pt(before)
    if line_single:
        pf.line_spacing = 1.0
    if indent:
        pf.first_line_indent = Cm(indent)
    if align == 'center':
        pf.alignment = WD_ALIGN_PARAGRAPH.CENTER
    elif align == 'right':
        pf.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    if keep:
        pf.keep_together = True
        pf.keep_with_next = True
    add_rich(p, markup, size)
    if bold:
        for r in p.runs:
            r.font.bold = True
    if color:
        for r in p.runs:
            r.font.color.rgb = RGBColor.from_string(color)
    return p


def para_parts(doc, parts, size=10.5, **kw):
    """parts: [('t','文字'), ('m','latex')] 显式混合。"""
    p = para(doc, '', size=size, **kw)
    for kind, val in parts:
        if kind == 'm':
            _add_omml(p, val, size)
        else:
            r = p.add_run(val)
            r.font.size = Pt(size)
            if kw.get('bold'):
                r.font.bold = True
    return p


def fml(doc, latex, size=10, indent=1.2):
    """答案册里独立成行的公式：缩进 1.2 cm、10 pt、段后 1 pt。"""
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    pf = p.paragraph_format
    pf.left_indent = Cm(indent)
    pf.space_after = Pt(1)
    pf.space_before = Pt(1)
    pf.line_spacing = 1.0
    p._p.append(parse_xml(omml_para(latex, size)))
    return p


# ---------------------------------------------------------------- 文档基础设置
def setup_document(doc):
    """A4 + 页边距 + docDefaults 去主题字体 + 单倍行距。"""
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21.0), Cm(29.7)
    sec.top_margin = sec.bottom_margin = Cm(2.54)
    sec.left_margin = sec.right_margin = Cm(3.17)

    styles = doc.styles.element
    dd = styles.find(qn('w:docDefaults'))
    rpr = dd.find(qn('w:rPrDefault')).find(qn('w:rPr'))
    rfonts = rpr.find(qn('w:rFonts'))
    if rfonts is None:
        rfonts = parse_xml(f'<w:rFonts {nsdecls("w")}/>')
        rpr.insert(0, rfonts)
    for a in ('asciiTheme', 'hAnsiTheme', 'eastAsiaTheme', 'cstheme'):
        if rfonts.get(qn('w:' + a)) is not None:
            del rfonts.attrib[qn('w:' + a)]
    rfonts.set(qn('w:ascii'), layout_font('latin'))
    rfonts.set(qn('w:hAnsi'), layout_font('latin'))
    rfonts.set(qn('w:eastAsia'), layout_font('chinese'))
    rfonts.set(qn('w:cs'), layout_font('latin'))

    ppr = dd.find(qn('w:pPrDefault'))
    if ppr is None:
        ppr = parse_xml(f'<w:pPrDefault {nsdecls("w")}/>')
        styles.find(qn('w:docDefaults')).append(ppr)
    ppr_d = ppr.find(qn('w:pPr'))
    if ppr_d is None:
        ppr_d = parse_xml(f'<w:pPr {nsdecls("w")}/>')
        ppr.append(ppr_d)
    sp = ppr_d.find(qn('w:spacing'))
    if sp is None:
        sp = parse_xml(f'<w:spacing {nsdecls("w")}/>')
        ppr_d.append(sp)
    sp.set(qn('w:line'), '240')
    sp.set(qn('w:lineRule'), 'auto')

    normal = doc.styles['Normal']
    normal.font.name = layout_font('latin')
    normal.font.size = Pt(10.5)
    normal.element.rPr.rFonts.set(qn('w:eastAsia'), layout_font('chinese'))
