import asyncio
import unittest
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientError

from backend.base.custom_exceptions import (DownloadLinkBroken,
                                            DownloadLinkChallenged,
                                            DownloadServiceRateLimitReached,
                                            EnqueuingDownloadFailure)
from backend.base.definitions import (DownloadClientIdentifier,
                                      DownloadService,
                                      EnqueuingDownloadFailureReason,
                                      GCDownloadService)
from backend.implementations.download_preppers.ddl.GetComics import (
    GetComicsPrepper, _purify_link)

MODULE = "backend.implementations.download_preppers.ddl.GetComics"


def _response(status: int, url: str, headers: Dict[str, str] = {}):
    r = MagicMock()
    r.status = status
    r.ok = status < 400
    r.real_url = url
    r.headers = headers
    return r


def _session_returning(response: MagicMock) -> MagicMock:
    session_cls = MagicMock()
    session = session_cls.return_value.__aenter__.return_value
    session.get = AsyncMock(return_value=response)
    session_cls.return_value.__aexit__ = AsyncMock(return_value=False)
    return session_cls


class purify_link(unittest.TestCase):
    def _purify(self, service: GCDownloadService, response: MagicMock):
        with patch(f"{MODULE}.AsyncSession", _session_returning(response)):
            return asyncio.run(
                _purify_link(service, "https://getcomics.org/dls/abc")
            )

    def test_getcomics_429_on_other_service_is_rate_limit(self):
        """GetComics' /dls/ redirect sits in front of MediaFire, Mega and
        Pixeldrain links too; its 429 must not mark those links broken."""
        for service in (
            GCDownloadService.MEDIAFIRE,
            GCDownloadService.MEGA,
            GCDownloadService.PIXELDRAIN,
            GCDownloadService.GETCOMICS
        ):
            with self.subTest(service=service):
                with self.assertRaises(DownloadServiceRateLimitReached) as e:
                    self._purify(
                        service,
                        _response(429, "https://getcomics.org/dls/abc")
                    )
                self.assertEqual(e.exception.service, DownloadService.GETCOMICS)

    def test_429_from_the_service_itself(self):
        with self.assertRaises(DownloadServiceRateLimitReached) as e:
            self._purify(
                GCDownloadService.PIXELDRAIN,
                _response(429, "https://pixeldrain.com/u/abc")
            )
        self.assertEqual(e.exception.service, DownloadService.PIXELDRAIN)

    def test_challenge_is_not_broken(self):
        with self.assertRaises(DownloadLinkChallenged):
            self._purify(
                GCDownloadService.GETCOMICS,
                _response(
                    403, "https://fs2.comicfiles.ru/a.cbz",
                    {"cf-mitigated": "challenge"}
                )
            )

    def test_plain_403_is_broken(self):
        with self.assertRaises(DownloadLinkBroken):
            self._purify(
                GCDownloadService.GETCOMICS,
                _response(403, "https://fs2.comicfiles.ru/a.cbz")
            )

    def test_404_is_broken(self):
        with self.assertRaises(DownloadLinkBroken):
            self._purify(
                GCDownloadService.MEDIAFIRE,
                _response(404, "https://getcomics.org/dls/abc")
            )


def _prepper() -> GetComicsPrepper:
    prepper = GetComicsPrepper.__new__(GetComicsPrepper)
    prepper.link = prepper.web_link = "https://getcomics.org/dc/titans-6-2023/"
    prepper._web_title = "Titans #6 (2023)"
    prepper.volume_id = 45
    prepper.issue_id = 1748
    prepper.force_match = False
    return prepper


def _group(*links: Any) -> Dict[str, Any]:
    by_service: Dict[GCDownloadService, list] = {}
    for service, link in links:
        by_service.setdefault(service, []).append(link)
    return {
        "web_sub_title": "Titans #6",
        "info": {"issue_number": 6.0},
        "links": by_service
    }


