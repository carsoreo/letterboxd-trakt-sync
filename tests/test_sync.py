import json
import os
import tempfile
import unittest
import zipfile
from datetime import datetime, timezone
from unittest import mock

from lbtrakt import __main__ as cli
from lbtrakt import letterboxd, sync
from lbtrakt.letterboxd import Watch

RSS = """<?xml version="1.0" encoding="utf-8"?>
<rss xmlns:letterboxd="https://letterboxd.com" xmlns:tmdb="https://themoviedb.org"><channel>
<item><title>Heat, 1995 - ★★★★½</title><guid>letterboxd-watch-1</guid>
 <letterboxd:watchedDate>2026-10-20</letterboxd:watchedDate><letterboxd:rewatch>Yes</letterboxd:rewatch>
 <letterboxd:filmTitle>Heat</letterboxd:filmTitle><letterboxd:filmYear>1995</letterboxd:filmYear>
 <letterboxd:memberRating>4.5</letterboxd:memberRating><tmdb:movieId>949</tmdb:movieId></item>
<item><title>A list</title><guid>letterboxd-list-9</guid></item>
<item><title>Review only</title><guid>letterboxd-review-3</guid><letterboxd:filmTitle>Alien</letterboxd:filmTitle></item>
</channel></rss>"""

DIARY = "﻿Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n" \
        "2026-01-02,Heat,1995,https://boxd.it/x,4.5,,,2026-01-01\n"
WATCHED = "Date,Name,Year,Letterboxd URI\n2026-01-02,Heat,1995,https://boxd.it/x\n2025-05-05,Alien,1979,https://boxd.it/y\n"
# attributes in the order Letterboxd writes them, and in another order
WATCHLIST = """<ul><li><div class="react-component" data-item-name="Don&#039;t Look Now (1973)" data-item-slug="dont-look-now"
 data-postered-identifier='{&quot;uid&quot;:&quot;film:1&quot;}' data-target-link="/film/dont-look-now/" ></div></li>
<li><div data-item-slug="fargo" data-item-name="Fargo (1996)"></div></li>
<li><div data-item-slug="../evil" data-item-name="Evil (2000)"></div></li></ul>"""
FILM = '<html><body class="film" data-type="film" data-tmdb-type="movie" data-tmdb-id="275"><p>Fargo</p></body></html>'
SERIES = '<html><body class="film" data-type="film" data-tmdb-type="tv" data-tmdb-id="30991"></body></html>'

RATINGS = "Date,Name,Year,Letterboxd URI,Rating\n2025-05-05,Alien,1979,https://boxd.it/y,5\n2026-02-01,Heat,1995,https://boxd.it/x,4\n"


def play(pid, tmdb, title, year, when):
    return {"id": pid, "watched_at": when, "movie": {"title": title, "year": year, "ids": {"tmdb": tmdb, "imdb": "tt1"}}}


class FakeTrakt:
    def __init__(self, history=(), ratings=(), unmatched=(), search=None, watchlist=()):
        self.history, self.ratings = list(history), list(ratings)
        self.watchlist = list(watchlist)  # TMDb ids
        self.added_history, self.added_ratings = [], []
        self.unmatched, self.search = set(unmatched), search or {}  # titles Trakt can't match by name

    def movie_history(self, start_at=None):
        return [p for p in self.history if not start_at or p["watched_at"] >= start_at]

    def movie_ratings(self):
        return self.ratings

    def find_movie(self, title, year):
        return self.search.get(title)

    def _add(self, store, movies):
        missing = [m for m in movies if "ids" not in m and m["title"] in self.unmatched]
        store += [m for m in movies if m not in missing]
        return {"added": len(movies) - len(missing), "not_found": missing}

    def add_history(self, movies):
        return self._add(self.added_history, movies)

    def add_ratings(self, movies):
        return self._add(self.added_ratings, movies)

    def watchlist_movies(self):
        return [{"movie": {"title": "x", "ids": {"tmdb": i}}} for i in self.watchlist]

    def add_watchlist(self, movies):
        missing = [m for m in movies if m["ids"]["tmdb"] in self.unmatched]
        self.watchlist += [m["ids"]["tmdb"] for m in movies if m not in missing]
        return {"added": len(movies) - len(missing), "not_found": missing}

    def remove_watchlist(self, movies):
        self.watchlist = [i for i in self.watchlist if {"ids": {"tmdb": i}} not in movies]
        return {"added": 0, "not_found": []}


