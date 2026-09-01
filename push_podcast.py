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
import shutil
import subprocess
import sys
import tempfile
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
FFMPEG = os.getenv("FFMPEG_PATH", "ffmpeg")

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}

# Where to grab the poster frame from, per episode kind. Full episodes usually
# open on a title card or a beat of silence, so we go further in.
POSTER_SEEK = {"full": 20, "short": 2}

_ID_RE = re.compile(r"/(?:d|folders)/([A-Za-z0-9_-]{20,})|[?&]id=([A-Za-z0-9_-]{20,})")


def poster_key(video_key: str) -> str:
    """The poster object key that pairs with a video key."""
    return re.sub(r"\.[^./]+$", "", video_key) + ".jpg"


def make_poster(source: str, dest: Path, kind: str) -> bool:
    """Grab a representative frame from `source` (a local path or an https URL).

    `-ss` before `-i` seeks first, so over HTTP ffmpeg range-requests only the
    bytes around that timestamp instead of pulling the whole file. The
    `thumbnail` filter then picks the most representative frame out of a batch,
    which avoids landing on a black frame or a mid-blink.
    """
    if not shutil.which(FFMPEG):
        print(f"  ! {FFMPEG} not found — skipping poster")
        return False

    for seek in (POSTER_SEEK.get(kind, 2), 1, 0):
        cmd = [
            FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", str(seek), "-i", source,
            # Fit inside a 1280 box without ever upscaling: portrait reels stay
            # portrait, and a 1080-wide source is not blown up to 1280.
            "-vf", "thumbnail,scale=w='min(1280,iw)':h='min(1280,ih)'"
                   ":force_original_aspect_ratio=decrease:flags=lanczos",
            "-frames:v", "1", "-q:v", "3",
            str(dest),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=300)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            continue
        if dest.exists() and dest.stat().st_size > 1024:
            return True
    return False


def upload_poster(s3, video_key: str, source: str, kind: str, overwrite: bool) -> str | None:
    """Create the poster for `video_key` and put it next to the video in S3."""
    key = poster_key(video_key)
    if not overwrite:
        try:
            s3.client.head_object(Bucket=s3.bucket, Key=key)
            print("  poster already in S3 — skipping")
            return s3.get_public_url(key)
        except Exception:
            pass

    with tempfile.TemporaryDirectory() as tmpdir:
        out = Path(tmpdir) / "poster.jpg"
        print("  making poster…", end="", flush=True)
        if not make_poster(source, out, kind):
            print(" failed")
            return None
        print(f" {out.stat().st_size // 1024} KB", end="", flush=True)
        s3.upload_file(out, s3_key=key, content_type="image/jpeg")
        print(" uploaded")
    return s3.get_public_url(key)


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
        # The file is already local here, so the poster is essentially free.
        upload_poster(s3, key, str(tmp_path), kind, overwrite)
    finally:
        tmp_path.unlink(missing_ok=True)

    url = s3.get_public_url(key)
    print(f"  {url}\n")
    return url


def backfill_posters(s3, overwrite: bool) -> int:
    """Generate posters for videos already in S3 that don't have one.

    ffmpeg reads straight from the object's public URL, so this only pulls the
    few MB around the seek point rather than the whole episode.
    """
    paginator = s3.client.get_paginator("list_objects_v2")
    videos, posters = [], set()
    for page in paginator.paginate(Bucket=s3.bucket, Prefix=f"{PODCAST_PREFIX}/"):
        for obj in page.get("Contents", []):
            key = obj["Key"]
            ext = Path(key).suffix.lower()
            if ext in VIDEO_EXTS:
                videos.append(key)
            elif ext == ".jpg":
                posters.add(key)

    todo = [k for k in videos if overwrite or poster_key(k) not in posters]
    print(f"\n{len(videos)} video(s) in s3://{s3.bucket}/{PODCAST_PREFIX}/, "
          f"{len(todo)} needing a poster:\n")

    done = 0
    for key in todo:
        kind = "full" if "/Full/" in key else "short"
        print(f"  {Path(key).name}")
        if upload_poster(s3, key, s3.get_public_url(key), kind, overwrite):
            done += 1
        print()
    return done


def main() -> int:
    ap = argparse.ArgumentParser(description="Upload Drive video(s) into the S3 Podcasts folders.")
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--backfill-posters", action="store_true", dest="backfill",
                       help="make posters for videos already in S3 (no Drive needed)")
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

    if args.backfill:
        made = backfill_posters(S3UploadService(), args.overwrite)
        print(f"Done. {made} poster(s) created.")
        return 0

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
