"""One explicitly authorized real Codex turn with generated, non-personal attachments.

Requires Pillow/reportlab and uses the user's existing Codex authentication.
The output directory must be new: rerunning cannot silently spend another turn.
"""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'services/bridge'))
from image_attachments import prepare_attachments


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--codex', required=True)
    parser.add_argument('--output', required=True)
    parser.add_argument('--source', help='Existing synthetic fixtures; avoids generation dependencies on Linux')
    args = parser.parse_args()
    root = Path(args.output).resolve()
    root.mkdir(parents=True, exist_ok=False)
    workspace = root / 'workspace'
    workspace.mkdir()
    source = Path(args.source).resolve() if args.source else root / 'source'
    if not args.source:
        from PIL import Image, ImageDraw
        from reportlab.pdfgen.canvas import Canvas
        source.mkdir()
        image = Image.new('RGB', (640, 360), 'white')
        draw = ImageDraw.Draw(image)
        draw.text((35, 25), '7392', fill='black', font_size=70)
        draw.rectangle((40, 140, 150, 250), fill='blue')
        draw.ellipse((250, 140, 360, 250), fill='red')
        draw.polygon([(480, 140), (420, 250), (540, 250)], fill='green')
        image.save(source / 'image.png')
        (source / 'note.txt').write_text('The text attachment verification code is TULIP-4826.\n', encoding='utf-8')
        pdf = Canvas(str(source / 'report.pdf'))
        pdf.drawString(60, 760, 'The PDF attachment verification code is ORBIT-9153.')
        pdf.save()
    def data(path, mime):
        return {'name': path.name, 'type': mime, 'data': 'data:' + mime + ';base64,' + base64.b64encode(path.read_bytes()).decode()}
    prompt, paths = prepare_attachments(
        'Read all three attachments. Report the digits and shapes/colors in the image, '
        'and the verification codes from the text and PDF. Answers exist only in the '
        'attachments. Use available local tools as needed; do not modify any files. '
        'Return a concise answer and say explicitly if any attachment cannot be read.',
        [data(source / 'image.png', 'image/png')], workspace / 'attachments',
        [data(source / 'note.txt', 'text/plain'), data(source / 'report.pdf', 'application/pdf')])
    manifest = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in source.iterdir()}
    (root / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    # This marker is persisted before the process can make a real model call.
    (root / 'call-started.json').write_text(json.dumps({'turn_budget': 1, 'cwd': str(workspace)}), encoding='utf-8')
    stderr = (root / 'stderr.log').open('w', encoding='utf-8')
    process = subprocess.Popen([args.codex, 'app-server'], cwd=workspace,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
                               text=True, encoding='utf-8', bufsize=1)
    result = {'status': 'incomplete', 'answers': [], 'tools': [], 'manifest': manifest}
    def send(item):
        process.stdin.write(json.dumps(item) + '\n')
        process.stdin.flush()
    try:
        send({'id': 1, 'method': 'initialize', 'params': {'clientInfo': {'name': 'attachment-verification', 'version': '1.0'}}})
        with (root / 'events.jsonl').open('w', encoding='utf-8') as events:
            for line in process.stdout:
                events.write(line)
                events.flush()
                event = json.loads(line)
                if event.get('id') in (1, 2, 3) and 'error' in event:
                    result.update(status='error', error=event['error'])
                    break
                if event.get('id') == 1:
                    send({'method': 'initialized'})
                    send({'id': 2, 'method': 'thread/start', 'params': {'cwd': str(workspace), 'approvalPolicy': 'never', 'sandbox': 'read-only'}})
                elif event.get('id') == 2:
                    response = event['result']
                    result.update(thread_id=response['thread']['id'], model=response.get('model'), model_provider=response.get('modelProvider'))
                    print(json.dumps({'started_thread': result['thread_id'], 'model': result['model']}), flush=True)
                    send({'id': 3, 'method': 'turn/start', 'params': {'threadId': result['thread_id'],
                          'input': [{'type': 'text', 'text': prompt}] + [{'type': 'localImage', 'path': path} for path in paths],
                          'cwd': str(workspace), 'approvalPolicy': 'never', 'sandboxPolicy': {'type': 'readOnly'}}})
                elif event.get('method') == 'item/completed':
                    item = event.get('params', {}).get('item', {})
                    if item.get('type') == 'agentMessage':
                        result['answers'].append(item.get('text', ''))
                    elif item.get('type') in ('commandExecution', 'imageView'):
                        result['tools'].append(item.get('type'))
                elif event.get('method') == 'turn/completed':
                    result['status'] = event['params']['turn']['status']
                    break
                elif 'id' in event and 'method' in event:
                    # Read-only test must never grant an unexpected approval request.
                    send({'id': event['id'], 'error': {'code': -32601, 'message': 'No interactive approvals in verification'}})
    finally:
        process.stdin.close()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=10)
        stderr.close()
        (root / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    answer = '\n'.join(result['answers'])
    result['verified'] = result['status'] == 'completed' and all(code in answer for code in ('7392', 'TULIP-4826', 'ORBIT-9153'))
    (root / 'result.json').write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=True), flush=True)
    return 0 if result['verified'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