class LetterboxdParsing(unittest.TestCase):
    def test_rss_keeps_only_diary_entries(self):
        w = letterboxd.parse_rss(RSS)
        self.assertEqual(len(w), 1)
        self.assertEqual((w[0].title, w[0].year, w[0].date, w[0].tmdb, w[0].rating, w[0].rewatch, w[0].source_id),
                         ("Heat", 1995, "2026-10-20", 949, 4.5, True, "letterboxd-watch-1"))

    def test_export_merges_diary_watched_and_ratings(self):
        w = {(x.title, x.date): x for x in letterboxd.parse_export(DIARY, WATCHED, RATINGS)}
        self.assertEqual(set(w), {("Heat", "2026-01-01"), ("Alien", None)})  # Heat not duplicated
        self.assertEqual(w[("Alien", None)].rating, 5.0)
        self.assertEqual(w[("Heat", "2026-01-01")].rating, 4.0)  # current rating beats the diary one

    def test_zip_ignores_deleted_and_orphaned_copies(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "export.zip")
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("diary.csv", DIARY)
                z.writestr("watched.csv", WATCHED)
                z.writestr("deleted/diary.csv", "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n")
                z.writestr("orphaned/watched.csv", "Date,Name,Year,Letterboxd URI\n")
            w = {(x.title, x.date) for x in letterboxd.read_export(path)}
        self.assertEqual(w, {("Heat", "2026-01-01"), ("Alien", None)})

    def test_import_csv_splits_under_limit(self):
        rows = [{"tmdbID": i, "imdbID": "", "Title": "x" * 200, "Year": 2000, "WatchedDate": "2026-01-01", "Rating10": ""}
                for i in range(6000)]
        chunks = letterboxd.import_csv_chunks(rows)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertLessEqual(len(c.encode()), letterboxd.MAX_IMPORT_BYTES)
            self.assertTrue(c.startswith("tmdbID,"))
        self.assertEqual(sum(c.count("\n") - 1 for c in chunks), 6000)


    def test_watchlist_page_gives_slugs_and_titles(self):
        self.assertEqual(letterboxd.parse_watchlist(WATCHLIST),
                         {"dont-look-now": "Don't Look Now (1973)", "fargo": "Fargo (1996)"})  # odd slug dropped

    def test_film_page_gives_tmdb_id_for_movies_only(self):
        self.assertEqual(letterboxd.parse_film_tmdb(FILM), 275)
        self.assertIsNone(letterboxd.parse_film_tmdb(SERIES))
        self.assertIsNone(letterboxd.parse_film_tmdb("<html><body>Just a moment...</body></html>"))

    def test_watchlist_pages_are_read_until_one_has_no_films(self):
        pages = {"https://letterboxd.com/me/watchlist/page/1/": WATCHLIST,
                 "https://letterboxd.com/me/watchlist/page/2/": '<div data-item-slug="heat" data-item-name="Heat (1995)">',
                 "https://letterboxd.com/me/watchlist/page/3/": "<p>nothing here</p>"}
        asked = []
        with mock.patch.object(letterboxd, "_get", lambda url: asked.append(url) or pages[url]), \
                mock.patch.object(letterboxd, "PAGE_PAUSE", 0):
            self.assertEqual(list(letterboxd.fetch_watchlist("me")), ["dont-look-now", "fargo", "heat"])
        self.assertEqual(asked, list(pages))


