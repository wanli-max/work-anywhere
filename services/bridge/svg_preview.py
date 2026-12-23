"""Bounded static SVG image representation; original downloads remain unchanged."""
import re
import xml.etree.ElementTree as ET
from file_preview import PreviewError

MAX_BYTES = 1024 * 1024
NAMESPACE = 'http://www.w3.org/2000/svg'
POLICY = "sandbox; default-src 'none'; style-src 'unsafe-inline'"
ELEMENTS = set(('svg g defs symbol use path rect circle ellipse line polyline polygon text tspan '
                'textPath linearGradient radialGradient stop clipPath mask pattern marker title desc style').split())
ATTRIBUTES = set(('id class x y x1 y1 x2 y2 cx cy r rx ry dx dy width height viewBox preserveAspectRatio '
                  'd points transform fill fill-opacity fill-rule stroke stroke-width stroke-opacity '
                  'stroke-linecap stroke-linejoin stroke-miterlimit stroke-dasharray stroke-dashoffset '
                  'opacity color font-family font-size font-weight font-style font-variant letter-spacing '
                  'word-spacing text-anchor dominant-baseline alignment-baseline baseline-shift textLength '
                  'lengthAdjust startOffset method spacing rotate paint-order vector-effect display visibility '
                  'clip-path clip-rule mask marker-start marker-mid marker-end markerWidth markerHeight '
                  'markerUnits orient refX refY gradientUnits gradientTransform spreadMethod offset stop-color '
                  'stop-opacity fx fy fr patternUnits patternContentUnits patternTransform maskUnits '
                  'maskContentUnits style href').split())
REFERENCE = re.compile(r'#[A-Za-z_][\w.:-]{0,127}\Z')


def safe_css(value):
    # Reject escape obfuscation, at-rules and external URLs; allow local paint servers.
    if '\\' in value or '@' in value or len(value) > 65536:
        return None
    value = re.sub(r'/\*.*?\*/', '', value, flags=re.S)
    if re.search(r'expression|behavior|binding|(?:javascript|vbscript|data|file|https?|ftp):|(?:image-set|src)\s*\(', value, re.I):
        return None
    for match in re.finditer(r'url\s*\((.*?)\)', value, re.I | re.S):
        if not REFERENCE.fullmatch(match[1].strip().strip('\'"')):
            return None
    remainder = re.sub(r'url\s*\((.*?)\)', '', value, flags=re.I | re.S)
    return None if re.search(r'url\s*\(', remainder, re.I) else value


def static_svg(raw):
    if len(raw) > MAX_BYTES:
        raise PreviewError(413, 'SVG 超过 1 MiB 安全预览上限；仍可下载原文件')
    if b'\x00' in raw or re.search(br'<!\s*(?:DOCTYPE|ENTITY)', raw, re.I):
        raise PreviewError(415, 'SVG 含不支持的编码或实体声明；请下载原文件')
    if raw.count(b'<') > 20000:
        raise PreviewError(413, 'SVG 结构超过安全预览上限；请下载原文件')
    try:
        root = ET.fromstring(raw)
    except (ET.ParseError, ValueError):
        raise PreviewError(415, '此文件不是有效的 SVG 图片') from None
    if root.tag not in ('svg', '{' + NAMESPACE + '}svg'):
        raise PreviewError(415, '此文件不是 SVG 图片')
    pending = [(root, 0)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if count > 10000 or depth > 64:
            raise PreviewError(413, 'SVG 结构超过安全预览上限；请下载原文件')
        tag = node.tag.rsplit('}', 1)[-1]
        node.tag = '{' + NAMESPACE + '}' + tag
        attributes = {}
        for key, value in node.attrib.items():
            key = 'href' if key == '{http://www.w3.org/1999/xlink}href' else key
            if key not in ATTRIBUTES or len(value) > 65536:
                continue
            cleaned = value if key == 'href' and REFERENCE.fullmatch(value) else None if key == 'href' else safe_css(value)
            if cleaned is not None:
                attributes[key] = cleaned
        node.attrib.clear()
        node.attrib.update(attributes)
        if tag == 'style':
            raw_css = ''.join(node.itertext())
            for child in list(node):
                node.remove(child)
            node.text = safe_css(raw_css) or ''
        for child in list(node):
            name = child.tag.rsplit('}', 1)[-1]
            if name not in ELEMENTS or child.tag not in (name, '{' + NAMESPACE + '}' + name):
                node.remove(child)
            else:
                pending.append((child, depth + 1))
    ET.register_namespace('', NAMESPACE)
    # Bound symbol/use expansion as well as the source tree; cycles never render.
    # Match browser first-wins ID resolution and strip duplicate IDs so later stubs cannot shadow heavy subtrees.
    ids = {}
    for node in root.iter():
        ident = node.get('id')
        if ident:
            if ident in ids:
                del node.attrib['id']
            else:
                ids[ident] = node
    costs = {}
    def cost(node, active=()):
        ident = id(node)
        if ident in active or len(active) > 64:
            raise PreviewError(413, 'SVG 引用过深或存在循环；请下载原文件')
        if ident in costs:
            return costs[ident]
        total = 1
        if node.tag == '{' + NAMESPACE + '}use':
            target = ids.get((node.get('href') or '')[1:])
            if target is not None:
                total += cost(target, (*active, ident))
        for child in node:
            total += cost(child, (*active, ident))
            if total > 50000:
                raise PreviewError(413, 'SVG 图形展开超过安全预览上限；请下载原文件')
        costs[ident] = total
        return total
    cost(root)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)
