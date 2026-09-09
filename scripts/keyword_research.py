#!/usr/bin/env python3
"""
Keyword research, rank tracking, and metadata validation — no App Store
Connect credentials required. Everything here runs against Apple's public,
unauthenticated iTunes Search/Lookup APIs plus local logic, so it works
before you have an API key, or if you never want to give one.

What's real here and what's estimated, honestly:

REAL, directly measured, right now:
  - `competitors` / `lookup` — actual apps and their actual public listing
    data (name, developer, rating, category), pulled live.
  - `rank-track` / `rank-history` / `share-of-voice` — your app's (or a
    competitor's) actual position in Apple's public search results for a
    keyword, measured by searching for it, same as a user would see. This
    is the same underlying mechanism every paid ASO rank tracker (AppTweak,
    Sensor Tower, Mobile Action, App Radar, ...) uses — none of them have a
    privileged Apple API for this either, because Apple doesn't expose
    per-keyword ranking or impression data to anyone, including the app's
    own owner, through any channel. What they're selling on top of this is
    scale (many keywords/countries/device profiles, checked on schedule)
    and accumulated history — both of which `rank-track`'s local SQLite
    history table now gives you too. Caveat that applies equally to every
    tool in this category: Apple personalizes live search results per
    signed-in user/device, so a single automated check can differ modestly
    from what one specific person sees. There is no way to eliminate that
    variance — only average it out with repeated checks, which is exactly
    what `rank-history` is for.

ESTIMATED — clearly labeled every time it's shown:
  - `score`'s Popularity/Difficulty/Opportunity numbers are an original
    heuristic derived from public search-result signals (how many apps
    match a term, how established the top-ranking apps for it already
    are). Useful for narrowing a candidate list, not a real Apple
    performance number for any specific app. Apple's own popularity score
    for a keyword *does* exist, but only inside Apple Search Ads (a
    separate, optional credential — see SKILL.md's "room for improvement"
    notes for why that's not wired in here yet).

Usage:
    python3 keyword_research.py score "voice notes,note taking,transcription" --country us
    python3 keyword_research.py competitors "note taking app" --country us --limit 10
    python3 keyword_research.py lookup "https://apps.apple.com/us/app/spotify/id324684580"
    python3 keyword_research.py rank-track <your-app-id-or-url> "voice notes,transcription" --country us
    python3 keyword_research.py rank-history <your-app-id-or-url> --term "voice notes"
    python3 keyword_research.py share-of-voice --apps "Us:<id>,Rival:<id>" --keywords "voice notes,transcription"
    python3 keyword_research.py validate --title "..." --subtitle "..." --keywords "..."

iOS is the default everywhere. Pass --platform macos to run any of
score/competitors/rank-track/rank-history/share-of-voice against the Mac
App Store catalog instead — a genuinely separate catalog and result set
from iOS (App Store Connect stores Keywords per-platform too: Mac and iOS
versions of the same app have entirely independent Keywords fields).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, urlencode

import requests

ITUNES_SEARCH_URL = "https://itunes.apple.com/search"
ITUNES_LOOKUP_URL = "https://itunes.apple.com/lookup"
# Apple doesn't publish a rate limit for these endpoints; ~1 req/sec is the
# commonly used, conservative pace that avoids getting throttled.
REQUEST_DELAY_SECONDS = 1.0
MAX_RETRIES = 4
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
MAX_SEARCH_RESULTS = 200  # Apple's documented ceiling for this endpoint
CACHE_TTL_SECONDS = 6 * 3600

LIMITS = {"title": 30, "subtitle": 30, "keywords": 100}
DEFAULT_DB_PATH = Path(__file__).parent / "aso_data.db"
APP_STORE_URL_RE = re.compile(r"id(\d+)")

# iOS and Mac are genuinely separate catalogs on Apple's public search API —
# different entity value, different apps, different competitive landscape.
# Keywords (and rank) are stored per-platform on App Store Connect's side
# too (appStoreVersionLocalizations is tied to one platform's appStoreVersion),
# so research needs to match that split, not reuse iOS results for Mac.
PLATFORM_ENTITY = {"ios": "software", "macos": "macSoftware"}


# --------------------------------------------------------------------------
# HTTP layer — retry with backoff on Apple's undocumented rate limiting,
# plus an optional local cache so repeated runs (re-scoring the same
# candidate list, building a share-of-voice matrix) don't re-hit the
# network for data that's minutes old.
# --------------------------------------------------------------------------


def _request_with_retry(url: str, params: dict, timeout: int = 15) -> dict:
    last_exc = None
    for attempt in range(MAX_RETRIES):
        try:
            # quote_via=quote (not the urlencode default) so spaces become
            # %20, not +. Apple's search endpoint intermittently 404s on
            # +-encoded multi-word terms ("ai note taker" -> 404) while the
            # identical query with %20 returns 200 every time — a real,
            # reproducible quirk of this endpoint, not a rate limit or a
            # transient error, so retrying wouldn't have fixed it.
            r = requests.get(f"{url}?{urlencode(params, quote_via=quote)}", timeout=timeout)
        except requests.RequestException as exc:
            last_exc = exc
            time.sleep((2 ** attempt) + random.uniform(0, 0.5))
            continue
        if r.status_code == 200:
            return r.json()
        if r.status_code in RETRYABLE_STATUS and attempt < MAX_RETRIES - 1:
            time.sleep((2 ** attempt) + random.uniform(0, 0.5))
            continue
        r.raise_for_status()
    raise RuntimeError(f"GET {url} failed after {MAX_RETRIES} attempts: {last_exc}")


def _db(db_path=None) -> sqlite3.Connection:
    path = Path(db_path) if db_path else DEFAULT_DB_PATH
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS search_cache (
            cache_key TEXT PRIMARY KEY,
            fetched_at REAL NOT NULL,
            payload TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS rank_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_id TEXT NOT NULL,
            term TEXT NOT NULL,
            country TEXT NOT NULL,
            platform TEXT NOT NULL DEFAULT 'ios',
            rank INTEGER,
            out_of INTEGER NOT NULL,
            checked_at TEXT NOT NULL
        )"""
    )
    # Older databases won't have the platform column yet — add it rather
    # than forcing a fresh db (existing history stays, defaults to 'ios',
    # which is accurate for every row that predates Mac support).
    cols = {row[1] for row in conn.execute("PRAGMA table_info(rank_history)")}
    if "platform" not in cols:
        conn.execute("ALTER TABLE rank_history ADD COLUMN platform TEXT NOT NULL DEFAULT 'ios'")
    conn.commit()
    return conn


