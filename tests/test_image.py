import gzip
import io
import tarfile

import pytest

from deploy.check_image import check_image


@pytest.mark.parametrize("compressed", [True, False])
def test_image_scan(compressed):
    marker = b"sensitive-marker"
    payload = b"x" * (1024 * 1024 - 2) + marker
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as out:
        for name, data in [
            ("manifest.json", b"[]"),
            ("layer.tar", gzip.compress(payload) if compressed else payload),
        ]:
            entry = tarfile.TarInfo(name)
            entry.size = len(data)
            out.addfile(entry, io.BytesIO(data))
    archive.seek(0)
    check_image(archive, b"not-present")
    archive.seek(0)
    with pytest.raises(ValueError, match="marker found"):
        check_image(archive, marker)
