"""Note API fixtures: in-memory SQLite, fake storage, no application bootstrap."""
import ast
import hashlib
import json
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from flask import Flask, jsonify, request
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.mysql import LONGTEXT


app = Flask(__name__)
app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', TESTING=True)
db = SQLAlchemy(app)


class User(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    storage_limit_gb = db.Column(db.Float, default=1)

    def get_storage_used(self):
        return sum(n.size for n in Note.query.all()) + sum(v.size for v in NoteVersion.query.all())


def load_definitions(filename, names):
    path = Path(__file__).parent / 'src/app' / filename
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if getattr(node, 'name', '') in names]
    exec(compile(tree, str(path), 'exec'), globals())


load_definitions('040_models.py', {'Note', 'Notebook', 'NoteVersion'})
load_definitions('090_helpers_names_payloads.py', {'_note_content_checksum'})


def login_required(fn):
    return fn


limiter = Mock()
limiter.limit.return_value = login_required
file_ops_rate_limit = None
_acquire_note_rewrite_lock = _acquire_user_quota_lock = _acquire_user_lifecycle_lock = Mock()
_release_note_rewrite_lock = _release_user_quota_lock = _release_lifecycle_lock = Mock()
_refresh_quota_snapshot = _purge_staged_locals_with_note_locks = Mock()
_lock_live_notebook_for_placement = Mock(return_value=True)
_request_content_length_exceeds = Mock(return_value=False)
_note_payload_delete_key = _utc_aware = lambda value: value
module = Path(__file__).parent / 'src/app/360_notes.py'
exec(compile(module.read_text(), str(module), 'exec'))


class EditorTest(unittest.TestCase):
    def setUp(self):
        global storage, session
        storage = Mock()
        storage.read_note.return_value = 'current'
        storage.reconcile_note_to_local.return_value = None
        session = {'logged_in_user_id': 1}
        ctx = app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        db.create_all()
        self.addCleanup(db.drop_all)
        self.user = User(id=1)
        self.note = Note(id='n', user_id=1, encrypted_note_key='key', note_key_nonce='nonce',
                         size=7, content_version=2, content_checksum=_note_content_checksum('current'),
                         encrypted_search_text='index', search_text_nonce='nonce')
        db.session.add_all([self.user, self.note])
        db.session.commit()

    def save(self, force=True):
        data = dict(encrypted_content='old', content_nonce='nonce', expected_content_version=2,
                    force_version=force)
        with app.test_request_context('/notes/api/notes/n', method='PUT', json=data):
            return notes_update_note('n')

    def assert_refused(self, status):
        response, code = self.save()
        self.assertEqual(code, status, response.json)
        self.assertEqual(self.note.content_version, 2)
        self.assertEqual(self.note.encrypted_search_text, 'index')
        self.assertEqual(NoteVersion.query.count(), 0)
        storage.rollback_staged_note.assert_called_once()
        storage.finalize_staged_note.assert_not_called()

    def test_restore_refuses_quota_even_when_replacement_is_smaller(self):
        self.user.storage_limit_gb = 9 / (1024 ** 3)
        db.session.commit()
        self.assert_refused(413)
        storage.read_note.assert_not_called()
        response = self.save(force=False)
        self.assertTrue(response.json['success'])
        self.assertFalse(response.json['version_saved'])

    def test_restore_refuses_oversize_history(self):
        self.note.size = NOTES_VERSION_MAX_BYTES + 1
        db.session.commit()
        self.assert_refused(413)
        storage.read_note.assert_not_called()

    def test_restore_refuses_unreadable_or_wrong_current_payload(self):
        for payload in (None, 'corrupt'):
            with self.subTest(payload=payload):
                storage.reset_mock()
                storage.read_note.return_value = payload
                self.assert_refused(422)

    def test_restore_refuses_failed_snapshot_insert(self):
        with patch.object(db.session, 'add', side_effect=RuntimeError('insert failed')), patch('builtins.print'):
            self.assert_refused(422)

    def test_force_bypasses_throttle_and_retains_replaced_body(self):
        db.session.add(NoteVersion(note_id='n', user_id=1, encrypted_content='old', size=3,
                                   created_at=self.note.updated_at))
        db.session.commit()
        response = self.save()
        self.assertTrue(response.json['version_saved'])
        self.assertEqual(response.json['content_version'], 3)
        self.assertEqual(self.note.content_version, 3)
        self.assertEqual(NoteVersion.query.order_by(NoteVersion.id.desc()).first().encrypted_content, 'current')
        storage.finalize_staged_note.assert_called_once()

    def test_search_text_has_its_own_version(self):
        with app.test_request_context('/notes/api/search-text'):
            self.assertEqual(notes_list_search_text().json['notes'], [dict(id='n', encrypted_search_text='index',
                                                                         search_text_nonce='nonce', content_version=2)])

    def test_trash_lists_notebook_and_permanent_delete_purges_its_history(self):
        nb = Notebook(id=8, user_id=1, encrypted_name='name', name_nonce='nonce', encrypted_name_key='key',
                      name_key_nonce='nonce', is_trashed=True)
        self.note.notebook = nb
        self.note.is_trashed = True
        db.session.add_all([nb, NoteVersion(note_id='n', user_id=1, encrypted_content='old', size=3)])
        db.session.commit()
        with app.test_request_context('/notes/api/trash'):
            note, notebook = notes_list_trash().json['items']
            self.assertTrue(note['is_trashed'])
            self.assertEqual(notebook['encrypted_name'], 'name')
        with app.test_request_context('/notes/api/notebooks/8?permanent=true', method='DELETE'), patch('builtins.print'):
            self.assertTrue(notes_delete_notebook(8).json['success'])
        self.assertEqual(Notebook.query.count(), 0)
        self.assertEqual(Note.query.count(), 0)
        self.assertEqual(NoteVersion.query.count(), 0)


if __name__ == '__main__':
    unittest.main()
