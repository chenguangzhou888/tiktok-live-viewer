"""
TikTok Live stream data extraction.

Flow:
  1. Visit TikTok homepage → get cookies (ttwid, etc.)
  2. Visit @username/live → extract roomId + stream data from embedded JSON
  3. Fall back to API call if page JSON doesn't contain stream URLs
"""

import re
import json
import os
from dataclasses import dataclass, field
from typing import Optional

import httpx
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------

@dataclass
class LiveInfo:
    live: bool
    room_id: Optional[str] = None
    title: Optional[str] = None
    nickname: Optional[str] = None
    viewer_count: Optional[int] = None
    flv_urls: dict[str, str] = field(default_factory=dict)
    hls_urls: dict[str, str] = field(default_factory=dict)
    cover_url: Optional[str] = None
    error: Optional[str] = None


# ---------------------------------------------------------------------------
# Browser-like headers
# ---------------------------------------------------------------------------

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/125.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
    "Accept-Encoding": "gzip, deflate, br",
    "Referer": "https://www.tiktok.com/",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
}

API_HEADERS = {
    **HEADERS,
    "Accept": "application/json, text/plain, */*",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class TikTokLiveClient:
    """Extract TikTok live stream data."""

    def __init__(self, proxy: Optional[str] = None):
        self._proxy = proxy or os.environ.get("TIKTOK_PROXY")

    # -- public API ----------------------------------------------------------

    def check_live(self, username: str) -> LiveInfo:
        """Quick check whether a user is currently live."""
        info = self._fetch_live_page(username)
        if info.live:
            return info
        if info.error:
            return info
        return info

    def get_stream(self, username: str) -> LiveInfo:
        """Get full stream data including playback URLs."""
        info = self._fetch_live_page(username)
        if not info.live:
            return info

        # If we already have stream URLs from the page, we're done
        if info.flv_urls or info.hls_urls:
            return info

        # Otherwise try the API
        if info.room_id:
            stream_urls = self._fetch_stream_api(info.room_id)
            info.flv_urls = stream_urls.get("flv", {})
            info.hls_urls = stream_urls.get("hls", {})

        if not info.flv_urls and not info.hls_urls:
            info.error = "Stream URLs not found — API may have changed"

        return info

    # -- internal ------------------------------------------------------------

    def _create_client(self) -> httpx.Client:
        transport = None
        if self._proxy:
            transport = httpx.HTTPTransport(proxy=self._proxy)
        return httpx.Client(
            headers=HEADERS,
            transport=transport,
            follow_redirects=True,
            timeout=30,
        )

    def _fetch_live_page(self, username: str) -> LiveInfo:
        """Visit the live page and extract room + stream data."""
        username = username.lstrip("@")
        url = f"https://www.tiktok.com/@{username}/live"

        try:
            with self._create_client() as client:
                # Seed cookies by hitting the homepage first
                client.get("https://www.tiktok.com/", timeout=8)

                resp = client.get(url)
                resp.raise_for_status()
                html = resp.text
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                return LiveInfo(
                    live=False,
                    error=f"User @{username} not found",
                )
            return LiveInfo(live=False, error=f"HTTP {exc.response.status_code}")
        except httpx.RequestError as exc:
            return LiveInfo(
                live=False,
                error=f"Network error — check proxy/VPN: {exc}",
            )

        return self._parse_page(html, username)

    def _parse_page(self, html: str, username: str) -> LiveInfo:
        """Extract live room data from TikTok page HTML."""
        room_id = None

        # Strategy 1: regex for roomId in raw HTML (works for SSR pages)
        m = re.search(r'"roomId"\s*:\s*"(\d+)"', html)
        if m:
            room_id = m.group(1)

        # Strategy 2: __UNIVERSAL_DATA_FOR_REHYDRATION__  (SSR JSON blob)
        m = re.search(
            r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>\s*(\{.*?\})\s*</script>',
            html,
            re.DOTALL,
        )
        if m:
            try:
                data = json.loads(m.group(1))
                room_id = room_id or self._dig_room_id(data)
                return self._parse_universal_data(data, room_id)
            except (json.JSONDecodeError, KeyError):
                pass

        # Strategy 3: SIGI_STATE (older embed style)
        m = re.search(
            r'<script[^>]*id="SIGI_STATE"[^>]*>\s*(\{.*?\})\s*</script>',
            html,
            re.DOTALL,
        )
        if m:
            try:
                data = json.loads(m.group(1))
                room_id = room_id or self._dig_room_id(data)
                return self._parse_sigi_state(data, room_id)
            except (json.JSONDecodeError, KeyError):
                pass

        if not room_id:
            return LiveInfo(
                live=False,
                error=f"@{username} is not currently live (no roomId found)",
            )

        return LiveInfo(live=True, room_id=room_id)

    # -- JSON blob parsing ---------------------------------------------------

    def _dig_room_id(self, data: dict) -> Optional[str]:
        """Walk into an arbitrary JSON blob looking for a roomId string."""
        for key, value in data.items():
            if key == "roomId" and isinstance(value, str) and value.isdigit():
                return value
            if isinstance(value, dict):
                found = self._dig_room_id(value)
                if found:
                    return found
        return None

    def _parse_universal_data(self, data: dict, room_id: Optional[str]) -> LiveInfo:
        """Extract fields from __UNIVERSAL_DATA_FOR_REHYDRATION__."""
        try:
            # Navigate into the hydration data structure
            default = data.get("__DEFAULT_SCOPE__", {})
            # The exact path varies — search broadly
            live_data = self._search_dict(default, "roomId")
            if not live_data:
                live_data = self._search_dict(data, "status")
            if not live_data:
                return LiveInfo(live=bool(room_id), room_id=room_id)

            status = live_data.get("status", 0)
            if isinstance(status, str):
                status = int(status) if status.isdigit() else 0

            flv = live_data.get("stream_url", {}).get("flv_pull_url", {})
            if not flv:
                flv = live_data.get("flv_pull_url", {})
            hls = live_data.get("stream_url", {}).get("hls_pull_url_map", {})
            if not hls:
                hls = live_data.get("hls_pull_url_map", {})

            return LiveInfo(
                live=status in (2, 4) or bool(flv),
                room_id=room_id or live_data.get("roomId"),
                title=live_data.get("title"),
                nickname=live_data.get("owner", {}).get("nickname")
                or live_data.get("nickname"),
                viewer_count=self._int_or_none(
                    live_data.get("user_count") or live_data.get("total_user")
                ),
                flv_urls=flv if isinstance(flv, dict) else {},
                hls_urls=hls if isinstance(hls, dict) else {},
                cover_url=self._dig_cover(live_data),
            )
        except Exception:
            return LiveInfo(live=bool(room_id), room_id=room_id)

    def _parse_sigi_state(self, data: dict, room_id: Optional[str]) -> LiveInfo:
        """Extract fields from SIGI_STATE blob."""
        live_data = self._search_dict(data, "roomId") or {}
        if not live_data:
            return LiveInfo(live=bool(room_id), room_id=room_id)

        flv = live_data.get("stream_url", {}).get("flv_pull_url", {})
        hls = live_data.get("stream_url", {}).get("hls_pull_url_map", {})

        return LiveInfo(
            live=bool(flv or hls or room_id),
            room_id=room_id or live_data.get("roomId"),
            title=live_data.get("title"),
            nickname=live_data.get("nickname"),
            viewer_count=self._int_or_none(
                live_data.get("user_count") or live_data.get("enter_count")
            ),
            flv_urls=flv if isinstance(flv, dict) else {},
            hls_urls=hls if isinstance(hls, dict) else {},
            cover_url=self._dig_cover(live_data),
        )

    def _fetch_stream_api(self, room_id: str) -> dict:
        """Call TikTok's internal live room API for stream URLs."""
        endpoints = [
            f"https://www.tiktok.com/api/live/detail/?roomID={room_id}",
            f"https://webcast.tiktok.com/webcast/room/info/?room_id={room_id}",
        ]

        with self._create_client() as client:
            client.headers.update(API_HEADERS)
            client.headers["Referer"] = "https://www.tiktok.com/"

            for url in endpoints:
                try:
                    resp = client.get(url, timeout=15)
                    if resp.status_code == 200:
                        data = resp.json()
                    else:
                        continue
                except (httpx.RequestError, json.JSONDecodeError):
                    continue

                result = self._parse_api_response(data)
                if result.get("flv") or result.get("hls"):
                    return result

        return {}

    def _parse_api_response(self, data: dict) -> dict:
        """Pull stream URLs out of a TikTok API JSON response."""
        result: dict[str, dict] = {}
        live_info = data.get("data", data)
        if not isinstance(live_info, dict):
            live_info = self._search_dict(data, "stream_url") or data

        flv = live_info.get("stream_url", {}).get("flv_pull_url", {})
        if not flv:
            flv = live_info.get("flv_pull_url", {})
        hls = live_info.get("stream_url", {}).get("hls_pull_url_map", {})
        if not hls:
            hls = live_info.get("hls_pull_url_map", {})

        if isinstance(flv, dict):
            result["flv"] = flv
        if isinstance(hls, dict):
            result["hls"] = {"src": hls} if isinstance(hls, str) else hls
        return result

    # -- helpers -------------------------------------------------------------

    @staticmethod
    def _search_dict(d: dict, target_key: str) -> Optional[dict]:
        """Recursively search for a dict containing `target_key`."""
        if not isinstance(d, dict):
            return None
        if target_key in d:
            return d
        for v in d.values():
            if isinstance(v, dict):
                found = TikTokLiveClient._search_dict(v, target_key)
                if found:
                    return found
        return None

    @staticmethod
    def _dig_cover(data: dict) -> Optional[str]:
        cover = data.get("cover", {})
        if isinstance(cover, dict):
            urls = cover.get("url_list", []) or cover.get("urls", [])
            if urls:
                return urls[0]
            avatars = cover.get("avatar_thumb", {}).get("url_list", [])
            if avatars:
                return avatars[0]
        return None

    @staticmethod
    def _int_or_none(val) -> Optional[int]:
        if val is None:
            return None
        try:
            return int(val)
        except (ValueError, TypeError):
            return None
