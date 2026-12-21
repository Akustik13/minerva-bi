"""HTML-тіло листа, яке готує агент (propose_email `body_html` / `format`): суворе очищення за білим списком, стандартний
стиль таблиць Minerva, Markdown → HTML і text/plain з HTML (лист іде як multipart/alternative).

На відміну від `html_clean.py` (чужий HTML цитати у формі листа), тут дозволено лише те, що потрібно для листа від
агента: таблиці, абзаци, списки, заголовки h1–h3, жирний / курсив / підкреслення, посилання http / https / mailto, span /
div. Картинок, script, iframe, форм і обробників подій немає; стилі — лише безпечні inline-властивості.
Стандартний стиль таблиць (рамки, відступи, шапка кольором, чергування рядків) заповнює лише ті властивості, які автор
не задав сам: оформлену таблицю не псуємо, голу — оформлюємо.
"""
import html as _html
import re
from html.parser import HTMLParser

ALLOWED_TAGS = frozenset({
    'table', 'thead', 'tbody', 'tr', 'th', 'td', 'p', 'br', 'b', 'strong', 'i', 'em', 'u', 'ul', 'ol', 'li',
    'h1', 'h2', 'h3', 'a', 'span', 'div',
})
VOID_TAGS = frozenset({'br'})
DROP_WITH_CONTENT = frozenset({
    'script', 'style', 'svg', 'math', 'iframe', 'frame', 'frameset', 'object', 'embed', 'applet', 'form', 'template',
    'noscript', 'noembed', 'noframes', 'xmp', 'plaintext', 'textarea', 'select', 'option', 'button', 'head', 'title',
    'canvas', 'audio', 'video', 'xml', 'portal',
})
HREF_SCHEMES = frozenset({'http', 'https', 'mailto'})
SPAN_ATTRS = {'td': ('colspan', 'rowspan'), 'th': ('colspan', 'rowspan')}

_SIDES = ('', '-top', '-right', '-bottom', '-left')
ALLOWED_STYLES = frozenset(
    {'border-collapse', 'border-color', 'border-width', 'border-style', 'background-color', 'color', 'text-align',
     'vertical-align', 'font-weight', 'font-size', 'white-space', 'width'}
    | {f'{p}{s}' for p in ('border', 'padding', 'margin') for s in _SIDES})
_STYLE_VALUE = re.compile(r'^[#a-z0-9 .,%()+\-]{1,100}$', re.IGNORECASE)
_STYLE_BAD = re.compile(r'url|expression|javascript|import|var\(|attr\(|env\(', re.IGNORECASE)

BORDER = '1px solid #c5ced9'
TABLE_STYLE = {'border-collapse': 'collapse', 'border': BORDER}
TH_STYLE = {'border': BORDER, 'padding': '6px 10px', 'background-color': '#1f4e79', 'color': '#ffffff',
            'font-weight': 'bold', 'text-align': 'left', 'vertical-align': 'top'}
TD_STYLE = {'border': BORDER, 'padding': '6px 10px', 'vertical-align': 'top'}
ZEBRA = {'background-color': '#f2f6fa'}


def safe_href(value: str) -> str:
    """Адреса посилання лише http / https / mailto, інакше ''."""
    compact = re.sub(r'[\x00-\x20\x7f]+', '', value or '')
    m = re.match(r'^([a-z][a-z0-9+.-]*):', compact, re.IGNORECASE)
    if not m or m.group(1).lower() not in HREF_SCHEMES:
        return ''
    return value.strip()[:2000]


def parse_style(value: str) -> dict:
    """style="…" → {властивість: значення} лише з дозволених властивостей і безпечних значень."""
    out = {}
    for decl in (value or '').split(';'):
        prop, sep, val = decl.partition(':')
        prop, val = prop.strip().lower(), val.strip()
        if not sep or prop not in ALLOWED_STYLES or not _STYLE_VALUE.match(val) or _STYLE_BAD.search(val):
            continue
        out[prop] = val
    return out


def _covers(own: dict, prop: str) -> bool:
    """Автор уже задав цю властивість (для border / padding — будь-яку з її сторін)."""
    if prop in own:
        return True
    if prop in ('border', 'padding'):
        return any(k == prop or k.startswith(prop + '-') for k in own)
    return False


def merge_style(defaults: dict, own: dict) -> str:
    merged = {k: v for k, v in defaults.items() if not _covers(own, k)}
    merged.update(own)
    return ';'.join(f'{k}:{v}' for k, v in merged.items())


