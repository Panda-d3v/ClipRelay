"""Generate local MP4 input without downloading a fixture."""

import argparse
import subprocess
from pathlib import Path


def generate_clip(path: Path, *, profile: str = "demo") -> None:
    if profile == "bulk":
        duration, dimensions, bitrate = 64, "1280x720", "12M"
    elif profile == "test":
        duration, dimensions, bitrate = 2, "640x360", "4M"
    else:
        duration, dimensions, bitrate = 8, "960x540", "7M"

    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc2=size={dimensions}:rate=30",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:sample_rate=48000",
            "-t",
            str(duration),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-threads:v",
            "2",
            "-b:v",
            bitrate,
            "-minrate",
            bitrate,
            "-maxrate",
            bitrate,
            "-bufsize",
            bitrate,
            "-x264-params",
            "nal-hrd=cbr",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            "-movflags",
            "+faststart",
            str(path),
        ],
        check=True,
        timeout=120,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("--profile", choices=["demo", "bulk", "test"], default="demo")
    args = parser.parse_args()
    generate_clip(args.output, profile=args.profile)
    print(f"{args.output}: {args.output.stat().st_size:,} bytes")


if __name__ == "__main__":
    main()