def _cache_key(**kw) -> str:
    raw = "|".join(f"{k}={v}" for k, v in sorted(kw.items()))
    return hashlib.sha256(raw.encode()).hexdigest()


def itunes_search(term: str, country: str = "us", limit: int = 50, use_cache: bool = True, db_path=None,
                   platform: str = "ios") -> list:
    if platform not in PLATFORM_ENTITY:
        raise ValueError(f"Unknown platform {platform!r} — expected one of {list(PLATFORM_ENTITY)}")
    limit = min(limit, MAX_SEARCH_RESULTS)
    key = _cache_key(kind="search", term=term, country=country, limit=limit, platform=platform)

    conn = _db(db_path) if use_cache else None
    if conn:
        row = conn.execute("SELECT payload, fetched_at FROM search_cache WHERE cache_key=?", (key,)).fetchone()
        if row and (time.time() - row[1]) < CACHE_TTL_SECONDS:
            conn.close()
            return json.loads(row[0])

    body = _request_with_retry(ITUNES_SEARCH_URL, {"term": term, "country": country, "entity": PLATFORM_ENTITY[platform], "limit": limit})
    results = body.get("results", [])

    if conn:
        conn.execute("INSERT OR REPLACE INTO search_cache VALUES (?, ?, ?)", (key, time.time(), json.dumps(results)))
        conn.commit()
        conn.close()
    return results


