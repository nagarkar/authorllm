"""A comic series' voices: which ElevenLabs voice speaks for each character,
and the spoken track of a strip's YouTube Short.

The voices live where every manuscript keeps them, in the series'
`_audio/cast.md` table (audio.py: one row per cast key, written only through
`audio.set_cast_row`, so `authorlm audio cast set` and the comic page write
the same file). A comic character's cast key is its illustration cast id
(`illustration_cast.md`), so the herdsman drawn in the panels is the
herdsman heard in the Short. A caption is read by the `narrator` row when
it has a voice, and is silent otherwise; sound effects are never spoken.

Picking a voice is free; hearing a line in it spends a few characters of the
ElevenLabs plan. A voice from the shared library is added to the account
first, because ElevenLabs reads only the account's own voices through its API.

The Short's sound is `[youtube] sound` in series.toml: "voices+music" (the
default: the balloons read in their characters' voices over a quiet bed of
music), "voices", "music" (the bed alone, louder) or "silent"; the page's
Voices and music card sets it. The music is a track from `[youtube]
music_dir`, chosen by the strip's number so strips take turns, unless the
strip picked its own track or no music (kept in its publish record).

Tests set CLIENT to a fake, so no test reaches ElevenLabs.
"""
from __future__ import annotations

import hashlib
import subprocess
import time
from pathlib import Path

from . import audio, comic, illus

CLIENT = None                  # tests: a fake with voices/library_voices/tts/add_library_voice
MODEL = "eleven_multilingual_v2"
SPOKEN = ("speech", "shout", "whisper", "thought")
LINE_GAP = 0.35                # seconds between two balloons of one panel
PANEL_PAD = 0.9                # seconds of quiet after a panel's last balloon
MUSIC_UNDER_VOICES = 0.13      # the bed's volume under speech
MUSIC_ALONE = 0.55
_ACCOUNT: list = [0.0, None]   # (when, the account's voices), kept ten minutes


def client():
    return CLIENT if CLIENT is not None else audio.ElevenLabs(audio.api_key())


def cast_file(root: Path) -> Path:
    return Path(root) / audio.AUDIO_DIR / audio.CAST_FILENAME


def _rows(root: Path) -> dict[str, dict]:
    cast, _warnings = audio.load_cast(Path(root), {"tts": {"model": MODEL}})
    return cast


def _heading_above(root: Path, entry: dict) -> str:
    """The heading a cast slot sits under (`## **Padre**`), its name."""
    try:
        rows = (root / entry["file"]).read_text(encoding="utf-8").split("\n")
    except (OSError, KeyError):
        return ""
    for row in reversed(rows[:max(int(entry.get("line") or 0) - 1, 0)]):
        if row.startswith("#"):
            return row.lstrip("#").strip().strip("*").strip()
    return ""


def characters(root: Path) -> list[dict]:
    """Every character of the series (its cast ids, and `narrator`), with
    the voice its cast.md row names and the character sheet it is drawn from."""
    root = Path(root)
    index, _ = illus.cast_index(root)
    rows = _rows(root)
    out = []
    for key in [*sorted(index), "narrator"]:
        entry = index.get(key) or {}
        row = rows.get(key) or {}
        name = ("Narrator (captions)" if key == "narrator"
                else _heading_above(root, entry) or key.replace("-", " ").title())
        out.append({"key": key, "name": name, "plate": entry.get("plate") or "",
                    "voiceId": row.get("voice_id", ""), "voiceName": row.get("voice_name", ""),
                    "speed": row.get("speed", 1.0)})
    return out


def account_voices() -> list[dict]:
    if _ACCOUNT[1] is None or time.monotonic() - _ACCOUNT[0] > 600:
        _ACCOUNT[:] = [time.monotonic(), client().voices()]
    return _ACCOUNT[1]


def find_voices(search: str, library: bool) -> list[dict]:
    """The account's voices whose name or labels hold every word of
    `search`, or the shared library's answer to it."""
    if library:
        return client().library_voices(search or "conversational", page_size=24)
    words = (search or "").casefold().split()
    found = account_voices()
    if words:
        found = [v for v in found if all(w in " ".join(
            [v["name"], v.get("category", ""), *map(str, (v.get("labels") or {}).values())]
        ).casefold() for w in words)]
    return found[:60]


