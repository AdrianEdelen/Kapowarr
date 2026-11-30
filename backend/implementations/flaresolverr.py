# -*- coding: utf-8 -*-

"""
Clearing CloudFlare challenges with FlareSolverr (or a compatible solver such
as Byparr).

A challenge is solved for a whole site, not for one URL: the solver is sent the
site's front page, and the resulting `cf_clearance` cookie is cached for the
cookie's domain together with the user agent of the browser that obtained it
(CloudFlare only accepts the cookie together with that user agent). Sessions
attach every cached clearance, scoped to its domain, so a request that
redirects to another site (e.g. a GetComics download link redirecting to the
file host) carries the right cookie. After a challenge is cleared the original
request is simply made again.

Sending the solver the URL itself does not work for file downloads: the browser
downloads the file instead of rendering a page, and the solver waits for a page
until it times out.
"""

from __future__ import annotations

from asyncio import TimeoutError as AsyncTimeoutError
from asyncio import sleep as async_sleep
from threading import Lock
from time import sleep, time
from typing import Any, Dict, List, Mapping, Set, Tuple, Union
from urllib.parse import urlparse

import requests
from aiohttp import ClientError, ClientSession, ClientTimeout
from requests import RequestException

from backend.base.definitions import Constants, ProxyType, StatusType
from backend.base.helpers import Session
from backend.base.logging import LOGGER
from backend.internals.settings import Settings
from backend.internals.status import StatusHandlers


def _domain_matches(host: str, domain: str) -> bool:
    "Whether a cookie for `domain` is sent to `host`."
    return host == domain or host.endswith("." + domain)


class FSCache:
    """
    The clearances obtained by the solver, shared by all sessions in all
    threads. Only ever hold `lock` briefly and never across an `await`.
    """
    lock = Lock()

    clearances: Dict[str, Tuple[str, float, float]] = {}
    "Cookie domain -> (cf_clearance value, expires at, obtained at)"

    user_agent: Union[str, None] = None
    "User agent of the browser that obtained the clearances"

    failures: Dict[str, float] = {}
    "Host -> time of the last failed attempt to clear it"

    solving: Set[str] = set()
    "Hosts that are being cleared right now"

    @staticmethod
    def _cookie_expiry(cookie: Mapping[str, Any]) -> float:
        """The expiry of a solver cookie. FlareSolverr names the field
        `expiry` (Selenium), Byparr `expires` (Playwright); a session cookie
        has none, or -1, and is kept for `FS_SESSION_COOKIE_LIFETIME`.
        """
        expiry = cookie.get("expiry", cookie.get("expires"))
        try:
            expiry = float(expiry) # type: ignore
        except (TypeError, ValueError):
            expiry = 0.0

        if expiry <= 0:
            expiry = time() + Constants.FS_SESSION_COOKIE_LIFETIME
        return expiry

    @classmethod
    def set_clearance(cls, solution: Mapping[str, Any]) -> bool:
        """Cache the clearance from a solver solution.

        Args:
            solution (Mapping[str, Any]): The `solution` of a solver response.

        Returns:
            bool: Whether the solution contained a clearance.
        """
        for cookie in solution.get("cookies") or []:
            if cookie.get("name") != "cf_clearance" or not cookie.get("value"):
                continue

            domain = (
                (cookie.get("domain") or "").lstrip(".")
                or urlparse(solution.get("url", "")).hostname
                or ""
            )
            if not domain:
                continue

            with cls.lock:
                cls.clearances[domain] = (
                    cookie["value"],
                    cls._cookie_expiry(cookie),
                    time()
                )
                cls.user_agent = (
                    solution.get("userAgent") or Constants.DEFAULT_USERAGENT
                )
            return True

        return False

    @classmethod
    def get_clearances(cls) -> List[Tuple[str, str]]:
        """The valid clearances.

        Returns:
            List[Tuple[str, str]]: The cookie domain and cf_clearance value of
                each clearance that hasn't expired.
        """
        now = time()
        with cls.lock:
            for domain in [
                d for d, (_, expires, _) in cls.clearances.items()
                if expires <= now
            ]:
                del cls.clearances[domain]
            return [
                (domain, value)
                for domain, (value, _, _) in cls.clearances.items()
            ]

    @classmethod
    def get_user_agent(cls) -> str:
        """The user agent to send. Once a clearance exists, every request uses
        the solver's user agent, because a clearance is only accepted together
        with it, and a redirect can take a request to a cleared site.
        """
        if cls.get_clearances() and cls.user_agent:
            return cls.user_agent
        return Constants.DEFAULT_USERAGENT

    @classmethod
    def cleared_since(cls, host: str, since: float) -> bool:
        "Whether a clearance covering `host` was obtained at or after `since`."
        now = time()
        with cls.lock:
            return any(
                _domain_matches(host, domain)
                and obtained >= since
                and expires > now
                for domain, (_, expires, obtained) in cls.clearances.items()
            )

    @classmethod
    def clear(cls) -> None:
        "Forget all clearances and failures."
        with cls.lock:
            cls.clearances.clear()
            cls.failures.clear()
            cls.solving.clear()
            cls.user_agent = None
        return