def itunes_lookup(app_id: str, country: str = "us") -> dict | None:
    """Public, unauthenticated per-app record — name, developer, category,
    rating, price, description. This is the *public* record only: it never
    includes an app's Keywords field, for this app or anyone else's — Apple
    doesn't expose that field to anyone but the app's own App Store Connect
    account, through any API or web page."""
    body = _request_with_retry(ITUNES_LOOKUP_URL, {"id": app_id, "country": country})
    results = body.get("results", [])
    return results[0] if results else None


def resolve_app_id(identifier: str) -> str:
    """Accept either a raw numeric App ID or a full apps.apple.com URL and
    return the numeric ID either way. This is the honest version of
    "give me a competitor's App Store URL": it resolves everything Apple
    does make public (see `itunes_lookup`) — never their Keywords field,
    which no URL or API exposes for any app."""
    identifier = identifier.strip()
    if identifier.isdigit():
        return identifier
    m = APP_STORE_URL_RE.search(identifier)
    if m:
        return m.group(1)
    raise ValueError(f"Not a numeric App ID or an apps.apple.com URL: {identifier!r}")


# --------------------------------------------------------------------------
# Keyword scoring (estimate — see module docstring)
# --------------------------------------------------------------------------


def _scale(value, low, high):
    """Clamp+scale a raw value into 1-100."""
    if high <= low:
        return 1
    pct = (value - low) / (high - low)
    return max(1, min(100, round(pct * 100)))


def score_keyword(term: str, country: str = "us", use_cache: bool = True, db_path=None, platform: str = "ios") -> dict:
    """
    Independent scoring heuristic (not a port of any third-party tool):

    Popularity: proxied by how many apps exist for this term — a term with
    very few matching apps is either extremely niche or barely searched;
    a term with a large, saturated result set suggests real, sustained
    search demand (that's *why* apps compete for it).

    Difficulty: proxied by how entrenched the top-ranking apps for this
    term already are — average rating count of the top 10 results, plus
    how many of them use the term directly in their app name (exact-title
    matches are the hardest incumbents to outrank).

    Opportunity: popularity weighted down by difficulty — same combinator
    concept common across ASO tools, independently computed here.

    Same formula for iOS and macOS — checked with real data first (see
    keyword_research.py's git history / SKILL.md) that Mac catalog match
    density for common terms is comparable to iOS, not systematically
    smaller, so no separate calibration was warranted.

    A real trap this scoring formula CANNOT see: intent mismatch. Popularity
    and difficulty are both computed purely from result-set size and rating
    counts — a term dominated by a completely different industry (e.g.
    "renter" surfacing Zillow/Realtor.com instead of design apps, or
    "decorator" surfacing icon/widget-theme apps instead of interior decor)
    can still score well, because those apps are real, popular, and
    Apple-categorized right alongside genuine competitors — category alone
    doesn't separate them (icon-widget apps and home-design apps are BOTH
    "Graphics & Design", for instance). There is no reliable way to detect
    this from numbers alone, so this function always returns the top
    competitor names too (see `top_competitors` below) — read them before
    trusting the score. A term whose top results aren't recognizably in
    your own product's business, regardless of how good the number looks,
    is not a match. This isn't an edge case to remember to check sometimes;
    treat every score as incomplete until you've read the names.
    """
    results = itunes_search(term, country=country, limit=50, use_cache=use_cache, db_path=db_path, platform=platform)
    result_count = len(results)

    top10 = results[:10]
    if top10:
        avg_rating_count = sum(a.get("userRatingCount", 0) or 0 for a in top10) / len(top10)
        title_matches = sum(1 for a in top10 if term.lower() in (a.get("trackName") or "").lower())
        title_match_ratio = title_matches / len(top10)
    else:
        avg_rating_count = 0
        title_match_ratio = 0

    top_competitors = [
        {"name": a.get("trackName"), "genre": a.get("primaryGenreName"), "ratingCount": a.get("userRatingCount", 0) or 0}
        for a in top10[:5]
    ]

    # Popularity: more matching apps -> more assumed demand. Scaled
    # generously since result counts vary hugely by term.
    popularity = _scale(result_count, low=0, high=50)

    # Difficulty: entrenched incumbents (high rating counts) + exact-title
    # saturation both make it harder to rank. Rating count scaled on a log
    # curve since it spans orders of magnitude.
    rating_component = _scale(math.log10(avg_rating_count + 1), low=0, high=5)  # 0 to 100k+ ratings
    difficulty = round(0.7 * rating_component + 0.3 * (title_match_ratio * 100))
    difficulty = max(1, min(100, difficulty))

    opportunity = round(popularity * (100 - difficulty) / 100)

    if opportunity >= 55 and difficulty <= 45:
        classification = "Sweet Spot"
    elif opportunity >= 40 and difficulty <= 60:
        classification = "Good Target"
    elif difficulty >= 75:
        classification = "High Competition"
    elif popularity <= 15:
        classification = "Low Volume"
    else:
        classification = "Moderate"

    return {
        "term": term,
        "country": country,
        "platform": platform,
        "result_count": result_count,
        "popularity": popularity,
        "difficulty": difficulty,
        "opportunity": opportunity,
        "classification": classification,
        "top_competitors": top_competitors,
    }