class LetterboxdToTrakt(unittest.TestCase):
    def test_adds_new_skips_existing_and_remembers(self):
        t = FakeTrakt(history=[play(1, 949, "Heat", 1995, "2026-10-20T12:00:00.000Z")])
        state = {}
        new = Watch("Alien", 1979, "2026-10-19", tmdb=348, rating=5.0, source_id="g2")
        dup = Watch("Heat", 1995, "2026-10-20", tmdb=949, source_id="g1")
        s = sync.letterboxd_to_trakt(t, [dup, new], state)
        self.assertEqual((s["added"], s["already_on_trakt"]), (1, 1))
        self.assertEqual(t.added_history, [{"ids": {"tmdb": 348}, "watched_at": "2026-10-19T12:00:00.000Z"}])
        self.assertEqual(t.added_ratings, [{"ids": {"tmdb": 348}, "rating": 10}])
        # second run: guids remembered, nothing re-sent
        s2 = sync.letterboxd_to_trakt(t, [dup, new], state)
        self.assertEqual(s2["checked"], 0)

    def test_undated_watch_matches_any_play_and_uses_release_date(self):
        t = FakeTrakt(history=[play(1, 949, "Heat", 1995, "2020-01-01T20:00:00.000Z")])
        s = sync.letterboxd_to_trakt(t, [Watch("Heat", 1995, None), Watch("Alien", 1979, None)], {}, sync_ratings=False)
        self.assertEqual(s["added"], 1)
        self.assertEqual(t.added_history, [{"title": "Alien", "year": 1979, "watched_at": "released"}])

    def test_dated_entry_matches_despite_year_mismatch(self):
        # Letterboxd says 2019, Trakt says 2020; same title on the same day is the same viewing
        t = FakeTrakt(history=[play(1, 581734, "Sound of Metal", 2020, "2026-05-11T12:00:00.000Z")])
        s = sync.letterboxd_to_trakt(t, [Watch("Sound of Metal", 2019, "2026-05-11")], {}, sync_ratings=False)
        self.assertEqual((s["added"], s["already_on_trakt"]), (0, 1))

    def test_unmatched_title_found_by_search_and_resent(self):
        t = FakeTrakt(unmatched={"The Godfather Part II", "Cowboy Bebop"},
                      search={"The Godfather Part II": {"tmdb": 240}})
        s = sync.letterboxd_to_trakt(t, [Watch("The Godfather Part II", 1974, None, rating=5.0),
                                         Watch("Cowboy Bebop", 1998, None)], {})
        self.assertEqual(s["added"], 1)
        self.assertEqual(s["not_found"], [{"title": "Cowboy Bebop", "year": 1998, "watched_at": "released"}])
        self.assertEqual(t.added_history, [{"watched_at": "released", "ids": {"tmdb": 240}}])
        self.assertEqual(t.added_ratings, [{"rating": 10, "ids": {"tmdb": 240}}])

    def test_titles_match_ignoring_punctuation(self):
        t = FakeTrakt(history=[play(1, 240, "The Godfather: Part II", 1974, "1974-12-20T00:00:00.000Z")])
        s = sync.letterboxd_to_trakt(t, [Watch("The Godfather Part II", 1974, None)], {}, sync_ratings=False)
        self.assertEqual(s["added"], 0)

    def test_undated_entry_matches_year_off_by_one(self):
        t = FakeTrakt(history=[play(1, 1339713, "Obsession", 2026, "2026-05-16T02:00:00.000Z")])
        s = sync.letterboxd_to_trakt(t, [Watch("Obsession", 2025, None)], {}, sync_ratings=False)
        self.assertEqual(s["added"], 0)

    def test_play_dated_before_1970_is_recognised(self):
        # Trakt dates an undated film on its release day; Windows can't put such a date in local time
        t = FakeTrakt(history=[play(1, 567, "Rear Window", 1954, "1954-09-01T12:00:00.000Z")])
        s = sync.letterboxd_to_trakt(t, [Watch("Rear Window", 1954, None)], {}, sync_ratings=False)
        self.assertEqual((s["added"], s["already_on_trakt"]), (0, 1))

    def test_undated_remake_not_confused(self):
        t = FakeTrakt(history=[play(1, 948, "Halloween", 1978, "2023-04-05T12:00:00.000Z")])
        s = sync.letterboxd_to_trakt(t, [Watch("Halloween", 2018, None)], {}, sync_ratings=False)
        self.assertEqual(s["added"], 1)

    def test_unchanged_rating_not_resent(self):
        t = FakeTrakt(ratings=[{"rating": 9, "movie": {"title": "Heat", "year": 1995, "ids": {"tmdb": 949}}}])
        sync.letterboxd_to_trakt(t, [Watch("Heat", 1995, "2026-10-20", tmdb=949, rating=4.5),
                                     Watch("heat", 1995, None, rating=4.5)], {})  # CSV rows have no tmdb id
        self.assertEqual(t.added_ratings, [])

    def test_dry_run_changes_nothing(self):
        t, state = FakeTrakt(), {}
        s = sync.letterboxd_to_trakt(t, [Watch("Heat", 1995, "2026-10-20", tmdb=949)], state, dry_run=True)
        self.assertEqual((s["added"], t.added_history, state), (1, [], {}))


