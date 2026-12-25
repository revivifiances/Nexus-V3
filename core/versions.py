"""Live client version numbers: Discord build, web Chrome and desktop Electron.

Why this exists
---------------
Discord keeps a list of an account's sessions and compares what a connection
claims to be against it. A hardcoded 2023-era identity (build 456245 next to a
Chrome/124 UA, or a payload missing fields a real client always sends) is a
mismatch it can act on by revoking the session: REST starts answering 401 and
the gateway closes IDENTIFY with 4004.

So nothing version-like is hardcoded any more except the offline fallbacks
below. Values are resolved at boot, cached on disk for a day, and every fetch
fails soft so an offline boot still produces a coherent identity.

Sources:
  build number     -> discord.com/login HTML -> hashed /assets/*.js chunks
  Chrome major     -> Google's public versionhistory API (no key needed)
  desktop version  -> cordapi.dolfi.es properties endpoint (version, Electron,
                      build), with the Discord installer redirect as fallback
"""

import json
import re
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed

from core import store

TTL = 86400          # a resolved value is trusted for a day
RETRY = 3600         # an unresolved value is retried hourly, not every boot
CACHE_NAME = "client_versions.json"
FETCH_TIMEOUT = 8
SCAN_BUDGET = 20     # hard cap for the asset-chunk scan
SCAN_WORKERS = 24

# Updated offline fallbacks (live values checked 2026-12). Real values are
# still fetched + cached for a day; this only covers a fully offline boot.
FALLBACK_BUILD = 700817
FALLBACK_CHROME = "160"
FALLBACK_FIREFOX = "147.0"

# Official Discord Windows desktop identity (discord 1.0.9275 era).
FALLBACK_DESKTOP = {
    "client_version": "1.0.9275",
    "electron_version": "44.13.2",
    "chromium_version": "152.0.7977.169",
    "native_build_number": 101989,
    "os_version": "10.0.26100",
    "os_sdk_version": "26100",
}

# Electron major -> Chromium version bundled with it. Used when the desktop
# endpoint reports an Electron version without an explicit Chromium version.
ELECTRON_CHROMIUM = {
    44: "152.0.7977.169",
    43: "150.0.7871.46",
    42: "148.0.7778.280",
    41: "146.0.0.0",
    40: "144.0.0.0",
    39: "142.0.0.0",
    38: "140.0.0.0",
    37: "138.0.7204.251",
    36: "136.0.0.0",
    35: "134.0.0.0",
    34: "132.0.0.0",
    33: "130.0.6723.191",
    32: "128.0.0.0",
}

# Known native shell build numbers keyed by desktop client version.
NATIVE_BUILDS = {
    "1.0.9275": 101989,
}

# Client-mod detection bits in the desktop launch_signature UUID (JQuery,
# BetterDiscord, Vencord, Replugged, ...). Cleared on every generated launch.
_LAUNCH_MOD_MASK = 0x00801010081008002081004001000800

_DESKTOP_PROPS_URL = "https://cordapi.dolfi.es/api/v2/properties/windows"
_INSTALLER_URL = (
    "https://discord.com/api/downloads/distributions/app/installers/latest"
    "?arch=x64&channel=stable&platform=win"
)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

_resolved = None

# Per-process desktop session identifiers. A real Electron client generates
# these once per launch; REST X-Super-Properties and gateway IDENTIFY must
# carry the same values or the two connections describe different launches.
_launch_signature = None
_client_launch_id = None
_heartbeat_session_id = None
_heartbeat_at = 0.0
_HEARTBEAT_ROTATE = 1800.0


def _cache_path():
    return store.DATA_DIR / CACHE_NAME


def _get_text(url, timeout=FETCH_TIMEOUT):
    req = urllib.request.Request(url, headers={"User-Agent": _UA})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _scan_chunk(path):
    try:
        js = _get_text("https://discord.com" + path)
    except Exception:
        return None
    match = re.search(r'"?buildNumber"?\s*:\s*"?(\d{5,7})"?', js)
    return int(match.group(1)) if match else None


def _fetch_build_number():
    html = _get_text("https://discord.com/login")
    chunks = re.findall(r'<script[^>]+src="(/assets/[^"]+\.js)"', html)
    if not chunks:
        return None

    pool = ThreadPoolExecutor(max_workers=SCAN_WORKERS)
    try:
        futures = [pool.submit(_scan_chunk, path) for path in chunks]
        try:
            for future in as_completed(futures, timeout=SCAN_BUDGET):
                try:
                    value = future.result()
                except Exception:
                    continue
                if value:
                    return value
        except TimeoutError:
            pass
        return None
    finally:
        pool.shutdown(wait=False)