def score_keywords_batch(terms: list, country: str = "us", use_cache: bool = True, db_path=None, platform: str = "ios") -> list:
    scored = []
    for i, term in enumerate(terms):
        if i > 0:
            time.sleep(REQUEST_DELAY_SECONDS)
        scored.append(score_keyword(term.strip(), country=country, use_cache=use_cache, db_path=db_path, platform=platform))
    scored.sort(key=lambda s: s["opportunity"], reverse=True)
    return scored


def get_competitors(term: str, country: str = "us", limit: int = 10, use_cache: bool = True, db_path=None, platform: str = "ios") -> list:
    results = itunes_search(term, country=country, limit=limit, use_cache=use_cache, db_path=db_path, platform=platform)
    return [
        {
            "id": a.get("trackId"),
            "name": a.get("trackName"),
            "developer": a.get("artistName"),
            "rating": a.get("averageUserRating"),
            "ratingCount": a.get("userRatingCount"),
            "genre": a.get("primaryGenreName"),
            "url": a.get("trackViewUrl"),
        }
        for a in results
    ]


# --------------------------------------------------------------------------
# Rank tracking & share of voice (real, directly measured — see module
# docstring for exactly what "real" means here and its one caveat).
# --------------------------------------------------------------------------


def find_app_rank(term: str, app_id, country: str = "us", max_results: int = MAX_SEARCH_RESULTS,
                   use_cache: bool = False, db_path=None, platform: str = "ios"):
    """Return (rank, out_of) — rank is 1-indexed position in the public
    search results, or None if the app isn't in the top `max_results`."""
    results = itunes_search(term, country=country, limit=max_results, use_cache=use_cache, db_path=db_path, platform=platform)
    for i, a in enumerate(results, start=1):
        if str(a.get("trackId")) == str(app_id):
            return i, len(results)
    return None, len(results)


def track_ranks(app_id, terms: list, country: str = "us", record: bool = True,
                 use_cache: bool = False, db_path=None, platform: str = "ios") -> list:
    rows = []
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for i, term in enumerate(terms):
        if i > 0:
            time.sleep(REQUEST_DELAY_SECONDS)
        rank, out_of = find_app_rank(term, app_id, country=country, use_cache=use_cache, db_path=db_path, platform=platform)
        rows.append({"term": term, "rank": rank, "out_of": out_of})
        if record:
            conn = _db(db_path)
            conn.execute(
                "INSERT INTO rank_history (app_id, term, country, platform, rank, out_of, checked_at) VALUES (?,?,?,?,?,?,?)",
                (str(app_id), term, country, platform, rank, out_of, checked_at),
            )
            conn.commit()
            conn.close()
    return rows