class _Cleaner(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.open = []
        self.skip = None
        self.tables = []        # {'data_rows': n, 'tr_bg': bool, 'row_counted': bool}

    def handle_starttag(self, tag, attrs):
        self._start(tag, attrs, closed=False)

    def handle_startendtag(self, tag, attrs):
        self._start(tag, attrs, closed=True)

    def _style_for(self, tag, own):
        if tag == 'table':
            self.tables.append({'data_rows': 0, 'tr_bg': False, 'row_counted': False})
            return merge_style(TABLE_STYLE, own)
        table = self.tables[-1] if self.tables else None
        if table is None:
            return ';'.join(f'{k}:{v}' for k, v in own.items())
        if tag == 'tr':
            table['tr_bg'], table['row_counted'] = 'background-color' in own, False
            return ';'.join(f'{k}:{v}' for k, v in own.items())
        if tag == 'th':
            return merge_style(TH_STYLE, own)
        if tag == 'td':
            if not table['row_counted']:
                table['row_counted'] = True
                table['data_rows'] += 1
            defaults = dict(TD_STYLE)
            if table['data_rows'] % 2 == 0 and not table['tr_bg']:
                defaults.update(ZEBRA)
            return merge_style(defaults, own)
        return ';'.join(f'{k}:{v}' for k, v in own.items())

    def _start(self, tag, attrs, closed):
        tag = (tag or '').lower()
        if self.skip is not None:
            if tag == self.skip[0] and not closed and tag not in VOID_TAGS:
                self.skip = (tag, self.skip[1] + 1)
            return
        if tag in DROP_WITH_CONTENT:
            if not closed:
                self.skip = (tag, 1)
            return
        if tag not in ALLOWED_TAGS:
            return
        own, parts = {}, [tag]
        for name, value in attrs:
            name, value = (name or '').lower(), (value if value is not None else '')
            if name == 'style':
                own = parse_style(value)
            elif name == 'href' and tag == 'a':
                href = safe_href(value)
                if href:
                    parts.append(f'href="{_html.escape(href, quote=True)}"')
            elif name in SPAN_ATTRS.get(tag, ()) and value.strip().isdigit() and 1 <= int(value) <= 100:
                parts.append(f'{name}="{int(value)}"')
        style = self._style_for(tag, own)
        if style:
            parts.append(f'style="{_html.escape(style, quote=True)}"')
        self.out.append('<' + ' '.join(parts) + '>')
        if tag in VOID_TAGS:
            return
        if closed:
            self._close(tag)
        else:
            self.open.append(tag)

    def _close(self, tag):
        if tag == 'table' and self.tables:
            self.tables.pop()
        self.out.append(f'</{tag}>')

    def handle_endtag(self, tag):
        tag = (tag or '').lower()
        if self.skip is not None:
            if tag == self.skip[0]:
                depth = self.skip[1] - 1
                self.skip = (tag, depth) if depth > 0 else None
            return
        if tag in VOID_TAGS or tag not in self.open:
            return
        while self.open:
            last = self.open.pop()
            self._close(last)
            if last == tag:
                break

    def handle_data(self, data):
        if self.skip is None and data:
            self.out.append(_html.escape(data, quote=False))

    def result(self) -> str:
        self.close()
        while self.open:
            self._close(self.open.pop())
        return ''.join(self.out)


def clean(raw) -> str:
    """Безпечний HTML листа за білим списком + стандартний стиль таблиць. Порожнє → ''."""
    if not raw:
        return ''
    parser = _Cleaner()
    try:
        parser.feed(str(raw))
        return parser.result().strip()
    except Exception:  # noqa: BLE001 — зламаний HTML: краще текст без розмітки
        return _html.escape(re.sub(r'<[^>]*>', ' ', str(raw)), quote=False).strip()


# ── text/plain з HTML ──

class _Text(HTMLParser):
    BLOCKS = frozenset({'p', 'div', 'h1', 'h2', 'h3', 'ul', 'ol'})

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.bufs = [[]]
        self.tables = []
        self.lists = []
        self.links = []
        self.skip = 0

    def _w(self, text):
        buf = self.bufs[-1]
        last = buf[-1][-1:] if buf else '\n'
        if last == '\n' or not buf:
            text = text.lstrip(' ')
        elif last == ' ':
            text = text.lstrip(' ')
        if text:
            buf.append(text)

    def _nl(self):
        buf = self.bufs[-1]
        if buf and not buf[-1].endswith('\n'):
            buf.append('\n')

    def handle_starttag(self, tag, attrs):
        if tag in DROP_WITH_CONTENT:
            self.skip += 1
            return
        if self.skip:
            return
        if tag == 'br':
            self.bufs[-1].append('\n')
        elif tag in self.BLOCKS:
            self._nl()
            if tag in ('ul', 'ol'):
                self.lists.append([tag, 0])
        elif tag == 'li':
            self._nl()
            if self.lists and self.lists[-1][0] == 'ol':
                self.lists[-1][1] += 1
                self._w(f'{self.lists[-1][1]}. ')
            else:
                self._w('- ')
        elif tag == 'table':
            self._nl()
            self.tables.append({'rows': [], 'row': None, 'head': False})
        elif tag == 'tr' and self.tables:
            self.tables[-1]['row'] = []
        elif tag in ('td', 'th') and self.tables:
            self.bufs.append([])
            if tag == 'th':
                self.tables[-1]['head'] = True
        elif tag == 'a':
            href = dict(attrs).get('href') or ''
            self.links.append((href, len(self.bufs[-1])))

    def handle_endtag(self, tag):
        if tag in DROP_WITH_CONTENT:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in self.BLOCKS or tag == 'li':
            if tag in ('ul', 'ol') and self.lists:
                self.lists.pop()
            self._nl()
        elif tag in ('td', 'th') and self.tables and len(self.bufs) > 1:
            cell = ' '.join(''.join(self.bufs.pop()).split())
            if self.tables[-1]['row'] is not None:
                self.tables[-1]['row'].append(cell)
        elif tag == 'tr' and self.tables and self.tables[-1]['row'] is not None:
            self.tables[-1]['rows'].append(self.tables[-1]['row'])
            self.tables[-1]['row'] = None
        elif tag == 'table' and self.tables:
            table = self.tables.pop()
            self._nl()
            self.bufs[-1].append(render_table(table['rows'], table['head']))
            self._nl()
        elif tag == 'a' and self.links:
            href, start = self.links.pop()
            shown = ''.join(self.bufs[-1][start:]).strip()
            plain = href.split(':', 1)[-1] if href.startswith('mailto:') else href
            if href and plain not in shown and href not in shown:
                self._w(f' ({plain})')

    def handle_data(self, data):
        if not self.skip and data:
            self._w(re.sub(r'\s+', ' ', data))


def render_table(rows, head) -> str:
    rows = [r for r in rows if r]
    if not rows:
        return ''
    cols = max(len(r) for r in rows)
    rows = [r + [''] * (cols - len(r)) for r in rows]
    widths = [min(max(len(r[i]) for r in rows), 40) for i in range(cols)]
    lines = []
    for n, row in enumerate(rows):
        lines.append(' | '.join(c.ljust(widths[i]) for i, c in enumerate(row)).rstrip())
        if n == 0 and head and len(rows) > 1:
            lines.append('-+-'.join('-' * w for w in widths))
    return '\n'.join(lines) + '\n'


def to_text(raw) -> str:
    """text/plain з HTML листа: абзаци, списки, таблиці стовпцями, посилання з адресою."""
    if not raw:
        return ''
    parser = _Text()
    try:
        parser.feed(str(raw))
        parser.close()
    except Exception:  # noqa: BLE001
        return _html.unescape(re.sub(r'<[^>]+>', ' ', str(raw))).strip()
    while len(parser.bufs) > 1:
        parser.bufs.pop()
    text = ''.join(parser.bufs[0]).replace('\xa0', ' ')
    text = '\n'.join(line.rstrip() for line in text.split('\n'))
    return re.sub(r'\n{3,}', '\n\n', text).strip()


# ── Markdown → HTML ──

_TABLE_SEP = re.compile(r'^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$')
_BULLET = re.compile(r'^\s*[-*+]\s+(.*)$')
_NUMBER = re.compile(r'^\s*\d+[.)]\s+(.*)$')
_HEADING = re.compile(r'^\s*(#{1,6})\s+(.*?)\s*#*\s*$')
_RULE = re.compile(r'^\s*([-*_])(\s*\1){2,}\s*$')


def _inline(text: str) -> str:
    text = _html.escape(text, quote=False)
    text = re.sub(r'`([^`]+)`', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\(((?:https?://|mailto:)[^)\s]+)\)', r'<a href="\2">\1</a>', text)
    text = re.sub(r'\*\*(.+?)\*\*|__(.+?)__', lambda m: f'<strong>{m.group(1) or m.group(2)}</strong>', text)
    text = re.sub(r'(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])', r'<em>\1</em>', text)
    text = re.sub(r'(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])', r'<em>\1</em>', text)
    return text


def _cells(line: str) -> list:
    line = line.strip()
    if line.startswith('|'):
        line = line[1:]
    if line.endswith('|'):
        line = line[:-1]
    return [c.strip() for c in line.split('|')]


def _align(cell: str) -> str:
    cell = cell.strip()
    if cell.startswith(':') and cell.endswith(':'):
        return 'center'
    return 'right' if cell.endswith(':') else ('left' if cell.startswith(':') else '')


def from_markdown(text) -> str:
    """Markdown (таблиці, списки, жирний / курсив, заголовки, посилання) → безпечний HTML листа."""
    lines = str(text or '').replace('\r\n', '\n').replace('\r', '\n').split('\n')
    out, para, i = [], [], 0

    def flush():
        if para:
            out.append('<p>' + '<br>'.join(_inline(x) for x in para) + '</p>')
            para.clear()

    while i < len(lines):
        line = lines[i]
        if not line.strip():
            flush()
            i += 1
        elif line.strip().startswith('```'):
            flush()
            block = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith('```'):
                block.append(lines[i])
                i += 1
            i += 1
            out.append('<div style="white-space:pre-wrap">' + _html.escape('\n'.join(block), quote=False) + '</div>')
        elif '|' in line and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]) and '-' in lines[i + 1]:
            flush()
            head, aligns = _cells(line), [_align(c) for c in _cells(lines[i + 1])]
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip() and '|' in lines[i]:
                rows.append(_cells(lines[i]))
                i += 1

            def cell(tag, value, n):
                align = aligns[n] if n < len(aligns) and aligns[n] else ''
                style = f' style="text-align:{align}"' if align else ''
                return f'<{tag}{style}>{_inline(value)}</{tag}>'
            body = ''.join('<tr>' + ''.join(cell('td', c, n) for n, c in enumerate(r)) + '</tr>' for r in rows)
            out.append('<table><thead><tr>' + ''.join(cell('th', c, n) for n, c in enumerate(head))
                       + '</tr></thead><tbody>' + body + '</tbody></table>')
        elif _HEADING.match(line):
            flush()
            m = _HEADING.match(line)
            level = min(len(m.group(1)), 3)
            out.append(f'<h{level}>{_inline(m.group(2))}</h{level}>')
            i += 1
        elif _RULE.match(line):
            flush()
            out.append('<div style="border-top:1px solid #c5ced9;margin:8px 0"></div>')
            i += 1
        elif _BULLET.match(line) or _NUMBER.match(line):
            flush()
            ordered = bool(_NUMBER.match(line)) and not _BULLET.match(line)
            pattern = _NUMBER if ordered else _BULLET
            items = []
            while i < len(lines) and pattern.match(lines[i]):
                items.append(pattern.match(lines[i]).group(1))
                i += 1
            tag = 'ol' if ordered else 'ul'
            out.append(f'<{tag}>' + ''.join(f'<li>{_inline(x)}</li>' for x in items) + f'</{tag}>')
        else:
            para.append(line.strip())
            i += 1
    flush()
    return clean(''.join(out))


FORMATS = ('text', 'html', 'markdown')


def prepare(body='', body_html='', fmt='') -> tuple:
    """(text/plain, безпечний HTML) для листа агента. Лише `body` (format порожній чи «text») — як раніше: HTML = ''
    і текст без змін. Є `body_html` або format html / markdown — HTML очищено, а text/plain Minerva робить з нього
    сама (обидві частини листа завжди кажуть те саме)."""
    body, body_html, fmt = str(body or '').strip(), str(body_html or '').strip(), str(fmt or '').strip().lower()
    if fmt and fmt not in FORMATS:
        raise ValueError(f'format — один із: {", ".join(FORMATS)}')
    if body_html:
        html = clean(body_html)
    elif fmt == 'html' and body:
        html = clean(body)
    elif fmt == 'markdown' and body:
        html = from_markdown(body)
    else:
        return body, ''
    return to_text(html), html
