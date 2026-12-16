"""Clean the edges of a paid take: the blip ElevenLabs leaves after the
last word, and the click of a clip that starts or stops mid-wave.

ElevenLabs ends many takes with the speech, a silence of a quarter to one
and a half seconds, then 10–50 ms of sound in the last frames of the
file. Played clip after clip, that blip is a tick just before each join.
A retake brings it back (¶ 23 of the Sermons, 2026-12-14), so it is
cleaned here rather than paid for again.

What is cut, and nothing else (owner: "I don't want to trim and fade any
actual legitimate voice"): a run of sound no longer than `BLIP_MAX_MS`,
starting after at least `GAP_MIN_MS` of quiet and ending within
`TAIL_MS` of the end. No syllable is that short or that isolated, so a
word is never taken. The silence before the blip is kept up to
`KEEP_SILENCE_MS`. Silence at either end of a take is cut down to
`KEEP_SILENCE_MS` as well (owner): ElevenLabs returns some takes with
one or two seconds of it, which stacked on the configured gaps and made
them uneven. Only frames with no sound go; the first and last sounding
frames keep `KEEP_SILENCE_MS` around them. Every take then gets a `FADE_IN_MS` fade-in and a
`FADE_OUT_MS` fade-out, both shorter than any phoneme; after a cut the
fade-out falls in the kept silence.

A role may also carry an effect (`[effects]` in audiobook.toml, by cast
key): `pitch` lowers or raises the voice without changing its pace, and
`shadow` lays a quieter, deeper copy of the voice `SHADOW_DELAY_MS`
behind it, so one reading sounds like more than one throat with no drift
between them. A voice that comes back with noise under it can have it
taken out first: `rumble` cuts everything below that many Hz, `denoise`
lowers steady broadband noise by that many dB, and `gate` turns the gaps
between phrases down by that ratio. The effect is part of the cleaned copy and of its recipe;
`clean_edges` makes the copy again from the raw take when the declared
effect changes, so changing an effect costs nothing.

A book may also level its takes (`[takes] loudness_lufs` in
audiobook.toml): ElevenLabs returns each voice at its own loudness, one
voice as much as 11 dB under another, and the chapter-wide normalisation
at stitch keeps that gap. Each cleaned copy is then measured and brought
to the one target by a plain gain, with a limiter holding its peaks at
`LEVEL_PEAK`. It travels with the effect as its `level` key, so it is
part of the recipe and a changed target re-makes the copies for free.

A take still sounding in its last frames (cut off mid-word) cannot be
mended by cleaning: it is reported (`endsSounding`) for a retake.

The raw take is never touched. The cleaned copy is written beside it with
`EDGED_MARK` in its name and becomes the state's take; the state entry's
`edges` records the recipe, the raw file and what was cut. The name is
the mark of a cleaned take, since audiostation rewrites the state
without the `edges` key.
"""

from __future__ import annotations

import math
import os
import re
import subprocess
from array import array
from pathlib import Path

from .audio import AudioError

SR = 44100
FRAME = SR // 100            # 10 ms
QUIET_DB = -45.0             # a frame below this is quiet
BLIP_MAX_MS = 80
GAP_MIN_MS = 250
TAIL_MS = 150
KEEP_SILENCE_MS = 300
FADE_IN_MS = 5
FADE_OUT_MS = 20
ANALYSE_SECS = 4.0           # the tail read for the analysis
EDGED_MARK = "-edged"
EDGE_RECIPE = (f"v2:blip<={BLIP_MAX_MS}ms,gap>={GAP_MIN_MS}ms,tail<={TAIL_MS}ms,"
               f"keep{KEEP_SILENCE_MS}ms,fade{FADE_IN_MS}/{FADE_OUT_MS}ms,"
               f"silent-edges<={KEEP_SILENCE_MS}ms")


SHADOW_PITCH = 0.84          # the shadow copy, relative to the voice
SHADOW_DELAY_MS = 22
SHADOW_VOICE_GAIN = 0.85     # the voice itself, leaving room for the shadow


DENOISE_FLOOR_DB = -48       # where `denoise` takes the noise to be
GATE_THRESHOLD = 0.003       # `gate` acts below this level (about -50 dB)
GATE_ATTACK_MS = 5
GATE_RELEASE_MS = 150
LEVEL_PEAK = 0.84            # the limiter's ceiling after levelling (-1.5 dBFS)
LEVEL_MAX_GAIN_DB = 24.0     # never more than this, up or down
LEVEL_FLOOR_LUFS = -60.0     # quieter than this is silence: left as it is


def recipe_for(effect: dict | None) -> str:
    """The recipe a cleaned take records: the edge recipe, then the effect."""
    if not effect:
        return EDGE_RECIPE
    return EDGE_RECIPE + ";fx:" + ",".join(
        f"{k}={effect[k]:g}" for k in sorted(effect))


