"""Notification routes with synthetic sessions and an in-memory database only."""
import ast
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask, jsonify, request, session
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError


app = Flask(__name__)
app.config.update(SQLALCHEMY_DATABASE_URI='sqlite://', TESTING=True, SECRET_KEY='synthetic')
db = SQLAlchemy(app)
modules = Path(__file__).parent / 'src/app'
for filename, names in [('030_db_app_setup.py', {'_utc_aware'}),
                        ('040_models.py', {'Notification', 'NotificationDismissal'})]:
    path = modules / filename
    tree = ast.parse(path.read_text())
    tree.body = [node for node in tree.body if getattr(node, 'name', None) in names]
    exec(compile(tree, str(path), 'exec'), globals())


def _current_session_user():
    if session.get('logged_in_user_id'):
        return SimpleNamespace(id=session['logged_in_user_id'], login_count=session['count'])


def admin_required(fn):
    return fn


limiter = Mock()
limiter.limit.return_value = admin_required
admin_rate_limit = None
csrf = SimpleNamespace(exempt=admin_required)
for filename in ('245_admin_notifications.py', '250_notifications_prompts_docs.py'):
    path = modules / filename
    exec(compile(path.read_text(), str(path), 'exec'), globals())


class NotificationTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        with app.app_context():
            db.create_all()
        _notifications_changed()

    def tearDown(self):
        with app.app_context():
            db.drop_all()

    def banner(self, trigger='always', **kwargs):
        with app.app_context():
            row = Notification(message='Hello', display_trigger=trigger, **kwargs)
            db.session.add(row)
            db.session.commit()
            return row.id

    def login(self, count=1, uid=1):
        with self.client.session_transaction() as state:
            guest = state.get('user_id')
            registered = state.get('just_registered')
            state.clear()
            state.update(logged_in_user_id=uid, just_logged_in=True, count=count,
                         user_id=guest, just_registered=registered)

    def active(self, site='same-origin'):
        response = self.client.get('/api/notifications/active', headers={'Sec-Fetch-Site': site})
        self.assertEqual(response.status_code, 200)
        return {item['id']: item for item in response.json}

    def dismiss(self, nid):
        return self.client.post(f'/api/notifications/{nid}/dismiss')

    def test_commit_failure_does_not_hide_first_login(self):
        nid = self.banner('first_login')
        self.login()
        self.assertIn(nid, self.active())
        for failure in (RuntimeError('synthetic'), IntegrityError(None, None, Exception())):
            with patch.object(db.session, 'commit', side_effect=failure):
                response = self.dismiss(nid)
            self.assertEqual(response.status_code, 500)
            self.assertIn('no-store', response.headers['Cache-Control'])
            self.assertFalse(response.json.get('success'))
            self.assertIn(nid, self.active())
        self.assertTrue(self.dismiss(nid).json['success'])
        self.assertTrue(self.dismiss(nid).json['success'])
        self.assertFalse(self.active())

    def test_failed_guest_dismissal_leaves_no_session_state(self):
        nid = self.banner()
        with patch.object(db.session, 'commit', side_effect=RuntimeError('synthetic')):
            self.assertEqual(self.dismiss(nid).status_code, 500)
        with self.client.session_transaction() as state:
            self.assertNotIn('user_id', state)
            self.assertNotIn('_session_notif_dismissed', state)
        self.assertIn(nid, self.active())

    def test_duplicate_race_success_requires_matching_row(self):
        nid = self.banner()
        self.login()
        commit = db.session.commit

        def race():
            db.session.rollback()
            db.session.add(NotificationDismissal(notification_id=nid, user_id=1))
            commit()
            raise IntegrityError(None, None, Exception())

        with patch.object(db.session, 'commit', side_effect=race):
            self.assertTrue(self.dismiss(nid).json['success'])
        self.assertFalse(self.active())

    def test_guest_dismissal_does_not_apply_to_other_accounts(self):
        nid = self.banner()
        self.assertTrue(self.dismiss(nid).json['success'])
        self.assertFalse(self.active())
        self.login()
        self.assertIn(nid, self.active())
        self.assertTrue(self.dismiss(nid).json['success'])
        self.login(2)
        self.assertFalse(self.active())
        self.login(uid=2)
        self.assertIn(nid, self.active())

    def test_login_banners_only_dismiss_for_this_login(self):
        ids = {self.banner(t) for t in ('every_login', 'once_login')}
        self.assertFalse(self.active())
        for nid in ids:
            self.assertEqual(self.dismiss(nid).status_code, 401)
        self.login()
        self.assertEqual(set(self.active()), ids)
        for nid in ids:
            self.assertTrue(self.dismiss(nid).json['success'])
        self.assertFalse(self.active())
        self.login(2)
        self.assertEqual(set(self.active()), ids)
        with app.app_context():
            self.assertEqual(NotificationDismissal.query.count(), 0)

    def test_one_shot_flags_survive_anonymous_fetch_and_stale_negative_cache(self):
        ids = {self.banner(t) for t in ('on_register', 'first_login')}
        with self.client.session_transaction() as state:
            state['just_registered'] = '1'
        self.assertFalse(self.active())
        self.login()
        self.active('cross-site')
        with self.client.session_transaction() as state:
            self.assertTrue(state['just_registered'] and state['just_logged_in'])
        with patch.dict(_notif_live, state=(time.monotonic(), False)):
            self.assertEqual(set(self.active()), ids)
        self.assertEqual(set(self.active()), ids)
        self.login(2)
        self.assertFalse(self.active())

    def test_registration_belongs_to_the_registered_account(self):
        self.banner('on_register')
        first = self.banner('first_login')
        with self.client.session_transaction() as state:
            state['just_registered'] = '1'
        self.login(uid=2)
        self.assertEqual(set(self.active()), {first})

    def test_stale_registration_flag_cannot_target_returning_account(self):
        self.banner('on_register')
        with self.client.session_transaction() as state:
            state['just_registered'] = '1'
        self.login(3)
        self.assertFalse(self.active())
        nid = self.banner('first_login')
        self.assertEqual(self.dismiss(nid).status_code, 404)

    def test_expiry_uses_utc_and_inactive_or_expired_cannot_be_dismissed(self):
        now = datetime.now(timezone.utc)
        future = (now + timedelta(days=1)).replace(microsecond=0)
        response = self.client.post('/admin/api/notifications', json={
            'message': 'Hello', 'expires_at': future.astimezone(timezone(timedelta(hours=9))).isoformat()})
        self.assertEqual(response.status_code, 201)
        nid = response.json['id']
        self.assertEqual(response.json['expires_at'], future.isoformat())
        self.assertEqual(self.client.get('/admin/api/notifications').json[0]['expires_at'], future.isoformat())
        for invalid in (False, [], 0):
            self.assertEqual(self.client.put(f'/admin/api/notifications/{nid}',
                                             json={'expires_at': invalid}).status_code, 400)
        for other in (self.banner(expires_at=now), self.banner(is_active=False)):
            self.assertEqual(self.dismiss(other).status_code, 404)
        self.assertEqual(self.active()[nid]['expires_at'], future.isoformat())
        cleared = self.client.put(f'/admin/api/notifications/{nid}', json={'expires_at': None})
        self.assertIsNone(cleared.json['expires_at'])