@patch(f"{MODULE}.iter_commit", lambda x: x)
@patch(f"{MODULE}.add_to_blocklist")
class purify_download_group(unittest.TestCase):
    def test_unavailable_links_are_skipped_not_blocklisted(
            self, add_to_blocklist: MagicMock):
        links = [
            (GCDownloadService.MEGA, "https://getcomics.org/dls/mega"),
            (GCDownloadService.MEDIAFIRE, "https://getcomics.org/dls/mf"),
            (GCDownloadService.GETCOMICS, "https://getcomics.org/dls/main"),
            (GCDownloadService.PIXELDRAIN, "https://getcomics.org/dls/pd")
        ]
        purify = AsyncMock(side_effect=[
            DownloadServiceRateLimitReached(DownloadService.GETCOMICS),
            DownloadLinkChallenged(links[1][1]),
            ClientError(),
            ("https://pixeldrain.com/u/x", DownloadClientIdentifier.PIXELDRAIN)
        ])
        with patch(f"{MODULE}._purify_link", purify):
            candidate, next_index, unavailable = asyncio.run(
                _prepper()._GetComicsPrepper__purify_download_group(
                    _group(*links), links, 0
                )
            )

        self.assertEqual(candidate[0], GCDownloadService.PIXELDRAIN)
        self.assertEqual(next_index, 4)
        self.assertTrue(unavailable)
        add_to_blocklist.assert_not_called()

    def test_broken_link_is_blocklisted(self, add_to_blocklist: MagicMock):
        links = [(GCDownloadService.MEDIAFIRE, "https://getcomics.org/dls/mf")]
        purify = AsyncMock(side_effect=DownloadLinkBroken(links[0][1]))
        with patch(f"{MODULE}._purify_link", purify):
            candidate, _, unavailable = asyncio.run(
                _prepper()._GetComicsPrepper__purify_download_group(
                    _group(*links), links, 0
                )
            )
        self.assertIsNone(candidate)
        self.assertFalse(unavailable)
        add_to_blocklist.assert_called_once()

    def _test_paths(self, purify: AsyncMock):
        group = _group(
            (GCDownloadService.MEDIAFIRE, "https://getcomics.org/dls/mf"),
            (GCDownloadService.GETCOMICS, "https://getcomics.org/dls/main")
        )
        with patch(f"{MODULE}._purify_link", purify):
            with self.assertRaises(EnqueuingDownloadFailure) as e:
                _prepper()._GetComicsPrepper__test_paths([[group]])
        return e.exception.reason

    def test_rate_limited_article_is_not_no_working_links(
            self, _add_to_blocklist: MagicMock):
        """The article itself is blocklisted on NO_WORKING_LINKS, so a burst
        of 429s must not produce it."""
        reason = self._test_paths(AsyncMock(
            side_effect=DownloadServiceRateLimitReached(
                DownloadService.GETCOMICS
            )
        ))
        self.assertEqual(
            reason, EnqueuingDownloadFailureReason.ONLY_RATE_LIMITED_LINKS
        )

    def test_challenged_article_is_not_no_working_links(
            self, _add_to_blocklist: MagicMock):
        reason = self._test_paths(AsyncMock(
            side_effect=DownloadLinkChallenged("https://getcomics.org/dls/x")
        ))
        self.assertEqual(
            reason, EnqueuingDownloadFailureReason.ONLY_RATE_LIMITED_LINKS
        )

    def test_all_broken_is_no_working_links(
            self, _add_to_blocklist: MagicMock):
        reason = self._test_paths(AsyncMock(
            side_effect=DownloadLinkBroken("https://getcomics.org/dls/x")
        ))
        self.assertEqual(
            reason, EnqueuingDownloadFailureReason.NO_WORKING_LINKS
        )


class direct_download_challenge(unittest.TestCase):
    @patch("backend.implementations.download_clients.base.Session")
    def test_unsolved_challenge_raises_challenged(self, session_cls):
        from requests import HTTPError

        from backend.implementations.download_clients.base import \
            BaseDirectDownload

        response = MagicMock()
        response.status_code = 403
        response.url = "https://fs2.comicfiles.ru/a.cbz"
        response.headers = {"cf-mitigated": "challenge"}
        response.raise_for_status.side_effect = HTTPError(response=response)

        download = BaseDirectDownload.__new__(BaseDirectDownload)
        with patch.object(
            BaseDirectDownload, "_convert_to_pure_link",
            return_value="https://fs2.comicfiles.ru/a.cbz", create=True
        ), patch.object(
            BaseDirectDownload, "_fetch_pure_link", create=True
        ) as fetch, patch(
            "backend.implementations.download_clients.base.Volume"
        ), patch(
            "backend.implementations.download_clients.base.Settings"
        ):
            fetch.return_value.__enter__.return_value = response
            with self.assertRaises(DownloadLinkChallenged):
                BaseDirectDownload.__init__(
                    download,
                    download_link="https://fs2.comicfiles.ru/a.cbz",
                    volume_id=45,
                    covered_issues=6.0,
                    download_service=DownloadService.GETCOMICS,
                    source_name="GetComics",
                    web_link=None,
                    web_title=None,
                    web_sub_title=None
                )


if __name__ == "__main__":
    unittest.main()
