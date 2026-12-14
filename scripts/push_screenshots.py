#!/usr/bin/env python3
"""
Replace an app version's screenshots in App Store Connect with a local folder
of per-locale PNGs.

Folder layout:   <dir>/<locale>/01-*.png, 02-*.png, ...   (sorted by filename)

For every locale folder that matches an appStoreVersionLocalization on the
target version, this DELETES every existing screenshot in the given display
type's set, uploads the local files in filename order, and waits for Apple to
finish processing them. Dry run by default; pass --apply to write.

Setup: see asc_client.py. Then:
    python3 push_screenshots.py --dir ../AppStore-Mac-Localized --version 2.6.1 --platform MAC_OS
    python3 push_screenshots.py ... --apply
    python3 push_screenshots.py ... --apply --locales en-US,de-DE
"""

import argparse
import hashlib
import os
import sys
import time
from pathlib import Path

from asc_client import BASE_URL, Client

DEFAULT_DISPLAY_TYPE = {"MAC_OS": "APP_DESKTOP"}


def find_version(client, app_id, platform, version_string):
    for v in client.paginate(
        f"/apps/{app_id}/appStoreVersions",
        params={"filter[platform]": platform, "filter[versionString]": version_string},
    ):
        return v
    sys.exit(f"No {platform} version {version_string} found for app {app_id}")


def screenshot_set(client, loc_id, display_type, apply):
    for s in client.paginate(f"/appStoreVersionLocalizations/{loc_id}/appScreenshotSets"):
        if s["attributes"]["screenshotDisplayType"] == display_type:
            return s["id"]
    if not apply:
        return None
    body = {"data": {
        "type": "appScreenshotSets",
        "attributes": {"screenshotDisplayType": display_type},
        "relationships": {"appStoreVersionLocalization": {
            "data": {"type": "appStoreVersionLocalizations", "id": loc_id}}},
    }}
    return client.post("/appScreenshotSets", body)["data"]["id"]


def upload_one(client, set_id, path: Path):
    data = path.read_bytes()
    created = client.post("/appScreenshots", {"data": {
        "type": "appScreenshots",
        "attributes": {"fileName": path.name, "fileSize": len(data)},
        "relationships": {"appScreenshotSet": {
            "data": {"type": "appScreenshotSets", "id": set_id}}},
    }})["data"]
    for op in created["attributes"]["uploadOperations"]:
        chunk = data[op["offset"]: op["offset"] + op["length"]]
        headers = {h["name"]: h["value"] for h in op.get("requestHeaders", [])}
        r = client.session.request(op["method"], op["url"], headers=headers, data=chunk)
        if r.status_code >= 400:
            sys.exit(f"Upload of {path} failed: {r.status_code} {r.text}")
    ok, resp = client.patch(f"/appScreenshots/{created['id']}", "appScreenshots", created["id"], {
        "uploaded": True,
        "sourceFileChecksum": hashlib.md5(data).hexdigest(),
    })
    if not ok:
        sys.exit(f"Commit of {path} failed: {resp}")
    return created["id"]


def wait_processed(client, shot_ids, timeout=600):
    pending = set(shot_ids)
    failed = {}
    deadline = time.time() + timeout
    while pending and time.time() < deadline:
        for sid in list(pending):
            state = client.get(f"/appScreenshots/{sid}")["data"]["attributes"]["assetDeliveryState"]
            if state["state"] == "COMPLETE":
                pending.discard(sid)
            elif state["state"] == "FAILED":
                pending.discard(sid)
                failed[sid] = state.get("errors")
        if pending:
            time.sleep(5)
    return pending, failed


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--version", required=True)
    ap.add_argument("--platform", default="MAC_OS")
    ap.add_argument("--display-type")
    ap.add_argument("--locales", help="comma-separated subset")
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args()

    display_type = args.display_type or DEFAULT_DISPLAY_TYPE.get(args.platform)
    if not display_type:
        sys.exit("--display-type is required for this platform")

    client = Client()
    app_id = client.app_id or sys.exit("Missing ASC_APP_ID")
    version = find_version(client, app_id, args.platform, args.version)
    print(f"{args.platform} {args.version}: {version['attributes']['appStoreState']} (id {version['id']})")

    locs = {l["attributes"]["locale"]: l["id"] for l in
            client.paginate(f"/appStoreVersions/{version['id']}/appStoreVersionLocalizations")}
    root = Path(args.dir)
    folders = sorted(p.name for p in root.iterdir() if p.is_dir())
    if args.locales:
        folders = [f for f in folders if f in args.locales.split(",")]

    missing = [f for f in folders if f not in locs]
    if missing:
        print(f"Skipping folders with no localization on this version: {', '.join(missing)}")
    no_folder = sorted(set(locs) - set(folders))
    if no_folder and not args.locales:
        print(f"Localizations with no folder (left untouched): {', '.join(no_folder)}")

    problems = []
    uploaded = {}
    for locale in [f for f in folders if f in locs]:
        files = sorted((root / locale).glob("*.png"))
        set_id = screenshot_set(client, locs[locale], display_type, args.apply)
        old = list(client.paginate(f"/appScreenshotSets/{set_id}/appScreenshots")) if set_id else []
        print(f"{locale}: delete {len(old)}, upload {len(files)}", flush=True)
        if not args.apply:
            continue

        for shot in old:
            ok, err = client.delete(f"/appScreenshots/{shot['id']}")
            if not ok:
                sys.exit(f"{locale}: delete {shot['id']} failed: {err}")
        new_ids = [upload_one(client, set_id, f) for f in files]

        # Pin the order explicitly; uploads normally land in creation order but don't rely on it.
        r = client.session.patch(
            f"{BASE_URL}/appScreenshotSets/{set_id}/relationships/appScreenshots",
            headers=client._headers(),
            json={"data": [{"type": "appScreenshots", "id": i} for i in new_ids]},
        )
        if r.status_code >= 400:
            problems.append(f"{locale}: reorder failed {r.status_code} {r.text}")
        uploaded[locale] = new_ids
        print(f"  {locale}: uploaded", flush=True)

    # Apple processes in parallel, so wait once for everything rather than per locale.
    if uploaded:
        pending, failed = wait_processed(client, [i for ids in uploaded.values() for i in ids], timeout=1800)
        for locale, ids in uploaded.items():
            p, f = [i for i in ids if i in pending], {i: failed[i] for i in ids if i in failed}
            if p or f:
                problems.append(f"{locale}: {len(p)} still processing, failed={f}")
        print(f"Processing finished: {sum(map(len, uploaded.values())) - len(pending) - len(failed)} complete")

    if not args.apply:
        print("\nDry run — pass --apply to delete and upload.")
    if problems:
        print("\nProblems:\n  " + "\n  ".join(problems))
        sys.exit(1)


if __name__ == "__main__":
    main()
