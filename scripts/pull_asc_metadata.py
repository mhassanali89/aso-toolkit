#!/usr/bin/env python3
"""
Pull the app's REAL live/draft App Name, Subtitle, and Keywords straight from
App Store Connect — the Step 1 baseline this whole skill is built around
("never trust memory/planning docs/old spreadsheets as current truth").

Two different resources hold these three fields, and it's a real trap to
only fetch one of them:
  - App Name + Subtitle live on `appInfos` -> `appInfoLocalizations`.
  - Keywords live on `appStoreVersions` -> `appStoreVersionLocalizations`,
    a completely different resource. An earlier version of this skill's
    Step 1 example only fetched the first — silently missing Keywords
    entirely, the one field this skill can't function without. Don't
    repeat that: always fetch both.

Every pull is also persisted to a local SQLite history
(scripts/aso_data.db, `metadata_snapshots` table) with a timestamp, so
"what did our ASO actually say on date X" survives after the terminal
closes and builds real history across audits, not just a point-in-time
printout.

Setup: see asc_client.py. Then:
    python3 pull_asc_metadata.py                  # all locales, live + draft version
    python3 pull_asc_metadata.py --history         # show stored snapshot history instead
"""

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from asc_client import Client

APP_ID = os.environ.get("ASC_APP_ID")
DB_PATH = Path(__file__).parent / "aso_data.db"


def _db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS metadata_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_id TEXT NOT NULL,
            locale TEXT NOT NULL,
            app_store_state TEXT,
            version_state TEXT,
            version_string TEXT,
            name TEXT,
            subtitle TEXT,
            keywords TEXT,
            checked_at TEXT NOT NULL
        )"""
    )
    conn.commit()
    return conn


APP_INFO_STATE_PRIORITY = {
    "READY_FOR_SALE": 0,
    "PENDING_APPLE_RELEASE": 1,
    "PENDING_DEVELOPER_RELEASE": 2,
    "IN_REVIEW": 3,
    "WAITING_FOR_REVIEW": 4,
    "PREPARE_FOR_SUBMISSION": 5,
    # Rejected/developer-rejected app info is a failed *edit* — it does not
    # replace what's actually live. Keep it lowest priority so a rejected
    # draft never silently overwrites the real live Name/Subtitle.
    "DEVELOPER_REJECTED": 90,
    "REJECTED": 91,
}


def pull_name_subtitle(client: Client, app_id: str) -> dict:
    """locale -> {name, subtitle, appStoreState}

    Apple can return MULTIPLE appInfos records for one app at once — e.g.
    a REJECTED failed-edit alongside the still-live READY_FOR_SALE one.
    Naively taking "the last one returned" silently shows rejected,
    never-went-live content as if it were current. Always prefer the
    highest-priority (most-live) state per locale.
    """
    infos = client.get(f"/apps/{app_id}/appInfos")["data"]
    infos.sort(key=lambda i: APP_INFO_STATE_PRIORITY.get(i["attributes"].get("appStoreState"), 50))

    out = {}
    for info in infos:
        state = info["attributes"].get("appStoreState")
        for loc in client.paginate(f"/appInfos/{info['id']}/appInfoLocalizations"):
            a = loc["attributes"]
            if a["locale"] in out:
                continue  # already captured from a higher-priority appInfo
            out[a["locale"]] = {
                "name": a.get("name"),
                "subtitle": a.get("subtitle"),
                "appStoreState": state,
            }
    return out


def pull_keywords(client: Client, app_id: str) -> dict:
    """locale -> {keywords, versionState, versionString} — from the most
    relevant appStoreVersion per platform (prefers a live/in-review version,
    falls back to the newest editable draft)."""
    versions = list(client.paginate(f"/apps/{app_id}/appStoreVersions", params={"limit": 50}))
    if not versions:
        return {}

    # Prefer states closest to "what's actually live or about to be" over
    # stale old drafts.
    priority = {
        "READY_FOR_SALE": 0,
        "PENDING_DEVELOPER_RELEASE": 1,
        "IN_REVIEW": 2,
        "WAITING_FOR_REVIEW": 3,
        "PREPARE_FOR_SUBMISSION": 4,
    }
    versions.sort(key=lambda v: priority.get(v["attributes"].get("appStoreState"), 99))
    version = versions[0]

    out = {}
    for loc in client.paginate(f"/appStoreVersions/{version['id']}/appStoreVersionLocalizations"):
        a = loc["attributes"]
        out[a["locale"]] = {
            "keywords": a.get("keywords"),
            "versionState": version["attributes"].get("appStoreState"),
            "versionString": version["attributes"].get("versionString"),
        }
    return out


def pull_and_record(client: Client, app_id: str) -> list:
    name_subtitle = pull_name_subtitle(client, app_id)
    keywords = pull_keywords(client, app_id)
    locales = sorted(set(name_subtitle) | set(keywords))
    checked_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    rows = []
    conn = _db()
    for locale in locales:
        ns = name_subtitle.get(locale, {})
        kw = keywords.get(locale, {})
        row = {
            "locale": locale,
            "app_store_state": ns.get("appStoreState"),
            "version_state": kw.get("versionState"),
            "version_string": kw.get("versionString"),
            "name": ns.get("name"),
            "subtitle": ns.get("subtitle"),
            "keywords": kw.get("keywords"),
            "checked_at": checked_at,
        }
        rows.append(row)
        conn.execute(
            """INSERT INTO metadata_snapshots
               (app_id, locale, app_store_state, version_state, version_string, name, subtitle, keywords, checked_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (app_id, locale, row["app_store_state"], row["version_state"], row["version_string"],
             row["name"], row["subtitle"], row["keywords"], checked_at),
        )
    conn.commit()
    conn.close()
    return rows


def show_history(app_id: str, locale: str = None, limit: int = 20):
    conn = _db()
    q = "SELECT locale, app_store_state, version_state, name, subtitle, keywords, checked_at FROM metadata_snapshots WHERE app_id=?"
    params = [app_id]
    if locale:
        q += " AND locale=?"
        params.append(locale)
    q += " ORDER BY checked_at DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(q, params).fetchall()
    conn.close()
    return rows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--history", action="store_true", help="Show stored snapshot history instead of pulling fresh")
    ap.add_argument("--locale", default=None, help="Filter --history to one locale")
    ap.add_argument("--limit", type=int, default=20)
    args = ap.parse_args()

    if not APP_ID:
        sys.exit("Set ASC_APP_ID to your app's numeric Apple ID.")

    if args.history:
        rows = show_history(APP_ID, locale=args.locale, limit=args.limit)
        if not rows:
            sys.exit("No metadata snapshots recorded yet — run without --history first.")
        for locale, state, vstate, name, subtitle, keywords, checked_at in rows:
            print(f"\n[{checked_at}] {locale}  (app: {state}, version: {vstate})")
            print(f"  Name:     {name!r}")
            print(f"  Subtitle: {subtitle!r}")
            print(f"  Keywords: {keywords!r}")
        return

    client = Client()
    rows = pull_and_record(client, APP_ID)
    for row in rows:
        print(f"\n{row['locale']}  (app: {row['app_store_state']}, version {row['version_string']}: {row['version_state']})")
        print(f"  Name:     {row['name']!r}")
        print(f"  Subtitle: {row['subtitle']!r}")
        print(f"  Keywords: {row['keywords']!r}")
    print(f"\nSnapshot recorded to {DB_PATH} — run with --history any time to see how this has changed over past audits.")


if __name__ == "__main__":
    main()
