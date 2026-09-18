#!/usr/bin/env python3
"""
Pull real download and subscription history from the App Store Connect Sales Reports API.

This is a DIFFERENT API from Analytics Reports (pull_asc_analytics.py) and has a
different, crucial property: it is NOT an "ongoing" subscription — Apple generates a
report for every past day regardless, so you can fetch real history back to your app's
launch, not just data from today forward.

Two report types matter for ASO/product decisions:
  - SALES / SUMMARY (MONTHLY): app unit downloads by day/territory/product-type.
    Product Type Identifier "1F" = free new download (the real acquisition metric).
    "7F" = free update/redownload on an already-installed device — NOT a new install,
    don't count it as one. "3F" = free download via an education institution program.
  - SUBSCRIBER / DETAILED (DAILY only — no weekly/monthly for this report type):
    every subscription event (trial start, paid conversion, renewal, refund) with
    plan name, price, proceeds, and country. This is where IAP/subscription revenue
    actually lives — it is NOT included in the SALES report despite what you'd expect.

Gotcha we hit in practice: subscription/IAP transactions in the SALES report (if you
go looking) will NOT show your subscription product IDs at all — only the base app
SKU shows up there. Don't conclude "$0 revenue" from an empty SALES report; you have
to pull the SUBSCRIBER report specifically.

Another gotcha we hit for real: Apple's "no report for this date" 404 is ambiguous.
It means EITHER "confirmed zero activity that day/period" OR "this period hasn't been
finalized yet" (a MONTHLY report for the current, still-in-progress month; a DAILY
report for today or possibly yesterday, before Apple's pipeline catches up) OR a
genuine transient error (we've seen bare 500s mid-range). Only the first of those is
a real zero. Treating all three the same way — which an earlier version of this
script did — silently writes fabricated "0 downloads" into aso_data.db for periods
Apple simply hasn't reported on yet, or that just failed to fetch. This version
never does that: a non-404 error is raised (never coerced to 0), and any period at
or after "today" is excluded rather than recorded — both are called out loudly in
the printed output and left OUT of totals/db-writes rather than filled with a 0.

Setup: see asc_client.py, plus:
    export ASC_VENDOR_NUMBER=...   # App Store Connect -> Reports -> Sales and Trends,
                                    # shown at the top of the page

Usage:
    python3 pull_asc_sales.py downloads --from 2025-08 --to 2026-07
    python3 pull_asc_sales.py downloads --from 2026-07-01 --to 2026-08-28 --freq DAILY
    python3 pull_asc_sales.py subscribers --from 2025-08-13 --to 2026-08-13
    python3 pull_asc_sales.py compare --release-date 2026-09-13
        # Before/after significance test around a release: pulls DAILY new-install
        # counts for N days on each side of --release-date and runs an exact
        # binomial test on the rate change, so "downloads dropped after the
        # release" claims are backed by a p-value instead of eyeballing two
        # small numbers. Find the real release date from the 7F
        # update-redownload spike in `downloads --freq DAILY`, not from memory
        # or a changelog — see SKILL.md Step 2.
"""

import argparse
import csv
import gzip
import io
import math
import os
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from asc_client import Client

VENDOR = os.environ.get("ASC_VENDOR_NUMBER")
APP_ID = os.environ.get("ASC_APP_ID")
OUT_DIR = Path(__file__).parent / "asc_reports" / "sales"
DB_PATH = Path(__file__).parent / "aso_data.db"


class ReportFetchError(Exception):
    """A report request failed with a status that is NOT Apple's normal
    "no report for this date" 404 — e.g. a transient 500. The caller must
    NOT treat this the same as a confirmed zero; what happened on this date
    is genuinely unknown, and recording it as 0 would fabricate history."""

    def __init__(self, report_date, status, body):
        self.report_date = report_date
        self.status = status
        self.body = body
        super().__init__(f"{report_date}: HTTP {status}")