class WatchlistToTrakt(unittest.TestCase):
    IDS = {"fargo": 275, "heat": 949, "alien": 348, "cowboy-bebop": None}

    def run_sync(self, t, state, slugs, dry_run=False):
        self.looked_up = []
        films = {s: s.title() for s in slugs}
        return sync.watchlist_to_trakt(t, films, lambda s: self.looked_up.append(s) or self.IDS[s], state, dry_run)

    def test_adds_what_trakt_lacks_and_looks_each_film_up_once(self):
        t, state = FakeTrakt(watchlist=[949]), {}  # Heat was put on Trakt by hand
        s = self.run_sync(t, state, ["fargo", "heat", "cowboy-bebop"])
        self.assertEqual((s["on_letterboxd"], s["added"], s["already_on_trakt"], s["not_found"]),
                         (3, ["Fargo"], 1, ["Cowboy-Bebop"]))
        self.assertEqual(t.watchlist, [949, 275])
        self.assertEqual(state["watchlist_added"], {"275": "Fargo"})
        s = self.run_sync(t, state, ["fargo", "heat", "cowboy-bebop"])
        self.assertEqual((s["added"], self.looked_up), ([], ["cowboy-bebop"]))  # only the series is asked about again

    def test_film_taken_off_trakt_is_not_put_back(self):
        t, state = FakeTrakt(), {}
        self.run_sync(t, state, ["fargo"])
        t.watchlist = []  # watched in another app: Trakt drops it from the watchlist
        self.assertEqual(self.run_sync(t, state, ["fargo"])["added"], [])
        self.assertEqual(t.watchlist, [])

    def test_removes_only_what_it_added(self):
        t, state = FakeTrakt(watchlist=[949]), {}
        self.run_sync(t, state, ["fargo", "heat"])
        s = self.run_sync(t, state, ["alien"])  # Fargo and Heat left the Letterboxd watchlist
        self.assertEqual((s["added"], s["removed"]), (["Alien"], ["Fargo"]))
        self.assertEqual(t.watchlist, [949, 348])  # Heat, added by hand, stays
        self.assertEqual(state["watchlist_added"], {"348": "Alien"})
        self.run_sync(t, state, ["alien", "fargo"])  # back on Letterboxd: added again
        self.assertEqual(t.watchlist, [949, 348, 275])

    def test_empty_read_removes_nothing(self):
        t, state = FakeTrakt(), {}
        self.run_sync(t, state, ["fargo"])
        self.assertEqual(self.run_sync(t, state, [])["removed"], [])
        self.assertEqual((t.watchlist, state["watchlist_added"]), ([275], {"275": "Fargo"}))

    def test_film_trakt_does_not_know_is_reported_and_tried_again(self):
        t, state = FakeTrakt(unmatched={275}), {}
        s = self.run_sync(t, state, ["fargo"])
        self.assertEqual((s["added"], s["not_found"], state["watchlist_added"]), ([], ["Fargo"], {}))
        t.unmatched = set()
        self.assertEqual(self.run_sync(t, state, ["fargo"])["added"], ["Fargo"])

    def test_dry_run_changes_nothing(self):
        t, state = FakeTrakt(watchlist=[275]), {"watchlist_added": {"275": "Fargo"}}
        s = self.run_sync(t, state, ["heat"], dry_run=True)
        self.assertEqual((s["added"], s["removed"]), (["Heat"], ["Fargo"]))
        self.assertEqual((t.watchlist, state), ([275], {"watchlist_added": {"275": "Fargo"}}))

    def test_sync_goes_on_when_letterboxd_refuses_the_watchlist_page(self):
        with tempfile.TemporaryDirectory() as d:
            config = os.path.join(d, "config.json")
            with open(config, "w", encoding="utf-8") as f:
                json.dump({"letterboxd_username": "me", "trakt_client_id": "id"}, f)
            lines = []
            with mock.patch.object(letterboxd, "fetch_rss", lambda name: []), \
                    mock.patch.object(letterboxd, "fetch_watchlist", side_effect=OSError("HTTP Error 403: Forbidden")), \
                    mock.patch.object(cli, "log", lines.append):
                cli.main(["--config", config, "sync"])
            self.assertEqual(lines[-1], "Letterboxd watchlist -> Trakt: skipped (HTTP Error 403: Forbidden)")
            with open(os.path.join(d, "state.json"), encoding="utf-8") as f:
                self.assertIn("export_since", json.load(f))  # the rest of the run was saved


