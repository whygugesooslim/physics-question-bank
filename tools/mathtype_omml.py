"""Read a bounded subset of Equation Native (CFB + MTEF 3/5) without running OLE.

Record layouts follow the Design Science MTEF 3 and 5 format documentation.
Unknown structure, symbol encodings and layout variants fail closed.
"""
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import struct

from lxml import etree

from card_content import formula_issues
from omml import M_NS, mr, mfrac, mrad, msub, msup, msubsup, mdelim

FREE = 0xFFFFFFFF
END = 0xFFFFFFFE
SIGNATURE = bytes.fromhex('d0cf11e0a1b11ae1')
MAX_BYTES = 8 * 1024 * 1024
REVIEW = 'MathType 公式待核：'


class Fallback(ValueError):
    """The original preview must be kept."""


def require(condition, reason):
    if not condition:
        raise Fallback(reason)


def compound_stream(raw, name):
    """Read a uniquely named root stream, including the CFB mini-stream."""
    require(512 <= len(raw) <= MAX_BYTES and raw[:8] == SIGNATURE, 'not OLE2')
    major, order, shift, mini_shift = struct.unpack_from('<4H', raw, 26)
    require((major, shift) in ((3, 9), (4, 12)) and order == 0xFFFE and mini_shift == 6,
            'OLE2 unsupported header')
    size = 1 << shift
    require(len(raw) % size == 0 and len(raw) >= 2 * size, 'OLE2 truncated sectors')
    count = len(raw)//size - 1
    _, nfat, directory, _, cutoff, minifat, nmini, difat, ndifat = struct.unpack_from('<9I', raw, 40)
    require(cutoff == 4096 and 0 < nfat <= count and nmini <= count and ndifat <= count,
            'OLE2 invalid allocation counts')

    def sector(index):
        require(index < count, 'OLE2 sector outside file')
        start = (index+1)*size
        return raw[start:start+size]

    fat_sectors = [i for i in struct.unpack_from('<109I', raw, 76) if i != FREE]
    visited = set()
    for _ in range(ndifat):
        require(difat not in visited, 'OLE2 DIFAT loop')
        visited.add(difat)
        values = struct.unpack(f'<{size//4}I', sector(difat))
        fat_sectors.extend(i for i in values[:-1] if i != FREE)
        difat = values[-1]
    require(len(fat_sectors) == nfat and len(set(fat_sectors)) == nfat and difat in (END,FREE),
            'OLE2 invalid DIFAT')
    fat = tuple(i for n in fat_sectors for i in struct.unpack(f'<{size//4}I', sector(n)))

    def chain(index, allocation, read, limit):
        seen = set()
        parts = []
        while index != END:
            require(index < len(allocation) and index not in seen and len(seen) < limit,
                    'OLE2 invalid sector chain')
            seen.add(index)
            parts.append(read(index))
            index = allocation[index]
        return b''.join(parts)

    directories = chain(directory, fat, sector, count)
    entries = [directories[i:i+128] for i in range(0,len(directories),128)]
    require(entries and entries[0][66] == 5, 'OLE2 missing root directory')
    stream_ids = []
    stack = [struct.unpack_from('<I',entries[0],76)[0]]
    seen = set()
    name_bytes = (name+'\0').encode('utf-16le')
    while stack:
        ident = stack.pop()
        if ident == FREE:
            continue
        require(0 < ident < len(entries) and ident not in seen, 'OLE2 invalid directory tree')
        seen.add(ident)
        entry = entries[ident]
        stack.extend(struct.unpack_from('<2I',entry,68))
        length = struct.unpack_from('<H',entry,64)[0]
        if entry[66] == 2 and length == len(name_bytes) and entry[:length] == name_bytes:
            stream_ids.append(ident)
    require(len(stream_ids) == 1, 'Equation Native stream missing or ambiguous')
    start, length = struct.unpack_from('<IQ',entries[stream_ids[0]],116)
    require(0 < length <= MAX_BYTES, 'Equation Native invalid size')
    if length >= cutoff:
        data = chain(start,fat,sector,(length+size-1)//size)
    else:
        require(nmini > 0, 'OLE2 missing mini FAT')
        mini_table = chain(minifat,fat,sector,nmini)
        require(len(mini_table) == nmini*size, 'OLE2 truncated mini FAT')
        table = struct.unpack(f'<{len(mini_table)//4}I',mini_table)
        root_start, root_size = struct.unpack_from('<IQ',entries[0],116)
        require(0 < root_size <= MAX_BYTES, 'OLE2 invalid mini-stream size')
        mini_data = chain(root_start,fat,sector,(root_size+size-1)//size)[:root_size]
        def mini_sector(index):
            require((index+1)*64 <= len(mini_data), 'OLE2 mini sector outside stream')
            return mini_data[index*64:(index+1)*64]
        data = chain(start,table,mini_sector,(length+63)//64)
    require(len(data) >= length, 'Equation Native truncated stream')
    return data[:length]


def native_payload(raw):
    stream = compound_stream(raw, 'Equation Native')
    require(len(stream) >= 28 and struct.unpack_from('<H',stream)[0] == 28,
            'Equation Native unsupported wrapper')
    length = struct.unpack_from('<I',stream,8)[0]
    require(5 <= length <= len(stream)-28 and not any(stream[28+length:]),
            'Equation Native invalid payload length')
    return stream[28:28+length]


@dataclass(frozen=True)
class Slot:
    nodes: tuple


@dataclass(frozen=True)
class Atom:
    xml: str
    text: str = ''


@dataclass(frozen=True)
class Script:
    sub: str
    sup: str
    before: bool


GREEK = frozenset('ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩαβγδεζηθικλμνξοπρςστυφχψωϑϕϖϵϱϰϝ')
SYMBOLS = frozenset('±×÷·°′″‴−∓∗⋅∕√∞∑∏∫∮∂∇∥⊥∠≈≃≅≠≡≤≥≪≫∝∈∉⊂⊆∪∩∴∵→←↔↑↓⇒⇐⇌⟶⟵⌈⌉⌊⌋〈〉⟨⟩∣‖…⋯⋮⋱ΩΩ△ΔℏℓÅÅℰℱℋℝℤℕ℃℉‰§∼≌⊕⊗□○⊙≜∘∙⨯∀∃•、，。；（）＜＞—＝：\xa0')
# Microsoft/Adobe Symbol codes used by Equation Editor (MTEF 3).
V3_SYMBOL = dict(zip('ABGDEZHQIKLMNXOPRSTUFCYWabgdezhqiklmnxoprVstufcyw',
                     'ΑΒΓΔΕΖΗΘΙΚΛΜΝΞΟΠΡΣΤΥΦΧΨΩαβγδεζηθικλμνξοπρςστυφχψω'))
V3_SYMBOL.update({0x22:'∀',0x24:'∃',0x2A:'∗',0x2D:'−',0x40:'≅',
                  0xB1:'±',0xB4:'×',0xB8:'÷',0xB9:'≠',0xA3:'≤',0xB3:'≥',
                  0xA5:'∞',0xB0:'°',0xB2:'″',0xA2:'′',0xD7:'⋅',0xBB:'≈',
                  0xAE:'→',0xAC:'←',0xAB:'↔',0xB7:'•',0xD6:'√',0xE5:'∑',
                  ord('J'):'ϑ',ord('j'):'ϕ',ord('v'):'ϖ'})
FENCES = (('⟨','⟩'),('(',')'),('{','}'),('[',']'),('|','|'),('‖','‖'),('⌊','⌋'),('⌈','⌉'))
ACCENTS = {2:'\u0307',3:'\u0308',4:'\u20db',8:'\u0303',9:'\u0302',11:'\u20d7',
           12:'\u20d6',13:'\u20e1',17:'\u0305',19:'\u0311',24:'\u20dc'}
PAIRS = {')':'(', ']':'[', '}':'{', '⟩':'⟨'}


def accent(xml, symbol):
    return f'<m:acc><m:accPr><m:chr m:val="{symbol}"/></m:accPr><m:e>{xml}</m:e></m:acc>'


def script_xml(base, script):
    if script.before:
        return (f'<m:sPre><m:sub>{script.sub}</m:sub><m:sup>{script.sup}</m:sup>'
                f'<m:e>{base}</m:e></m:sPre>')
    if script.sub and script.sup:
        return msubsup(base,script.sub,script.sup)
    return msub(base,script.sub) if script.sub else msup(base,script.sup)


class MTEF:
    def __init__(self, data, size):
        self.data = data
        self.pos = 0
        self.size = size
        self.version, self.platform, product, _, _ = self.take(5)
        require(self.version in (3,5), f'MTEF version {self.version}')
        require(self.platform in (0,1) and product in (0,1), 'MTEF unsupported producer')
        if self.version == 5:
            require(self.string() and self.u8() in (0,1), 'MTEF unsupported header')
        self.encodings = [b'MTCode',b'Unknown',b'Symbol',b'MTExtra']
        self.fonts = []
        self.styles = []
        self.default_styles = []
        self.v3_fonts = {}
        self.colors = []

    def take(self, n):
        end = self.pos+n
        require(end <= len(self.data), 'MTEF truncated record')
        raw = self.data[self.pos:end]
        self.pos = end
        return raw

    def u8(self):
        return self.take(1)[0]

    def u16(self):
        return int.from_bytes(self.take(2),'little')

    def uint(self):
        value = self.u8()
        return self.u16() if value == 255 else value

    def string(self):
        end = self.data.find(b'\0', self.pos, self.pos+1024)
        require(end >= 0, 'MTEF unterminated string')
        return self.take(end-self.pos+1)[:-1]

    def dimensions(self):
        count = self.u8()
        pending = None
        for _ in range(count):
            started = False
            while True:
                if pending is None:
                    value = self.u8()
                    part, pending = value>>4, value&15
                else:
                    part,pending = pending,None
                if not started:
                    require(part <= 4, 'MTEF unknown dimension unit')
                    started = True
                elif part == 15:
                    break
                else:
                    require(part <= 11, 'MTEF invalid dimension')

    def definitions(self, tag):
        if tag == 19:
            self.encodings.append(self.string())
        elif tag == 17:
            enc, name = self.uint(),self.string()
            require(1 <= enc <= len(self.encodings), 'MTEF unknown font encoding index')
            self.fonts.append((self.encodings[enc-1],name))
        elif tag == 8 and self.version == 5:
            font, style = self.uint(),self.u8()
            require(1 <= font <= len(self.fonts) and style <= 3,'MTEF unknown style definition')
            self.styles.append((font,style))
        elif tag == 8:
            face,style,name = self.u8(),self.u8(),self.string()
            require(face and style <= 3,'MTEF unknown v3 font')
            self.v3_fonts[-face] = name,style
        elif tag == 18:
            require(self.u8()==0, 'MTEF equation preferences options')
            self.dimensions()
            self.dimensions()
            for _ in range(self.u8()):
                font = self.uint()
                style = self.u8() if font else 0
                require(font <= len(self.fonts) and style <= 3, 'MTEF unknown style definition')
                self.default_styles.append((font,style))
        elif tag == 16:
            flags = self.u8()
            require(not flags&~7, 'COLOR_DEF unknown options')
            values = tuple(self.u16() for _ in range(4 if flags&1 else 3))
            require(all(v<=1000 for v in values), 'COLOR_DEF invalid value')
            if flags&4:
                self.string()
            self.colors.append(not flags&3 and not any(values))

    def glyph(self, opt):
        require(not opt & ~(0x37 if self.version==5 else 1), f'CHAR options 0x{opt:02X}')
        face = (self.uint() if self.version==5 else self.u8()) - 128
        style = 2 if face in (3,4,7) else 0
        if self.version == 5:
            require(not opt & 0x04 or not opt & 0x10, 'MTEF conflicting character encodings')
            require(not opt & 0x20, 'CHAR no MTCode')
            code = self.u16()
            if opt & 4:
                self.u8()
            if opt & 16:
                self.u16()
            if face < 0:
                require(-face <= len(self.styles), 'CHAR undefined explicit style')
                style = self.styles[-face-1][1]
            elif 1 <= face <= len(self.default_styles) and self.default_styles[face-1][0]:
                style = self.default_styles[face-1][1]
            else:
                require(face in range(1,13) or face in (22,23,24), f'CHAR typeface {face}')
        else:
            code = self.u16()
            if face in (4,5,6) and code < 256:
                letter = chr(code)
                if letter in V3_SYMBOL:
                    code = ord(V3_SYMBOL[letter])
                elif code in V3_SYMBOL:
                    code = ord(V3_SYMBOL[code])
                else:
                    require(letter in '0123456789 !%()+,./:;<=>[]|',f'CHAR v3 Symbol 0x{code:04X}')
            elif face < 0:
                data = self.v3_fonts.get(face)
                require(data and data[0].lower() in (b'times new roman',b'arial',b'courier new'),
                        'CHAR unknown v3 explicit encoding')
                style = (2 if data[1]&1 else 0)|(1 if data[1]&2 else 0)
            else:
                require(face in range(1,9) or face==12, f'CHAR v3 typeface {face}')
        char = '.' if code==0xFF0E else chr(code)
        require(char in GREEK or char in SYMBOLS or code == 0x2236 or
                char == '.' or 32 <= code <= 126 or 0x4E00 <= code <= 0x9FFF,
                f'CHAR MTCode 0x{code:04X}')
        xml = mr(char,self.size,upright=not bool(style&2))
        if style & 1:
            xml = xml.replace('<w:b w:val="0"/>','<w:b w:val="1"/>',1)
            if style & 2:
                xml = xml.replace('<m:r>','<m:r><m:rPr><m:sty m:val="bi"/></m:rPr>',1)
            else:
                xml = xml.replace('<m:sty m:val="p"/>','<m:sty m:val="b"/>',1)
        if opt & 1:
            while True:
                tag = self.u8()
                if tag == 0:
                    break
                require(tag == 6, f'EMBELL unsupported record {tag}')
                if self.version==5:
                    require(self.u8()==0, 'EMBELL options')
                embell = self.u8()
                if embell in (5,6,18):
                    xml += mr({5:'′',6:'″',18:'‴'}[embell],self.size,upright=True)
                else:
                    require(embell in ACCENTS,f'EMBELL {embell}')
                    xml = accent(xml,ACCENTS[embell])
        return Atom(xml,char)

    def slot(self, node):
        require(isinstance(node,Slot), 'MTEF expected slot')
        return self.sequence(node.nodes)

    def sequence(self, nodes):
        atoms = []
        pending = None
        for node in nodes:
            if isinstance(node,Script):
                if node.before:
                    require(pending is None,'MTEF stacked prescript')
                    pending = node
                    continue
                require(atoms and pending is None,'MTEF script missing base')
                base = atoms.pop()
                if base.text in PAIRS:
                    wanted = [PAIRS[base.text]]
                    for i in range(len(atoms)-1,-1,-1):
                        token = atoms[i].text
                        if token in PAIRS:
                            wanted.append(PAIRS[token])
                        elif token in PAIRS.values():
                            require(token==wanted.pop(),'MTEF unbalanced scripted group')
                            if not wanted:
                                base = Atom(''.join(atom.xml for atom in atoms[i:])+base.xml)
                                del atoms[i:]
                                break
                    require(not wanted,'MTEF unbalanced scripted group')
                atoms.append(Atom(script_xml(base.xml,node)))
                continue
            require(isinstance(node,Atom),'MTEF nested slot outside template')
            if pending:
                node = Atom(script_xml(node.xml,pending))
                pending = None
            atoms.append(node)
        require(pending is None,'MTEF prescript missing base')
        return ''.join(atom.xml for atom in atoms)

    def template(self, depth):
        selector, variant = self.u8(), self.u8()
        if self.version==5 and variant&128:
            variant = (variant&127)|(self.u8()<<8)
        opt = self.u8()
        label = f'TMPL v{self.version} {selector}/{variant}'
        require(opt==0,label+' options')
        frac, root, vector = (11,10,31) if self.version==5 else (14,13,255)
        scripts = (27,28,29) if self.version==5 else (15,)
        adorn = {12:'under',13:'over',32:'̃',33:'̂',34:'̑'} if self.version==5 else {16:'under',17:'over'}
        require(selector in (*range(8),frac,root,vector,*scripts,*adorn) and selector!=255,label)
        fields = self.objects(depth)
        if selector==frac:
            require(variant in ((0,1,2,3,6,7) if self.version==5 else (0,1)) and len(fields)==2,label)
            numerator,denominator = map(self.slot,fields)
            require(numerator and denominator,label+' empty fraction')
            if self.version==5 and variant&2:
                shape = 'lin' if variant&4 else 'skw'
                return Atom(f'<m:f><m:fPr><m:type m:val="{shape}"/></m:fPr>'
                            f'<m:num>{numerator}</m:num><m:den>{denominator}</m:den></m:f>')
            return Atom(mfrac(numerator,denominator))
        if selector==root:
            require(variant in (0,1) and len(fields) in (1,2),label)
            value = self.slot(fields[0])
            index = self.slot(fields[1]) if len(fields)==2 else ''
            require(value and bool(index)==bool(variant),label+' slots')
            return Atom(f'<m:rad><m:deg>{index}</m:deg><m:e>{value}</m:e></m:rad>' if index else mrad(value))
        if selector in scripts:
            require(len(fields)==2 and variant in ((0,1) if self.version==5 else (0,1,2)),label)
            sub,sup = map(self.slot,fields)
            expected = {27:(True,False),28:(False,True),29:(True,True)}[selector] if self.version==5 else ((False,True),(True,False),(True,True))[variant]
            require((bool(sub),bool(sup))==expected,label+' script slots')
            return Script(sub,sup,self.version==5 and variant==1)
        if selector==vector:
            require(variant in (1,2,3) and len(fields)==1,label)
            value = self.slot(fields[0])
            require(value,label+' empty vector')
            return Atom(accent(value,{1:'\u20d6',2:'\u20d7',3:'\u20e1'}[variant]))
        if selector in adorn:
            require(variant==0 and len(fields)==1,label)
            value = self.slot(fields[0])
            require(value,label+' empty accent')
            sign = adorn[selector]
            if len(sign)==1:
                return Atom(accent(value,sign))
            position = 'bot' if sign=='under' else 'top'
            return Atom(f'<m:bar><m:barPr><m:pos m:val="{position}"/></m:barPr><m:e>{value}</m:e></m:bar>')
        if self.version==5:
            require(variant in (1,2,3),label)
            left,right = bool(variant&1),bool(variant&2)
        else:
            require(variant in (0,1,2),label)
            left,right = variant!=2,variant!=1
        require(len(fields)==1+left+right,label+' fence slots')
        expected = tuple(c for c,present in zip(FENCES[selector],(left,right)) if present)
        equivalent = {'〈':'⟨','〉':'⟩','∣':'|'}
        require(all(isinstance(f,Atom) and equivalent.get(f.text,f.text)==c
                    for f,c in zip(fields[1:],expected)),label+' fence glyphs')
        body = self.slot(fields[0])
        require(body,label+' empty fence')
        return Atom(mdelim(body,FENCES[selector][0] if left else '',FENCES[selector][1] if right else ''))

    def objects(self, depth=0):
        require(depth <= 64,'MTEF nesting limit')
        nodes = []
        while True:
            raw = self.u8()
            tag,opt = (raw,0) if self.version==5 else (raw&15,raw>>4)
            if tag==0:
                require(opt==0,'MTEF END options')
                return tuple(nodes)
            if tag==8 or self.version==5 and tag in (16,17,18,19):
                require(not opt and (tag!=18 or depth==0),f'MTEF misplaced definition {tag}')
                self.definitions(tag)
                continue
            if self.version==5 and tag==15:
                color = self.uint()
                require(color==0 or color<=len(self.colors) and self.colors[color-1],
                        'COLOR nonblack or undefined')
                continue
            if 9 <= tag <= 14:
                require(opt==0,f'MTEF size options {opt}')
                if tag==9:
                    marker = self.u8()
                    # Known sizing fields represent layout only. Output uses the document's math scale.
                    if marker==101:
                        self.u16()
                    elif marker==100:
                        require(self.u8()<=7,'MTEF unknown size')
                        self.u16()
                    else:
                        require(marker<=7,'MTEF unknown size')
                        self.u8()
                continue
            require(tag in (1,2,3,4,5),f'MTEF record {tag}')
            if self.version==5:
                opt = self.u8()
            if tag==1:
                require(not opt & ~7,f'LINE options 0x{opt:02X}')
                if opt & 4:
                    self.u16()  # OMML uses the document's default interline spacing.
                if opt & 2:
                    marker = self.u8()
                    # MathType 5 also emits the ruler body inline without the record tag.
                    require(marker==7 or self.version==5 and marker<=32,'LINE ruler missing')
                    stops = self.u8() if marker==7 else marker
                    for _ in range(stops):
                        require(self.u8()<=4,'LINE ruler type')
                        self.u16()
                    # A tab requiring a ruler is not accepted by the glyph decoder.
                nodes.append(Slot(()) if opt&1 else Slot(self.objects(depth+1)))
            elif tag==2:
                nodes.append(self.glyph(opt))
            elif tag==3:
                require(not opt,f'TMPL options 0x{opt:02X}')
                nodes.append(self.template(depth+1))
            else:
                require(not opt,f'MTEF stack options 0x{opt:02X}')
                if tag==4:
                    h,v = self.u8(),self.u8()
                    # Preserve equation order and first/center/last vertical anchor.
                    require(h in (1,2,3) and v in (0,1,2,3,4),f'PILE alignment {h}/{v}')
                    lines = [self.slot(n) for n in self.objects(depth+1)]
                    require(lines and all(lines),'MTEF empty pile row')
                    align = {0:'top',1:'center',2:'bottom',3:'center',4:'center'}[v]
                    just = {1:'left',2:'center',3:'right'}[h]
                    xml = f'<m:eqArr><m:eqArrPr><m:baseJc m:val="{align}"/></m:eqArrPr>'
                    # eqArr is centered by default. Use a one-column matrix for side justification.
                    if just=='center':
                        nodes.append(Atom(xml+''.join(f'<m:e>{r}</m:e>' for r in lines)+'</m:eqArr>'))
                    else:
                        nodes.append(Atom(matrix_xml(lines,1,just,align)))
                else:
                    v,h,j,rows,cols = self.take(5)
                    partitions = self.take((rows+4)//4 + (cols+4)//4)
                    require(rows and cols and rows*cols<=256 and not any(partitions),
                            'MATRIX partitions or dimensions')
                    require(v in (0,1,2,3,4) and h in (1,2,3) and j in (0,1,2,3,4),
                            f'MATRIX alignment {v}/{h}/{j}')
                    cells = [self.slot(n) for n in self.objects(depth+1)]
                    require(len(cells)==rows*cols,'MATRIX slots')
                    align = {0:'top',1:'center',2:'bottom',3:'center',4:'center'}[v]
                    nodes.append(Atom(matrix_xml(cells,cols,{1:'left',2:'center',3:'right'}[h],align)))

    def convert(self):
        roots = self.objects()
        require(not any(self.data[self.pos:]),'MTEF data after END')
        require(len(roots)==1,'MTEF root count')
        math = self.slot(roots[0]) if isinstance(roots[0],Slot) else self.sequence(roots)
        require(math, 'MTEF empty equation')
        xml = f'<m:oMath {M_NS}>{math}</m:oMath>'
        if issue := next(formula_issues(etree.fromstring(xml.encode())), None):
            raise Fallback(REVIEW + issue)
        return xml


def matrix_xml(cells, cols, justify, align):
    properties = (f'<m:mPr><m:baseJc m:val="{align}"/><m:mcs><m:mc><m:mcPr>'
                  f'<m:count m:val="{cols}"/><m:mcJc m:val="{justify}"/></m:mcPr></m:mc></m:mcs></m:mPr>')
    rows = ''.join('<m:mr>'+''.join(f'<m:e>{cell}</m:e>' for cell in cells[i:i+cols])+'</m:mr>'
                   for i in range(0,len(cells),cols))
    return '<m:m>'+properties+rows+'</m:m>'


@dataclass(frozen=True)
class Conversion:
    xml: str | None
    reason: str | None
    version: int | None


def convert_bin(raw, size=11.5):
    """Return OMML or a stable reason without modifying the input."""
    version = None
    try:
        stream = native_payload(raw)
        version = stream[0]
        return Conversion(MTEF(stream,size).convert(),None,version)
    except (Fallback,etree.XMLSyntaxError) as exc:
        return Conversion(None,str(exc),version)


@lru_cache(maxsize=512)
def convert_file(path: Path, size=11.5):
    try:
        with path.open('rb') as handle:
            raw = handle.read(MAX_BYTES+1)
    except OSError:
        return Conversion(None,'OLE asset unreadable',None)
    return convert_bin(raw,size)


def preview_conversion(run, folder, size=11.5):
    """Resolve the retained Equation Native payload for an ole_preview run."""
    names = [a['path'] for a in run.get('original_assets',[]) if a['path'].lower().endswith('.bin')]
    if len(names)!=1:
        return Conversion(None,'OLE .bin missing or ambiguous',None)
    path = (folder/names[0]).resolve()
    if not path.is_relative_to(folder/'assets'):
        return Conversion(None,'OLE asset outside card assets',None)
    return convert_file(path,size)


def native_card_run(run, formula):
    """Store a converted preview while preserving its original deduplication key."""
    node = etree.fromstring(formula.encode())
    plain = ''.join(node.xpath('.//m:t/text()',namespaces={'m':etree.QName(node).namespace}))
    return dict(kind='omml',conversion='mathtype_omml',xml=formula,text=plain,
                semantic_key=run.get('semantic_key') or run.get('sha256') or
                ':'.join(entry['sha256'] for entry in run.get('original_assets', [])),
                original_assets=run.get('original_assets', []))