def rank_history_for(app_id, term: str = None, limit: int = 30, db_path=None, platform: str = None) -> list:
    conn = _db(db_path)
    q = "SELECT term, country, platform, rank, out_of, checked_at FROM rank_history WHERE app_id=?"
    params = [str(app_id)]
    if term:
        q += " AND term=?"
        params.append(term)
    if platform:
        q += " AND platform=?"
        params.append(platform)
    q += " ORDER BY checked_at DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return rows


def share_of_voice(apps: list, terms: list, country: str = "us", max_results: int = 100,
                    use_cache: bool = False, db_path=None, platform: str = "ios"):
    """apps: list of (label, app_id) tuples.

    Direct-measured search position for each app across each term, right
    now. A visibility score per app is an original, transparent heuristic —
    linear position weighting across the tracked keyword set, conceptually
    the same as vendor "Visibility Score" metrics, not a port of any one
    of them.
    """
    matrix = {label: {} for label, _ in apps}
    for i, term in enumerate(terms):
        if i > 0:
            time.sleep(REQUEST_DELAY_SECONDS)
        results = itunes_search(term, country=country, limit=max_results, use_cache=use_cache, db_path=db_path, platform=platform)
        pos_by_id = {str(a.get("trackId")): idx for idx, a in enumerate(results, start=1)}
        for label, app_id in apps:
            matrix[label][term] = pos_by_id.get(str(app_id))

    scores = {}
    for label, _ in apps:
        contrib = sum((max_results + 1 - r) for r in matrix[label].values() if r)
        scores[label] = round(100 * contrib / (len(terms) * max_results), 1) if terms else 0.0
    return matrix, scores


# --------------------------------------------------------------------------
# Local metadata validation (pure, no network)
# --------------------------------------------------------------------------