def _fetch_chrome_major():
    data = json.loads(
        _get_text(
            "https://versionhistory.googleapis.com/v1/chrome/platforms/"
            "win64/channels/stable/versions"
        )
    )
    return data["versions"][0]["version"].split(".")[0]


def _fetch_firefox_version():
    data = json.loads(
        _get_text("https://product-details.mozilla.org/1.0/firefox_versions.json")
    )
    value = str(data.get("LATEST_FIREFOX_VERSION") or "").strip()
    return value or None


def _chromium_for_electron(electron_version):
    try:
        major = int(str(electron_version).split(".")[0])
    except (TypeError, ValueError):
        return FALLBACK_DESKTOP["chromium_version"]
    return ELECTRON_CHROMIUM.get(major, FALLBACK_DESKTOP["chromium_version"])


def _fetch_desktop():
    """Resolve the current Windows desktop client identity.

    Primary source is the live properties service (version, Electron, build).
    If it is unavailable, Discord's own installer redirect still names the
    current desktop version; Electron is mapped from the known release table
    or the offline fallback.
    """
    version = electron = build = None
    try:
        payload = json.loads(_get_text(_DESKTOP_PROPS_URL))
        client = (payload or {}).get("client") or {}
        version = str(client.get("version") or "").strip() or None
        electron = str(client.get("electron_version") or "").strip() or None
        raw_build = client.get("build_number")
        if isinstance(raw_build, int) and raw_build > 1000:
            build = raw_build
    except Exception:
        pass

    if not version:
        try:
            req = urllib.request.Request(_INSTALLER_URL, headers={"User-Agent": _UA})
            with urllib.request.urlopen(req, timeout=FETCH_TIMEOUT) as resp:
                final = resp.geturl()
            match = re.search(r"/(\d+\.\d+\.\d+)/", final)
            if match:
                version = match.group(1)
        except Exception:
            pass

    if not version:
        return None
    if not electron:
        electron = FALLBACK_DESKTOP["electron_version"]
    return {
        "client_version": version,
        "electron_version": electron,
        "chromium_version": _chromium_for_electron(electron),
        "native_build_number": NATIVE_BUILDS.get(version, FALLBACK_DESKTOP["native_build_number"]),
        "build_number": build,
    }


def _fetch_all():
    out = {"build_number": None, "chrome_major": None, "firefox_version": None,
           "desktop": None}
    with ThreadPoolExecutor(max_workers=4) as pool:
        build = pool.submit(_fetch_build_number)
        chrome = pool.submit(_fetch_chrome_major)
        firefox = pool.submit(_fetch_firefox_version)
        desktop = pool.submit(_fetch_desktop)
        try:
            out["build_number"] = build.result(timeout=SCAN_BUDGET + 2)
        except Exception:
            pass
        try:
            out["chrome_major"] = chrome.result(timeout=FETCH_TIMEOUT + 2)
        except Exception:
            pass
        try:
            out["firefox_version"] = firefox.result(timeout=FETCH_TIMEOUT + 2)
        except Exception:
            pass
        try:
            out["desktop"] = desktop.result(timeout=FETCH_TIMEOUT + 4)
        except Exception:
            pass
    return out


def _load():
    try:
        data = store.load_json(_cache_path(), {})
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _save(build, chrome, desktop=None, firefox=None):
    try:
        payload = {
            "build_number": build,
            "chrome_major": chrome,
            "fetched": time.time(),
        }
        if isinstance(desktop, dict):
            payload["desktop"] = desktop
        if firefox:
            payload["firefox_version"] = firefox
        store.save_json(_cache_path(), payload)
    except Exception:
        pass


def _desktop_defaults():
    return dict(FALLBACK_DESKTOP)


