"""
Gateway spoofer for discord.py-self
Patches DiscordWebSocket.identify to inject spoofed platform properties during gateway connection.

Based on examples/spoofer/spoof.py but refactored to avoid global state issues.
"""

import json
from typing import Optional, Dict, Any

# What the current real desktop client sends in IDENTIFY (1.0.9275 era).
# Omitting it is one of the signals that separates a spoofed connection from
# a genuine one.
CAPABILITIES = 1767421

# Platform configurations adapted from spoof.py. Live versions/UA for
# desktop/web are filled in from device_spoofer.identify_properties().
PLATFORM_CONFIGS = {
    "desktop": {
        "os": "Windows",
        "browser": "Discord Client",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) discord/1.0.9275 Chrome/152.0.7977.169 Electron/44.13.2 Safari/537.36",
        "browser_version": "44.13.2",
        "os_version": "10.0.26100",
        "referrer": "",
        "referring_domain": "",
        "release_channel": "stable",
    },
    "web": {
        "os": "Windows",
        "browser": "Chrome",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/160.0.0.0 Safari/537.36",
        "browser_version": "160.0.0.0",
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
        "release_channel": "stable",
    },
    "firefox": {
        "os": "Windows",
        "browser": "Firefox",
        "device": "",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:147.0) Gecko/20100101 Firefox/147.0",
        "browser_version": "147.0",
        "os_version": "10",
        "referrer": "",
        "referring_domain": "",
        "release_channel": "stable",
    },
    "ios": {
        "os": "iOS",
        "browser": "Discord iOS",
        "device": "iPhone16,2",
        "system_locale": "en-US",
        "browser_user_agent": "Discord/346.0 CFNetwork/1496.0.7 Darwin/23.5.0",
        "browser_version": "",
        "os_version": "17.5",
        "referrer": "",
        "referring_domain": "",
    },
    "android": {
        "os": "Android",
        "browser": "Discord Android",
        "device": "Pixel 8",
        "system_locale": "en-US",
        "browser_user_agent": "Discord-Android/214116;ROM:13;Device:Pixel 8",
        "browser_version": "214.116",
        "os_version": "13",
        "referrer": "",
        "referring_domain": "",
    },
    "xbox": {
        "os": "Console",
        "browser": "Discord Embedded",
        "device": "Xbox Series X",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; Xbox; Xbox Series X) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/46.0.2486.0 Safari/537.36 Edge/13.10586",
        "browser_version": "",
        "os_version": "",
        "referrer": "",
        "referring_domain": "",
    },
    "playstation": {
        "os": "Console",
        "browser": "Discord Embedded",
        "device": "PlayStation 5",
        "system_locale": "en-US",
        "browser_user_agent": "Mozilla/5.0 (PlayStation 5 3.11) AppleWebKit/605.1.15 (KHTML, like Gecko)",
        "browser_version": "",
        "os_version": "",
        "referrer": "",
        "referring_domain": "",
    },
    "vr": {
        # Matching the VR client properties Discord uses to tag a connection
        # as the vr platform. device must be "Discord VR": an empty device
        # made Discord bucket the session under desktop, where the official
        # client's DND status then overrode it.
        "os": "Windows",
        "browser": "Discord VR",
        "device": "Discord VR",
        "system_locale": "en-US",
        "browser_user_agent": "DiscordVR/1.0.0 (Windows 10.0.22631)",
        "browser_version": "1.0.0",
        "os_version": "10.0.22631",
        "referrer": "",
        "referring_domain": "",
        "release_channel": "stable",
    },
}