def validate_metadata(title: str = "", subtitle: str = "", keywords: str = "") -> dict:
    """Pure local validation — no network call. Character limits and
    word-stem duplication across the three indexed fields."""
    issues = []
    counts = {"title": len(title), "subtitle": len(subtitle), "keywords": len(keywords)}
    for field, limit in LIMITS.items():
        if counts[field] > limit:
            issues.append(f"{field} is {counts[field]}/{limit} — over the limit")

    def words(s):
        return {w.strip(",.:-").lower() for w in s.replace(",", " ").split() if len(w) > 2}

    title_words, subtitle_words, keyword_words = words(title), words(subtitle), words(keywords)
    dup_title_subtitle = title_words & subtitle_words
    dup_title_keywords = title_words & keyword_words
    dup_subtitle_keywords = subtitle_words & keyword_words

    if dup_title_subtitle:
        issues.append(f"Title/Subtitle share words (wasted index space): {sorted(dup_title_subtitle)}")
    if dup_title_keywords:
        issues.append(f"Title/Keywords share words (wasted index space): {sorted(dup_title_keywords)}")
    if dup_subtitle_keywords:
        issues.append(f"Subtitle/Keywords share words (wasted index space): {sorted(dup_subtitle_keywords)}")

    return {"counts": counts, "limits": LIMITS, "issues": issues, "ok": not issues}


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("score", help="Score one or more comma-separated keywords (estimate)")
    s.add_argument("terms", help="Comma-separated keyword(s)")
    s.add_argument("--country", default="us")
    s.add_argument("--platform", default="ios", choices=list(PLATFORM_ENTITY))
    s.add_argument("--no-cache", action="store_true")
    s.add_argument("--db", default=None)

    c = sub.add_parser("competitors", help="List apps currently ranking for a search term")
    c.add_argument("term")
    c.add_argument("--country", default="us")
    c.add_argument("--platform", default="ios", choices=list(PLATFORM_ENTITY))
    c.add_argument("--limit", type=int, default=10)
    c.add_argument("--no-cache", action="store_true")
    c.add_argument("--db", default=None)

    l = sub.add_parser("lookup", help="Public iTunes record for an app, from its numeric ID or App Store URL")
    l.add_argument("app", help="Numeric App ID or an apps.apple.com URL")
    l.add_argument("--country", default="us")

    rt = sub.add_parser("rank-track", help="Measure your app's current organic search position for a set of keywords, and store the snapshot")
    rt.add_argument("app", help="Your app's numeric ID or App Store URL")
    rt.add_argument("keywords", help="Comma-separated keyword(s) to check")
    rt.add_argument("--country", default="us")
    rt.add_argument("--platform", default="ios", choices=list(PLATFORM_ENTITY))
    rt.add_argument("--no-record", action="store_true", help="Don't persist this snapshot to the local history DB")
    rt.add_argument("--db", default=None)

    rh = sub.add_parser("rank-history", help="Show stored rank-track snapshots for an app over time")
    rh.add_argument("app", help="Your app's numeric ID or App Store URL")
    rh.add_argument("--term", default=None, help="Filter to one keyword")
    rh.add_argument("--platform", default=None, choices=list(PLATFORM_ENTITY), help="Filter to one platform (default: show all)")
    rh.add_argument("--limit", type=int, default=30)
    rh.add_argument("--db", default=None)

    sov = sub.add_parser("share-of-voice", help="Compare your app against competitors across a keyword set, right now")
    sov.add_argument("--apps", required=True, help="label:app_id_or_url,label:app_id_or_url,...")
    sov.add_argument("--keywords", required=True, help="Comma-separated keyword(s)")
    sov.add_argument("--country", default="us")
    sov.add_argument("--platform", default="ios", choices=list(PLATFORM_ENTITY))
    sov.add_argument("--db", default=None)

    v = sub.add_parser("validate", help="Check Title/Subtitle/Keywords limits and duplication (no network call)")
    v.add_argument("--title", default="")
    v.add_argument("--subtitle", default="")
    v.add_argument("--keywords", default="")

    args = ap.parse_args()

    if args.cmd == "score":
        terms = [t for t in args.terms.split(",") if t.strip()]
        results = score_keywords_batch(terms, country=args.country, use_cache=not args.no_cache, db_path=args.db, platform=args.platform)
        print(f"{'term':30s} {'pop':>4s} {'diff':>4s} {'opp':>4s}  classification")
        for r in results:
            print(f"{r['term'][:30]:30s} {r['popularity']:4d} {r['difficulty']:4d} {r['opportunity']:4d}  {r['classification']}")
            names = r.get("top_competitors") or []
            if names:
                shown = ", ".join(f"{c['name']} [{c['genre']}]" for c in names)
                print(f"{'':30s}   who's actually there: {shown}")
            else:
                print(f"{'':30s}   who's actually there: (no results)")
        print("\n(Popularity/Difficulty/Opportunity are estimates from public iTunes")
        print(" Search data, not real Apple performance numbers for your app.)")
        print("(\"who's actually there\" is real, not estimated — the top apps this term")
        print(" surfaces right now. A good score means nothing if these aren't in your")
        print(" business — see the score_keyword() docstring. Judge every term by this")
        print(" line, not by the number alone; a matching category is not enough, e.g.")
        print(" icon/widget-theme apps and home-design apps are both \"Graphics & Design\".)")

    elif args.cmd == "competitors":
        for a in get_competitors(args.term, country=args.country, limit=args.limit, use_cache=not args.no_cache, db_path=args.db, platform=args.platform):
            rating = f"{a['rating']}★ ({a['ratingCount']:,})" if a["rating"] else "no ratings"
            print(f"- [id {a['id']}] {a['name']} — {a['developer']} — {rating} — {a['genre']}")

    elif args.cmd == "lookup":
        app_id = resolve_app_id(args.app)
        info = itunes_lookup(app_id, country=args.country)
        if not info:
            sys.exit(f"No public listing found for ID {app_id} in country {args.country}.")
        print(f"{info.get('trackName')}  (id {app_id})")
        print(f"  Developer:  {info.get('artistName')}")
        print(f"  Category:   {info.get('primaryGenreName')}")
        rating_count = info.get('userRatingCount', 0) or 0
        print(f"  Rating:     {info.get('averageUserRating')}★ ({rating_count:,})")
        print(f"  Price:      {info.get('formattedPrice')}")
        print(f"  Updated:    {str(info.get('currentVersionReleaseDate', '?'))[:10]}")
        print(f"  URL:        {info.get('trackViewUrl')}")
        print("\n  (Public listing only — the Keywords field is never exposed for any")
        print("   app, including this one, through any API. See SKILL.md.)")

    elif args.cmd == "rank-track":
        app_id = resolve_app_id(args.app)
        terms = [t.strip() for t in args.keywords.split(",") if t.strip()]
        rows = track_ranks(app_id, terms, country=args.country, record=not args.no_record, db_path=args.db, platform=args.platform)
        print(f"{'keyword':30s} {'rank':>14s}  out of")
        for r in rows:
            rank_str = str(r["rank"]) if r["rank"] else f"not in top {r['out_of']}"
            print(f"{r['term'][:30]:30s} {rank_str:>14s}  {r['out_of']}")
        if not args.no_record:
            print(f"\nSnapshot recorded to {args.db or DEFAULT_DB_PATH} — run `rank-history` later to see the trend.")
        print("\n(This is your app's real, directly-measured position in Apple's public")
        print(" search results right now — see the module docstring for how this compares")
        print(" to paid rank trackers and the one caveat that applies to all of them.)")

    elif args.cmd == "rank-history":
        app_id = resolve_app_id(args.app)
        rows = rank_history_for(app_id, term=args.term, limit=args.limit, db_path=args.db, platform=args.platform)
        if not rows:
            sys.exit("No history yet for this app — run `rank-track` first (more than once, to see a trend).")
        print(f"{'checked_at':20s} {'term':25s} {'country':7s} {'platform':8s} {'rank':>6s}  out of")
        for term, country, platform, rank, out_of, checked_at in reversed(rows):
            rank_str = str(rank) if rank else "—"
            print(f"{checked_at:20s} {term[:25]:25s} {country:7s} {platform:8s} {rank_str:>6s}  {out_of}")

    elif args.cmd == "share-of-voice":
        apps = []
        for pair in args.apps.split(","):
            label, _, ident = pair.partition(":")
            if not ident:
                sys.exit(f"--apps entries must be label:id_or_url, got: {pair!r}")
            apps.append((label.strip(), resolve_app_id(ident.strip())))
        terms = [t.strip() for t in args.keywords.split(",") if t.strip()]
        matrix, scores = share_of_voice(apps, terms, country=args.country, db_path=args.db, platform=args.platform)

        col_w = max(10, max(len(label) for label, _ in apps) + 2)
        header = f"{'keyword':28s}" + "".join(f"{label:>{col_w}s}" for label, _ in apps)
        print(header)
        for term in terms:
            row = f"{term[:28]:28s}"
            for label, _ in apps:
                r = matrix[label][term]
                row += f"{(str(r) if r else '—'):>{col_w}s}"
            print(row)
        print("\nVisibility score (0-100, linear position-weighted across this keyword set):")
        for label, score in sorted(scores.items(), key=lambda kv: kv[1], reverse=True):
            print(f"  {label:20s} {score}")

    elif args.cmd == "validate":
        result = validate_metadata(args.title, args.subtitle, args.keywords)
        for field, limit in LIMITS.items():
            print(f"{field}: {result['counts'][field]}/{limit}")
        if result["issues"]:
            print("\nIssues:")
            for issue in result["issues"]:
                print(f"  - {issue}")
        else:
            print("\nNo issues found.")
        sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
