"""Where a script has no voice: the one place that finds silent stretches and the runtime from line timings.

A line's `at` and `dur` (seconds) come from the finished video ("as built"). A line counts as voiced when its
`voiced` flag is true (or missing and it has a `say`). Drafts without timings are not estimated: `timed` is False,
`silences` is empty and `runtime_s` is None.
"""
from __future__ import annotations

from typing import Any

MIN_SILENCE_S = 2.5


def _num(value: Any) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _is_voiced(line: dict) -> bool:
    flag = line.get("voiced")
    return flag if isinstance(flag, bool) else bool(str(line.get("say") or "").strip())


def _span(line: dict) -> tuple[float, float] | None:
    start, length = _num(line.get("at")), _num(line.get("dur"))
    return None if start is None or length is None else (start, start + length)


def _gaps(voice: list[tuple[float, float]], runtime: float, minimum: float) -> list[dict]:
    gaps, cursor = [], 0.0
    for start, end in sorted(voice):
        if start - cursor >= minimum:
            gaps.append({"from": round(cursor, 2), "to": round(start, 2)})
        cursor = max(cursor, end)
    if runtime - cursor >= minimum:
        gaps.append({"from": round(cursor, 2), "to": round(runtime, 2)})
    return gaps


def analyse(lines: Any, recovered: Any = None, minimum: float = MIN_SILENCE_S) -> dict:
    """{timed, runtime_s, silences: [{from, to}]} for a draft's lines. `recovered.duration_s` (the video's real
    length) sets the runtime when present, else the end of the last timed line. Stretches under `minimum` are not
    reported. Untimed drafts, or drafts where a voiced line has no timing, return timed False and nothing else."""
    items = [ln for ln in lines if isinstance(ln, dict)] if isinstance(lines, list) else []
    spans = [(ln, _span(ln)) for ln in items]
    timed = any(span for _, span in spans) and all(span for ln, span in spans if _is_voiced(ln))
    if not timed:
        return {"timed": False, "runtime_s": None, "silences": []}
    ends = [span[1] for _, span in spans if span]
    declared = _num((recovered or {}).get("duration_s")) if isinstance(recovered, dict) else None
    runtime = max([declared or 0.0, *ends])
    voice = [span for ln, span in spans if span and _is_voiced(ln)]
    return {"timed": True, "runtime_s": round(runtime, 2), "silences": _gaps(voice, runtime, minimum)}


# ── the clock of one piece ──
# A hook cut is the hook clip followed by the base video, so every line plays later than in the base video. Motion and
# Explainer hooks sit in front of the whole base video (shift = the hook's length). Vox2 hooks B and C replace line 1:
# the file is the hook followed by the body from `joined_at_s` seconds (shift = hook length - joined_at_s). Hook A of
# a Vox2 video is built into the full cut (no shift). Nothing is guessed: without the data the offset is None.
FPS = 30.0


def _hook_length(extra: dict) -> float | None:
    seconds, frames = _num(extra.get("dur_s")), _num(extra.get("frames"))
    return seconds if seconds else (frames / FPS if frames else None)


def piece_clock(recovered: Any, key: str, cut: str, hook_id: str) -> dict:
    """{time_offset_s, hook_dur_s, replaces_line_1, hook_vo} for a piece (file name `key`, cut full|hook|test|study)."""
    unknown = {"time_offset_s": None, "hook_dur_s": None, "replaces_line_1": False, "hook_vo": None}
    if cut != "hook":
        return {**unknown, "time_offset_s": 0.0}
    block = recovered if isinstance(recovered, dict) else {}
    letter = str(hook_id or "").lower()
    extra = (block.get("hook_extra") or {}).get(letter) or {}
    vo_at, vo_dur = _num(extra.get("vo_at")), _num(extra.get("vo_dur"))
    hook_vo = [vo_at, round(vo_at + vo_dur, 3)] if vo_at is not None and vo_dur else None
    out = (block.get("outputs") or {}).get(f"{str(key).removesuffix('.mp4')}.mp4") or {}
    length, joined = _num(out.get("hook_len_s")), _num(out.get("joined_at_s"))
    if length is not None and joined is not None:
        return {"time_offset_s": round(length - joined, 2), "hook_dur_s": round(length, 2), "replaces_line_1": True,
                "hook_vo": hook_vo}
    length = _hook_length(extra) if extra else None
    if length:
        return {"time_offset_s": round(length, 2), "hook_dur_s": round(length, 2), "replaces_line_1": False, "hook_vo": hook_vo}
    return unknown


def analyse_piece(lines: Any, recovered: Any, clock: dict, minimum: float = MIN_SILENCE_S) -> dict:
    """The silent stretches and line times as they play in a piece's own video (see `piece_clock`). Same shape as
    `analyse` plus `lines`: [{n, at, replaced}] with times shifted by the piece's offset."""
    offset = clock.get("time_offset_s")
    if offset is None:
        return {**analyse(lines, recovered, minimum), "clock": clock, "lines": []}
    items = [ln for ln in lines if isinstance(ln, dict)] if isinstance(lines, list) else []
    replaced = bool(clock.get("replaces_line_1"))
    shifted = [{"n": i + 1, "replaced": replaced and i == 0,
                "at": None if (replaced and i == 0) or _num(ln.get("at")) is None else round(_num(ln["at"]) + offset, 2)}
               for i, ln in enumerate(items)]
    base = analyse([ln for i, ln in enumerate(items) if not (replaced and i == 0)], recovered, minimum)
    if not base["timed"]:
        return {**base, "clock": clock, "lines": shifted}
    voice = [(s + offset, e + offset) for ln in items[1 if replaced else 0:] if _is_voiced(ln) and (span := _span(ln)) for s, e in [span]]
    hook_len, hook_vo = clock.get("hook_dur_s"), clock.get("hook_vo")
    if hook_len:
        voice.append(tuple(hook_vo) if hook_vo else (0.0, float(hook_len)))
    runtime = round(base["runtime_s"] + offset, 2)
    return {"timed": True, "runtime_s": runtime, "silences": _gaps(voice, runtime, minimum), "clock": clock, "lines": shifted}
