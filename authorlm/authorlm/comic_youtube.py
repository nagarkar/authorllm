"""A published strip on YouTube: a Short made from the export, and a kit for
the channel's Community post (YouTube's API cannot create those, so the
author posts them by hand from the page).

The Short is the export's tall frames (`<stem>-export-short-N.png`, drawn by
the page with the strip's fonts) held in turn, with a short cross-fade
between them, as a 1080x1920 H.264 video. Its sound is comic_voices': the
balloons read in their characters' voices over a quiet bed of music, each
panel held while its balloons are read, or the music alone with each panel
held long enough to read. ffmpeg makes it.

It is uploaded with an existing YouTube sign-in, named in series.toml
`[youtube]`: `token_file` (an authorized-user token with the upload scope,
such as the one another tool keeps for the same channel) and `channel_id`.
The upload goes ahead only when the signed-in channel is `channel_id`, so a
strip can never land on the wrong channel. The page runs it right after
Publish: pressing Publish is the approval for the whole release (owner: "we've
already approved the actual sort of image ... or the full comic strip. So
that's the main part of the approval").

What was sent is recorded beside the strip, in
`_illustrations/<stem>.publish.json`: the Short's video id, the export it was
made from, and when the Community post was marked as posted. A Short is
uploaded once per export; publishing the same export again does not upload a
second copy, and a newer export needs "Upload a new Short" (the old video
stays on the channel: deleting a public video is the author's call).

Tests set UPLOAD to a fake, so no test reaches YouTube.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import illus

UPLOAD = None          # tests: a fake (path, body, settings) -> video id
FADE = 0.4             # seconds of cross-fade between frames
SCOPES = ["https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.force-ssl"]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def state_path(root: Path, stem: str) -> Path:
    return Path(root) / illus.ILLUS_DIR / f"{stem}.publish.json"


def load_state(root: Path, stem: str) -> dict:
    p = state_path(root, stem)
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def save_state(root: Path, stem: str, state: dict) -> None:
    p = state_path(root, stem)
    p.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def frames(root: Path, stem: str, kind: str) -> list[Path]:
    """The export's images of one kind ("short" or "post"), in panel order."""
    d = Path(root) / illus.ILLUS_DIR
    found = list(d.glob(f"{stem}-export-{kind}-*.png"))
    return sorted(found, key=lambda p: int(p.stem.rsplit("-", 1)[1]))


def frame_bytes(paths: list[Path]) -> list[bytes]:
    """Each frame's bytes, read once. A Short that starts from these keeps
    them even when a later export overwrites the same paths on disk."""
    return [p.read_bytes() for p in paths]


def export_id_of(blobs: list[bytes]) -> str:
    """Which export a set of image bytes is: a hash of those bytes."""
    h = hashlib.sha1()
    for b in blobs:
        h.update(b)
    return h.hexdigest()[:16]


def export_id(paths: list[Path]) -> str:
    """Which export a set of images is: a hash of their bytes on disk now."""
    return export_id_of(frame_bytes(paths))


def seconds_for(words: int) -> float:
    """How long a frame stays: time to read its balloons, 3.5 s at least."""
    return round(max(3.5, 2.0 + 0.4 * words), 1)


def make_video(images: list[Path], seconds: list[float], out: Path,
               sound: Path | None = None) -> None:
    """The frames held for `seconds` each, cross-faded, with `sound` under
    them (comic_voices.soundtrack), or silence when there is none."""
    if not images or len(images) != len(seconds):
        raise ValueError("the Short needs one duration per frame")
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for img, s in zip(images, seconds):
        cmd += ["-loop", "1", "-framerate", "30", "-t", f"{s + FADE:.2f}", "-i", str(img)]
    if sound is not None:
        cmd += ["-i", str(sound)]
    else:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]
    parts = [f"[{i}:v]scale=1080:1920:force_original_aspect_ratio=decrease,"
             f"pad=1080:1920:(ow-iw)/2:(oh-ih)/2:white,setsar=1,format=yuv420p[v{i}]"
             for i in range(len(images))]
    last, offset = "v0", 0.0
    for i in range(1, len(images)):
        offset += seconds[i - 1]
        parts.append(f"[{last}][v{i}]xfade=transition=fade:duration={FADE}:offset={offset:.2f}[x{i}]")
        last = f"x{i}"
    total = sum(seconds) + FADE
    cmd += ["-filter_complex", ";".join(parts), "-map", f"[{last}]", "-map", f"{len(images)}:a",
            "-t", f"{total:.2f}", "-c:v", "libx264", "-preset", "medium", "-crf", "20",
            "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "128k",
            "-movflags", "+faststart", str(out)]
    done = subprocess.run(cmd, capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"ffmpeg could not make the Short: {done.stderr.strip()[-400:]}")


def _service(settings: dict):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    token = Path(str(settings.get("token_file") or "")).expanduser()
    if not token.is_file():
        raise ValueError("series.toml [youtube] token_file names no file: the YouTube sign-in "
                         "is needed to upload the Short")
    creds = Credentials.from_authorized_user_file(str(token))
    if not creds.valid and creds.refresh_token:
        creds.refresh(Request())
        # Written whole, so another tool reading the same token never sees half of it.
        tmp = token.with_name(f".{token.name}.tmp")
        tmp.write_text(creds.to_json(), encoding="utf-8")
        tmp.replace(token)
    if not creds.valid:
        raise ValueError(f"the YouTube sign-in in {token} has expired: sign in again")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload(path: Path, body: dict, settings: dict) -> str:
    """Upload the video and return its id, after checking the channel."""
    if UPLOAD is not None:
        return UPLOAD(path, body, settings)
    from googleapiclient.http import MediaFileUpload

    yt = _service(settings)
    want = str(settings.get("channel_id") or "")
    mine = yt.channels().list(part="id", mine=True).execute().get("items") or []
    got = mine[0]["id"] if mine else ""
    if not want or got != want:
        raise ValueError(f"the YouTube sign-in is for channel {got or 'none'}, not the series' "
                         f"channel {want or '(set [youtube] channel_id)'}: nothing was uploaded")
    req = yt.videos().insert(part="snippet,status", body=body,
                             media_body=MediaFileUpload(str(path), mimetype="video/mp4",
                                                        chunksize=-1, resumable=True))
    reply = None
    while reply is None:
        _, reply = req.next_chunk()
    return reply["id"]


def short_body(series: dict, title: str, number: int, post: str, page: str) -> dict:
    """The Short's title, description and settings."""
    yt = series.get("youtube") or {}
    name = series["series"].get("title") or ""
    head = f"{title} | {name} #{number}"
    tags = [t for t in yt.get("hashtags") or [] if t]
    desc = "\n\n".join(x for x in [post.strip(), f"The full strip: {page}" if page else "",
                                   " ".join(["#Shorts", *tags])] if x)
    return {
        "snippet": {"title": head[:100], "description": desc[:5000],
                    "categoryId": str(yt.get("category") or "23"),
                    "defaultLanguage": "en", "tags": [name, "comic", "Shorts"]},
        "status": {"privacyStatus": str(yt.get("privacy") or "public"),
                   "selfDeclaredMadeForKids": False,
                   # The art is drawn by an image model; say so unless the series says otherwise.
                   "containsSyntheticMedia": bool(yt.get("synthetic_media", True))},
    }


def community_text(post: str, page: str) -> str:
    return "\n\n".join(x for x in [post.strip(), f"The full strip: {page}" if page else ""] if x)