def set_voice(root: Path, key: str, voice_id: str, name: str, public_owner_id: str = "",
              speed: float = 1.0) -> dict:
    """Write the character's row in cast.md. A library voice is added to
    the account first, under its own name."""
    if public_owner_id:
        voice_id = client().add_library_voice(public_owner_id, voice_id, name)
        _ACCOUNT[1] = None
    path = cast_file(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    row = {"key": key, "voice": name, "voice_id": voice_id, "model": "", "stability": "0.5",
           "similarity": "0.75", "speed": f"{speed:g}", "note": "comic character"}
    path.write_text(audio.set_cast_row(text, row), encoding="utf-8")
    return next(c for c in characters(root) if c["key"] == key)


def _voice(root: Path, key: str) -> dict:
    v = _rows(root).get(key)
    if not v or not v.get("voice_id"):
        raise LookupError(f"{key} has no voice yet: pick one in the Voices card")
    return v


def speak(root: Path, key: str, text: str) -> Path:
    """The line in the character's voice, kept under _audio/comic/ by what
    it is (voice, settings and words), so the same line is paid for once."""
    v = _voice(root, key)
    ident = hashlib.sha1(f"{v['voice_id']}|{v['model']}|{v['stability']}|{v['similarity']}|"
                         f"{v['speed']}|{text}".encode()).hexdigest()[:16]
    out = Path(root) / audio.AUDIO_DIR / "comic" / f"{key}-{ident}.mp3"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        data, _rid = client().tts(text, v, "mp3_44100_128")
        out.write_bytes(data)
    return out


def duration(path: Path) -> float:
    done = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                           "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    return float(done.stdout.strip() or 0)


def spoken_lines(series: dict, panel) -> list[tuple[str, str]]:
    """(cast key, words) for each balloon of a panel that is read aloud."""
    out = []
    for ln in panel.lines:
        if ln.kind == "caption":
            out.append(("narrator", ln.text))
        elif ln.kind in SPOKEN and ln.speaker:
            out.append((comic.speaker_cast(series, ln.speaker), ln.text))
    return out


def missing_voices(root: Path, series: dict, data: dict) -> list[str]:
    rows = _rows(root)
    need = {k for p in comic.shown(data) for k, _ in spoken_lines(series, p)
            if not (k == "narrator" and "narrator" not in rows)}
    return sorted(k for k in need if not (rows.get(k) or {}).get("voice_id"))


MODES = {"voices+music": "Voices and music", "voices": "Voices only",
         "music": "Music only", "silent": "Silent"}


def tracks(root: Path, series: dict) -> list[Path]:
    """The music beds in `[youtube] music_dir`, in name order."""
    folder = str((series.get("youtube") or {}).get("music_dir") or "")
    if not folder:
        return []
    d = Path(folder).expanduser()
    d = d if d.is_absolute() else Path(root) / d
    return sorted(p for p in d.glob("*") if p.suffix.lower() in (".mp3", ".wav", ".m4a"))


def strip_music(root: Path, stem: str) -> str:
    """The strip's own music choice, kept in its publish record: "" (take its
    turn in the folder), "none", or a track's file name."""
    from . import comic_youtube
    return str(comic_youtube.load_state(root, stem).get("music") or "") if stem else ""


def set_strip_music(root: Path, stem: str, choice: str) -> None:
    from . import comic_youtube
    state = comic_youtube.load_state(root, stem)
    if choice:
        state["music"] = choice
    else:
        state.pop("music", None)
    comic_youtube.save_state(root, stem, state)


def music_track(root: Path, series: dict, number: int, stem: str = "") -> Path | None:
    """The bed under this strip's Short, or None: none when the series' sound
    has no music or the strip opted out; the strip's own pick; else the
    strip's turn in the folder, by its number."""
    if sound_mode(series) in ("voices", "silent"):
        return None
    found = tracks(root, series)
    choice = strip_music(root, stem)
    if choice == "none" or not found:
        return None
    if choice:
        return next((p for p in found if p.name == choice), None)
    return found[(max(number, 1) - 1) % len(found)]


def sound_mode(series: dict) -> str:
    mode = str((series.get("youtube") or {}).get("sound") or "voices+music")
    if mode not in MODES:
        raise ValueError(f"series.toml [youtube] sound = {mode!r}: say one of {', '.join(MODES)}")
    return mode


def set_sound_mode(root: Path, mode: str) -> None:
    """Write `sound` in series.toml's [youtube] table, every other line as it was."""
    if mode not in MODES:
        raise ValueError(f"not a sound: {mode!r}")
    path = Path(root) / comic.SERIES_FILE
    rows = path.read_text(encoding="utf-8").split("\n")
    start = next((i for i, r in enumerate(rows) if r.strip() == "[youtube]"), None)
    line = f'sound = "{mode}"'
    if start is None:
        rows += ["", "[youtube]", line]
    else:
        end = next((i for i in range(start + 1, len(rows)) if rows[i].startswith("[")), len(rows))
        at = next((i for i in range(start + 1, end) if rows[i].split("=")[0].strip() == "sound"), None)
        if at is None:
            rows.insert(start + 1, line)
        else:
            rows[at] = line + ("  " + rows[at][rows[at].index("#"):] if "#" in rows[at] else "")
    path.write_text("\n".join(rows), encoding="utf-8")


def panel_track(root: Path, series: dict, panel, floor: float, out: Path) -> float:
    """The panel's balloons read in turn into `out` (a WAV); returns its
    length, which the panel is held for (at least `floor` seconds)."""
    parts = [speak(root, k, t) for k, t in spoken_lines(series, panel)
             if not (k == "narrator" and "narrator" not in _rows(root))]
    if not parts:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                        "anullsrc=channel_layout=stereo:sample_rate=44100", "-t", f"{floor:.2f}",
                        str(out)], check=True)
        return floor
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    for p in parts:
        cmd += ["-i", str(p)]
    chains, labels = [], []
    for i in range(len(parts)):
        pad = LINE_GAP if i < len(parts) - 1 else PANEL_PAD
        chains.append(f"[{i}:a]aresample=44100,aformat=channel_layouts=stereo,apad=pad_dur={pad}[a{i}]")
        labels.append(f"[a{i}]")
    chains.append(f"{''.join(labels)}concat=n={len(parts)}:v=0:a=1[cat]")
    chains.append(f"[cat]apad=whole_dur={floor:.2f}[out]")
    cmd += ["-filter_complex", ";".join(chains), "-map", "[out]", str(out)]
    subprocess.run(cmd, check=True, capture_output=True)
    return max(floor, duration(out))


