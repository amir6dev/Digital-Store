"""Look for a CI-only sentinel in a Docker image archive, including gzip layers."""

import gzip
import os
import sys
import tarfile


def scan_stream(stream, marker):
    carry = b""
    while data := stream.read(1024 * 1024):
        chunk = carry + data
        if marker in chunk:
            raise ValueError("CI secret marker found in image")
        carry = chunk[-len(marker) :]


def check_image(stream, marker):
    if not marker:
        raise ValueError("Missing CI marker")
    manifest = False
    with tarfile.open(fileobj=stream, mode="r|*") as archive:
        for entry in archive:
            if not entry.isfile():
                continue
            manifest |= entry.name == "manifest.json"
            with archive.extractfile(entry) as part:
                magic = part.peek(4)[:4]
                if magic.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=part) as layer:
                        scan_stream(layer, marker)
                elif magic == b"\x28\xb5\x2f\xfd":
                    raise ValueError("Unsupported zstd layer: refusing incomplete scan")
                else:
                    scan_stream(part, marker)
    if not manifest:
        raise ValueError("Missing Docker archive manifest")


if __name__ == "__main__":
    check_image(sys.stdin.buffer, os.environ["BOT_TOKEN"].encode())
