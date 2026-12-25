"""
device_spoofer.py
Device header spoofer for discord.py-self 2.4.0
Patches HTTPClient.request + HTTPClient.ws_connect to inject a coherent
client identity on every REST call and gateway upgrade.

One identity source: versions.resolve() gives the live Discord desktop
version, Electron, Chromium and build number; identify_properties() turns
that into the exact field set sent in X-Super-Properties and gateway IDENTIFY.

Usage:
    spoofer = HeaderSpoofer(token=client.http.token, profile='desktop')
    spoofer.patch()

    spoofer.set_profile('android')   # switch profile live
    spoofer.rotate_session()    # new installation ID
"""

import base64
import json
import re
import time
import uuid
from typing import Optional, Dict, Any


_BUILD_CACHE:      Optional[int] = None
_BUILD_CACHE_TIME: float         = 0.0
_BUILD_TTL     = 3600
_BUILD_FALLBACK = 700817
_DEFAULT_PROFILE = 'desktop'


def _fetch_build_number() -> int:
    global _BUILD_CACHE, _BUILD_CACHE_TIME
    now = time.time()
    if _BUILD_CACHE and now - _BUILD_CACHE_TIME < _BUILD_TTL:
        return _BUILD_CACHE
    try:
        from core import versions as _versions

        _BUILD_CACHE = _versions.build_number()
    except Exception:
        _BUILD_CACHE = _BUILD_FALLBACK
    _BUILD_CACHE_TIME = now
    return _BUILD_CACHE


def _ua_for(profile: dict) -> str:
    """Profile UA with the live desktop Electron / Chrome version applied."""
    try:
        from core import versions as _versions

        return _versions.ua_for_profile(profile)
    except Exception:
        return profile.get('ua', '')


