"""Sync logic between Letterboxd watches and Trakt movie history.

state (a dict saved as JSON) remembers:
  lb_seen         identity keys of every Letterboxd viewing, so they are never exported back
  lb_undated      undated Letterboxd films -> time they were imported; Trakt plays of them up to then
                  (release-date or "now" placeholders) are Letterboxd's, not new watches
  synced_guids    RSS entries already pushed to Trakt
  export_since    Trakt plays after this time are exported to Letterboxd
  exported_ids    Trakt history ids already written to an import file
  lb_film_ids     Letterboxd film slug -> TMDb movie id, so each watchlist film is looked up once
  watchlist_added TMDb id -> title of the films this tool put on the Trakt watchlist; only these are ever removed
"""
import os
from datetime import date, datetime, timedelta, timezone

from .letterboxd import import_csv_chunks, norm


def local_date(iso):
    utc = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    try:
        local = utc.astimezone()
    except (OSError, OverflowError):  # Windows can't place dates before 1970 in local time: use today's UTC offset
        local = utc.astimezone(datetime.now().astimezone().tzinfo)
    return local.date().isoformat()


def play_keys(play, any_date=True):
    """Identity keys for a Trakt history item. '?' keys let undated Letterboxd films match any play."""
    m = play["movie"]
    day = local_date(play["watched_at"])
    keys = {f"d:{norm(m['title'])}|{day}"}
    for d in (day, "?") if any_date else (day,):
        keys.add(f"t:{norm(m['title'])}|{m.get('year')}|{d}")
        if m["ids"].get("tmdb"):
            keys.add(f"tmdb:{m['ids']['tmdb']}|{d}")
    return keys


def _movie_ref(w):
    if w.tmdb:
        return {"ids": {"tmdb": w.tmdb}}
    return {"title": w.title, "year": w.year}


def _post_with_search(trakt, post, items):
    """Post items; titles Trakt can't match by name are looked up with search and sent again by id."""
    res = post(items)
    added, missing, retry = res["added"], [], []
    for item in res["not_found"]:
        ids = "ids" not in item and trakt.find_movie(item["title"], item.get("year"))
        if ids:
            retry.append({k: v for k, v in dict(item, ids=ids).items() if k not in ("title", "year")})
        else:
            missing.append(item)
    if retry:
        again = post(retry)
        added += again["added"]
        missing += again["not_found"]
    return added, missing


def letterboxd_to_trakt(trakt, watches, state, sync_ratings=True, dry_run=False):
    synced = set(state.get("synced_guids", []))
    watches = [w for w in watches if not (w.source_id and w.source_id in synced)]
    summary = {"checked": len(watches), "added": 0, "already_on_trakt": 0, "ratings": 0, "not_found": []}
    if not watches:
        return summary

    dates = [w.date for w in watches]
    # a day early so time-zone shifts can't hide a same-day play; undated films need full history
    start = None if None in dates else (date.fromisoformat(min(dates)) - timedelta(days=1)).isoformat() + "T00:00:00.000Z"
    existing = set()
    for play in trakt.movie_history(start_at=start):
        existing |= play_keys(play)

    new = [w for w in watches if not (w.keys() & existing)]
    summary["already_on_trakt"] = len(watches) - len(new)
    history = [dict(_movie_ref(w), watched_at=f"{w.date}T12:00:00.000Z" if w.date else "released") for w in new]

    ratings = []
    if sync_ratings:
        current = {}
        for r in trakt.movie_ratings():
            m = r["movie"]
            current[m["ids"].get("tmdb")] = current[(norm(m["title"]), m.get("year"))] = r["rating"]
        latest = {}
        for w in watches:  # later entries win, so the newest Letterboxd rating is kept
            if w.rating:
                latest[w.tmdb or (norm(w.title), w.year)] = w
        for key, w in latest.items():
            r10 = max(1, min(10, round(w.rating * 2)))
            if current.get(key) != r10:
                ratings.append(dict(_movie_ref(w), rating=r10))

    if not dry_run:
        if history:
            summary["added"], summary["not_found"] = _post_with_search(trakt, trakt.add_history, history)
        if ratings:
            summary["ratings"] = _post_with_search(trakt, trakt.add_ratings, ratings)[0]
        seen = set(state.get("lb_seen", []))
        undated = state.setdefault("lb_undated", {})
        # a day of slack: Trakt logs "released" as now when it has no release date
        cutoff = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        for w in watches:
            seen |= w.keys()
            if not w.date:
                for k in w.keys():
                    undated.setdefault(k, cutoff)
            if w.source_id:
                synced.add(w.source_id)
        state["lb_seen"], state["synced_guids"] = sorted(seen), sorted(synced)
    else:
        summary["added"], summary["ratings"] = len(history), len(ratings)
    return summary


