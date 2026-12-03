"""Prepare a self-contained application, then use the host-compatible release packager."""

import argparse
import base64
from pathlib import Path
import tempfile

from .release import APP_FILES, MAX_FILE_BYTES, build_release


def build_application(source, revision, archive):
    source = Path(source).resolve()
    with tempfile.TemporaryDirectory(prefix="dispatch-build-") as directory:
        prepared = Path(directory)
        for name in (*APP_FILES, "app/booking-voices.zip", "app/sw.js"):
            path = source / name
            if path.is_symlink() or not path.resolve().is_relative_to(source) or not path.is_file():
                raise ValueError(f"expected a regular project file: {name}")
            if path.stat().st_size > MAX_FILE_BYTES:
                raise ValueError(f"source exceeds size limit: {name}")
        for name in APP_FILES:
            data = (source / name).read_bytes()
            if name == "app/server.py":
                worker_marker = b'PUSH_WORKER = b""'
                if data.count(worker_marker) != 1:
                    raise ValueError("service worker marker missing in server.py")
                worker = (source / "app/sw.js").read_bytes()
                data = data.replace(worker_marker, b"PUSH_WORKER = " + repr(worker).encode("ascii"))
                marker = b'BUNDLED_BOOKING_AUDIO = b""'
                if data.count(marker) != 1:
                    raise ValueError("booking audio marker missing in server.py")
                audio = base64.b64encode((source / "app/booking-voices.zip").read_bytes())
                data = data.replace(marker, b'BUNDLED_BOOKING_AUDIO = b"' + audio + b'"')
            target = prepared / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        build_release(prepared, revision, archive)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("revision")
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    build_application(args.source, args.revision, args.archive)
