import asyncio
import unittest
from socket import AF_INET
from time import time
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import requests
from aiohttp import TCPConnector, web
from aiohttp.abc import AbstractResolver

from backend.base.definitions import Constants, ProxyType
from backend.base.helpers import AsyncSession, Session
from backend.implementations.flaresolverr import FlareSolverr, FSCache

SOLVER_UA = "Mozilla/5.0 (Solver) Firefox/151.0"
CLEARANCE = "clearance-value-123"


def _settings(base_url: str = "http://solver:8191") -> MagicMock:
    settings = MagicMock()
    settings.return_value.sv.flaresolverr_base_url = base_url
    settings.return_value.sv.proxy_type = ProxyType.NONE
    return settings


def _solution(url: str, cookie_domain: str, **cookie: Any) -> Dict[str, Any]:
    return {
        "status": "ok",
        "message": "Success",
        "solution": {
            "url": url,
            "status": 200,
            "userAgent": SOLVER_UA,
            "headers": {},
            "response": "<html></html>",
            "cookies": [{
                "name": "cf_clearance",
                "value": CLEARANCE,
                "domain": cookie_domain,
                "path": "/",
                "httpOnly": True,
                "secure": True,
                "sameSite": "None",
                **cookie
            }]
        }
    }


class fscache(unittest.TestCase):
    def setUp(self) -> None:
        FSCache.clear()

    def test_byparr_cookie_uses_expires(self):
        "Byparr (Playwright) names the expiry `expires`, not `expiry`"
        expires = time() + 3600
        FSCache.set_clearance(
            _solution("https://fs2.comicfiles.ru/", ".comicfiles.ru",
                      expires=expires)["solution"]
        )
        self.assertEqual(
            FSCache.get_clearances(), [("comicfiles.ru", CLEARANCE)]
        )
        self.assertEqual(FSCache.clearances["comicfiles.ru"][1], expires)

    def test_flaresolverr_cookie_uses_expiry(self):
        expiry = time() + 3600
        FSCache.set_clearance(
            _solution("https://getcomics.org/", ".getcomics.org",
                      expiry=expiry)["solution"]
        )
        self.assertEqual(FSCache.clearances["getcomics.org"][1], expiry)

    def test_session_cookie_gets_default_lifetime(self):
        FSCache.set_clearance(
            _solution("https://getcomics.org/", "getcomics.org",
                      expires=-1)["solution"]
        )
        self.assertAlmostEqual(
            FSCache.clearances["getcomics.org"][1],
            time() + Constants.FS_SESSION_COOKIE_LIFETIME,
            delta=5
        )

    def test_value_is_stored_without_cookie_attributes(self):
        "Sending SameSite/Path/... inside the value makes CF reject it"
        FSCache.set_clearance(
            _solution("https://getcomics.org/", ".getcomics.org",
                      expires=time() + 60)["solution"]
        )
        self.assertEqual(FSCache.get_clearances()[0][1], CLEARANCE)

    def test_user_agent_follows_clearances(self):
        self.assertEqual(
            FSCache.get_user_agent(), Constants.DEFAULT_USERAGENT
        )
        FSCache.set_clearance(
            _solution("https://getcomics.org/", ".getcomics.org",
                      expires=time() + 60)["solution"]
        )
        self.assertEqual(FSCache.get_user_agent(), SOLVER_UA)

    def test_expired_clearance_is_dropped(self):
        FSCache.set_clearance(
            _solution("https://getcomics.org/", ".getcomics.org",
                      expires=time() + 60)["solution"]
        )
        FSCache.clearances["getcomics.org"] = (CLEARANCE, time() - 1, 0.0)
        self.assertEqual(FSCache.get_clearances(), [])
        self.assertEqual(
            FSCache.get_user_agent(), Constants.DEFAULT_USERAGENT
        )

    def test_cleared_since_matches_subdomains(self):
        before = time() - 1
        FSCache.set_clearance(
            _solution("https://fs2.comicfiles.ru/", ".comicfiles.ru",
                      expires=time() + 60)["solution"]
        )
        self.assertTrue(FSCache.cleared_since("fs1.comicfiles.ru", before))
        self.assertTrue(FSCache.cleared_since("comicfiles.ru", before))
        self.assertFalse(FSCache.cleared_since("getcomics.org", before))
        self.assertFalse(
            FSCache.cleared_since("fs1.comicfiles.ru", time() + 1)
        )


