"""Video coverage for website references."""

import io
import shutil
import subprocess

import pytest
from PIL import Image

from duplo.site_media import timeline


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires ffmpeg"
)
@pytest.mark.parametrize("duration, count", [(45, 45), (120, 90)])
def test_full_timeline(tmp_path, duration, count):
    clip = tmp_path / "demo.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"color=red:size=330x330:rate=2:duration={duration}",
            "-vf",
            f"drawbox=color=blue:t=fill:enable='gte(t,{duration - 2})'",
            "-c:v",
            "mpeg4",
            str(clip),
        ],
        check=True,
    )
    grids = list(timeline(clip, tmp_path / "frames", 10))
    assert sum(n for _, n in grids) == count
    assert len(grids) <= 10
    with (
        Image.open(io.BytesIO(grids[0][0])) as first,
        Image.open(io.BytesIO(grids[-1][0])) as last,
    ):
        assert first.getpixel((10, 10))[0] > 200
        assert last.getpixel((last.width - 10, last.height - 10))[2] > 200