def _pitch(factor: float) -> str:
    return (f"asetrate={SR}*{factor:.6f},aresample={SR},"
            f"atempo={1 / factor:.6f}")


def effect_filter(effect: dict | None) -> str:
    """The ffmpeg filters for an effect, to follow the trim and fades (one
    input, one output); empty when there is none."""
    if not effect:
        return ""
    parts = []
    # Noise first, on the voice as rendered: what is removed here is not
    # there for the pitch, the shadow or the levelling to bring up.
    if effect.get("rumble"):
        parts.append(f"highpass=f={effect['rumble']:g}:p=2")
    if effect.get("denoise"):
        parts.append(f"afftdn=nr={effect['denoise']:g}:nf={DENOISE_FLOOR_DB}")
    if effect.get("gate") and effect["gate"] > 1:
        parts.append(f"agate=threshold={GATE_THRESHOLD}:ratio={effect['gate']:g}"
                     f":attack={GATE_ATTACK_MS}:release={GATE_RELEASE_MS}")
    if effect.get("pitch") or effect.get("shadow"):
        parts.append(f"aresample={SR}")
    if not parts:
        return ""
    pitch = effect.get("pitch")
    if pitch:
        parts.append(_pitch(pitch))
    shadow = effect.get("shadow")
    if shadow:
        parts.append(
            f"asplit=2[fxv][fxs];[fxv]volume={SHADOW_VOICE_GAIN}[fxv1];"
            f"[fxs]{_pitch(SHADOW_PITCH)},adelay={SHADOW_DELAY_MS},"
            f"volume={shadow:g}[fxs1];"
            "[fxv1][fxs1]amix=inputs=2:normalize=0,alimiter=limit=0.9")
    return "," + ",".join(parts)


def measure_lufs(ffmpeg: str, src: Path, af: str) -> float | None:
    """Integrated loudness of `src` after the filters `af`; None when it
    cannot be measured (too short, or silence)."""
    proc = subprocess.run([ffmpeg, "-hide_banner", "-nostats", "-i", str(src),
                           "-af", af + ",ebur128", "-f", "null", "-"],
                          capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, check=False)
    found = re.findall(r"I:\s+(-?\d+(?:\.\d+)?) LUFS", proc.stderr)
    if proc.returncode != 0 or not found:
        return None
    value = float(found[-1])
    return value if value > LEVEL_FLOOR_LUFS else None


def level_filter(measured: float | None, target: float) -> tuple[str, float]:
    """(filters, gain in dB) that bring a take measured at `measured` to
    `target`; no filters when it could not be measured."""
    if measured is None:
        return "", 0.0
    gain = max(-LEVEL_MAX_GAIN_DB, min(LEVEL_MAX_GAIN_DB, target - measured))
    return (f",volume={gain:.2f}dB,alimiter=limit={LEVEL_PEAK}:level=disabled",
            round(gain, 2))


def raw_rel(rel: str) -> str:
    """The raw take a cleaned copy was made from, by its name."""
    return rel.replace(f"{EDGED_MARK}.", ".", 1) if is_edged(rel) else rel


def frame_db(samples: array) -> list[float]:
    """RMS of each 10 ms frame, in dB."""
    out = []
    for i in range(0, len(samples) - FRAME + 1, FRAME):
        acc = 0.0
        for v in samples[i:i + FRAME]:
            acc += v * v
        out.append(10 * math.log10(acc / FRAME + 1e-12))
    return out


def sounding_runs(db: list[float]) -> list[tuple[int, int]]:
    """[start, end) frame runs at or above `QUIET_DB`."""
    runs, start = [], None
    for i, v in enumerate(db):
        if v > QUIET_DB and start is None:
            start = i
        elif v <= QUIET_DB and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(db)))
    return runs


def _first_loud(samples: array, starts: range) -> int | None:
    """Where the first sounding 10 ms frame begins, trying `starts` in order."""
    floor = FRAME * 10 ** (QUIET_DB / 10)
    for i in starts:
        acc = 0.0
        for v in samples[i:i + FRAME]:
            acc += v * v
        if acc > floor:
            return i
    return None