class TraktToLetterboxd(unittest.TestCase):
    def test_undated_import_dated_today_is_not_exported_back(self):
        t = FakeTrakt()
        state = {"export_since": "2000-01-01T00:00:00.000Z"}
        sync.letterboxd_to_trakt(t, [Watch("Raise the Red Lantern", 1991, None)], state, sync_ratings=False)
        # Trakt had no release date, so it logged the play "now"
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        t.history = [play(7, 10404, "Raise the Red Lantern", 1991, now)]
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(sync.trakt_to_letterboxd(t, state, d)["exported"], 0)

    def test_release_dated_imports_not_exported_but_later_rewatch_is(self):
        t = FakeTrakt()
        state = {"export_since": "2000-01-01T00:00:00.000Z"}
        sync.letterboxd_to_trakt(t, [Watch("Whiplash", 2014, None)], state, sync_ratings=False)
        t.history = [play(9, 244786, "Whiplash", 2014, "2030-01-01T12:00:00.000Z"),   # rewatch years later
                     play(8, 244786, "Whiplash", 2014, "2014-10-10T00:00:00.000Z")]   # imported, release date
        with tempfile.TemporaryDirectory() as d:
            s = sync.trakt_to_letterboxd(t, state, d)
            self.assertEqual(s["exported"], 1)
            with open(s["files"][0], encoding="utf-8") as f:
                self.assertIn("2030-01-01", f.read())

    def test_first_run_only_sets_watermark(self):
        state = {}
        s = sync.trakt_to_letterboxd(FakeTrakt(), state, "unused", now="2026-10-21T00:00:00.000Z")
        self.assertEqual((s["exported"], state["export_since"]), (0, "2026-10-21T00:00:00.000Z"))
        dry = {}
        sync.trakt_to_letterboxd(FakeTrakt(), dry, "unused", dry_run=True)
        self.assertEqual(dry, {})

    def test_exports_trakt_only_plays_once(self):
        t = FakeTrakt(history=[  # newest first, like the API
            play(3, 348, "Alien", 1979, "2026-10-21T02:00:00.000Z"),
            play(2, 949, "Heat", 1995, "2026-10-20T16:00:00.000Z"),
        ], ratings=[{"rating": 8, "movie": {"title": "Alien", "year": 1979, "ids": {"tmdb": 348}}}])
        state = {"export_since": "2026-10-01T00:00:00.000Z"}
        sync.letterboxd_to_trakt(t, [Watch("Heat", 1995, "2026-10-20", tmdb=949)], state)  # Heat came from Letterboxd
        with tempfile.TemporaryDirectory() as d:
            s = sync.trakt_to_letterboxd(t, state, d, now="2026-10-22T00:00:00.000Z")
            self.assertEqual(s["exported"], 1)
            with open(s["files"][0], encoding="utf-8") as f:
                text = f.read()
            self.assertIn("348,tt1,Alien,1979,", text)
            self.assertIn(",8", text)
            self.assertNotIn("Heat", text)
            again = sync.trakt_to_letterboxd(t, state, d, since="2026-10-01T00:00:00.000Z")
            self.assertEqual(again["exported"], 0)  # play id remembered
            self.assertEqual(len(os.listdir(d)), 1)


if __name__ == "__main__":
    unittest.main()