def trakt_to_letterboxd(trakt, state, out_dir, since=None, now=None, dry_run=False):
    """Write a Letterboxd import CSV of Trakt movie plays that didn't come from Letterboxd."""
    now = now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    since = since or state.get("export_since")
    if not since:  # first run: start from now rather than dumping the whole Trakt history
        if not dry_run:
            state["export_since"] = now
        return {"exported": 0, "files": [], "note": "first run, exporting plays from now on"}

    seen = set(state.get("lb_seen", []))
    undated = state.get("lb_undated", {})
    done = set(state.get("exported_ids", []))
    ratings = {r["movie"]["ids"].get("tmdb"): r["rating"] for r in trakt.movie_ratings()}
    rows, ids = [], []
    for play in reversed(trakt.movie_history(start_at=since)):  # oldest first
        if play["id"] in done or play_keys(play, any_date=False) & seen:
            continue
        # a film Letterboxd has without a date: plays up to its import are Letterboxd's; later rewatches export
        cutoffs = [undated[k] for k in play_keys(play) if k in undated]
        if cutoffs and play["watched_at"] <= max(cutoffs):
            continue
        m = play["movie"]
        rows.append({
            "tmdbID": m["ids"].get("tmdb") or "",
            "imdbID": m["ids"].get("imdb") or "",
            "Title": m["title"],
            "Year": m.get("year") or "",
            "WatchedDate": local_date(play["watched_at"]),
            "Rating10": ratings.get(m["ids"].get("tmdb"), ""),
        })
        ids.append(play["id"])

    files = []
    if rows and not dry_run:
        os.makedirs(out_dir, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        for n, text in enumerate(import_csv_chunks(rows), 1):
            path = os.path.join(out_dir, f"letterboxd-import-{stamp}{'-%d' % n if n > 1 else ''}.csv")
            with open(path, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            files.append(path)
    if not dry_run:
        state["exported_ids"] = sorted(done | set(ids))
        state["export_since"] = now
    return {"exported": len(rows), "files": files}


def watchlist_to_trakt(trakt, films, tmdb_id, state, dry_run=False):
    """Copy the Letterboxd watchlist, {slug: title}, to the Trakt watchlist.

    tmdb_id(slug) looks a film up on Letterboxd. A film is added once: when it later leaves the
    Trakt watchlist (Trakt drops it once it's watched, or you take it off there) it isn't put back.
    Films that leave the Letterboxd watchlist are removed from Trakt only if this tool added them.
    """
    ids = dict(state.get("lb_film_ids", {}))
    mine = dict(state.get("watchlist_added", {}))
    summary = {"on_letterboxd": len(films), "added": [], "already_on_trakt": 0, "removed": [], "not_found": []}
    wanted = {}
    for slug, title in films.items():
        # shortcut: a miss (TMDb has it as a TV series) is looked up again every run, cache misses if there are ever many
        tmdb = ids.get(slug) or tmdb_id(slug)
        if tmdb:
            ids[slug] = tmdb
            wanted[str(tmdb)] = title
        else:
            summary["not_found"].append(title)

    on_trakt = {str(i["movie"]["ids"].get("tmdb")) for i in trakt.watchlist_movies()}
    summary["already_on_trakt"] = len(on_trakt & wanted.keys())
    add = {k: t for k, t in wanted.items() if k not in mine and k not in on_trakt}
    # no films read is more likely a page that failed to load than an emptied watchlist: remove nothing
    gone = {k: t for k, t in mine.items() if k not in wanted} if films else {}
    remove = {k: t for k, t in gone.items() if k in on_trakt}
    if dry_run:
        summary["added"], summary["removed"] = list(add.values()), list(remove.values())
        return summary

    state["lb_film_ids"] = ids
    if add:
        res = trakt.add_watchlist([{"ids": {"tmdb": int(k)}} for k in add])
        unknown = {str(m.get("ids", {}).get("tmdb")) for m in res["not_found"]}
        for k, t in add.items():
            if k in unknown:
                summary["not_found"].append(t)
            else:
                mine[k] = t
                summary["added"].append(t)
        state["watchlist_added"] = mine  # kept even if the removal below fails
    if remove:
        trakt.remove_watchlist([{"ids": {"tmdb": int(k)}} for k in remove])
        summary["removed"] = list(remove.values())
    state["watchlist_added"] = {k: t for k, t in mine.items() if k not in gone}
    return summary