def plan_edges(samples: array) -> dict:
    """Where the cleaned take starts and ends, from the decoded mono
    samples. Returns `{startSample, endSample, blipMs, endsSounding}`;
    `blipMs` 0 means no blip was cut."""
    n = len(samples)
    off = max(0, n - int(ANALYSE_SECS * SR))
    off -= off % FRAME
    db = frame_db(samples[off:])
    runs = sounding_runs(db)
    frames = len(db)
    end, blip = n, 0
    if len(runs) >= 2:
        (ps, pe), (bs, be) = runs[-2], runs[-1]
        if ((be - bs) * 10 <= BLIP_MAX_MS and (bs - pe) * 10 >= GAP_MIN_MS
                and (frames - be) * 10 <= TAIL_MS):
            blip = (be - bs) * 10
            end = off + min(bs, pe + KEEP_SILENCE_MS // 10) * FRAME
    tail = db[(end - off) // FRAME - 2:(end - off) // FRAME] if end > off else []
    sounding = bool(tail) and max(tail) > QUIET_DB
    # Silent edges: keep KEEP_SILENCE_MS before the first sounding frame
    # and after the last one that survives the blip cut.
    keep = KEEP_SILENCE_MS * SR // 1000
    start = 0
    first = _first_loud(samples, range(0, end - FRAME + 1, FRAME))
    if first is not None:
        last = _first_loud(samples, range((end // FRAME - 1) * FRAME, -1, -FRAME))
        start = max(0, first - keep)
        end = min(end, last + FRAME + keep)
    return {"startSample": start, "endSample": end, "blipMs": blip,
            "endsSounding": sounding}


def decode(ffmpeg: str, path: Path) -> array:
    proc = subprocess.run([ffmpeg, "-v", "error", "-i", str(path), "-f", "f32le",
                           "-ac", "1", "-ar", str(SR), "-"],
                          capture_output=True, stdin=subprocess.DEVNULL, check=False)
    if proc.returncode != 0:
        raise AudioError(f"ffmpeg could not read {path.name}: "
                         f"{proc.stderr.decode(errors='replace').strip()[-300:]}")
    a = array("f")
    a.frombytes(proc.stdout[: len(proc.stdout) // 4 * 4])
    return a


def is_edged(rel: str) -> bool:
    return f"{EDGED_MARK}." in Path(rel).name


def edged_rel(rel: str, quality: str) -> str:
    """`audio/<id>.<time>.<quality>.mp3` → `audio/<id>.<time>-edged.<quality>.mp3`
    (a take without a time: `audio/<id>-edged.<quality>.mp3`)."""
    tail = f".{quality}.mp3"
    if not rel.endswith(tail):
        raise AudioError(f"{rel} does not end in {tail}")
    return rel[: -len(tail)] + EDGED_MARK + tail


def bitrate_of(quality: str) -> str | None:
    m = re.fullmatch(r"mp3_\d+_(\d+)", quality)
    return f"{m.group(1)}k" if m else None


def clean_take(ffmpeg: str, root: Path, rel: str, quality: str,
               dry_run: bool = False, effect: dict | None = None) -> dict:
    """Write the cleaned copy of the raw take at `rel`, with the role's
    `effect` when it has one. Returns `{raw, rel, blipMs, trimmedSecs,
    endsSounding, recipe}` (`leadSecs` is what came off the start), and `gainDb` when the take was levelled; on a dry run nothing is written and `rel` is
    where it would go."""
    bitrate = bitrate_of(quality)
    if not bitrate:
        raise AudioError(f"edges: {quality} is not an mp3 quality")
    src = root / rel
    samples = decode(ffmpeg, src)
    if len(samples) < SR // 10:
        raise AudioError(f"edges: {rel} is shorter than 100 ms")
    p = plan_edges(samples)
    out_rel = edged_rel(rel, quality)
    info = {"raw": rel, "rel": out_rel, "blipMs": p["blipMs"],
            "trimmedSecs": round((len(samples) - p["endSample"]) / SR, 3),
            "leadSecs": round(p["startSample"] / SR, 3),
            "endsSounding": p["endsSounding"], "recipe": recipe_for(effect)}
    if dry_run:
        return info
    start = p["startSample"] / SR
    end = p["endSample"] / SR
    fo = FADE_OUT_MS / 1000
    af = (f"atrim=start={start:.6f}:end={end:.6f},asetpts=PTS-STARTPTS,"
          f"afade=t=in:d={FADE_IN_MS / 1000},"
          f"afade=t=out:st={max(end - start - fo, 0):.6f}:d={fo}"
          + effect_filter(effect))
    level = (effect or {}).get("level")
    if level:
        leveller, info["gainDb"] = level_filter(measure_lufs(ffmpeg, src, af), level)
        af += leveller
    dest = root / out_rel
    tmp = dest.with_name(dest.name + ".tmp.mp3")
    proc = subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(src), "-af", af,
                           "-ar", str(SR), "-ac", "1", "-c:a", "libmp3lame",
                           "-b:a", bitrate, str(tmp)],
                          capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, check=False)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise AudioError(f"ffmpeg edges on {rel} exited {proc.returncode}: "
                         f"{proc.stderr.strip()[-300:]}")
    try:
        os.replace(tmp, dest)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return info