@patch("backend.implementations.flaresolverr.Settings", _settings())
class flaresolverr_solve(unittest.TestCase):
    def setUp(self) -> None:
        FSCache.clear()

    def _post(self, post: MagicMock, status: int, body: Any) -> None:
        post.return_value.status_code = status
        post.return_value.json.return_value = body

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_solves_site_front_page_not_the_file(self, post: MagicMock):
        self._post(post, 200, _solution(
            "https://fs2.comicfiles.ru/", ".comicfiles.ru",
            expires=time() + 3600
        ))
        file_url = "https://fs2.comicfiles.ru/2023.12.27/Titans%20006.cbz"

        self.assertTrue(FlareSolverr().solve(file_url, time()))

        sent = post.call_args.kwargs["json"]
        self.assertEqual(sent["url"], "https://fs2.comicfiles.ru/")
        self.assertEqual(
            sent["maxTimeout"], Constants.FS_RESOLVE_TIMEOUT * 1000
        )
        self.assertEqual(
            FSCache.get_clearances(), [("comicfiles.ru", CLEARANCE)]
        )

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_failed_solve_does_not_raise(self, post: MagicMock):
        "Byparr answers a timeout with 408 and no `solution`"
        self._post(post, 408, {
            "detail": "Timed out while loading the page or solving the challenge"
        })
        self.assertFalse(
            FlareSolverr().solve("https://fs2.comicfiles.ru/a.cbz", time())
        )
        self.assertEqual(FSCache.get_clearances(), [])

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_non_json_failure_does_not_raise(self, post: MagicMock):
        post.return_value.status_code = 502
        post.return_value.json.side_effect = ValueError
        self.assertFalse(
            FlareSolverr().solve("https://fs2.comicfiles.ru/a.cbz", time())
        )

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_failed_site_is_not_retried_right_away(self, post: MagicMock):
        self._post(post, 500, {"status": "error", "message": "Timeout"})
        fs = FlareSolverr()
        self.assertFalse(fs.solve("https://fs2.comicfiles.ru/a.cbz", time()))
        self.assertFalse(fs.solve("https://fs2.comicfiles.ru/b.cbz", time()))
        self.assertEqual(post.call_count, 1)

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_clearance_by_other_request_is_reused(self, post: MagicMock):
        started = time() - 1
        FSCache.set_clearance(_solution(
            "https://fs2.comicfiles.ru/", ".comicfiles.ru",
            expires=time() + 60
        )["solution"])
        self.assertTrue(
            FlareSolverr().solve("https://fs1.comicfiles.ru/a.cbz", started)
        )
        post.assert_not_called()

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_no_clearance_in_solution(self, post: MagicMock):
        "Site wasn't actually challenged: retrying won't help"
        body = _solution("https://getcomics.org/", ".getcomics.org")
        body["solution"]["cookies"] = []
        self._post(post, 200, body)
        self.assertFalse(
            FlareSolverr().solve("https://getcomics.org/dc/x/", time())
        )


@patch("backend.implementations.flaresolverr.Settings", _settings(""))
class flaresolverr_not_setup(unittest.TestCase):
    def setUp(self) -> None:
        FSCache.clear()

    @patch("backend.implementations.flaresolverr.StatusHandlers")
    @patch("backend.implementations.flaresolverr.requests.post")
    def test_not_setup(self, post: MagicMock, _status: MagicMock):
        self.assertFalse(
            FlareSolverr().solve("https://getcomics.org/dc/x/", time())
        )
        post.assert_not_called()


def _fake_response(
    url: str, status: int, challenge: bool = False
) -> MagicMock:
    response = MagicMock()
    response.url = url
    response.status_code = status
    response.headers = {"cf-mitigated": "challenge"} if challenge else {}
    response.request.method = "GET"
    response.request.url = url
    return response


