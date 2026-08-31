#!/usr/bin/env python
"""Push a Google Drive video straight into the Podcasts area of the S3 bucket.

Layout it writes to:
    Podcasts/Full/{YYYY-MM-DD}-full.{ext}
    Podcasts/Short/{YYYY-MM-DD}/{original name}.{ext}

Usage
-----
    python push_podcast.py --full  --date 2026-09-04 <drive-url-or-id>
    python push_podcast.py --short --date 2026-09-04 <url> [<url> ...]
    python push_podcast.py --short --date 2026-09-04 --folder <drive-folder-url>
    python push_podcast.py --short --date today --name "רילס 1" <url>

`--date` accepts YYYY-MM-DD, `today`, or is inferred from the Drive file's
created time when omitted. Streams Drive -> S3 without buffering whole files
in memory, so multi-GB full episodes are fine.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from pathlib import Path

# Load .env before importing settings-backed modules.
_ENV = Path(__file__).with_name(".env")
if _ENV.exists():
    for _line in _ENV.read_text(encoding="utf-8").splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

from src.services.google_drive import GoogleDriveService  # noqa: E402
from src.services.s3_upload import S3UploadService  # noqa: E402

PODCAST_PREFIX = os.getenv("S3_PODCAST_PREFIX", "Podcasts")

_ID_RE = re.compile(r"/(?:d|folders)/([A-Za-z0-9_-]{20,})|[?&]id=([A-Za-z0-9_-]{20,})")


def drive_id(value: str) -> str:
    """Accept a full Drive URL or a bare file/folder ID."""
    match = _ID_RE.search(value)
    if match:
        return match.group(1) or match.group(2)
    if re.fullmatch(r"[A-Za-z0-9_-]{20,}", value):
        return value
    raise SystemExit(f"Could not read a Drive ID out of: {value}")


def parse_date(value: str | None, fallback_iso: str | None = None) -> str:
    if value in (None, "", "auto"):
        if fallback_iso:
            return fallback_iso[:10]
        raise SystemExit("No --date given and the Drive file has no created time.")
    if value == "today":
        return dt.date.today().isoformat()
    try:
        return dt.date.fromisoformat(value).isoformat()
    except ValueError:
        raise SystemExit(f"--date must be YYYY-MM-DD or 'today', got: {value}")


def build_key(kind: str, date: str, filename: str, override_name: str | None) -> str:
    ext = Path(filename).suffix.lstrip(".").lower() or "mp4"
    if kind == "full":
        return f"{PODCAST_PREFIX}/Full/{date}-full.{ext}"
    name = override_name or Path(filename).stem
    return f"{PODCAST_PREFIX}/Short/{date}/{name}.{ext}"


def push_one(drive: GoogleDriveService, s3: S3UploadService, file_id: str,
             kind: str, date_arg: str | None, override_name: str | None,
             overwrite: bool) -> str:
    meta = drive.service.files().get(
        fileId=file_id,
        fields="id,name,size,mimeType,createdTime",
        supportsAllDrives=True,
    ).execute()

    filename = meta["name"]
    size = int(meta.get("size", 0))
    date = parse_date(date_arg, meta.get("createdTime"))
    key = build_key(kind, date, filename, override_name)

    print(f"  {filename}  ({size / 1e9:.2f} GB)")
    print(f"  -> s3://{s3.bucket}/{key}")

    if not overwrite:
        try:
            s3.client.head_object(Bucket=s3.bucket, Key=key)
            print("  ! already exists in S3 — skipping (use --overwrite to replace)\n")
            return s3.get_public_url(key)
        except Exception:
            pass

    request = drive.service.files().get_media(fileId=file_id, supportsAllDrives=True)
    from googleapiclient.http import MediaIoBaseDownload
    import tempfile

    # Stream to a temp file, then multipart-upload it. Keeps memory flat and
    # lets boto3 handle retries/multipart for large full episodes.
    with tempfile.NamedTemporaryFile(suffix=Path(filename).suffix, delete=False) as tmp:
        downloader = MediaIoBaseDownload(tmp, request, chunksize=32 * 1024 * 1024)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                print(f"\r  downloading… {int(status.progress() * 100)}%", end="", flush=True)
        tmp_path = Path(tmp.name)
    print("\r  downloading… 100%")

    try:
        print("  uploading…", end="", flush=True)
        s3.upload_file(tmp_path, s3_key=key, content_type=meta.get("mimeType"))
        print(" done")
    finally:
        tmp_path.unlink(missing_ok=True)

    url = s3.get_public_url(key)
    print(f"  {url}\n")
    return url


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload Drive video(s) into the S3 Podcasts folders.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--full", action="store_const", const="full", dest="kind",
                       help="a full episode -> Podcasts/Full/{date}-full.{ext}")
    group.add_argument("--short", action="store_const", const="short", dest="kind",
                       help="short clip(s) -> Podcasts/Short/{date}/{name}.{ext}")
    ap.add_argument("urls", nargs="*", help="Drive file URL(s) or ID(s)")
    ap.add_argument("--folder", help="Drive folder URL/ID — upload every video inside it")
    ap.add_argument("--date", help="YYYY-MM-DD, or 'today'. Defaults to the file's Drive created date.")
    ap.add_argument("--name", help="override the S3 filename (short episodes, single file only)")
    ap.add_argument("--overwrite", action="store_true", help="replace an object that already exists")
    args = ap.parse_args()

    if not args.urls and not args.folder:
        ap.error("give at least one Drive URL/ID, or --folder")
    if args.name and (args.folder or len(args.urls) > 1):
        ap.error("--name only applies to a single file")

    drive = GoogleDriveService()
    s3 = S3UploadService()

    file_ids: list[str] = [drive_id(u) for u in args.urls]

    if args.folder:
        folder = drive_id(args.folder)
        listed = drive.service.files().list(
            q=f"'{folder}' in parents and mimeType contains 'video/' and trashed=false",
            fields="files(id,name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
            pageSize=200,
        ).execute().get("files", [])
        if not listed:
            print(f"No video files found in folder {folder}")
        file_ids += [f["id"] for f in listed]

    print(f"\nPushing {len(file_ids)} file(s) as {args.kind} episodes:\n")
    urls = []
    for fid in file_ids:
        urls.append(push_one(drive, s3, fid, args.kind, args.date, args.name, args.overwrite))

    print("Done. Now open WordPress → Podcast → Import from S3 to create the episodes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
