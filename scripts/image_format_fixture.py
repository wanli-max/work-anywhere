"""Optional image acceptance fixture; all images and QR payloads are synthetic.

Install qrcode, Pillow and zxing-cpp into a temporary directory and set
QR_TEST_DEPS to that directory. These are test-only dependencies.
Verified with qrcode==8.2, Pillow==12.3.0 and zxing-cpp==2.3.0 (binary wheel):
python -m pip install --target artifacts/qr-test-deps --only-binary=:all: qrcode==8.2 Pillow==12.3.0 zxing-cpp==2.3.0
"""
import base64
import io
import json
import os
from pathlib import Path
import sys

if os.environ.get('QR_TEST_DEPS'):
    sys.path.insert(0, str(Path(os.environ['QR_TEST_DEPS']).resolve()))


def decode(path, expected):
    from PIL import Image
    import zxingcpp
    with Image.open(path) as picture:
        result = zxingcpp.read_barcode(picture)
    if result is None or result.text != expected:
        raise AssertionError('Rendered QR did not decode to the synthetic payload')
    print(json.dumps({'decoded': result.text, 'format': str(result.format)}))


def fixture():
    from PIL import Image
    import qrcode
    import test_attachment_http as source
    case = source.AttachmentHTTPTests()
    try:
        case.setUp()
        root = Path(case.b.STATE['threads'][case.thread]['cwd'])
        images = []
        with Image.open(io.BytesIO(source.checkerboard_png())) as picture:
            for suffix, fmt, mime in (('png', 'PNG', 'image/png'), ('jpg', 'JPEG', 'image/jpeg'),
                                      ('gif', 'GIF', 'image/gif'), ('webp', 'WEBP', 'image/webp')):
                path = root / ('合成 ' + suffix) / ('普通 图片.' + suffix)
                path.parent.mkdir()
                picture.save(path, format=fmt)
                link = str(path) if fmt == 'JPEG' else path.as_uri() if fmt == 'WEBP' else str(path.relative_to(root)).replace('\\', '/')
                images.append({'name': fmt, 'link': link, 'mime': mime, 'width': 320, 'height': 180,
                               'bytes': base64.b64encode(path.read_bytes()).decode()})
        payload = 'WA-SYNTHETIC-IMAGE-ROUNDTRIP-20261210'
        qr = qrcode.QRCode(box_size=6, border=4)
        qr.add_data(payload); qr.make(fit=True)
        picture = qr.make_image(fill_color='black', back_color='white').convert('RGB')
        path = root / '仅供测试 二维码.png'; picture.save(path)
        images.append({'name': 'QR', 'link': str(path), 'mime': 'image/png',
                       'width': picture.width, 'height': picture.height, 'payload': payload,
                       'bytes': base64.b64encode(path.read_bytes()).decode()})
        rows = [{'uuid': 'format-user', 'type': 'user', 'message': {'content': 'Display synthetic image formats'}},
                {'uuid': 'format-assistant', 'parentUuid': 'format-user', 'type': 'assistant',
                 'message': {'content': [{'type': 'text', 'text': '\n\n'.join('![' + img['name'] + '](' + img['link'] + ')' for img in images)}]}}]
        native = root / 'image-formats.jsonl'
        native.write_text('\n'.join(json.dumps(row, ensure_ascii=False) for row in rows) + '\n', encoding='utf-8')
        for job in case.b.STATE['jobs'].values(): job['status'] = 'completed'
        case.b.STATE['threads'][case.thread]['native_path'] = str(native)
        with case.b.LOCK: case.b.save({})
        print(json.dumps({'port': case.api.server_port, 'thread': case.thread, 'images': images,
                          'session': case.api_module.Handler.session_store.create('alice', False)}), flush=True)
        for line in sys.stdin:
            if json.loads(line).get('op') == 'stop': break
    finally:
        case.doCleanups()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--decode': decode(sys.argv[2], sys.argv[3])
    else: fixture()