def resolve(force=False):
    """Return the resolved client version bundle.

    Keys: build_number, chrome_major, live, desktop_version, electron_version,
    chromium_version, chromium_major, native_build_number, os_version,
    os_sdk_version, release_channel.
    """
    global _resolved
    if _resolved is not None and not force:
        return _resolved

    cached = {} if force else _load()
    build = cached.get("build_number")
    chrome = cached.get("chrome_major")
    firefox = cached.get("firefox_version")
    desktop = cached.get("desktop") if isinstance(cached.get("desktop"), dict) else None
    try:
        age = time.time() - float(cached.get("fetched") or 0)
    except (TypeError, ValueError):
        age = float("inf")

    complete = bool(build and chrome and firefox and desktop)
    stale = force or age > TTL or (not complete and age > RETRY)
    if stale:
        try:
            fresh = _fetch_all()
        except Exception:
            fresh = {}
        build = fresh.get("build_number") or build
        chrome = fresh.get("chrome_major") or chrome
        firefox = fresh.get("firefox_version") or firefox
        fresh_desktop = fresh.get("desktop")
        if isinstance(fresh_desktop, dict):
            desktop = fresh_desktop
        _save(build, chrome, desktop, firefox)

    desktop = desktop or {}
    client_version = str(desktop.get("client_version") or FALLBACK_DESKTOP["client_version"])
    electron = str(desktop.get("electron_version") or FALLBACK_DESKTOP["electron_version"])
    chromium = str(
        desktop.get("chromium_version")
        or _chromium_for_electron(electron)
        or FALLBACK_DESKTOP["chromium_version"]
    )
    native = desktop.get("native_build_number") or NATIVE_BUILDS.get(
        client_version, FALLBACK_DESKTOP["native_build_number"]
    )
    resolved_build = int(build or desktop.get("build_number") or FALLBACK_BUILD)

    _resolved = {
        "build_number": resolved_build,
        "chrome_major": str(chrome) if chrome else FALLBACK_CHROME,
        "firefox_version": str(firefox) if firefox else FALLBACK_FIREFOX,
        "live": bool(build or desktop.get("build_number")),
        "desktop_version": client_version,
        "electron_version": electron,
        "chromium_version": chromium,
        "chromium_major": chromium.split(".")[0],
        "native_build_number": int(native),
        "os_version": FALLBACK_DESKTOP["os_version"],
        "os_sdk_version": FALLBACK_DESKTOP["os_sdk_version"],
        "release_channel": str(desktop.get("release_channel") or "stable"),
    }
    return _resolved


def _resolved_or_default():
    return resolve()


def build_number():
    return _resolved_or_default()["build_number"]


def chrome_major():
    return _resolved_or_default()["chrome_major"]


def firefox_version():
    return _resolved_or_default().get("firefox_version") or FALLBACK_FIREFOX


def desktop_version():
    return _resolved_or_default().get("desktop_version") or FALLBACK_DESKTOP["client_version"]


def electron_version():
    return _resolved_or_default().get("electron_version") or FALLBACK_DESKTOP["electron_version"]


def chromium_version():
    return _resolved_or_default().get("chromium_version") or FALLBACK_DESKTOP["chromium_version"]


def native_build_number():
    return _resolved_or_default().get("native_build_number") or FALLBACK_DESKTOP["native_build_number"]


def desktop_chrome_major():
    return chromium_version().split(".")[0]


def desktop_ua():
    """Discord desktop CA pattern: discord/<version> Chrome/<electron chromium>
    Electron/<version> Safari/537.36."""
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) discord/{desktop_version()} "
        f"Chrome/{chromium_version()} Electron/{electron_version()} "
        "Safari/537.36"
    )


def mac_desktop_ua():
    return (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        f"(KHTML, like Gecko) discord/{desktop_version()} "
        f"Chrome/{chromium_version()} Electron/{electron_version()} "
        "Safari/537.36"
    )


def firefox_ua():
    """Windows Firefox UA matching the live Firefox release."""
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:"
        f"{firefox_version()}) Gecko/20100101 Firefox/{firefox_version()}"
    )


def modernize_ua(ua):
    """Rewrite the Chrome version inside a Chromium UA to the live major.

    The UA, the Sec-CH-UA hints and client_build_number all describe one
    browser; leaving Chrome/124 in place while claiming today's build number
    is a contradiction the server can see. Desktop Electron UAs are already
    built from the desktop identity and are left untouched.
    """
    if not ua or "Chrome/" not in ua:
        return ua
    if "discord/" in ua or "Electron/" in ua:
        return ua
    major = chrome_major()
    return re.sub(r"Chrome/\d+[0-9.]*", f"Chrome/{major}.0.0.0", ua)


def ua_for_profile(profile):
    """Coherent UA for a profile dict (desktop gets the Electron pattern)."""
    if not isinstance(profile, dict):
        return desktop_ua()
    browser = profile.get("browser", "")
    os_name = profile.get("os", "")
    raw = profile.get("ua") or profile.get("browser_user_agent") or ""
    if browser == "Discord Client":
        if os_name == "Mac OS X":
            return mac_desktop_ua()
        return desktop_ua()
    if browser == "Firefox" or "Firefox/" in raw:
        return firefox_ua()
    return modernize_ua(raw)


