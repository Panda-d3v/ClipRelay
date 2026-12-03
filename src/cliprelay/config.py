import argparse
from dataclasses import dataclass
from pathlib import Path

MIB = 1024 * 1024
CHUNK_BYTES = MIB


@dataclass(frozen=True, slots=True)
class Settings:
    data_dir: Path
    max_upload_bytes: int = 100 * MIB
    patch_slots: int = 8
    read_timeout: float = 30.0


def positive_int(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def add_api_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--port", type=positive_int, default=8000)
    parser.add_argument("--max-size-mib", type=positive_int, default=100)
    parser.add_argument("--patch-slots", type=positive_int, default=8)
    parser.add_argument("--read-timeout", type=positive_int, default=30)


def add_worker_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ffmpeg-timeout", type=positive_int, default=120)