@patch("backend.implementations.flaresolverr.Settings", _settings())
class sync_session(unittest.TestCase):
    """The flow of a GetComics download link: getcomics.org/dls/... redirects
    to the file on fs2.comicfiles.ru, which is challenged."""

    FILE = "https://fs2.comicfiles.ru/2023.12.27/Titans%20006.cbz"

    def setUp(self) -> None:
        FSCache.clear()

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_challenge_is_cleared_and_request_repeated(self, post: MagicMock):
        post.return_value.status_code = 200
        post.return_value.json.return_value = _solution(
            "https://fs2.comicfiles.ru/", ".comicfiles.ru",
            expires=time() + 3600
        )
        sent: List[Dict[str, Any]] = []

        def fake_request(ssn: Session, method: str, url: str, *_: Any):
            prepared = ssn.prepare_request(requests.Request(method, self.FILE))
            sent.append({
                "ua": prepared.headers.get("User-Agent"),
                "cookie": prepared.headers.get("Cookie")
            })
            if prepared.headers.get("Cookie") == f"cf_clearance={CLEARANCE}":
                return _fake_response(self.FILE, 200)
            return _fake_response(self.FILE, 403, challenge=True)

        with patch.object(
            requests.Session, "request", autospec=True,
            side_effect=fake_request
        ), Session() as ssn:
            result = ssn.get("https://getcomics.org/dls/abc")

        self.assertEqual(result.status_code, 200)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0]["ua"], Constants.DEFAULT_USERAGENT)
        self.assertIsNone(sent[0]["cookie"])
        self.assertEqual(sent[1]["ua"], SOLVER_UA)
        self.assertEqual(sent[1]["cookie"], f"cf_clearance={CLEARANCE}")

    def test_clearance_is_only_sent_to_its_domain(self):
        FSCache.set_clearance(_solution(
            "https://fs2.comicfiles.ru/", ".comicfiles.ru",
            expires=time() + 3600
        )["solution"])
        with Session() as ssn:
            ssn._apply_clearances()
            to_file = ssn.prepare_request(requests.Request("GET", self.FILE))
            to_gc = ssn.prepare_request(
                requests.Request("GET", "https://getcomics.org/dls/abc")
            )
        self.assertEqual(
            to_file.headers.get("Cookie"), f"cf_clearance={CLEARANCE}"
        )
        self.assertIsNone(to_gc.headers.get("Cookie"))

    @patch("backend.implementations.flaresolverr.requests.post")
    def test_unsolved_challenge_returns_403(self, post: MagicMock):
        post.return_value.status_code = 408
        post.return_value.json.return_value = {"detail": "Timed out"}

        with patch.object(
            requests.Session, "request", autospec=True,
            return_value=_fake_response(self.FILE, 403, challenge=True)
        ) as request, Session() as ssn:
            result = ssn.get("https://getcomics.org/dls/abc")

        self.assertEqual(result.status_code, 403)
        self.assertEqual(request.call_count, 1)


class _StaticResolver(AbstractResolver):
    "Resolves every host to localhost, so tests can use real host names."

    async def resolve(self, host: str, port: int = 0, family: int = AF_INET):
        return [{
            "hostname": host, "host": "127.0.0.1", "port": port,
            "family": AF_INET, "proto": 0, "flags": 0
        }]

    async def close(self) -> None:
        return


class async_session(unittest.TestCase):
    """Same flow against a real local server: a GetComics link that redirects
    to a challenged file host, and a solver that clears the host."""

    def setUp(self) -> None:
        FSCache.clear()

    def test_redirect_to_challenged_host(self):
        asyncio.run(self._redirect_to_challenged_host())

    async def _redirect_to_challenged_host(self):
        solver_requests: List[Dict[str, Any]] = []
        file_requests: List[Dict[str, Any]] = []

        async def solver(request: web.Request) -> web.Response:
            body = await request.json()
            solver_requests.append(body)
            return web.json_response(_solution(
                body["url"], ".comicfiles.test", expires=time() + 3600
            ))

        async def dls(request: web.Request) -> web.Response:
            port = request.url.port
            raise web.HTTPFound(f"http://fs2.comicfiles.test:{port}/file.cbz")

        async def file(request: web.Request) -> web.Response:
            file_requests.append({
                "cookie": request.cookies.get("cf_clearance"),
                "ua": request.headers.get("User-Agent")
            })
            if (
                request.cookies.get("cf_clearance") == CLEARANCE
                and request.headers.get("User-Agent") == SOLVER_UA
            ):
                return web.Response(
                    body=b"CBZ", content_type="application/octet-stream"
                )
            return web.Response(
                status=403, text="Just a moment...",
                headers={"cf-mitigated": "challenge"}
            )

        app = web.Application()
        app.router.add_post("/v1", solver)
        app.router.add_get("/dls/{token}", dls)
        app.router.add_get("/file.cbz", file)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1] # type: ignore

        try:
            with patch(
                "backend.implementations.flaresolverr.Settings",
                _settings(f"http://127.0.0.1:{port}")
            ):
                session = AsyncSession()
                await session._connector.close() # type: ignore
                session._connector = TCPConnector(resolver=_StaticResolver())
                async with session:
                    response = await session.get(
                        f"http://getcomics.test:{port}/dls/abc"
                    )
                    body = await response.read()

            self.assertEqual(response.status, 200)
            self.assertEqual(body, b"CBZ")
            self.assertEqual(
                [r["url"] for r in solver_requests],
                [f"http://fs2.comicfiles.test:{port}/"]
            )
            self.assertEqual(file_requests[0]["cookie"], None)
            self.assertEqual(file_requests[-1]["cookie"], CLEARANCE)
            self.assertEqual(file_requests[-1]["ua"], SOLVER_UA)
        finally:
            await runner.cleanup()


if __name__ == "__main__":
    unittest.main()