def soundtrack(root: Path, series: dict, data: dict, number: int, floors: list[float],
               folder: Path, stem: str = "") -> tuple[Path | None, list[float], str]:
    """The Short's sound and how long each panel stays: (the audio file or
    None for silence, seconds per panel, what the sound is made of)."""
    mode = sound_mode(series)
    music = music_track(root, series, number, stem)
    seconds = list(floors)
    voice = None
    if mode in ("voices+music", "voices"):
        missing = missing_voices(root, series, data)
        if missing:
            raise LookupError(f"pick a voice for {', '.join(missing)} in the Voices card first")
        pieces = []
        for i, panel in enumerate(comic.shown(data)):
            wav = folder / f"panel-{i + 1}.wav"
            # With voices a panel stays while its balloons are read (2.5 s at least).
            seconds[i] = round(panel_track(root, series, panel, 2.5, wav), 2)
            pieces.append(wav)
        voice = folder / "voices.wav"
        cmd = ["ffmpeg", "-y", "-loglevel", "error"]
        for p in pieces:
            cmd += ["-i", str(p)]
        cmd += ["-filter_complex", "".join(f"[{i}:a]" for i in range(len(pieces)))
                + f"concat=n={len(pieces)}:v=0:a=1[o]", "-map", "[o]", str(voice)]
        subprocess.run(cmd, check=True, capture_output=True)
    if music is None and voice is None:
        return None, seconds, "silent"
    total = sum(seconds) + 0.4
    out = folder / "sound.m4a"
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if music is not None:
        level = MUSIC_UNDER_VOICES if voice is not None else MUSIC_ALONE
        cmd += ["-stream_loop", "-1", "-i", str(music)]
    if voice is not None:
        cmd += ["-i", str(voice)]
    if music is not None and voice is not None:
        f = (f"[0:a]volume={level},afade=t=in:d=1,afade=t=out:st={max(total - 1.5, 0):.2f}:d=1.5[m];"
             f"[1:a]apad[v];[m][v]amix=inputs=2:duration=first:normalize=0[o]")
    elif music is not None:
        f = f"[0:a]volume={level},afade=t=in:d=1,afade=t=out:st={max(total - 1.5, 0):.2f}:d=1.5[o]"
    else:
        f = "[0:a]apad[o]"
    cmd += ["-filter_complex", f, "-map", "[o]", "-t", f"{total:.2f}", "-c:a", "aac",
            "-b:a", "160k", str(out)]
    subprocess.run(cmd, check=True, capture_output=True)
    what = " + ".join(x for x in ["voices" if voice else "", f"music ({music.name})" if music else ""] if x)
    return out, seconds, what


def sound_id(root: Path, series: dict, data: dict, number: int, stem: str = "") -> str:
    """What the Short's sound is made of, so a new voice, track, line or
    line order makes a new Short. The order counts on its own: swapping two
    lines leaves the picture as it was, so the exported frames do not change."""
    mode = sound_mode(series)
    music = music_track(root, series, number, stem)
    rows = _rows(root)
    keys = sorted({k for p in comic.shown(data) for k, _ in spoken_lines(series, p)})
    said = [f"{k}:{w}" for p in comic.shown(data) for k, w in spoken_lines(series, p)]
    parts = [mode, music.name if music else "",
             *(f"{k}={(rows.get(k) or {}).get('voice_id', '')}" for k in keys), *said]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:10] if mode != "silent" else ""