def _profiles_base():
    return {
        'desktop': {
            'os':              'Windows',
            'browser':         'Discord Client',
            'device':          '',
            'os_version':      '10.0.26100',
            'ua':              '',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'pc': {
            'os':              'Windows',
            'browser':         'Discord Client',
            'device':          '',
            'os_version':      '10.0.26100',
            'ua':              '',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'mac': {
            'os':              'Mac OS X',
            'browser':         'Discord Client',
            'device':          '',
            'os_version':      '10.15.7',
            'ua':              '',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'ios': {
            'os':              'iOS',
            'browser':         'Discord iOS',
            'device':          'iPhone14,3',
            'os_version':      '17.5',
            'ua':              'Discord/346.0 CFNetwork/1496.0.7 Darwin/23.5.0',
            'browser_version': '346.0',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'android': {
            'os':              'Android',
            'browser':         'Discord Android',
            'device':          'Android',
            'os_version':      '13',
            'ua':              'Discord-Android/253 (Android 13; Pixel 7)',
            'browser_version': '253',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'web': {
            'os':              'Windows',
            'browser':         'Chrome',
            'device':          '',
            'os_version':      '10',
            'ua':              'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'firefox': {
            # Firefox web session: for tokens authenticated from Firefox, so
            # REST + gateway identity matches the source browser instead of
            # tripping Discord's session/source mismatch check.
            'os':              'Windows',
            'browser':         'Firefox',
            'device':          '',
            'os_version':      '10',
            'ua':              '',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'xbox': {
            'os':              'Console',
            'browser':         'Discord Embedded',
            'device':          'Xbox Series X',
            'os_version':      '',
            'ua':              'Mozilla/5.0 (Windows NT 10.0; Win64; x64; Xbox; Xbox Series X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/46.0.2486.0 Safari/537.36 Edge/13.10586',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'playstation': {
            'os':              'Console',
            'browser':         'Discord Embedded',
            'device':          'PlayStation 5',
            'os_version':      '',
            'ua':              'Mozilla/5.0 (PlayStation 5 3.11) AppleWebKit/605.1.15 (KHTML, like Gecko)',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
        'vr': {
            # despise PCVR/Windows variant: os=Windows, browser=Discord VR,
            # UA=DiscordVR/1.0.0 (Windows 10.0.22631), impersonate chrome approx.
            'os':              'Windows',
            'browser':         'Discord VR',
            'device':          'Discord VR',
            'os_version':      '10.0.22631',
            'ua':              'DiscordVR/1.0.0 (Windows 10.0.22631)',
            'browser_version': '1.0.0',
            'locale':          'en-US',
            'timezone':        'America/New_York',
            'release_channel': 'stable',
        },
    }


_PROFILES = _profiles_base()


def profile_for(name: str = 'desktop') -> dict:
    """Enriched profile with live desktop/Electron/Chrome fields filled in."""
    name = (name or 'desktop').lower().strip()
    if name not in _PROFILES:
        name = 'desktop'
    base = dict(_PROFILES[name])
    try:
        from core import versions as _versions

        return _versions.enrich_profile(name, base)
    except Exception:
        return base


def profile_ua(name: str = 'desktop') -> str:
    return profile_for(name).get('ua', '')


def identify_properties(name: str = 'desktop') -> dict:
    """Full property set shared by X-Super-Properties and gateway IDENTIFY.

    Desktop gets the modern Electron identity fields Discord's own client
    sends (client_version, Electron/Chromium browser_version, native build,
    OS architecture/SDK, launch + heartbeat ids, mod flags, app state).
    """
    name = (name or 'desktop').lower().strip()
    p = profile_for(name)
    props = {
        'os':                       p.get('os', 'Windows'),
        'browser':                  p.get('browser', 'Discord Client'),
        'device':                   p.get('device', ''),
        'system_locale':            p.get('locale', 'en-US'),
        'browser_user_agent':       p.get('ua', ''),
        'browser_version':          _browser_version_for(p),
        'os_version':               p.get('os_version', ''),
        'referrer':                 '',
        'referring_domain':         '',
        'referrer_current':         '',
        'referring_domain_current': '',
        'release_channel':          p.get('release_channel', 'stable'),
        'client_build_number':      _fetch_build_number(),
        'client_event_source':      None,
    }
    if p.get('browser') == 'Discord Client':
        try:
            from core import versions as _versions
        except Exception:
            _versions = None
        props.update({
            'client_version':           p.get('client_version') or (_versions.desktop_version() if _versions else ''),
            'native_build_number':      p.get('native_build_number') or (_versions.native_build_number() if _versions else 0),
            'os_arch':                  p.get('os_arch', 'x64'),
            'app_arch':                 p.get('app_arch', 'x64'),
            'os_sdk_version':           p.get('os_sdk_version', ''),
            'launch_signature':         _versions.launch_signature() if _versions else str(uuid.uuid4()),
            'client_launch_id':         _versions.client_launch_id() if _versions else str(uuid.uuid4()),
            'client_heartbeat_session_id': _versions.heartbeat_session_id() if _versions else str(uuid.uuid4()),
            'has_client_mods':          False,
            'client_app_state':         'focused',
        })
    return props


def _browser_version_for(p: dict) -> str:
    if p.get('browser') == 'Discord Client':
        try:
            from core import versions as _versions

            return _versions.electron_version()
        except Exception:
            return p.get('browser_version') or ''
    ua = p.get('ua', '') or ''
    match = re.search(r'Chrome/([0-9.]+)', ua)
    if match and 'Discord Client' not in (p.get('browser') or ''):
        return match.group(1)
    ff = re.search(r'Firefox/([0-9.]+)', ua)
    if ff:
        return ff.group(1)
    return p.get('browser_version') or ''


def build_xsp(name: str = 'desktop') -> str:
    props = identify_properties(name)
    return base64.b64encode(
        json.dumps(props, separators=(',', ':')).encode()
    ).decode()


def client_hints(name: str = 'desktop') -> dict:
    """Sec-CH-UA family matching the active UA.

    Only Chromium clients send these; consoles/mobile native clients do not.
    """
    name = (name or 'desktop').lower().strip()
    p = profile_for(name)
    ua = p.get('ua', '') or ''
    if 'Chrome/' not in ua and p.get('browser') != 'Discord Client':
        return {}
    if p.get('browser') == 'Discord Client':
        try:
            from core import versions as _versions

            major = _versions.desktop_chrome_major()
        except Exception:
            match = re.search(r'Chrome/(\d+)', ua)
            major = match.group(1) if match else '152'
        brands = f'"Chromium";v="{major}", "Not=A?Brand";v="24"'
    else:
        match = re.search(r'Chrome/(\d+)', ua)
        major = match.group(1) if match else '120'
        brands = (
            f'"Chromium";v="{major}", "Google Chrome";v="{major}", '
            '"Not=A?Brand";v="24"'
        )
    platform_hint = {
        'Windows': '"Windows"',
        'Mac OS X': '"macOS"',
        'iOS': '"iOS"',
        'Android': '"Android"',
    }.get(p.get('os', 'Windows'), '"Windows"')
    return {
        'Sec-Ch-Ua': brands,
        'Sec-Ch-Ua-Mobile': '?1' if name in ('ios', 'android') else '?0',
        'Sec-Ch-Ua-Platform': platform_hint,
    }


def _base_headers(name: str, installation_id: Optional[str] = None,
                  content_type: Optional[str] = 'application/json',
                  *, include_encoding: bool = False) -> Dict[str, str]:
    name = (name or 'desktop').lower().strip()
    if name not in _PROFILES:
        name = 'desktop'
    p = profile_for(name)
    h = {
        'User-Agent':          p.get('ua', ''),
        'Accept':              '*/*',
        'Accept-Language':     f"{p.get('locale', 'en-US')},en;q=0.9",
        'Priority':            'u=1, i',
        'Origin':              'https://discord.com',
        'Referer':             'https://discord.com/channels/@me',
        'Sec-Fetch-Dest':      'empty',
        'Sec-Fetch-Mode':      'cors',
        'Sec-Fetch-Site':      'same-origin',
        'X-Debug-Options':     'bugReporterEnabled',
        'X-Discord-Locale':    p.get('locale', 'en-US'),
        'X-Discord-Timezone':  p.get('timezone', 'America/New_York'),
        'X-Super-Properties':  build_xsp(name),
    }
    if include_encoding:
        h['Accept-Encoding'] = 'gzip, deflate, br, zstd'
    if installation_id:
        h['X-Installation-ID'] = installation_id
    h.update(client_hints(name))
    if content_type:
        h['Content-Type'] = content_type
    return h


def request_headers(name: str = 'desktop', installation_id: Optional[str] = None,
                    content_type: Optional[str] = 'application/json',
                    *, include_fingerprint: bool = True,
                    include_encoding: bool = True) -> Dict[str, str]:
    """REST header set for curl_cffi/async API transport."""
    h = _base_headers(
        name, installation_id, content_type, include_encoding=include_encoding
    )
    if include_fingerprint:
        try:
            from core.fingerprint import get_cached as _get_cached

            fp_value, cookies = _get_cached()
            if fp_value:
                h['X-Fingerprint'] = fp_value
            if cookies:
                h['Cookie'] = cookies
        except Exception:
            pass
    return h


def gateway_headers(name: str = 'desktop') -> Dict[str, str]:
    """Gateway websocket upgrade headers matching the REST identity.

    Cookies are deliberately omitted (real clients send them on REST only).
    """
    name = (name or 'desktop').lower().strip()
    if name not in _PROFILES:
        name = 'desktop'
    p = profile_for(name)
    h = {
        'User-Agent':          p.get('ua', ''),
        'Origin':              'https://discord.com',
        'Accept-Language':     f"{p.get('locale', 'en-US')},en;q=0.9",
        'Cache-Control':       'no-cache',
        'Pragma':              'no-cache',
        'Priority':            'u=1, i',
        'Sec-Fetch-Dest':      'empty',
        'Sec-Fetch-Mode':      'cors',
        'Sec-Fetch-Site':      'same-origin',
    }
    h.update(client_hints(name))
    return h


def fingerprint_headers(name: str = 'desktop') -> Dict[str, str]:
    """Headers for GET /experiments — same identity, no auth/cookies."""
    name = (name or 'desktop').lower().strip()
    if name not in _PROFILES:
        name = 'desktop'
    p = profile_for(name)
    h = {
        'User-Agent':          p.get('ua', ''),
        'Accept':              '*/*',
        'Accept-Language':     f"{p.get('locale', 'en-US')},en;q=0.9",
        'Accept-Encoding':     'gzip, deflate, br, zstd',
        'Priority':            'u=1, i',
        'Origin':              'https://discord.com',
        'Referer':             'https://discord.com/',
        'Sec-Fetch-Dest':      'empty',
        'Sec-Fetch-Mode':      'cors',
        'Sec-Fetch-Site':      'same-origin',
    }
    h.update(client_hints(name))
    return h


class HeaderSpoofer:

    def __init__(self, token: str, profile: str = 'desktop'):
        self.token            = token
        self._profile_name    = (profile or 'desktop').lower().strip()
        if self._profile_name not in _PROFILES:
            self._profile_name = 'desktop'
        self._profile         = profile_for(self._profile_name)
        self._installation_id = self._load_or_make_installation_id(self._profile_name)
        self._build_number    = _fetch_build_number()
        self._patched         = False
        self._original_request = None
        self._original_ws_connect = None

    @staticmethod
    def _installation_path():
        try:
            from core import store

            return store.DATA_DIR / 'installation_ids.json'
        except Exception:
            return None

    def _load_or_make_installation_id(self, profile: str) -> str:
        """Stable per profile across restarts, like a real client install.

        A fresh uuid on every boot would make the same account look like a
        brand-new installation each launch.
        """
        path = self._installation_path()
        ids = {}
        if path is not None:
            try:
                from core import store

                data = store.load_json(path, {})
                if isinstance(data, dict):
                    ids = data
            except Exception:
                ids = {}
        value = ids.get(profile)
        if not isinstance(value, str) or not value:
            value = str(uuid.uuid4())
            ids[profile] = value
            self._save_installation_ids(ids)
        return value

    def _save_installation_ids(self, ids: dict):
        path = self._installation_path()
        if path is None:
            return
        try:
            from core import store

            store.save_json(path, ids)
        except Exception:
            pass

    def _store_installation_id(self):
        path = self._installation_path()
        if path is None:
            return
        try:
            from core import store

            ids = store.load_json(path, {})
            if not isinstance(ids, dict):
                ids = {}
            ids[self._profile_name] = self._installation_id
            store.save_json(path, ids)
        except Exception:
            pass

    def set_profile(self, profile: str):
        profile = (profile or 'desktop').lower().strip()
        if profile not in _PROFILES:
            profile = 'desktop'
        changed = profile != self._profile_name
        self._profile_name = profile
        self._profile      = profile_for(profile)
        self._installation_id = self._load_or_make_installation_id(profile)
        self._build_number = _fetch_build_number()
        if changed:
            try:
                from core import fingerprint as _fp

                reset = getattr(_fp, 'reset', None)
                if callable(reset):
                    reset()
            except Exception:
                pass

    def rotate_session(self):
        self._installation_id = str(uuid.uuid4())
        self._store_installation_id()

    def refresh_build_number(self) -> int:
        global _BUILD_CACHE, _BUILD_CACHE_TIME
        _BUILD_CACHE      = None
        _BUILD_CACHE_TIME = 0.0
        self._build_number = _fetch_build_number()
        return self._build_number

    def _browser_version(self, p: dict) -> str:
        """A desktop client reports its Electron version; Chromium web reports
        its Chrome version; native mobile/VR/console profiles keep the pinned
        version."""
        try:
            return _browser_version_for(p)
        except Exception:
            return p.get('browser_version') or ''

    def _build_xsp(self) -> str:
        self._build_number = _fetch_build_number()
        return build_xsp(self._profile_name)

    def get_headers(self, content_type: Optional[str] = 'application/json') -> Dict[str, str]:
        # aiohttp picks codecs it can decode; don't advertise zstd here.
        return request_headers(
            self._profile_name,
            self._installation_id,
            content_type,
            include_fingerprint=True,
            include_encoding=False,
        )

    def patch(self):
        if self._patched:
            return

        # discord.py 1.7.3's HTTPClient.request OVERWRITES kwargs['headers']
        # (kwargs['headers'] = headers), so pre-injecting is discarded.
        # Wrap the inner aiohttp session call per-request to merge ours last.
        # ws_connect builds its own minimal headers (only User-Agent), so the
        # gateway upgrade handshake is patched too and carries the same
        # coherent identity.
        try:
            from discord.http import HTTPClient
            # idempotent: a second cog load / hot-reload must not double-wrap
            if getattr(HTTPClient.request, "_despise_patched", False):
                print(f"[*] Device spoofer already patched (profile {self._profile_name})")
                self._patched = True
                return
            _spoofer  = self
            _original = HTTPClient.request
            _original_ws = HTTPClient.ws_connect
            self._original_request = _original
            self._original_ws_connect = _original_ws

            async def _patched_request(http_self, route, *, files=None, form=None, **kwargs):
                # Keep the /experiments fingerprint + cookies warm so REST
                # calls carry X-Fingerprint/Cookie like a real client. Cached
                # for an hour; fail-soft when offline.
                try:
                    from core import fingerprint as _fp

                    await _fp.refresh()
                except Exception:
                    pass
                # session is created on login; may be None at cog init
                sess = getattr(http_self, "_HTTPClient__session", None)
                if sess is None:
                    return await _original(http_self, route, files=files, form=form, **kwargs)
                orig_sess_req = sess.request

                def _merging_request(method, url, **skw):
                    # aiohttp ClientSession.request is sync-returning a
                    # _RequestContextManager, NOT a coroutine — must stay sync
                    # or `async with` breaks (TypeError: coroutine ...).
                    try:
                        ct = None
                        if 'data' in skw and isinstance(skw.get('headers', {}), dict):
                            h = {k.lower(): v for k, v in skw['headers'].items()}
                            if h.get('content-type', '').startswith('application/json'):
                                ct = 'application/json'
                        injected = _spoofer.get_headers(content_type=ct)
                        base = dict(skw.pop('headers', {}) or {})
                        base.update(injected)  # ours wins (UA + XSP + hints)
                        skw['headers'] = base
                    except Exception:
                        pass
                    return orig_sess_req(method, url, **skw)

                sess.request = _merging_request
                try:
                    return await _original(http_self, route, files=files, form=form, **kwargs)
                finally:
                    # restore to avoid stacking wrappers on every call
                    try:
                        if getattr(http_self, "_HTTPClient__session", None) is sess:
                            sess.request = orig_sess_req
                    except Exception:
                        pass

            async def _patched_ws_connect(http_self, url, *, compress=0):
                # HTTPClient.ws_connect takes no headers kwarg: it builds a
                # minimal dict (User-Agent only) and calls the private
                # session.ws_connect. Wrap that call so the upgrade handshake
                # carries the same coherent identity as REST.
                sess = getattr(http_self, "_HTTPClient__session", None)
                if sess is None:
                    return await _original_ws(http_self, url, compress=compress)
                orig_sess_ws = sess.ws_connect

                def _merging_ws_connect(target, **skw):
                    try:
                        h = dict(skw.pop('headers', None) or {})
                        h.update(gateway_headers(_spoofer._profile_name))
                        skw['headers'] = h
                    except Exception:
                        pass
                    return orig_sess_ws(target, **skw)

                sess.ws_connect = _merging_ws_connect
                try:
                    return await _original_ws(http_self, url, compress=compress)
                finally:
                    try:
                        if getattr(http_self, "_HTTPClient__session", None) is sess:
                            sess.ws_connect = orig_sess_ws
                    except Exception:
                        pass

            HTTPClient.request = _patched_request
            HTTPClient.request._despise_patched = True
            HTTPClient.ws_connect = _patched_ws_connect
            HTTPClient.ws_connect._despise_patched = True
            print(f"[*] Device spoofer patched HTTP + gateway for {self._profile_name}")
        except Exception as e:
            print(f"[!] Device spoofer HTTP patch error: {e}")

        self._patched = True

    def unpatch(self):
        try:
            from discord.http import HTTPClient
            original = getattr(self, "_original_request", None)
            if original is not None:
                HTTPClient.request = original
            original_ws = getattr(self, "_original_ws_connect", None)
            if original_ws is not None:
                HTTPClient.ws_connect = original_ws
            try:
                if getattr(HTTPClient.request, "_despise_patched", False):
                    delattr(HTTPClient.request, "_despise_patched")
            except Exception:
                pass
            try:
                if getattr(HTTPClient.ws_connect, "_despise_patched", False):
                    delattr(HTTPClient.ws_connect, "_despise_patched")
            except Exception:
                pass
            self._patched = False
        except Exception:
            pass
