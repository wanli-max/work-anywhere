"""Cold disk and missing/corrupt/repaired source checks for synthetic fixtures."""
from contextlib import closing
from attachment_store import AttachmentStore


def check_resource_recovery(case, directory, thread_id, asset_id, expected, fetch):
    store = AttachmentStore(directory)  # No browser, transcript, or store cache.
    metadata, raw = store.read(thread_id, asset_id)
    case.assertEqual(raw, expected)
    with closing(store._connect()) as db:
        row = db.execute('SELECT * FROM assets WHERE id=?', (asset_id,)).fetchone()
        path = store._path(row)
    case.assertEqual(fetch()[:2], (200, expected))
    path.unlink()  # Only the synthetic fixture's original, saved as expected above.
    try:
        case.assertEqual(fetch()[0], 404)
        path.write_bytes(b'corrupt synthetic bytes')
        case.assertEqual(fetch()[0], 409, 'same identity must not serve changed bytes')
    finally:
        path.write_bytes(expected)
    case.assertEqual(fetch()[:2], (200, expected))
    case.assertEqual(AttachmentStore(directory).read(thread_id, asset_id)[0], metadata)
