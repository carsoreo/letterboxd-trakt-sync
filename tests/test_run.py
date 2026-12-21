import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

from lbtrakt import __main__ as cli
from lbtrakt.trakt import TraktError


class Stop(Exception):
    pass


class RunLoop(unittest.TestCase):
    def waits(self, outcomes):
        """The seconds `run` sleeps after each round; a round ends as its outcome says (None: it worked)."""
        slept = []

        def sleep(seconds):
            slept.append(seconds)
            if len(slept) == len(outcomes):
                raise Stop

        def fetch(_username):
            outcome = outcomes[len(slept)]
            if outcome:
                raise outcome
            return []

        with tempfile.TemporaryDirectory() as d:
            config = os.path.join(d, "config.json")
            with open(config, "w", encoding="utf-8") as f:
                json.dump({"letterboxd_username": "someone", "trakt_client_id": "id", "sync_watchlist": False, "interval_hours": 6}, f)
            with mock.patch.object(cli.time, "sleep", sleep), mock.patch.object(cli.letterboxd, "fetch_rss", fetch), \
                    mock.patch.object(cli.sync, "letterboxd_to_trakt", return_value="ok"), \
                    mock.patch.object(cli.sync, "trakt_to_letterboxd", return_value="ok"), mock.patch.object(cli, "log"):
                with self.assertRaises(Stop):
                    cli.main(["--config", config, "run"])
        return slept

    def test_a_round_that_works_waits_the_interval(self):
        self.assertEqual(self.waits([None, None]), [6 * 3600] * 2)

    def test_a_network_failure_is_tried_again_in_ten_minutes(self):
        self.assertEqual(self.waits([OSError("no network"), None, None]), [600, 6 * 3600, 6 * 3600])

    def test_three_quick_tries_then_the_usual_round_and_quick_again_after_it(self):
        down = OSError("no network")
        self.assertEqual(self.waits([down] * 6), [600, 600, 600, 6 * 3600, 600, 600])

    def test_a_trakt_error_waits_the_round(self):
        self.assertEqual(self.waits([TraktError("bad answer"), OSError("no network")]), [6 * 3600, 600])

    def test_a_refusal_from_the_site_is_not_asked_again_soon(self):
        refused = urllib.error.HTTPError("https://letterboxd.com/someone/rss/", 403, "Forbidden", None, None)
        self.assertEqual(self.waits([refused, OSError("no network"), refused]), [6 * 3600, 600, 6 * 3600])

    def test_wait_seconds(self):
        self.assertEqual([cli.wait_seconds(n, 2) for n in (0, 1, 3, 4)], [7200, 600, 600, 7200])


if __name__ == "__main__":
    unittest.main()