class FlareSolverr:
    def __init__(self) -> None:
        settings = Settings().sv

        self.base_url = settings.flaresolverr_base_url or None

        self.proxy_data: Union[Dict[str, Any], None] = None
        if settings.proxy_type != ProxyType.NONE:
            self.proxy_data = {
                "proxy": {
                    "url": "%s://%s:%d" % (
                        settings.proxy_type.value.rstrip('h'),
                        settings.proxy_host, settings.proxy_port
                    )
                }
            }
            if settings.proxy_username and settings.proxy_password:
                self.proxy_data["proxy"]["username"] = settings.proxy_username
                self.proxy_data["proxy"]["password"] = settings.proxy_password

        return

    @staticmethod
    def test_flaresolverr(base_url: str) -> bool:
        """Test the connection to a FlareSolverr instance.

        Args:
            base_url (str): The base URL of the FlareSolverr instance. Supply
                base URL without API extension.

        Returns:
            bool: Whether the connection was successful.
        """
        with Session() as session:
            try:
                result = session.get(f"{base_url}/health")

                if result.status_code != 200:
                    return False

                # FlareSolverr reports {"status": "ok"}. Compatible solvers
                # (e.g. Byparr) answer 200 without a status key, so only
                # an explicit non-ok status counts as a failure.
                result = result.json()
                if result.get("status", "ok") != "ok":
                    return False

            except RequestException:
                return False
        return True

    def is_enabled(self) -> bool:
        """Check if FlareSolverr is enabled.

        Returns:
            bool: Whether FlareSolverr is enabled.
        """
        return self.base_url is not None

    @staticmethod
    def is_challenge(headers: Mapping[str, str]) -> bool:
        """Whether a response is a CloudFlare challenge.

        Args:
            headers (Mapping[str, str]): The response headers.

        Returns:
            bool: Whether the response is a challenge.
        """
        return (
            headers.get(Constants.CF_CHALLENGE_HEADER[0])
            == Constants.CF_CHALLENGE_HEADER[1]
        )

    @staticmethod
    def _site_of(url: str) -> Tuple[str, str]:
        "The host of a URL, and the URL of the site's front page."
        parsed = urlparse(url)
        return parsed.hostname or "", f"{parsed.scheme}://{parsed.netloc}/"

    def _request_data(self, site: str) -> Dict[str, Any]:
        return {
            'cmd': 'request.get',
            'url': site,
            'maxTimeout': Constants.FS_RESOLVE_TIMEOUT * 1000,
            **(self.proxy_data or {})
        }

    def _check(self, host: str, since: float) -> str:
        """What a caller that hit a challenge on `host` should do.

        Returns:
            str: "retry" if `host` got cleared at or after `since`; "skip" if
                clearing it failed recently; "wait" if another caller is
                clearing it right now; "solve" if this caller has claimed it
                and must ask the solver (and then call `_release`).
        """
        if FSCache.cleared_since(host, since):
            return "retry"

        with FSCache.lock:
            failed_at = FSCache.failures.get(host, 0.0)
            if time() - failed_at < Constants.FS_FAILURE_BACKOFF:
                return "skip"

            if host in FSCache.solving:
                return "wait"

            FSCache.solving.add(host)
            return "solve"

    @staticmethod
    def _release(host: str, solved: bool) -> None:
        with FSCache.lock:
            FSCache.solving.discard(host)
            if solved:
                FSCache.failures.pop(host, None)
            else:
                FSCache.failures[host] = time()
        return

    @staticmethod
    def _handle_response(
        site: str,
        status: int,
        fs_response: Any
    ) -> bool:
        """Cache the clearance from a solver response, or log why there is
        none.

        Returns:
            bool: Whether a clearance was obtained.
        """
        solution = (
            fs_response.get("solution")
            if isinstance(fs_response, dict)
            else None
        )
        if not solution:
            reason = (
                isinstance(fs_response, dict)
                and (fs_response.get("message") or fs_response.get("detail"))
            ) or f"HTTP {status}"
            LOGGER.warning(f"FlareSolverr failed to clear {site}: {reason}")
            return False

        if not FSCache.set_clearance(solution):
            LOGGER.warning(
                f"FlareSolverr loaded {site} but got no CloudFlare clearance"
            )
            return False

        LOGGER.info(f"FlareSolverr cleared the CloudFlare challenge of {site}")
        return True

    def _not_setup(self) -> bool:
        if self.base_url:
            return False

        LOGGER.warning(
            "Request blocked by CloudFlare and FlareSolverr not setup"
        )
        StatusHandlers().report(StatusType.CF_CHALLENGE_WITH_NO_FS, '')
        return True

    def _solve_site(self, site: str) -> bool:
        try:
            response = requests.post(
                self.base_url + Constants.FS_API_BASE, # type: ignore
                json=self._request_data(site),
                timeout=Constants.REQUEST_TIMEOUT + Constants.FS_RESOLVE_TIMEOUT
            )
            try:
                fs_response = response.json()
            except ValueError:
                fs_response = None
            return self._handle_response(
                site, response.status_code, fs_response
            )

        except RequestException as e:
            LOGGER.warning(f"FlareSolverr failed to clear {site}: {e!r}")
            return False

    async def _solve_site_async(self, site: str) -> bool:
        try:
            async with ClientSession(
                timeout=ClientTimeout(
                    total=Constants.REQUEST_TIMEOUT
                    + Constants.FS_RESOLVE_TIMEOUT
                ),
                trust_env=True
            ) as session:
                async with session.post(
                    self.base_url + Constants.FS_API_BASE, # type: ignore
                    json=self._request_data(site)
                ) as response:
                    try:
                        fs_response = await response.json(content_type=None)
                    except ValueError:
                        fs_response = None
                    return self._handle_response(
                        site, response.status, fs_response
                    )

        except (ClientError, AsyncTimeoutError) as e:
            LOGGER.warning(f"FlareSolverr failed to clear {site}: {e!r}")
            return False

    def solve(self, url: str, since: float) -> bool:
        """Clear the CloudFlare challenge of the site that `url` is on.

        Args:
            url (str): The URL that got challenged.
            since (float): When the challenged request was started. A clearance
                obtained after this (by another request) is used instead of
                solving again.

        Returns:
            bool: Whether the site is cleared, so that retrying the request
                makes sense.
        """
        if self._not_setup():
            return False

        host, site = self._site_of(url)
        while True:
            action = self._check(host, since)
            if action == "retry":
                return True
            if action == "skip":
                LOGGER.debug(f"Not clearing {site} again yet; it failed recently")
                return False
            if action == "solve":
                break
            sleep(1)

        solved = False
        try:
            solved = self._solve_site(site)
        finally:
            self._release(host, solved)
        return solved

    async def solve_async(self, url: str, since: float) -> bool:
        """Clear the CloudFlare challenge of the site that `url` is on.

        Args:
            url (str): The URL that got challenged.
            since (float): When the challenged request was started. A clearance
                obtained after this (by another request) is used instead of
                solving again.

        Returns:
            bool: Whether the site is cleared, so that retrying the request
                makes sense.
        """
        if self._not_setup():
            return False

        host, site = self._site_of(url)
        while True:
            action = self._check(host, since)
            if action == "retry":
                return True
            if action == "skip":
                LOGGER.debug(f"Not clearing {site} again yet; it failed recently")
                return False
            if action == "solve":
                break
            await async_sleep(1)

        solved = False
        try:
            solved = await self._solve_site_async(site)
        finally:
            self._release(host, solved)
        return solved