class GatewaySpoofer:
    """Manages Gateway IDENTIFY properties with shared platform state."""
    
    def __init__(self):
        self._platform = "desktop"
        self._patched = False
        self._original_identify = None
        self._original_presence = None
        self._original_from_client = None
        # kwargs the installed DiscordWebSocket.change_presence accepts.
        # discord.py-self 1.8 dropped `afk` (2.0-style signature); blindly
        # forwarding it raises TypeError on every presence push and the
        # callers' `except Exception: pass` hides it (status never changes).
        self._presence_kwargs = ("activity", "status", "since")
        # VR + iOS stay green even if you go idle (no notifs but green dot)
        self._force_online_platforms = {"vr", "ios"}
        
    def set_platform(self, platform: str):
        """Set the platform used by subsequent Gateway IDENTIFY payloads."""
        platform = platform.lower().strip()
        if platform == "pc":
            platform = "desktop"
        if platform not in PLATFORM_CONFIGS:
            raise ValueError(f"Unknown platform: {platform}")
        changed = platform != self._platform
        self._platform = platform
        if changed:
            try:
                from core import fingerprint as _fp

                reset = getattr(_fp, "reset", None)
                if callable(reset):
                    reset()
            except Exception:
                pass
        
    def get_platform(self) -> str:
        """Get the currently selected platform."""
        return self._platform
        
    def get_platform_config(self, platform: str = None) -> Dict[str, Any]:
        """Get the configuration for a platform."""
        if platform is None:
            platform = self.get_platform()
        return PLATFORM_CONFIGS.get(platform, PLATFORM_CONFIGS["desktop"])
    
    def patch(self, bot=None):
        """Patch DiscordWebSocket.identify to use our platform properties.

        discord.py 1.7.3 uses `$os`/`$browser`/`$device` keys and preserves
        presence/intents/shards/guild_subscriptions. We keep that logic and
        only swap the properties dict (sending BOTH $ and plain keys so the
        server picks it up regardless of gateway version).
        """
        if self._patched:
            return
            
        try:
            from discord.gateway import DiscordWebSocket
            
            # Store original method
            self._original_identify = DiscordWebSocket.identify
            
            # Create patched method with closure access to spoofer instance
            spoofer = self
            
            async def _patched_identify(self):
                platform = spoofer.get_platform()
                props = spoofer.get_platform_config(platform)
                # One identity source shared with REST X-Super-Properties:
                # same UA, Electron/Chrome versions, client_build_number,
                # native build, launch/heartbeat ids.
                try:
                    from core import device_spoofer as _ds

                    full_props = _ds.identify_properties(platform)
                except Exception:
                    from core import versions as _versions

                    full_props = {
                        "os": props.get("os", "Windows"),
                        "browser": props.get("browser", "Discord Client"),
                        "device": props.get("device", ""),
                        "system_locale": props.get("system_locale", "en-US"),
                        "browser_user_agent": props.get("browser_user_agent", ""),
                        "browser_version": props.get("browser_version", ""),
                        "os_version": props.get("os_version", ""),
                        "referrer": props.get("referrer", ""),
                        "referring_domain": props.get("referring_domain", ""),
                        "release_channel": props.get("release_channel", "stable"),
                        "client_build_number": _versions.build_number(),
                    }
                # Modern clients send plain-key desktop properties. Keep the
                # legacy $-key mirror only for the VR profile (the VR test /
                # spoof shape depends on it); desktop must be 1:1 with the
                # official client payload.
                full_props = dict(full_props)
                if platform == "vr":
                    full_props.update({
                        "$os": full_props.get("os", "Windows"),
                        "$browser": full_props.get("browser", "Discord Client"),
                        "$device": full_props.get("device", ""),
                        "$referrer": full_props.get("referrer", ""),
                        "$referring_domain": full_props.get("referring_domain", ""),
                    })
                build_number = full_props.get("client_build_number")
                print(f"[GatewaySpoofer] IDENTIFY as {platform}: {full_props.get('browser')} / {full_props.get('browser_user_agent')} (build {build_number})")
                payload = {
                    "op": self.IDENTIFY,
                    "d": {
                        "token": self.token,
                        "properties": full_props,
                        "compress": False,
                        "large_threshold": 250,
                        "capabilities": CAPABILITIES,
                        "client_state": {
                            "guild_versions": {},
                            "highest_last_message_id": "0",
                            "read_state_version": 0,
                            "user_guild_settings_version": -1,
                            "user_settings_version": -1,
                            "private_channels_version": "0",
                            "api_code_version": 0,
                        },
                        "guild_subscriptions": self._connection.guild_subscriptions,
                    },
                }
                state = self._connection
                try:
                    from core.session_profiles import (
                        effective_status as _effective_status,
                    )
                    from core.session_profiles import (
                        get_status_override as _status_override,
                    )
                    _override = _status_override(platform)
                    _status = _effective_status(platform)
                except Exception:
                    _override, _status = None, "online"
                # Presence in IDENTIFY must use the modern `activities` array.
                # The legacy `game` field made Discord ignore the presence
                # block, so the new session inherited the account's stored
                # status (desktop DND) instead of its own override.
                _acts = []
                if state._activity is not None:
                    try:
                        _acts = [state._activity.to_dict()]
                    except Exception:
                        _acts = []

                def _presence(st: str) -> dict:
                    return {
                        "status": st,
                        "activities": list(_acts),
                        "since": 0 if st == "idle" else None,
                        "afk": st == "idle",
                    }

                if _override is not None:
                    # Explicit per-platform choice wins over everything.
                    payload["d"]["presence"] = _presence(_status)
                elif platform in spoofer._force_online_platforms:
                    # VR locked green: ignore local idle/invisible for gateway
                    payload["d"]["presence"] = _presence("online")
                elif state._activity is not None or state._status is not None:
                    payload["d"]["presence"] = _presence(state._status or "online")
                if state._intents is not None:
                    payload["d"]["intents"] = state._intents.value
                if self.shard_id is not None and self.shard_count is not None:
                    payload["d"]["shard"] = [self.shard_id, self.shard_count]
                await self.call_hooks("before_identify", self.shard_id, initial=self._initial_identify)
                await self.send_as_json(payload)

            async def _patched_change_presence(self, *, activity=None, status=None, afk=False, since=0.0):
                # Explicit per-platform choice wins; otherwise keep VR/iOS
                # green on later presence updates too (op 3).
                try:
                    from core.session_profiles import (
                        get_status_override as _status_override,
                    )
                    _override = _status_override(spoofer.get_platform())
                except Exception:
                    _override = None
                if _override is not None:
                    status = _override
                    afk = _override == "idle"
                elif spoofer.get_platform() in spoofer._force_online_platforms:
                    status = "online"
                    afk = False
                    since = 0.0
                # Forward only the kwargs this discord.py build accepts.
                kwargs = {
                    "activity": activity,
                    "status": status,
                    "since": since,
                    "afk": afk,
                }
                allowed = getattr(spoofer, "_presence_kwargs", ()) or ()
                kwargs = {k: v for k, v in kwargs.items() if k in allowed}
                return await spoofer._original_presence(self, **kwargs)
            
            DiscordWebSocket.identify = _patched_identify
            spoofer._original_presence = DiscordWebSocket.change_presence
            # Detect what this build's change_presence actually accepts so
            # the patched wrapper never forwards an unsupported kwarg.
            try:
                import inspect as _inspect
                params = set(_inspect.signature(spoofer._original_presence).parameters)
            except Exception:
                params = {"activity", "status", "since"}
            spoofer._presence_kwargs = tuple(
                name for name in ("activity", "status", "since", "afk")
                if name in params
            )
            DiscordWebSocket.change_presence = _patched_change_presence
            # Fresh-identify shortcut: after a session switch the loop asks
            # for RESUME with a nulled session id, which can only end in
            # INVALID_SESSION + a second full connection cycle. Identify
            # immediately instead. Same outcome (fresh IDENTIFY, no
            # restart), roughly one round trip faster.
            spoofer._original_from_client = DiscordWebSocket.from_client

            @classmethod
            async def _patched_from_client(cls, client, **kwargs):
                if kwargs.get("resume") and kwargs.get("session") is None:
                    kwargs["resume"] = False
                return await spoofer._original_from_client(client, **kwargs)

            DiscordWebSocket.from_client = _patched_from_client

            # Member-list presence extractor: discord.py 1.7.3 cannot parse
            # GUILD_MEMBER_LIST_UPDATE, so the activities riding along with
            # op-14 syncs are dropped. A minimal parser recovers them onto
            # the cached members (what profile cards are built from).
            from discord.state import ConnectionState

            def _parse_guild_member_list_update(self, data):
                try:
                    guild = self._get_guild(int(data.get("guild_id", 0)))
                except Exception:
                    return
                if guild is None:
                    return
                try:
                    from discord.activity import create_activity
                except Exception:
                    return
                try:
                    ops = data.get("ops", []) or []
                except Exception:
                    return
                for op in ops:
                    try:
                        items = op.get("items", []) or []
                    except Exception:
                        continue
                    for item in items:
                        try:
                            member_data = item.get("member") or {}
                            user_data = member_data.get("user") or {}
                            member_id = int(user_data.get("id", 0))
                        except Exception:
                            continue
                        if not member_id:
                            continue
                        try:
                            member = guild.get_member(member_id)
                        except Exception:
                            member = None
                        if member is None:
                            continue
                        try:
                            acts_data = (item.get("presence") or {}).get("activities") or []
                        except Exception:
                            continue
                        if not acts_data:
                            continue
                        try:
                            member.activities = tuple(
                                act for act in
                                (create_activity(dict(a)) for a in acts_data if isinstance(a, dict))
                                if act is not None
                            )
                        except Exception:
                            pass

            if not hasattr(ConnectionState, "parse_guild_member_list_update"):
                ConnectionState.parse_guild_member_list_update = _parse_guild_member_list_update
            # The live connection built its parsers dict at Client init,
            # before this patch ran - inject directly as well.
            try:
                from discord.state import ConnectionState as _ConnectionState
                _handler = getattr(_ConnectionState, "parse_guild_member_list_update", None)
                conn = getattr(bot, "_connection", None) if bot is not None else None
                live_parsers = getattr(conn, "parsers", None)
                if (
                    _handler is not None
                    and isinstance(live_parsers, dict)
                    and "GUILD_MEMBER_LIST_UPDATE" not in live_parsers
                ):
                    live_parsers["GUILD_MEMBER_LIST_UPDATE"] = _handler.__get__(conn, type(conn))
            except Exception:
                pass

            # SESSIONS_REPLACE carries the current user's own per-session
            # statuses. Discord never sends PRESENCE_UPDATE for the user's
            # own presence, so without this parser the session cog cannot
            # notice when its status is dragged away (e.g. a manual Idle on
            # another client changes the account baseline).
            def _parse_sessions_replace(self, data):
                try:
                    self.dispatch("sessions_replace", data)
                except Exception:
                    pass

            if not hasattr(ConnectionState, "parse_sessions_replace"):
                ConnectionState.parse_sessions_replace = _parse_sessions_replace

            # Also capture our own session status from READY so the bot knows
            # the current dot (needed when desktop/web is left to the official
            # client and the bot only wants to update its activity card).
            try:
                _orig_parse_ready = getattr(ConnectionState, "parse_ready", None)
                if _orig_parse_ready is not None and not getattr(
                    _orig_parse_ready, "_nexus_wrapped", False
                ):
                    def _parse_ready(self, data):
                        try:
                            sid = data.get("session_id")
                            for item in data.get("sessions") or []:
                                if (
                                    isinstance(item, dict)
                                    and str(item.get("session_id")) == str(sid)
                                ):
                                    st = str(item.get("status") or "").lower()
                                    if st:
                                        self._nexus_own_status = st
                                    break
                        except Exception:
                            pass
                        return _orig_parse_ready(self, data)

                    _parse_ready._nexus_wrapped = True
                    ConnectionState.parse_ready = _parse_ready
                    self._original_parse_ready = _orig_parse_ready
            except Exception:
                pass
            try:
                from discord.state import ConnectionState as _ConnectionState
                _sess_handler = getattr(_ConnectionState, "parse_sessions_replace", None)
                conn = getattr(bot, "_connection", None) if bot is not None else None
                live_parsers = getattr(conn, "parsers", None)
                if (
                    _sess_handler is not None
                    and isinstance(live_parsers, dict)
                    and "SESSIONS_REPLACE" not in live_parsers
                ):
                    live_parsers["SESSIONS_REPLACE"] = _sess_handler.__get__(conn, type(conn))
            except Exception:
                pass
            self._patched = True
            print(f"[GatewaySpoofer] Patched DiscordWebSocket.identify with platform: {self.get_platform()} "
                  f"(presence wrapper afk-safe, forwards {list(spoofer._presence_kwargs)})")
            
        except Exception as e:
            print(f"[GatewaySpoofer] Failed to patch: {e}")
            
    def unpatch(self):
        """Restore original DiscordWebSocket.identify."""
        if not self._patched:
            return
            
        try:
            from discord.gateway import DiscordWebSocket
            if self._original_identify:
                DiscordWebSocket.identify = self._original_identify
            if self._original_presence:
                DiscordWebSocket.change_presence = self._original_presence
            if self._original_from_client:
                DiscordWebSocket.from_client = self._original_from_client
            try:
                from discord.state import ConnectionState
                if hasattr(ConnectionState, "parse_guild_member_list_update"):
                    delattr(ConnectionState, "parse_guild_member_list_update")
                if hasattr(ConnectionState, "parse_sessions_replace"):
                    delattr(ConnectionState, "parse_sessions_replace")
                if getattr(self, "_original_parse_ready", None) is not None:
                    ConnectionState.parse_ready = self._original_parse_ready
            except Exception:
                pass
            self._patched = False
            print("[GatewaySpoofer] Unpatched DiscordWebSocket.identify")
        except Exception as e:
            print(f"[GatewaySpoofer] Failed to unpatch: {e}")


# Global instance for bot-wide use
_global_spoofer: Optional[GatewaySpoofer] = None


def get_gateway_spoofer() -> GatewaySpoofer:
    """Get or create the global gateway spoofer instance."""
    global _global_spoofer
    if _global_spoofer is None:
        _global_spoofer = GatewaySpoofer()
    return _global_spoofer


def set_gateway_platform(platform: str):
    """Set the gateway platform for the current context."""
    spoofer = get_gateway_spoofer()
    spoofer.set_platform(platform)


def get_gateway_platform_config(platform: str = None) -> Dict[str, Any]:
    """Get gateway platform configuration."""
    spoofer = get_gateway_spoofer()
    return spoofer.get_platform_config(platform)
