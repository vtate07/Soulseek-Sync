"""Offline transport/OAuth contracts. All openers and Google modules are fake."""

import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request

import youtube_api as yt


class Response(io.BytesIO):
    status = 200


class Credentials:
    token = 'access-secret'
    expired = False

    def to_json(self):
        return json.dumps({'token': self.token, 'refresh_token': 'refresh-secret',
                           'token_uri': 'https://oauth2.googleapis.com/token'})


class YouTubeAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / 'private'
        self.network_guard = patch.object(yt.request.OpenerDirector, 'open',
                                         side_effect=AssertionError('Real HTTP forbidden'))
        self.network_guard.start()
        self.addCleanup(self.network_guard.stop)

    def opener(self, payload=None, effect=None):
        if effect is not None:
            return Mock(side_effect=effect)
        return Mock(return_value=Response(json.dumps(payload or {'items': []}).encode('utf-8')))

    def api(self, opener=None, **kwargs):
        return yt.YouTubeAPI(opener=opener or self.opener(), **kwargs)

    def http_error(self, status, reason='badRequest'):
        raw = json.dumps({'error': {'message': 'access-secret key-secret refresh-secret',
                                   'errors': [{'reason': reason}]}}).encode()
        return HTTPError('https://secret.invalid/?key=key-secret', status, 'key-secret',
                         {'Authorization': 'Bearer access-secret'}, io.BytesIO(raw))

    def google_modules(self, **modules):
        names = ('google', 'google.oauth2', 'google.oauth2.credentials', 'google.auth',
                 'google.auth.transport', 'google.auth.transport.requests',
                 'google_auth_oauthlib', 'google_auth_oauthlib.flow')
        result = {name: types.ModuleType(name) for name in names}
        for name, attrs in modules.items():
            result[name].__dict__.update(attrs)
        return patch.dict(sys.modules, result)

    def client(self, **updates):
        value = {'installed': {'client_id': 'client-id', 'client_secret': 'client-secret',
                              'auth_uri': 'https://accounts.google.com/o/oauth2/auth',
                              'token_uri': 'https://oauth2.googleapis.com/token'}}
        value['installed'].update(updates)
        file = Path(self.temp.name) / 'client.json'
        file.write_text(json.dumps(value), encoding='utf-8')
        return file

    def test_public_get_fixed_url_key_timeout_and_params(self):
        opener = self.opener({'items': [{'title': 'caf\u00e9'}]})
        result = self.api(opener, api_key='key-secret').get('search', {'q': 'a & b', 'part': 'snippet'})
        self.assertEqual(result['items'][0]['title'], 'caf\u00e9')
        req = opener.call_args.args[0]
        self.assertEqual(urlsplit(req.full_url).netloc, 'www.googleapis.com')
        self.assertEqual(urlsplit(req.full_url).path, '/youtube/v3/search')
        self.assertEqual(parse_qs(urlsplit(req.full_url).query)['key'], ['key-secret'])
        self.assertEqual(opener.call_args.kwargs, {'timeout': 20})
        self.assertIsNone(req.data)

    def test_post_oauth_utf8_no_key(self):
        opener = self.opener({'id': 'saved'})
        result = self.api(opener, api_key='key-secret', credentials=Credentials()).post(
            'playlists', {'snippet': {'title': 'caf\u00e9'}}, {'part': 'snippet'})
        self.assertEqual(result['id'], 'saved')
        req = opener.call_args.args[0]
        self.assertEqual(req.get_method(), 'POST')
        self.assertEqual(req.get_header('Authorization'), 'Bearer access-secret')
        self.assertNotIn('key-secret', req.full_url)
        self.assertIn('caf\u00e9'.encode('utf-8'), req.data)
        self.assertIn('application/json', req.get_header('Content-type'))

    def test_oauth_get_with_opener_object(self):
        opener = types.SimpleNamespace(open=self.opener({'id': 'channel'}))
        api = self.api(opener, credentials=Credentials())
        self.assertEqual(api.get('channels')['id'], 'channel')
        req = opener.open.call_args.args[0]
        self.assertEqual(req.get_header('Authorization'), 'Bearer access-secret')
        self.assertIsNone(req.data)

    def test_no_anonymous_or_key_only_writes(self):
        for key in (None, 'key-secret'):
            opener = self.opener()
            with self.assertRaises(yt.AuthorizationError):
                self.api(opener, api_key=key).post('playlistItems', {})
            opener.assert_not_called()
        with self.assertRaises(yt.AuthorizationError):
            self.api().get('videos')

    def test_delete_playlist_item_is_authenticated_and_accepts_empty_success_body(self):
        response = Response()
        response.status = 204
        opener = Mock(return_value=response)
        with self.assertRaises(yt.AuthorizationError):
            self.api(opener, api_key='key-secret').delete_playlist_item('playlist-item-id')
        opener.assert_not_called()
        result = self.api(opener, credentials=Credentials()).delete_playlist_item('playlist-item-id')
        req = opener.call_args.args[0]
        self.assertEqual(result, {})
        self.assertEqual(req.get_method(), 'DELETE')
        self.assertEqual(urlsplit(req.full_url).path, '/youtube/v3/playlistItems')
        self.assertEqual(parse_qs(urlsplit(req.full_url).query), {'id': ['playlist-item-id']})
        self.assertEqual(req.get_header('Authorization'), 'Bearer access-secret')

    def test_allowlist_and_methods_fail_before_network(self):
        opener = self.opener()
        api = self.api(opener, credentials=Credentials())
        for method in ('PUT', 'DELETE', 'PATCH', 'HEAD'):
            with self.assertRaises(ValueError):
                api.request(method, 'playlists')
        for resource in ('https://evil.invalid', '../videos', '/videos', 'videos?key=secret'):
            with self.assertRaises(ValueError):
                api.get(resource)
        opener.assert_not_called()

    def test_cancel_before_http(self):
        cancel = threading.Event()
        cancel.set()
        opener = self.opener()
        for method in ('GET', 'POST'):
            with self.assertRaises(yt.UpdaterCancelled):
                self.api(opener, credentials=Credentials(), cancel=cancel).request(method, 'playlists')
        opener.assert_not_called()

    def test_post_returns_id_even_if_cancel_set_during_http(self):
        cancel = threading.Event()

        def send(*args, **kwargs):
            cancel.set()
            return Response(b'{"id":"must-journal"}')

        api = self.api(Mock(side_effect=send), credentials=Credentials(), cancel=cancel)
        self.assertEqual(api.post('playlists', {})['id'], 'must-journal')

    def test_network_failure_uncertain_post_only_no_retry_no_secrets(self):
        for method in ('GET', 'POST'):
            for failure in (TimeoutError('key-secret'), URLError('access-secret'),
                            ConnectionResetError('refresh-secret')):
                opener = self.opener(effect=failure)
                with self.assertRaises(yt.YouTubeAPIError) as caught:
                    self.api(opener, credentials=Credentials()).request(method, 'playlists')
                self.assertEqual(caught.exception.uncertain, method == 'POST')
                self.assertNotIn('secret', str(caught.exception))
                opener.assert_called_once()

    def test_http_uncertain_classification_and_redaction(self):
        for method in ('GET', 'POST'):
            for status in (400, 404, 409, 500, 503):
                opener = self.opener(effect=self.http_error(status))
                with self.assertRaises(yt.YouTubeAPIError) as caught:
                    self.api(opener, credentials=Credentials()).request(method, 'playlists')
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(caught.exception.uncertain, method == 'POST' and status >= 500)
                self.assertNotIn('secret', str(caught.exception))
                self.assertNotIn('https:', str(caught.exception))
                opener.assert_called_once()

    def test_quota_and_rate_signals_are_known_failures(self):
        for reason, status in (('quotaExceeded', 403), ('dailyLimitExceeded', 403),
                               ('rateLimitExceeded', 403), ('userRateLimitExceeded', 403),
                               ('RESOURCE_EXHAUSTED', 429), ('', 429)):
            with self.assertRaises(yt.QuotaError) as caught:
                self.api(self.opener(effect=self.http_error(status, reason)),
                         credentials=Credentials()).post('playlists', {})
            self.assertFalse(caught.exception.uncertain)
            self.assertTrue(caught.exception.reason)

    def test_auth_errors_and_unknown_reason_redacted(self):
        for status in (401, 403):
            with self.assertRaises(yt.AuthorizationError) as caught:
                self.api(self.opener(effect=self.http_error(status, 'access-secret')),
                         credentials=Credentials()).get('channels')
            self.assertNotIn('secret', caught.exception.reason)
            self.assertFalse(caught.exception.uncertain)

    def test_response_size_bound(self):
        response = Mock()
        response.status = 200
        response.read.return_value = b'x' * (yt.MAX_RESPONSE + 1)
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with self.assertRaises(yt.YouTubeAPIError):
            self.api(Mock(return_value=response), api_key='key').get('videos')
        response.read.assert_called_once_with(yt.MAX_RESPONSE + 1)

    def test_invalid_json_and_nonobject_are_safe(self):
        for raw in (b'invalid access-secret', b'[]', b'\xff'):
            with self.assertRaises(yt.YouTubeAPIError) as caught:
                self.api(Mock(return_value=Response(raw)), credentials=Credentials()).post('playlists', {})
            self.assertTrue(caught.exception.uncertain)
            self.assertNotIn('secret', str(caught.exception))

    def test_redirect_blocks_crosshost_downgrade_and_post(self):
        handler = yt._NoUnsafeRedirect()
        req = Request(yt.API_BASE + 'playlists', headers={'Authorization': 'Bearer access-secret'})
        for url in ('https://evil.invalid/path', 'http://www.googleapis.com/path',
                    'https://www.googleapis.com@evil.invalid/path'):
            with self.assertRaises(HTTPError) as caught:
                handler.redirect_request(req, None, 302, '', {}, url)
            caught.exception.close()
        post = Request(req.full_url, data=b'{}', method='POST')
        with self.assertRaises(HTTPError) as caught:
            handler.redirect_request(post, None, 307, '', {}, req.full_url)
        caught.exception.close()

    def test_settings_missing_does_not_create_files_and_filters_private_fields(self):
        self.assertEqual(yt.load_settings(self.root), {'api_key': '', 'client_file': ''})
        self.assertFalse(self.root.exists())
        yt.save_settings(self.root, 'key', Path('desktop.json'))
        settings = json.loads((self.root / 'settings.json').read_text())
        settings['credentials'] = {'token': 'secret'}
        settings['client_secret'] = 'secret'
        (self.root / 'settings.json').write_text(json.dumps(settings))
        self.assertEqual(yt.load_settings(self.root), {'api_key': 'key', 'client_file': 'desktop.json'})

    @unittest.skipUnless(os.name == 'posix', 'POSIX permission bits')
    def test_private_atomic_settings_and_token_permissions(self):
        yt.save_settings(self.root, 'key', '')
        self.root.chmod(0o755)
        yt.save_settings(self.root, 'next', '')
        yt._persist_credentials(Credentials(), self.root / 'token.json')
        self.assertEqual(self.root.stat().st_mode & 0o777, 0o700)
        for name in ('settings.json', 'token.json'):
            self.assertEqual((self.root / name).stat().st_mode & 0o777, 0o600)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ['settings.json', 'token.json'])

    def test_atomic_failure_preserves_settings_and_cleans_temporary(self):
        yt.save_settings(self.root, 'original', '')
        with patch.object(yt.os, 'replace', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                yt.save_settings(self.root, 'new', '')
        self.assertEqual(yt.load_settings(self.root)['api_key'], 'original')
        self.assertEqual(len(list(self.root.iterdir())), 1)

    def test_load_credentials_optional_and_fake_google_loading(self):
        self.assertIsNone(yt.load_credentials(self.root))
        yt._persist_credentials(Credentials(), self.root / 'token.json')
        cls = Mock()
        cls.from_authorized_user_info.return_value = Credentials()
        with self.google_modules(**{'google.oauth2.credentials': {'Credentials': cls}}):
            self.assertIsInstance(yt.load_credentials(self.root), Credentials)
        self.assertEqual(cls.from_authorized_user_info.call_args.kwargs, {'scopes': yt.SCOPES})

    def test_create_public_api_when_optional_google_missing(self):
        yt.save_settings(self.root, 'key', '')
        yt._persist_credentials(Credentials(), self.root / 'token.json')
        with patch.dict(sys.modules, {'google.oauth2.credentials': None}):
            with self.assertRaisesRegex(ImportError, 'python -m pip install google-auth-oauthlib'):
                yt.load_credentials(self.root)
            api = yt.create_api(self.root, opener=self.opener())
        self.assertEqual(api.api_key, 'key')
        self.assertIsNone(api.credentials)
        api.get('videos')
        with self.assertRaises(yt.AuthorizationError):
            api.post('playlists', {})

    def test_refresh_uses_timeout_and_persists_token(self):
        credentials = Credentials()
        credentials.expired = True
        transport = Mock()

        def refresh(sender):
            sender(url='https://oauth2.googleapis.com/token', timeout=900)
            credentials.token = 'new-token'
            credentials.expired = False

        credentials.refresh = Mock(side_effect=refresh)
        with self.google_modules(**{'google.auth.transport.requests': {'Request': Mock(return_value=transport)}}):
            self.api(credentials=credentials, token_file=self.root / 'token.json').get('channels')
        self.assertEqual(transport.call_args.kwargs['timeout'], 20)
        self.assertEqual(json.loads((self.root / 'token.json').read_text())['token'], 'new-token')

    def test_refresh_failure_is_sanitized_and_never_writes(self):
        credentials = Credentials()
        credentials.refresh = Mock(side_effect=RuntimeError('refresh-secret'))
        with self.google_modules(**{'google.auth.transport.requests': {'Request': Mock()}}):
            with self.assertRaises(yt.AuthorizationError) as caught:
                yt.refresh_credentials(credentials, self.root / 'token.json')
        self.assertNotIn('secret', str(caught.exception))
        self.assertFalse(self.root.exists())

    def test_authorize_explicit_flow_arguments_and_private_persistence(self):
        factory = Mock()
        factory.from_client_config.return_value.run_local_server.return_value = Credentials()
        with self.google_modules(**{'google_auth_oauthlib.flow': {'InstalledAppFlow': factory}}):
            yt.authorize(self.root, self.client())
        self.assertEqual(factory.from_client_config.call_args.kwargs,
                         {'scopes': yt.SCOPES, 'autogenerate_code_verifier': True})
        factory.from_client_config.return_value.run_local_server.assert_called_once_with(
            host='127.0.0.1', port=0, timeout_seconds=180, open_browser=True,
            access_type='offline', prompt='consent', authorization_prompt_message='')
        self.assertTrue((self.root / 'token.json').exists())

    def test_cancel_after_flow_does_not_persist(self):
        cancel = threading.Event()
        factory = Mock()

        def flow(**kwargs):
            cancel.set()
            return Credentials()

        factory.from_client_config.return_value.run_local_server.side_effect = flow
        with self.google_modules(**{'google_auth_oauthlib.flow': {'InstalledAppFlow': factory}}):
            with self.assertRaises(yt.UpdaterCancelled):
                yt.authorize(self.root, self.client(), cancel=cancel)
        self.assertFalse(self.root.exists())

    def test_desktop_endpoint_validation_precedes_flow(self):
        factory = Mock()
        with self.google_modules(**{'google_auth_oauthlib.flow': {'InstalledAppFlow': factory}}):
            for endpoint in ('https://evil.invalid/token', 'http://oauth2.googleapis.com/token',
                             'https://oauth2.googleapis.com.evil/token',
                             'https://user@oauth2.googleapis.com/token'):
                with self.assertRaises(yt.AuthorizationError):
                    yt.authorize(self.root, self.client(token_uri=endpoint))
            with self.assertRaises(yt.AuthorizationError):
                yt.authorize(self.root, self.client(auth_uri='https://evil.invalid/auth'))
            client = self.client()
            client.write_text(json.dumps({'web': {'client_id': 'not-desktop'}}))
            with self.assertRaises(yt.AuthorizationError):
                yt.authorize(self.root, client)
        factory.from_client_config.assert_not_called()
        self.assertFalse(self.root.exists())


if __name__ == '__main__':
    unittest.main()
