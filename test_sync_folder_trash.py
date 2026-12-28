"""Folder sync guards: in-memory SQLite and isolated Flask routes only."""
import ast
import hashlib
import unittest
from types import SimpleNamespace

from ios.test_backup_scope import PARTS, isolated_app


class SyncFolderTrash(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app, cls.db, cls.api = isolated_app()
        ns = cls.api.apiv1_sync_folder_trash.__globals__
        path = next(PARTS.glob('170_*.py'))
        tree = ast.parse(path.read_text())
        tree.body = [item for item in tree.body if isinstance(item, ast.FunctionDef) and item.name in {
            '_collect_descendant_folder_ids', '_bfs_folder_ids', '_user_folders_in_trash_state',
            'trash_folder_recursive', '_clear_file_folder_link_key'}]
        exec(compile(tree, str(path), 'exec'), ns)
        device = SimpleNamespace(id='desktop', platform='linux', lock_enabled=False)
        ns.update(_MAX_FOLDER_TREE_NODES=1000, _acquire_user_lifecycle_lock=lambda uid: None,
                  _release_lifecycle_lock=lambda lock: None, get_shared_ancestor_info=lambda fid: None,
                  _request_device_auth=lambda: (device, SimpleNamespace(id=1), None),
                  _touch_device_last_seen=lambda device: None)

    def setUp(self):
        ctx = self.app.app_context()
        ctx.push()
        self.addCleanup(ctx.pop)
        self.db.drop_all()
        self.db.create_all()
        self.client = self.app.test_client()
        self.db.session.add_all([self.api.User(id=1, username='test', password_hash=''),
                                 self.api.Folder(id=1, user_id=1, name='target', change_seq=0)])
        self.db.session.commit()

    def add_file(self, fid, parent, seq):
        self.db.session.add(self.api.File(id=fid, registered_user_id=1, user_id='test', folder_id=parent,
                                          is_temp_upload=False,
                                          orig_name=fid, filename=fid, management_token=fid, change_seq=seq))
        self.db.session.commit()

    def trash(self, body, route='trash-checked'):
        return self.client.post('/apiv1/sync/folders/1/' + route, json=body)

    def test_require_both_guards_even_for_seq_zero(self):
        caps = self.client.get('/apiv1/sync/capabilities').json
        for capability in ('guarded_folder_trash', 'require_version', 'deferred_sha256', 'async_complete'):
            self.assertTrue(caps[capability])
        for body in ({'if_seq': 0}, {'if_subtree': 'empty'}, {'if_seq': 0, 'if_subtree': None},
                     {'if_seq': 0, 'if_subtree': 'invalid'}, {'if_seq': False, 'if_subtree': 'empty'}):
            self.assertEqual(self.trash(body).status_code, 400, body)
        self.assertEqual(self.trash({'if_seq': 1, 'if_subtree': 'empty'}).status_code, 412)
        self.assertEqual(self.trash({'if_seq': 0, 'if_subtree': 'empty'}).status_code, 200)

    def test_duplicate_cleanup_rejects_new_file_but_manual_trash_stays_recursive(self):
        self.add_file('late', 1, 8)
        response = self.trash({'if_seq': 0, 'if_subtree': 'empty'})
        self.assertEqual(response.status_code, 412)
        self.assertEqual(response.json['code'], 'precondition_failed')
        self.assertFalse(response.json['current']['is_trashed'])
        self.assertEqual(self.trash({'if_seq': 0}, 'trash').status_code, 412)
        self.assertFalse(self.api.File.query.one().is_trashed)
        self.assertEqual(self.trash({}, 'trash').status_code, 200)
        self.assertTrue(self.api.File.query.one().is_trashed)

    def test_legacy_empty_guard_covers_items_outside_the_drive_feed(self):
        self.add_file('late', 1, 8)
        self.api.File.query.one().is_temp_upload = True
        self.db.session.commit()
        self.assertEqual(self.trash({'if_empty': 'yes'}, 'trash').status_code, 400)
        self.assertEqual(self.trash({'if_empty': True}, 'trash').status_code, 412)
        self.assertFalse(self.api.File.query.one().is_trashed)

    def test_nested_changes_invalidate_snapshot_without_bumping_root(self):
        self.db.session.add(self.api.Folder(id=2, user_id=1, name='nested', parent_id=1, change_seq=3))
        self.add_file('old', 2, 4)
        guard = {'if_seq': 0, 'if_subtree': hashlib.sha256(b'file:old:2:4\nfolder:2:1:3\n').hexdigest()}
        self.assertEqual(self.trash({'if_seq': 0, 'if_subtree': 'empty'}).status_code, 412)
        self.add_file('late', 2, 5)
        self.assertEqual(self.trash(guard).status_code, 412)
        self.assertFalse(any(f.is_trashed for f in self.api.File.query.all()))
        self.db.session.get(self.api.File, 'late').is_trashed = True
        self.db.session.get(self.api.File, 'old').change_seq = 6
        self.db.session.commit()
        self.assertEqual(self.trash(guard).status_code, 412)
        guard['if_subtree'] = hashlib.sha256(b'file:old:2:6\nfolder:2:1:3\n').hexdigest()
        self.assertEqual(self.trash(guard).status_code, 200)
        self.assertTrue(all(f.is_trashed for f in self.api.Folder.query.all()))
        self.assertEqual(self.db.session.get(self.api.File, 'old').trashed_by_device_id, 'desktop')
