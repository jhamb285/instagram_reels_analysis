import subprocess
from pathlib import Path


def get_duration(path: str) -> float:
    try:
        out = subprocess.check_output([
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path)
        ]).decode().strip()
        return float(out)
    except FileNotFoundError:
        return 0.0


def trim_video(src: str, dst: str, seconds: float) -> str:
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-y", "-i", str(src), "-t", str(seconds), "-c", "copy", str(dst)],
        check=True, capture_output=True,
    )
    return str(dst)


def trim_if_needed(src: str, max_seconds: float, dst: str) -> str:
    if get_duration(src) <= max_seconds:
        return str(src)
    return trim_video(src, dst, max_seconds)