def enrich_profile(name, profile):
    """Fill in everything derived from the resolved live versions.

    Pure dict merge: callers keep their profile shape and gain the fields
    needed for X-Super-Properties, gateway IDENTIFY and REST headers.
    """
    name = (name or "desktop").lower().strip()
    p = dict(profile or {})
    if name in ("desktop", "pc", "mac") or p.get("browser") == "Discord Client":
        resolved = _resolved_or_default()
        mac = p.get("os") == "Mac OS X"
        p["ua"] = mac_desktop_ua() if mac else desktop_ua()
        p["browser_version"] = electron_version()
        p["client_version"] = desktop_version()
        p["electron_version"] = electron_version()
        p["chromium_version"] = chromium_version()
        p["native_build_number"] = native_build_number()
        p["os_version"] = "10.15.7" if mac else (resolved.get("os_version") or FALLBACK_DESKTOP["os_version"])
        p["os_arch"] = "x64"
        p["app_arch"] = "x64"
        p["os_sdk_version"] = "" if mac else (resolved.get("os_sdk_version") or FALLBACK_DESKTOP["os_sdk_version"])
        p["release_channel"] = p.get("release_channel") or resolved.get("release_channel") or "stable"
        return p

    p["ua"] = ua_for_profile(p)
    if p.get("browser") == "Chrome" or "Chrome/" in p["ua"]:
        match = re.search(r"Chrome/([0-9.]+)", p["ua"])
        if match:
            p["browser_version"] = match.group(1)
    elif p.get("browser") == "Firefox" or "Firefox/" in p["ua"]:
        match = re.search(r"Firefox/([0-9.]+)", p["ua"])
        if match:
            p["browser_version"] = match.group(1)
    return p


def browser_version_for(p):
    """Version that belongs in browser_version for an enriched profile."""
    if p.get("browser") == "Discord Client":
        return electron_version()
    ua = p.get("ua", "")
    match = re.search(r"Chrome/([0-9.]+)", ua or "")
    if match:
        return match.group(1)
    ff = re.search(r"Firefox/([0-9.]+)", ua or "")
    if ff:
        return ff.group(1)
    return p.get("browser_version") or ""


def _new_launch_signature():
    raw = uuid.uuid4().int & ~_LAUNCH_MOD_MASK
    return str(uuid.UUID(int=raw & ~(0xF << 76) | (4 << 76)))


def launch_signature():
    global _launch_signature
    if not _launch_signature:
        _launch_signature = _new_launch_signature()
    return _launch_signature


def client_launch_id():
    global _client_launch_id
    if not _client_launch_id:
        _client_launch_id = str(uuid.uuid4())
    return _client_launch_id


def heartbeat_session_id():
    global _heartbeat_session_id, _heartbeat_at
    now = time.monotonic()
    if not _heartbeat_session_id or now - _heartbeat_at >= _HEARTBEAT_ROTATE:
        _heartbeat_session_id = str(uuid.uuid4())
        _heartbeat_at = now
    return _heartbeat_session_id


def reset_session_ids():
    """Force fresh launch identifiers (used when a new desktop session starts)."""
    global _launch_signature, _client_launch_id, _heartbeat_session_id, _heartbeat_at
    _launch_signature = None
    _client_launch_id = None
    _heartbeat_session_id = None
    _heartbeat_at = 0.0


def tls_impersonate(profile="desktop"):
    """Pick the curl_cffi impersonation closest to the claimed Chrome major.

    curl_cffi ships a fixed set of handshake profiles; using the newest one at
    or below the version claimed in the UA keeps the TLS fingerprint and the
    headers describing the same browser instead of e.g. Chrome/152 headers on
    a Chrome/120 handshake.
    """
    try:
        from curl_cffi.requests import BrowserType

        values = {b.value for b in BrowserType}
    except Exception:
        return "chrome120"

    profile = (profile or "desktop").lower()
    if profile in ("firefox", "ff") or profile.startswith("firefox"):
        ff = sorted(
            (int(v[len("firefox"):]), v)
            for v in values
            if v.startswith("firefox") and v[len("firefox"):].isdigit()
        )
        if ff:
            try:
                major = int(str(firefox_version()).split(".")[0])
            except (TypeError, ValueError):
                major = 0
            below = [v for n, v in ff if n <= major]
            return below[-1] if below else ff[-1][1]
        return "firefox147"
    if profile == "ios":
        ios = sorted(v for v in values if v.startswith("safari") and v.endswith("_ios"))
        if ios:
            return ios[-1]
    if profile == "android":
        android = sorted(
            (int(v[6:].split("_")[0]), v)
            for v in values
            if v.startswith("chrome") and v.endswith("_android") and v[6:].split("_")[0].isdigit()
        )
        if android:
            try:
                major = int(chrome_major())
            except Exception:
                major = 0
            below = [v for n, v in android if n <= major]
            return below[-1] if below else android[-1][1]

    want = chrome_major()
    if profile in ("desktop", "pc", "mac"):
        want = desktop_chrome_major()
    chrome = sorted(
        (int(v[6:]), v)
        for v in values
        if v.startswith("chrome") and v[6:].isdigit()
    )
    if not chrome:
        return "chrome120"
    try:
        major = int(want)
    except (TypeError, ValueError):
        major = 120
    below = [v for n, v in chrome if n <= major]
    return below[-1] if below else chrome[0][1]
