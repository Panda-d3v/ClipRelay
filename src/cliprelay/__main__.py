import argparse
import logging
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack
from pathlib import Path

from cliprelay.config import add_api_options, add_worker_options

LOG = logging.getLogger("cliprelay")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run ClipRelay and its preview worker."
    )
    parser.add_argument(
        "--data-dir", type=Path, help="Keep uploads and jobs in this directory."
    )
    add_api_options(parser)
    add_worker_options(parser)
    args = parser.parse_args()
    if not shutil.which("ffmpeg"):
        parser.error("FFmpeg must be on PATH.")

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    stop = threading.Event()

    def request_stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    with ExitStack() as stack:
        data_dir = args.data_dir
        if data_dir is None:
            data_dir = Path(
                stack.enter_context(tempfile.TemporaryDirectory(prefix="cliprelay-"))
            )
        LOG.info("Data directory: %s", data_dir.resolve())
        common = ["--data-dir", str(data_dir.resolve())]
        worker_args = ["--ffmpeg-timeout", str(args.ffmpeg_timeout)]
        api_args = [
            "--port",
            str(args.port),
            "--max-size-mib",
            str(args.max_size_mib),
            "--patch-slots",
            str(args.patch_slots),
            "--read-timeout",
            str(args.read_timeout),
        ]
        children = []
        try:
            for name, options in [("api", api_args), ("worker", worker_args)]:
                child = subprocess.Popen(
                    [sys.executable, "-m", f"cliprelay.{name}", *common, *options],
                    start_new_session=True,
                )
                children.append((name, child))
            while not stop.wait(0.1):
                for name, child in children:
                    if (code := child.poll()) is not None:
                        LOG.error("%s exited with status %d", name, code)
                        return 1
            return 0
        finally:
            for _, child in children:
                if child.poll() is None:
                    child.terminate()
            for _, child in children:
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


if __name__ == "__main__":
    sys.exit(main())