def _db():
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sales_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_id TEXT NOT NULL,
            month TEXT NOT NULL,
            total_units INTEGER NOT NULL,
            pulled_at TEXT NOT NULL,
            UNIQUE(app_id, month, pulled_at)
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS subscriber_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            app_id TEXT NOT NULL,
            from_date TEXT NOT NULL,
            to_date TEXT NOT NULL,
            total_events INTEGER NOT NULL,
            distinct_subscribers INTEGER NOT NULL,
            refunds INTEGER NOT NULL,
            pulled_at TEXT NOT NULL
        )"""
    )
    conn.commit()
    return conn


def month_range(start_ym: str, end_ym: str):
    """Yield 'YYYY-MM' strings from start to end inclusive."""
    sy, sm = map(int, start_ym.split("-"))
    ey, em = map(int, end_ym.split("-"))
    y, m = sy, sm
    while (y, m) <= (ey, em):
        yield f"{y:04d}-{m:02d}"
        m += 1
        if m > 12:
            m = 1
            y += 1


def day_range(start_ymd: str, end_ymd: str):
    d = date.fromisoformat(start_ymd)
    end = date.fromisoformat(end_ymd)
    while d <= end:
        yield d.isoformat()
        d += timedelta(days=1)


def fetch_report(client, report_type, sub_type, freq, report_date, version=None):
    """Returns the decoded TSV report text, or None for a confirmed-empty 404.

    Raises ReportFetchError for any other non-200 — callers must not coerce
    that into a zero (see the ReportFetchError docstring and the module
    docstring's "Another gotcha" section)."""
    if not VENDOR:
        sys.exit("Set ASC_VENDOR_NUMBER (App Store Connect -> Reports -> Sales and Trends).")
    params = {
        "filter[frequency]": freq,
        "filter[reportDate]": report_date,
        "filter[reportSubType]": sub_type,
        "filter[reportType]": report_type,
        "filter[vendorNumber]": VENDOR,
    }
    if version:
        params["filter[version]"] = version
    r = client.session.get(
        "https://api.appstoreconnect.apple.com/v1/salesReports", headers=client._headers(), params=params
    )
    if r.status_code == 404:
        return None  # confirmed: Apple has no report for this date — a real, known zero
    if r.status_code == 403:
        # A permission error means we genuinely don't know the value for this
        # date — NOT that it's zero. Treating this the same as a 404 (no
        # report) would silently record fabricated "0 downloads" into
        # history, which is worse than not recording anything at all. Stop
        # immediately rather than let that happen for every remaining date.
        sys.exit(
            f"\n403 FORBIDDEN on {report_date}: the API key's role does not have Sales and "
            "Analytics reporting access (this needs the tier Apple calls \"Admin\" in the key "
            "role picker — App Manager, Developer, Marketing, etc. all 403 here). Nothing was "
            "recorded for this run. Generate a key with that access tier and retry — see "
            "scripts/README.md."
        )
    if r.status_code != 200:
        # Same principle as the 403 case, just for transient/unexpected errors
        # (we've hit bare 500s mid-range in practice): unknown is not zero.
        # Raise instead of returning None so the caller can't accidentally
        # merge this into the "no report = 0" path.
        raise ReportFetchError(report_date, r.status_code, r.text)
    return gzip.decompress(r.content).decode("utf-8", errors="replace")


def _current_period(freq: str) -> str:
    """The period string (YYYY-MM or YYYY-MM-DD) that is still "in progress"
    right now, in UTC. Apple doesn't finalize a report until its period has
    fully elapsed, so requesting this period (or anything later) will 404
    like a real zero would — that 404 must not be recorded as one."""
    today = datetime.now(timezone.utc).date()
    return today.strftime("%Y-%m") if freq == "MONTHLY" else today.isoformat()


def cmd_downloads(args):
    if not APP_ID:
        sys.exit("Set ASC_APP_ID.")
    client = Client()
    freq = args.freq
    periods = list(day_range(args.from_, args.to) if freq == "DAILY" else month_range(args.from_, args.to))
    current_period = _current_period(freq)

    totals = {}
    unknown_periods = []  # errored fetch OR still-in-progress period — status is
    # genuinely unknown; NEVER written to totals/db as a fabricated 0.
    type_units = Counter()
    country_units = Counter()
    all_rows = []

    for period in periods:
        if period >= current_period:
            print(f"  {period}: skipped — still in progress, Apple hasn't finalized this period yet (not recorded as zero)")
            unknown_periods.append(period)
            continue
        try:
            text = fetch_report(client, "SALES", "SUMMARY", freq, period)
        except ReportFetchError as e:
            print(f"  warning: {period} -> HTTP {e.status} (report status UNKNOWN, NOT recorded as zero) {e.body[:150]}", file=sys.stderr)
            unknown_periods.append(period)
            continue
        if not text:
            totals[period] = 0
            continue
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        total = 0
        for row in reader:
            if row.get("Apple Identifier") != APP_ID:
                continue
            units = int(row.get("Units") or 0)
            total += units
            type_units[row.get("Product Type Identifier", "?")] += units
            country_units[row.get("Country Code", "?")] += units
            all_rows.append(row)
        totals[period] = total
        print(f"{period}: {total} total units")

    new_installs = type_units.get("1F", 0) + type_units.get("3F", 0)
    print(f"\n=== Real new installs (1F + 3F, excludes update-redownloads) ===")
    print(f"Total: {new_installs}")
    print("\n=== By product type ===")
    for t, u in type_units.most_common():
        label = {"1F": "free new download", "7F": "free update/redownload (NOT a new install)",
                  "3F": "free download, education program"}.get(t, t)
        print(f"  {t} ({label}): {u}")
    print("\n=== Top territories ===")
    for c, u in country_units.most_common(15):
        print(f"  {c}: {u}")

    if unknown_periods:
        print(f"\n=== {len(unknown_periods)} period(s) with unknown/unavailable data — EXCLUDED above and NOT written to {DB_PATH} ===")
        for p in unknown_periods:
            print(f"  {p}")

    pulled_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = OUT_DIR / f"downloads_{freq.lower()}_{args.from_}_to_{args.to}_{pulled_at.replace(':', '')}.csv"
    if all_rows:
        with csv_path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            writer.writeheader()
            writer.writerows(all_rows)
        print(f"\nRaw rows saved to {csv_path}")
    else:
        print("\nNo rows for this app in the requested range — nothing to save.")

    if freq == "MONTHLY":
        conn = _db()
        for m, total in totals.items():
            conn.execute(
                "INSERT INTO sales_snapshots (app_id, month, total_units, pulled_at) VALUES (?,?,?,?)",
                (APP_ID, m, total, pulled_at),
            )
        conn.commit()
        conn.close()
        print(f"Monthly totals recorded to {DB_PATH} (sales_snapshots) — run `downloads` again later to build a real trend across audits.")
    else:
        print(f"Daily totals not recorded to {DB_PATH} (sales_snapshots is monthly-only) — raw CSV above has the full daily breakdown.")


def cmd_subscribers(args):
    client = Client()
    rows = []
    days = list(day_range(args.from_, args.to))
    current_period = _current_period("DAILY")
    unknown_days = []
    print(f"Pulling {len(days)} days (Apple only exposes this report daily — this is slow, be patient)...")
    for i, d in enumerate(days, 1):
        if d >= current_period:
            unknown_days.append(d)
        else:
            try:
                text = fetch_report(client, "SUBSCRIBER", "DETAILED", "DAILY", d, version="1_3")
            except ReportFetchError as e:
                print(f"  warning: {d} -> HTTP {e.status} (unknown, excluded) {e.body[:150]}", file=sys.stderr)
                unknown_days.append(d)
                text = None
            if text:
                reader = csv.DictReader(io.StringIO(text), delimiter="\t")
                for row in reader:
                    if not APP_ID or row.get("App Apple ID") == APP_ID:
                        rows.append(row)
        if i % 30 == 0:
            print(f"  ...{i}/{len(days)} days checked, {len(rows)} events so far")

    print(f"\nTotal subscriber events: {len(rows)}")
    if unknown_days:
        print(f"({len(unknown_days)} day(s) excluded — still in progress or fetch error, NOT counted as zero-event days: {unknown_days[0]}..{unknown_days[-1]})")
    by_plan = Counter(r["Subscription Name"] for r in rows)
    by_offer = Counter((r.get("Subscription Offer Type") or "Paid/Renewal") for r in rows)
    by_country = Counter(r.get("Country") for r in rows)
    subscriber_ids = set(r["Subscriber ID"] for r in rows if r.get("Subscriber ID"))
    refunds = [r for r in rows if (r.get("Refund") or "").strip()]
    proceeds_by_currency = defaultdict(float)
    for r in rows:
        try:
            proceeds_by_currency[r["Proceeds Currency"]] += float(r["Developer Proceeds"] or 0) * int(r["Units"] or 1)
        except (ValueError, KeyError):
            pass

    print(f"Distinct subscribers: {len(subscriber_ids)}")
    print(f"Refunds: {len(refunds)}")
    print("\n=== By plan ===")
    for k, v in by_plan.most_common():
        print(f"  {k}: {v}")
    print("\n=== By offer type ===")
    for k, v in by_offer.most_common():
        print(f"  {k}: {v}")
    print("\n=== Top countries ===")
    for k, v in by_country.most_common(15):
        print(f"  {k}: {v}")
    print("\n=== Proceeds by currency (not FX-converted — sum per currency) ===")
    for k, v in proceeds_by_currency.items():
        print(f"  {k}: {v:.2f}")

    pulled_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    csv_path = OUT_DIR / f"subscribers_{args.from_}_to_{args.to}_{pulled_at.replace(':', '')}.csv"
    if rows:
        with csv_path.open("w", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
            writer.writeheader()
            writer.writerows(rows)
        print(f"\nRaw events saved to {csv_path}")
    else:
        print("\nNo subscriber events for this app in the requested range — nothing to save.")

    conn = _db()
    conn.execute(
        """INSERT INTO subscriber_snapshots
           (app_id, from_date, to_date, total_events, distinct_subscribers, refunds, pulled_at)
           VALUES (?,?,?,?,?,?,?)""",
        (APP_ID or "?", args.from_, args.to, len(rows), len(subscriber_ids), len(refunds), pulled_at),
    )
    conn.commit()
    conn.close()
    print(f"Summary recorded to {DB_PATH} (subscriber_snapshots) — run `subscribers` again later to build a real trend across audits.")


def _binomial_pmf(k, n, p):
    return math.comb(n, k) * (p ** k) * ((1 - p) ** (n - k))


def _two_sided_binomial_pvalue(observed, n, p):
    """Exact two-sided binomial test p-value: sum the probability of every
    outcome at least as extreme (<=) as the observed one.

    Framing: pool before+after into `n` total installs. Under the null
    hypothesis that the daily install RATE didn't change, each of those `n`
    installs independently lands in the "after" window with probability
    p = after_days / (before_days + after_days) — purely a function of how
    many days are in each window, not of any assumed rate. That reduces
    "did the rate change" to a standard exact binomial test, with no
    external stats library needed and no normal-approximation error for the
    small counts this toolkit deals with.
    """
    if n == 0:
        return None
    obs_p = _binomial_pmf(observed, n, p)
    eps = 1e-9
    return sum(_binomial_pmf(k, n, p) for k in range(n + 1) if _binomial_pmf(k, n, p) <= obs_p * (1 + eps))


def cmd_compare(args):
    if not APP_ID:
        sys.exit("Set ASC_APP_ID.")
    client = Client()
    release = date.fromisoformat(args.release_date)
    window = args.window
    today = datetime.now(timezone.utc).date()

    before_start = release - timedelta(days=window)
    before_end = release - timedelta(days=1)
    after_start = release
    # Apple hasn't finalized today (and reporting can lag a day behind) — never
    # silently count an in-progress day as a zero-download day.
    after_end = min(release + timedelta(days=window - 1), today - timedelta(days=1))

    if after_end < after_start:
        sys.exit(
            f"Release date {release} is too recent — no fully-reported day exists yet after it "
            "(Apple's daily report for today, and sometimes yesterday, isn't finalized). Wait a "
            "day or two and retry."
        )

    def pull_window(start, end, label):
        days_counted = 0
        installs_total = 0
        unknown = []
        d = start
        current_period = _current_period("DAILY")
        while d <= end:
            ds = d.isoformat()
            if ds >= current_period:
                unknown.append(ds)
                d += timedelta(days=1)
                continue
            try:
                text = fetch_report(client, "SALES", "SUMMARY", "DAILY", ds)
            except ReportFetchError as e:
                print(f"  warning [{label}]: {ds} -> HTTP {e.status} (unknown, excluded) {e.body[:120]}", file=sys.stderr)
                unknown.append(ds)
                d += timedelta(days=1)
                continue
            day_installs = 0
            if text:
                for row in csv.DictReader(io.StringIO(text), delimiter="\t"):
                    if row.get("Apple Identifier") != APP_ID:
                        continue
                    if row.get("Product Type Identifier") in ("1F", "3F"):
                        day_installs += int(row.get("Units") or 0)
            days_counted += 1
            installs_total += day_installs
            d += timedelta(days=1)
        return days_counted, installs_total, unknown

    print(f"Release date: {release}")
    print(f"Before window: {before_start} to {before_end} ({window} days requested)")
    b_days, b_installs, b_unknown = pull_window(before_start, before_end, "before")
    requested_after_days = (after_end - after_start).days + 1
    print(f"After window:  {after_start} to {after_end} ({requested_after_days} days available"
          + (f", {window} requested" if requested_after_days < window else "") + ")")
    a_days, a_installs, a_unknown = pull_window(after_start, after_end, "after")

    if b_unknown or a_unknown:
        print(f"\n{len(b_unknown) + len(a_unknown)} day(s) had unknown/unavailable data — excluded from "
              "both windows' day-counts and totals (see warnings above), not treated as zero.")

    if b_days == 0 or a_days == 0:
        sys.exit("\nNot enough confirmed days in one of the windows to compare — try a larger --window or check the warnings above.")

    b_rate = b_installs / b_days
    a_rate = a_installs / a_days
    pct = ((a_rate - b_rate) / b_rate * 100) if b_rate else None

    print(f"\n=== Before ({b_days} days): {b_installs} new installs, {b_rate:.2f}/day ===")
    print(f"=== After  ({a_days} days): {a_installs} new installs, {a_rate:.2f}/day ===")
    if pct is not None:
        print(f"Change: {pct:+.1f}%")
    else:
        print("Change: before-window rate was 0/day — percent change undefined.")

    n = b_installs + a_installs
    p = a_days / (b_days + a_days)
    p_value = _two_sided_binomial_pvalue(a_installs, n, p)

    if p_value is None:
        print("\nZero installs in both windows — nothing to test.")
    else:
        print(f"\nExact two-sided binomial test p-value: {p_value:.4f}")
        if p_value < 0.05:
            print("=> Statistically significant rate change (p < 0.05) — the shift is unlikely to be pure noise "
                  "at this volume. Still doesn't tell you WHY; the release is one of several possible causes.")
        else:
            print(f"=> NOT statistically significant (p >= 0.05). At {b_rate:.1f}-{a_rate:.1f} installs/day, a "
                  "swing this size is within normal random variation for a Poisson process — do not attribute "
                  "this to the release without more days of data. Re-run with a larger --window once more days "
                  "have accumulated.")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("downloads", help="Download/unit history (SALES/SUMMARY report)")
    d.add_argument("--from", dest="from_", required=True, help="YYYY-MM (or YYYY-MM-DD with --freq DAILY)")
    d.add_argument("--to", required=True, help="YYYY-MM (or YYYY-MM-DD with --freq DAILY)")
    d.add_argument("--freq", default="MONTHLY", choices=["DAILY", "MONTHLY"],
                    help="DAILY gives day-by-day resolution — use it to see the effect of a specific release date, not just a monthly total")
    d.set_defaults(func=cmd_downloads)

    s = sub.add_parser("subscribers", help="Daily subscription/IAP event history (SUBSCRIBER report)")
    s.add_argument("--from", dest="from_", required=True, help="YYYY-MM-DD")
    s.add_argument("--to", required=True, help="YYYY-MM-DD")
    s.set_defaults(func=cmd_subscribers)

    c = sub.add_parser("compare", help="Before/after significance test around a release date (exact binomial test on daily new installs)")
    c.add_argument("--release-date", required=True, help="YYYY-MM-DD the new version went live — find this from the 7F update-redownload spike in `downloads --freq DAILY`, not from memory")
    c.add_argument("--window", type=int, default=14, help="Days to compare on each side of the release date (default 14)")
    c.set_defaults(func=cmd_compare)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
