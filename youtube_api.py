"""Official YouTube API transport and opt-in desktop OAuth support.

Importing this module performs no I/O and requires only the standard library.
"""

from http.client import HTTPException
import json
import os
from pathlib import Path
import tempfile
from urllib import error, parse, request


API_BASE = 'https://www.googleapis.com/youtube/v3/'
SCOPES = ['https://www.googleapis.com/auth/youtube.force-ssl']
MAX_RESPONSE = 10 * 1024 * 1024
RESOURCES = frozenset(('playlists', 'playlistItems', 'videos', 'search', 'channels'))
INSTALL_HELP = ('Google OAuth is missing from the app environment. Run the app launcher to install '
                'the optional dependency automatically, or install it inside the project .venv with '
                '.venv/bin/python -m pip install -r requirements-youtube.txt. '
                'Direct installation: python -m pip install google-auth-oauthlib')


class YouTubeAPIError(Exception):
    def __init__(self, message, status=None, reason='', uncertain=False):
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.uncertain = uncertain


class QuotaError(YouTubeAPIError):
    pass


class AuthorizationError(YouTubeAPIError):
    pass


class UpdaterCancelled(YouTubeAPIError):
    pass


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise UpdaterCancelled('YouTube operation cancelled')


def _private_json(path, value):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == 'posix':
        path.parent.chmod(0o700)
    fd, temporary = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            json.dump(value, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json(path):
    with Path(path).open('rb') as stream:
        raw = stream.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError('Credential/settings file exceeds the 1 MB limit')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('Expected a JSON object')
    return value


def load_settings(data_dir):
    """Return only the API key and desktop client path, never token contents."""
    try:
        settings = _read_json(Path(data_dir) / 'settings.json')
    except FileNotFoundError:
        settings = {}
    return {key: settings.get(key, '') if isinstance(settings.get(key, ''), str) else ''
            for key in ('api_key', 'client_file')}


def save_settings(data_dir, api_key, client_file):
    _private_json(Path(data_dir) / 'settings.json',
                  {'api_key': str(api_key or ''), 'client_file': str(client_file or '')})


def _credentials_class():
    try:
        from google.oauth2.credentials import Credentials
    except ImportError:
        raise ImportError(INSTALL_HELP) from None
    return Credentials


def _valid_endpoint(value, hosts):
    try:
        url = parse.urlsplit(value)
        return (url.scheme == 'https' and url.hostname in hosts and
                url.port in (None, 443) and not url.username and not url.password and
                not url.fragment and not url.query)
    except (ValueError, TypeError, AttributeError):
        return False


def load_credentials(data_dir):
    token_file = Path(data_dir) / 'token.json'
    if not token_file.exists():
        return None
    info = _read_json(token_file)
    if not _valid_endpoint(info.get('token_uri'),
                           {'oauth2.googleapis.com', 'accounts.google.com', 'www.googleapis.com'}):
        raise AuthorizationError('Stored OAuth token has an invalid Google token endpoint')
    return _credentials_class().from_authorized_user_info(info, scopes=SCOPES)


def _persist_credentials(credentials, token_file):
    if token_file is not None:
        _private_json(token_file, json.loads(credentials.to_json()))


def refresh_credentials(credentials, token_file=None):
    """Refresh explicitly supplied credentials, optionally persisting the result."""
    try:
        from google.auth.transport.requests import Request
    except ImportError:
        raise ImportError(INSTALL_HELP) from None
    transport = Request()

    def bounded_request(*args, **kwargs):
        kwargs['timeout'] = 20
        return transport(*args, **kwargs)

    try:
        credentials.refresh(bounded_request)
    except Exception:
        raise AuthorizationError('Google OAuth refresh failed; authorize again') from None
    _persist_credentials(credentials, token_file)
    return credentials


def authorize(data_dir, client_file, cancel=None):
    """Explicitly launch the Google installed-app flow, never a browser-cookie flow."""
    _check_cancel(cancel)
    try:
        config = _read_json(client_file)
    except (OSError, ValueError):
        raise AuthorizationError('Cannot read desktop OAuth client JSON') from None
    installed = config.get('installed')
    if (not isinstance(installed, dict) or 'web' in config or
            not installed.get('client_id') or not installed.get('client_secret') or
            not _valid_endpoint(installed.get('auth_uri'), {'accounts.google.com'}) or
            not _valid_endpoint(installed.get('token_uri'),
                                {'oauth2.googleapis.com', 'accounts.google.com', 'www.googleapis.com'})):
        raise AuthorizationError('Use a Desktop OAuth client with Google authorization endpoints')
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        raise ImportError(INSTALL_HELP) from None
    try:
        flow = InstalledAppFlow.from_client_config(
            config, scopes=SCOPES, autogenerate_code_verifier=True)
        credentials = flow.run_local_server(host='127.0.0.1', port=0,
                                            timeout_seconds=180, open_browser=True, access_type='offline',
                                            prompt='consent', authorization_prompt_message='')
    except Exception:
        raise AuthorizationError('Google desktop authorization failed') from None
    _check_cancel(cancel)
    _persist_credentials(credentials, Path(data_dir) / 'token.json')
    return credentials


class _NoUnsafeRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        destination = parse.urlsplit(newurl)
        if (destination.scheme != 'https' or destination.netloc != 'www.googleapis.com' or
                req.get_method() != 'GET'):
            raise error.HTTPError(req.full_url, code, 'Redirect blocked', headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class YouTubeAPI:
    def __init__(self, api_key=None, credentials=None, token_file=None, cancel=None, opener=None):
        self.api_key = api_key
        self.credentials = credentials
        self.token_file = token_file
        self.cancel = cancel
        self.opener = opener if opener is not None else request.build_opener(_NoUnsafeRedirect())

    def get(self, resource, params=None):
        return self.request('GET', resource, params=params)

    def post(self, resource, body, params=None):
        return self.request('POST', resource, body=body, params=params)

    def delete_playlist_item(self, item_id):
        return self.request('DELETE', 'playlistItems', params={'id': item_id})

    def request(self, method, resource, body=None, params=None):
        _check_cancel(self.cancel)
        method = method.upper()
        if method not in ('GET', 'POST', 'DELETE'):
            raise ValueError('Unsupported YouTube API method')
        if resource not in RESOURCES:
            raise ValueError('Unsupported YouTube API resource')
        if method == 'POST' and resource not in ('playlists', 'playlistItems'):
            raise ValueError('Writes are restricted to playlists and playlist items')
        if method == 'DELETE' and (resource != 'playlistItems' or not (params or {}).get('id')):
            raise ValueError('Only specific playlist items can be deleted')
        credentials = self.credentials
        if method != 'GET' and credentials is None:
            raise AuthorizationError('OAuth authorization is required to write YouTube playlists')
        headers = {'Accept': 'application/json'}
        query = dict(params or {})
        # The key is supplied only from configuration, not caller-controlled params.
        query.pop('key', None)
        query.pop('access_token', None)
        if credentials is not None:
            if getattr(credentials, 'expired', False):
                refresh_credentials(credentials, self.token_file)
            token = getattr(credentials, 'token', None)
            if not token:
                raise AuthorizationError('OAuth credentials have no access token; authorize again')
            headers['Authorization'] = 'Bearer ' + token
        elif self.api_key:
            query['key'] = self.api_key
        else:
            raise AuthorizationError('A YouTube API key or OAuth authorization is required')
        data = None
        if method == 'POST':
            data = json.dumps(body, ensure_ascii=False).encode('utf-8')
            headers['Content-Type'] = 'application/json; charset=utf-8'
        url = API_BASE + resource
        if query:
            url += '?' + parse.urlencode(query, doseq=True)
        req = request.Request(url, data=data, headers=headers, method=method)
        _check_cancel(self.cancel)
        try:
            open_request = self.opener if callable(self.opener) else self.opener.open
            with open_request(req, timeout=20) as response:
                raw = response.read(MAX_RESPONSE + 1)
                status = getattr(response, 'status', 200)
        except error.HTTPError as exc:
            try:
                raw = exc.read(MAX_RESPONSE + 1)
            except Exception:
                raw = b''
            finally:
                exc.close()
            self._http_error(exc.code, raw, method)
        except (OSError, EOFError, HTTPException):
            raise YouTubeAPIError('YouTube network request failed',
                                  uncertain=method != 'GET') from None
        if status >= 400:
            self._http_error(status, raw, method)
        if len(raw) > MAX_RESPONSE:
            raise YouTubeAPIError('YouTube response exceeded the 10 MB limit', status=status,
                                  uncertain=method != 'GET')
        if method == 'DELETE' and status == 204:
            return {}
        try:
            result = json.loads(raw.decode('utf-8'))
            if not isinstance(result, dict):
                raise ValueError()
        except (ValueError, UnicodeError):
            raise YouTubeAPIError('YouTube returned invalid JSON', status=status,
                                  uncertain=method != 'GET') from None
        # Never check cancellation here: callers must first journal returned write IDs.
        return result

    @staticmethod
    def _http_error(status, raw, method):
        reasons = []
        try:
            payload = json.loads(raw.decode('utf-8'))['error']
            reasons = [item.get('reason', '') for item in payload.get('errors', [])
                       if isinstance(item, dict)]
            reasons.append(payload.get('status', ''))
        except (ValueError, UnicodeError, KeyError, TypeError, AttributeError):
            pass
        # Never propagate server text, URLs or arbitrary reason values containing secrets.
        quota = ('quotaExceeded', 'dailyLimitExceeded', 'dailyLimitExceededUnreg',
                 'rateLimitExceeded', 'userRateLimitExceeded', 'RESOURCE_EXHAUSTED')
        reason = next((item for item in reasons if item in quota), '')
        if reason or status == 429:
            raise QuotaError('YouTube quota or rate limit exceeded', status=status,
                             reason=reason or 'rateLimitExceeded',
                             uncertain=method != 'GET' and status >= 500) from None
        if status in (401, 403):
            raise AuthorizationError('YouTube authorization was rejected', status=status,
                                     reason='authorizationRequired') from None
        if status == 400 and 'manualSortRequired' in reasons:
            raise YouTubeAPIError('Set the source playlist ordering to Manual on YouTube before replacing tracks',
                                  status=status, reason='manualSortRequired') from None
        raise YouTubeAPIError('YouTube API request failed (HTTP %s)' % status,
                              status=status, uncertain=method != 'GET' and (status >= 500 or status == 408)) from None


def create_api(data_dir, cancel=None, opener=None):
    settings = load_settings(data_dir)
    try:
        credentials = load_credentials(data_dir)
    except ImportError:
        credentials = None
    return YouTubeAPI(api_key=settings['api_key'], credentials=credentials,
                      token_file=Path(data_dir) / 'token.json', cancel=cancel, opener=opener)
