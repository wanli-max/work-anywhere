"""Selected native messages and safe link bytes, with no model or source mutation."""
import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace
import zlib

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'services/api'), str(ROOT / 'services/bridge')]
import test_attachment_store as fixture
from attachment_store import AttachmentStore
import forward_export as export
from forward_prepare import _read
from forward_store import ForwardError

TID = '11111111-1111-4111-a111-111111111111'


class ForwardExportTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(); self.addCleanup(temp.cleanup)
        self.root = Path(temp.name); self.project = self.root / 'project'; self.project.mkdir()
        self.store = AttachmentStore(self.root / 'private-assets')
        self.pdf = self.project / '报告 空格 (v2).pdf'; self.pdf.write_bytes(b'%PDF-synthetic\0unchanged bytes')
        self.png = self.project / 'photo.png'; self.png.write_bytes(fixture.PNG)
        file = {'id': 'b' * 32, 'name': '截图.png', 'data': 'data:application/pdf;base64,' + base64.b64encode(b'file bytes').decode()}
        self.bundle = self.store.prepare('  用户原话  ', [fixture.image()], [file])
        self.store.bind(self.bundle['attachments'], TID, 'c' * 32, 'user', text='  用户原话  ')

    def build(self, messages, ids=None, omitted=None, **kwargs):
        return export.build(TID, messages, {'message_ids': ids or [row['id'] for row in messages], 'omit_ids': omitted or []},
                            self.store, self.project, allowed_roots=kwargs.pop('allowed_roots', []), **kwargs)

    def test_image_only_reference_parser_and_nonimage_content(self):
        import hashlib
        text = '![inline](photo.png) [file](report.pdf) ![ref][p] ![short]\n[p]: photo2.png\n[short]: photo3.png\n`![code](secret.png)`\n    ![indent](secret2.png)'
        self.assertEqual(list(export.local_links(text, images_only=True)),
                         [('photo.png', 'photo.png'), ('photo2.png', 'photo2.png'), ('photo3.png', 'photo3.png')])
        href = self.pdf.name
        payload = {'message_ids': ['assistant'], 'image_reference': hashlib.sha256(('assistant' + '\0' + href).encode()).hexdigest()}
        packet = export.build(TID, [{'id': 'assistant', 'role': 'assistant', 'text': '![PDF](<' + href + '>)'}],
                              payload, self.store, self.project, allowed_roots=[])
        self.assertEqual(packet['assets'], [])
        self.assertEqual(packet['package']['issues'][0]['status'], 415)

    def test_native_image_reference_reads_only_assistant_image(self):
        import hashlib
        href = 'photo.png'
        reference = hashlib.sha256(('assistant' + '\0' + href).encode()).hexdigest()
        payload = {'message_ids': ['assistant'], 'image_reference': reference}
        rows = [{'id': 'assistant', 'role': 'assistant',
                 'text': '![photo](photo.png) [PDF](<报告 空格 (v2).pdf>)',
                 'attachments': self.bundle['attachments']}]
        with patch.object(export, 'read_link', wraps=export.read_link) as reader:
            packet = export.build(TID, rows, payload, self.store, self.project, allowed_roots=[])
        self.assertEqual(reader.call_count, 1)
        self.assertEqual(len(packet['assets']), 1)
        self.assertEqual(packet['assets'][0]['name'], 'photo.png')
        for role, text in [('user', '![photo](photo.png)'),
                           ('assistant', '[photo](photo.png)'),
                           ('assistant', '`![photo](photo.png)`'),
                           ('assistant', '![other](other.png)')]:
            with self.subTest(role=role, text=text), patch.object(export, 'read_link') as reader:
                with self.assertRaises(export.ExportError) as denied:
                    export.build(TID, [{'id': 'assistant', 'role': role, 'text': text}],
                                 payload, self.store, self.project, allowed_roots=[])
                self.assertEqual(denied.exception.status, 409)
                reader.assert_not_called()

    def test_authoritative_order_exact_bytes_names_roles_and_explicit_links(self):
        messages = [{'id': 'user', 'role': 'user', 'text': '  用户原话  ', 'attachments': self.bundle['attachments']},
                    {'id': 'assistant', 'role': 'assistant', 'text': '[PDF](<报告 空格 (v2).pdf>) ![photo](photo.png)'}]
        packet = self.build(messages, ['assistant', 'user'])
        self.assertEqual([row['id'] for row in packet['package']['messages']], ['user', 'assistant'])
        self.assertEqual(packet['package']['messages'][0]['text'], '  用户原话  ')
        self.assertEqual([asset['name'] for asset in packet['assets'][:2]], ['截图.png', '截图.png'])
        bodies = {asset['name']: base64.b64decode(asset['data']) for asset in packet['assets']}
        self.assertEqual(bodies[self.pdf.name], self.pdf.read_bytes()); self.assertEqual(bodies['photo.png'], fixture.PNG)
        self.assertEqual(len(packet['package']['messages'][1]['links']), 2)
        self.assertEqual(packet['package']['issues'], [])
        self.assertNotIn('image_paths', json.dumps(packet)); self.assertNotIn('private-assets', json.dumps(packet))

    def test_code_bare_paths_directories_and_external_pages_are_not_downloaded(self):
        (self.project / 'folder').mkdir()
        text = ('[web](https://example.invalid/a.pdf) `/tmp/private.pdf` C:\\private\\file.pdf\n'
                '`[code](photo.png)`\n```text\n[fenced](photo.png)\n```\n'
                '    [indented](photo.png)\n[dir](folder/)\n```\n[unclosed](photo.png)')
        packet = self.build([{'id': 'assistant', 'role': 'assistant', 'text': text}])
        self.assertEqual(packet['assets'], []); self.assertEqual(packet['package']['issues'], [])
        self.assertEqual(packet['package']['messages'][0]['text'], text)

    def test_reference_links_and_file_autolinks_preserve_usage_order(self):
        uri = self.pdf.as_uri()
        text = ('![first][PHOTO] [report][] [photo] <' + uri + '>\n'
                '[photo]: photo.png "title"\n[report]: <报告 空格 (v2).pdf>\n'
                '`[ignored][photo]`\n```\n[hidden][photo]\n```')
        packet = self.build([{'id': 'assistant', 'role': 'assistant', 'text': text}])
        links = packet['package']['messages'][0]['links']
        self.assertEqual([item['href'] for item in links], ['photo.png', self.pdf.name, 'photo.png', uri])
        self.assertEqual(len(packet['assets']), 3)
        self.assertEqual(packet['package']['issues'], [])

    def test_model_link_rewrite_preserves_code_paths_and_changes_only_explicit_destinations(self):
        text = ('[file](<报告 空格 (v2).pdf>) [ref][ID] <file:///tmp/a.pdf> [gone](missing.pdf)\n'
                '[ID]: <报告 空格 (v2).pdf> "title"\n[web](https://example.invalid/a.pdf)\n'
                '`[literal](missing.pdf)`\n    [code](missing.pdf)\n```\n[file](missing.pdf)\n```\nC:\\temp\\file.pdf')
        result = export.rewrite_local_links(text, {'报告 空格 (v2).pdf': 'file:///target/new.pdf', 'file:///tmp/a.pdf': 'file:///target/a.pdf'})
        self.assertIn('[file](<file:///target/new.pdf>)', result)
        self.assertIn('[ID]: <file:///target/new.pdf> "title"', result)
        self.assertIn('<file:///target/a.pdf>', result)
        self.assertIn('[gone](about:blank#not-forwarded)', result)
        for literal in ('`[literal](missing.pdf)`', '    [code](missing.pdf)', '```\n[file](missing.pdf)\n```', 'C:\\temp\\file.pdf', '[web](https://example.invalid/a.pdf)'):
            self.assertIn(literal, result)
        self.assertEqual(export.rewrite_local_links('[spaced](<a    b.pdf>)', {'a    b.pdf': 'file:///target/spaced.pdf'}),
                         '[spaced](<file:///target/spaced.pdf>)')

    def test_grants_private_names_and_relative_escape_enforce_existing_boundary(self):
        outside = self.root / 'outside.pdf'; outside.write_bytes(b'not authorized')
        grant = self.root / 'granted'; grant.mkdir(); allowed = grant / '中文 文件.bin'; allowed.write_bytes(b'allowed exact bytes')
        private = self.project / '.config'; private.mkdir(); (private / 'secret.txt').write_text('private')
        (self.project / '.env').write_text('synthetic secret')
        text = ('[outside](../outside.pdf) [env](.env) [config](.config/secret.txt) '
                '[grant](<' + str(allowed) + '>) [relative grant](../granted/中文 文件.bin)')
        packet = self.build([{'id': 'assistant', 'role': 'assistant', 'text': text}], allowed_roots=[grant])
        self.assertEqual(len(packet['assets']), 1); self.assertEqual(base64.b64decode(packet['assets'][0]['data']), b'allowed exact bytes')
        self.assertEqual(len(packet['package']['issues']), 4)
        self.assertTrue(all(issue['status'] == 403 for issue in packet['package']['issues']))

    def test_thread_bound_resource_aliases_no_cross_thread_read_or_namespace_collision(self):
        href = '/api/codex/threads/' + TID + '/attachments/' + fixture.AID
        rows = [{'id': 'user', 'role': 'user', 'text': '', 'attachments': [self.bundle['attachments'][0]]},
                {'id': 'assistant', 'role': 'assistant', 'text': '![same](' + href + ') [foreign](' + href.replace(TID, '22222222-2222-4222-a222-222222222222') + ')'}]
        packet = self.build(rows)
        self.assertEqual(len(packet['assets']), 1)
        ref = packet['assets'][0]['id']; self.assertNotEqual(ref, fixture.AID)
        self.assertEqual(packet['package']['messages'][1]['links'][0]['attachment_id'], ref)
        self.assertEqual(packet['package']['issues'][0]['status'], 403)
        shared = self.build([{'id': 'assistant', 'role': 'assistant', 'text': '[file](photo.png)'}], allow_local_links=False)
        self.assertEqual(shared['assets'], []); self.assertEqual(shared['package']['issues'][0]['status'], 403)

    def test_unavailable_omission_retry_identity_and_changed_message_are_explicit(self):
        rows = [{'id': 'assistant', 'role': 'assistant', 'text': '[missing](missing.pdf) [good](photo.png)'}]
        first = self.build(rows); issue = first['package']['issues'][0]
        second = self.build(rows, omitted=[issue['id']])
        self.assertIn('明确移除', second['package']['issues'][0]['error']); self.assertEqual(len(second['assets']), 1)
        with self.assertRaises(export.ExportError): self.build(rows, omitted=['0' * 32])
        with self.assertRaises(export.ExportError): self.build(rows, ids=['not-present'])
        with self.assertRaises(export.ExportError): self.build(rows + [{**rows[0], 'text': 'changed'}])

    @unittest.skipIf(os.name == 'nt', 'parent-directory symlink race is exercised on Linux; Windows handle-path checks run on normal reads')
    def test_open_descriptor_recheck_denies_parent_symlink_swap_before_read(self):
        sub = self.project / 'sub'; sub.mkdir(); (sub / 'file.bin').write_bytes(b'public')
        outside = self.root / 'private'; outside.mkdir(); (outside / 'file.bin').write_bytes(b'private never exported')
        original = os.open
        def swapped(path, flags, *args, **kwargs):
            if Path(path) == sub / 'file.bin':
                sub.rename(self.project / 'old-sub'); sub.symlink_to(outside, target_is_directory=True)
            return original(path, flags, *args, **kwargs)
        with patch.object(export.os, 'open', side_effect=swapped):
            packet = self.build([{'id': 'assistant', 'role': 'assistant', 'text': '[race](sub/file.bin)'}])
        self.assertEqual(packet['assets'], []); self.assertEqual(packet['package']['issues'][0]['status'], 403)

    def test_bounded_gzip_parser_rejects_inflation_and_unknown_encoding(self):
        compressor = zlib.compressobj(wbits=16 + zlib.MAX_WBITS)
        compressed = compressor.compress(b'{"body":"' + b'x' * 2000 + b'"}') + compressor.flush()
        response = SimpleNamespace(read=io.BytesIO(compressed).read, headers={'Content-Encoding': 'gzip'})
        with self.assertRaises(ForwardError): _read(response, 128)
        response = SimpleNamespace(read=io.BytesIO(b'{}').read, headers={'Content-Encoding': 'br'})
        with self.assertRaises(ForwardError): _read(response, 128)


if __name__ == '__main__': unittest.main()
