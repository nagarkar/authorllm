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

The Short's voices are one conversation (ElevenLabs Text to Dialogue): every
spoken line of the strip goes in one request, in script order, so each line
is voiced as a reply to the one before it; the owner chose this over lines
voiced one by one, on hearing both. The answer gives each line's start and
end, and the conversation is cut between panels at the middle of the pause,
so each panel stays on screen while its own lines are heard. "Hear a line"
voices the line the same way, so what is auditioned is what the Short has.
A conversation is kept under _audio/comic/ by its voices and words in
order: the same strip is paid for once, and changing any line or the order
voices the whole conversation again (a few hundred characters a strip).
`[youtube] dialogue_model` in series.toml picks the model; unset, ElevenLabs'
default.

Tests set CLIENT to a fake, so no test reaches ElevenLabs.
"""
from __future__ import annotations

import hashlib
import json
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


def converse(root: Path, lines: list[tuple[str, str]], model: str = "") -> tuple[Path, list[dict]]:
    """(cast key, words) lines voiced as one conversation: the audio and, per
    line, {"input", "start", "end"}. Kept by voices, words, order and model."""
    inputs = [{"text": t, "voice_id": _voice(root, k)["voice_id"]} for k, t in lines]
    if sum(len(i["text"]) for i in inputs) > 2000:
        raise ValueError("the strip's lines run past 2,000 characters, more than one "
                         "ElevenLabs conversation holds: shorten them")
    ident = hashlib.sha1(json.dumps([model, inputs]).encode()).hexdigest()[:16]
    folder = Path(root) / audio.AUDIO_DIR / "comic"
    out, times = folder / f"talk-{ident}.mp3", folder / f"talk-{ident}.json"
    if not (out.exists() and times.exists()):
        folder.mkdir(parents=True, exist_ok=True)
        data, spans = client().dialogue(inputs, "mp3_44100_128", model)
        out.write_bytes(data)
        times.write_text(json.dumps(spans), encoding="utf-8")
    return out, json.loads(times.read_text(encoding="utf-8"))


SAMPLE_HOSTS = ("storage.googleapis.com", "elevenlabs.io")


def sample(root: Path, url: str) -> Path:
    """ElevenLabs' own free recording of a library voice, kept on this Mac
    so the page plays it from its own address: the page sends every sound
    through its volume control (audioGain.tsx), and a browser plays a file
    from another site there as silence. Only ElevenLabs' hosts are fetched."""
    from urllib.parse import urlparse
    host = urlparse(url).hostname or ""
    if urlparse(url).scheme != "https" or not any(host == h or host.endswith("." + h) for h in SAMPLE_HOSTS):
        raise ValueError("not an ElevenLabs voice sample")
    out = Path(root) / audio.AUDIO_DIR / "comic" / "samples" / f"{hashlib.sha1(url.encode()).hexdigest()[:16]}.mp3"
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(client().voice_sample(url))
    return out


def dialogue_model(series: dict) -> str:
    return str((series.get("youtube") or {}).get("dialogue_model") or "")


def speak(root: Path, key: str, text: str, series: dict | None = None) -> Path:
    """One line in the character's voice, voiced as the Short voices it."""
    return converse(root, [(key, text)], dialogue_model(series or {}))[0]


def duration(path: Path) -> float:
    done = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                           "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    return float(done.stdout.strip() or 0)


def spoken_lines(series: dict, panel) -> list[tuple[str, str]]:
    """(cast key, words) for each balloon of a panel that is read aloud."""
    out = []
    for ln in panel.lines:
        if ln.kind == "caption":
            out.append(("narrator", comic.plain(ln.text)))
        elif ln.kind in SPOKEN and ln.speaker:
            out.append((comic.speaker_cast(series, ln.speaker), comic.plain(ln.text)))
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


def conversation_tracks(root: Path, series: dict, data: dict, folder: Path) -> list[float]:
    """The strip's lines as one conversation, cut into `panel-N.wav` in
    `folder`; returns how long each panel stays (2.5 s at least, and a
    moment after its last line). A panel without a spoken line is quiet."""
    voiced = "narrator" in _rows(root)
    panels = [[(k, t) for k, t in spoken_lines(series, p) if voiced or k != "narrator"]
              for p in comic.shown(data)]
    flat = [ln for lines in panels for ln in lines]
    talk, spans = converse(root, flat, dialogue_model(series)) if flat else (None, [])
    at = {s["input"]: s for s in spans}
    whole = duration(talk) if talk else 0.0
    ranges: list[tuple[float, float] | None] = []
    n = 0
    for lines in panels:
        idx = [i for i in range(n, n + len(lines)) if i in at]
        ranges.append((min(at[i]["start"] for i in idx), max(at[i]["end"] for i in idx)) if idx else None)
        n += len(lines)
    said = [i for i, r in enumerate(ranges) if r]
    out = []
    for i, r in enumerate(ranges):
        wav = folder / f"panel-{i + 1}.wav"
        if r is None:
            subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                            "anullsrc=channel_layout=stereo:sample_rate=44100", "-t", "2.50",
                            str(wav)], check=True)
            out.append(2.5)
            continue
        k = said.index(i)
        a = 0.0 if k == 0 else (ranges[said[k - 1]][1] + r[0]) / 2
        b = whole if k == len(said) - 1 else (r[1] + ranges[said[k + 1]][0]) / 2
        hold = max(2.5, b - a + LINE_GAP)
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(talk), "-af",
                        f"atrim={a:.3f}:{b:.3f},asetpts=PTS-STARTPTS,aresample=44100,"
                        f"aformat=channel_layouts=stereo,apad=whole_dur={hold:.3f}",
                        str(wav)], check=True, capture_output=True)
        out.append(round(max(hold, duration(wav)), 2))
    return out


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
        for i, sec in enumerate(conversation_tracks(root, series, data, folder)):
            seconds[i] = sec
            pieces.append(folder / f"panel-{i + 1}.wav")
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
    parts = [mode, music.name if music else "", "dialogue", dialogue_model(series),
             *(f"{k}={(rows.get(k) or {}).get('voice_id', '')}" for k in keys), *said]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:10] if mode != "silent" else ""

