"""Session-scoped reads of TNAFlix account pages."""

from __future__ import annotations

import re
from collections.abc import Mapping
from copy import copy
from http.cookiejar import CookieJar
from urllib.parse import urljoin, urlsplit

from base_api import BaseCore, LoginFailed
from base_api.modules.errors import HTTPStatusError, RateLimitError
from base_api.modules.static_functions import parse_retry_after
from base_api.modules.urls import FetchedText
from curl_cffi.requests import Cookies
from selectolax.lexbor import LexborHTMLParser

from tnaflix_api.modules.consts import extractor_video_list

ORIGIN = "https://www.tnaflix.com"
SessionCookies = CookieJar | Mapping[str, str]
_SESSION_NAMES = {"tna_session_token", "_fsd"}
_PLAYLIST = re.compile(r"/account/playlist/playlist-videos/([0-9]+)")
_LIST = re.compile(r"/account/(?:video/(?:watch-later|history|liked|favorite)|playlist/index|subscribed)")


class AccountReader:
    """Use the supplied core's transport without putting credentials in its session or cache."""

    def __init__(self, core: BaseCore, cookies: SessionCookies):
        self.core = core
        self.configuration = core.configuration
        self._cookies = Cookies()
        if isinstance(cookies, CookieJar):
            for cookie in cookies:
                if (cookie.name in _SESSION_NAMES and not cookie.is_expired()
                        and cookie.domain.lstrip(".").lower() in {"tnaflix.com", "www.tnaflix.com"}):
                    scoped = copy(cookie)
                    scoped.secure = True
                    self._cookies.jar.set_cookie(scoped)
        elif isinstance(cookies, Mapping):
            for name in _SESSION_NAMES:
                if value := cookies.get(name):
                    self._cookies.set(name, value, domain="www.tnaflix.com", secure=True)
        if not self._cookies:
            raise LoginFailed("Supply cookies from a signed-in TNAFlix session.")

    def copy_cookies(self) -> CookieJar:
        jar = CookieJar()
        for cookie in self._cookies.jar:
            jar.set_cookie(copy(cookie))
        return jar

    def clear_cookies(self) -> None:
        self._cookies.clear()

    async def fetch_text(self, url: str, *, method: str = "GET") -> str:
        parts = urlsplit(url)
        if (method != "GET" or not url.startswith(ORIGIN + "/") or parts.fragment
                or not (_LIST.fullmatch(parts.path) or _PLAYLIST.fullmatch(parts.path))
                or (parts.query and not re.fullmatch(r"page=[1-9][0-9]*", parts.query))):
            raise ValueError("Expected a read-only TNAFlix library page.")
        if not self._cookies:
            raise LoginFailed("The TNAFlix session was cleared.")
        self.core.initialize_session()
        await self.core.enforce_delay()
        session = self.core.session
        assert session is not None
        response = await session.request(
            "GET", url, cookies=self._cookies, discard_cookies=True, allow_redirects=False
        )
        if response.status_code == 429:
            raise RateLimitError("TNAFlix temporarily limited account requests.", url,
                                 retry_after=parse_retry_after(self.core.logger, response))
        if response.status_code in {401, 403} or 300 <= response.status_code < 400:
            raise LoginFailed("TNAFlix rejected this session. Sign in again.")
        if response.status_code >= 400:
            raise HTTPStatusError("Could not open the TNAFlix list.", response.status_code, url)
        return FetchedText(response.text, url=response.url)


def account_section(content: str):
    parser = LexborHTMLParser(content)
    if not parser.css_first('a[href="/logout"], a[href="https://www.tnaflix.com/logout"]'):
        raise LoginFailed("TNAFlix did not recognize the signed-in session.")
    section = parser.css_first("main section.content")
    if section is None or not section.css_first(".section-header"):
        raise ValueError("Missing TNAFlix account listing.")
    return section


def video_rows(content: str):
    section = account_section(content)
    for row in extractor_video_list(section.html):
        parts = urlsplit(row["url"])
        if (not row["url"].startswith(ORIGIN + "/") or not row["video_id"].isdigit()
                or not parts.path.rstrip("/").endswith("/video" + row["video_id"])):
            raise ValueError("Unexpected TNAFlix video link.")
        row["url"] = ORIGIN + parts.path
        yield row


def playlist_rows(content: str):
    section = account_section(content)
    for row in section.css("table tbody tr"):
        # Edit and delete controls share the same row as the title link.
        links = row.css('a[href*="/account/playlist/playlist-videos/"]:not([data-method])')
        if not links:
            continue
        link = next((a for a in links if a.text(strip=True)), None)
        if link is None:
            raise ValueError("Missing TNAFlix playlist title.")
        parts = urlsplit(urljoin(ORIGIN, link.attributes["href"]))
        match = _PLAYLIST.fullmatch(parts.path)
        if parts.netloc != "www.tnaflix.com" or not match:
            raise ValueError("Unexpected TNAFlix playlist link.")
        cell = row.css_first("td:nth-child(2)")
        count = cell.text(strip=True).replace(",", "") if cell else ""
        yield {"url": ORIGIN + parts.path, "playlist_id": match[1], "name": link.text(strip=True),
               "video_count": int(count) if count.isdigit() else None}


def category_url(url: str) -> str:
    """Return the canonical root of a TNAFlix featured category."""
    parts = urlsplit(urljoin(ORIGIN + "/", url))
    match = re.fullmatch(r"/([a-z0-9]+(?:-[a-z0-9]+)*-porn)(?:/featured/[1-9][0-9]*)?/?", parts.path)
    if (not match or parts.netloc.lower() not in {"tnaflix.com", "www.tnaflix.com"}
            or parts.scheme not in {"http", "https"}):
        raise ValueError("Expected a TNAFlix category link.")
    return ORIGIN + "/" + match[1]


def subscription_rows(content: str):
    section = account_section(content)
    for link in section.css("a.thumb[href]"):
        parts = urlsplit(urljoin(ORIGIN, link.attributes["href"]))
        title = link.css_first(".thumb-title")
        if parts.netloc != "www.tnaflix.com" or title is None:
            raise ValueError("Unexpected TNAFlix subscription link.")
        url = ORIGIN + parts.path
        if not re.fullmatch(r"/(?:profile|channel)/[^/]+/?", parts.path):
            url = category_url(url)
        fields = {"url": url, "name": title.text(strip=True)}
        img = link.css_first("img")
        if img and (src := img.attributes.get("data-src") or img.attributes.get("src")):
            fields["thumbnail_url"] = urljoin(ORIGIN, src)
        yield fields
