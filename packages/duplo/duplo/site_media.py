"""Collect product pictures and video frames for a desktop website read.

Every request goes through the reader's own Network, so robots rules, the
public-address check and the transfer limits apply to media as well.
"""

from __future__ import annotations

from hashlib import sha256
import io
import math
import subprocess
from pathlib import Path
import re
import shutil
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from . import fetcher, video_extractor
from .site_contract import clean
from .site_transport import MIB, Denied, Redirect

# Names that mark icons and decorations, not the product.
DECOR = re.compile(
    r"icon|logo|favicon|sprite|avatar|badge|button|arrow|flag|emoji|spinner|loader|pixel", re.I
)
MAX_PICTURES = 12
MAX_VIDEOS = 2
VIDEO_SHEETS = 10
MAX_IMAGE_TRIES = 16
IMAGE_LIMIT = 8 * MIB
VIDEO_LIMIT = 32 * MIB


def candidates(html, url):
    """Return (images, videos) for one page. A page's own preview picture comes first."""
    images, videos = fetcher.extract_media_urls(html, url)
    lead = []
    for tag in BeautifulSoup(html, "lxml").find_all("meta"):
        if not isinstance(tag, Tag):
            continue
        name = str(tag.get("property") or tag.get("name") or "").lower()
        if name in ("og:image", "twitter:image") and tag.get("content"):
            lead.append(urljoin(url, str(tag["content"])))
    return lead + images, videos


def normalize(raw):
    """Decode, bound and re-encode one picture. Refuse icons and anything unreadable."""
    from PIL import Image

    with Image.open(io.BytesIO(raw)) as im:
        if im.format not in ("PNG", "JPEG", "WEBP"):
            raise ValueError("Unsupported picture")
        if im.width < 320 or im.height < 200 or im.width * im.height > 40_000_000:
            raise ValueError("Not a product picture")
        im = im.convert("RGBA")
        flat = Image.new("RGB", im.size, "white")
        flat.paste(im, mask=im.getchannel("A"))
    flat.thumbnail((1600, 1600))
    out = io.BytesIO()
    flat.save(out, "JPEG", quality=88)
    return out.getvalue(), flat.width, flat.height


def timeline(clip, folder, slots):
    """Sample the full clip, packing consecutive frames into bounded contact sheets."""
    from PIL import Image

    inputs = [
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "mov,matroska,webm",
    ]
    duration = float(
        subprocess.check_output(
            ["ffprobe", *inputs, "-show_entries", "format=duration", "-of", "csv=p=0", str(clip)],
            timeout=10,
            stderr=subprocess.DEVNULL,
        )
    )
    if not 0 < duration <= 3600:
        raise ValueError("Unsupported duration")
    # About one frame per second. For longer clips spread the budget over the whole timeline.
    count = min(slots * 9, math.ceil(duration))
    side = math.ceil(math.sqrt(count / slots))
    size = 1599 // side
    folder.mkdir()
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            *inputs,
            "-i",
            str(clip),
            "-an",
            "-sn",
            "-vf",
            f"fps={count / duration:.10f},scale=w='min(iw,{size})':h='min(ih,{size})':force_original_aspect_ratio=decrease",
            "-frames:v",
            str(count),
            str(folder / "%03d.png"),
        ],
        timeout=45,
        check=True,
        stderr=subprocess.DEVNULL,
    )
    paths = sorted(folder.glob("*.png"))
    if len(paths) < max(1, count - 1):
        raise ValueError("Incomplete timeline")
    for offset in range(0, len(paths), side * side):
        batch = paths[offset : offset + side * side]
        with Image.open(batch[0]) as first:
            w, h = first.size
        sheet = Image.new("RGB", ((w + 4) * side - 4, (h + 4) * side - 4), "#777777")
        for i, path in enumerate(batch):
            with Image.open(path) as frame:
                sheet.paste(frame, ((i % side) * (w + 4), (i // side) * (h + 4)))
        out = io.BytesIO()
        sheet.save(out, "PNG")
        yield out.getvalue(), len(batch)


def collect(net, found, store, note):
    """Fetch and store pictures for *found*, a list of (page url, html).

    Video frames come first because they show the product in use.
    """
    pictures, seen, marks = [], set(), set()

    def keep(raw, url, page, kind, frames=0):
        if len(pictures) >= MAX_PICTURES:
            return
        try:
            data, width, height = normalize(raw)
        except Exception:  # Pillow raises many types for hostile or broken files.
            return
        mark = sha256(data).hexdigest()
        if not frames and mark in marks:
            return
        marks.add(mark)
        name = f"picture-{len(pictures)}.jpg"
        store(name, data)
        pictures.append(
            dict(
                file=name,
                type="image/jpeg",
                kind=kind,
                url=url[:1024],
                page=page[:1024],
                width=width,
                height=height,
                bytes=len(data),
                hash=mark,
                **({"frames": frames} if frames else {}),
            )
        )

    def fetch(url, limit):
        try:
            target = clean(url)
        except (ValueError, UnicodeError):
            return None, None
        for _ in range(2):  # Media often sits on another host. Follow one such move.
            if target in seen:
                return None, None
            seen.add(target)
            try:
                final, reply = net.page(target, False, limit=limit)
                return final, reply
            except Redirect as exc:
                target = str(exc)
            except Denied:
                note(target, "Picture or video could not be read")
                return None, None
        return None, None

    images, videos = [], []
    for page, html in found:
        found_images, found_videos = candidates(html, page)
        images += [(u, page) for u in found_images]
        videos += [(u, page) for u in found_videos]

    for index, (url, page) in enumerate(dict.fromkeys(videos)):
        if index >= MAX_VIDEOS or len(pictures) >= MAX_PICTURES:
            break
        final, reply = fetch(url, VIDEO_LIMIT)
        if reply is None:
            continue
        if not video_extractor.ffmpeg_available():
            note(final, "Video frames need ffmpeg on this Mac")
            continue
        suffix = Path(urlsplit(final).path).suffix.lower()
        clip = Path(f"video-{index}{suffix if suffix in ('.mp4', '.mov', '.webm') else '.mp4'}")
        folder = Path(f"frames-{index}")
        try:
            clip.write_bytes(reply.body)
            slots = VIDEO_SHEETS // min(len(set(videos)), MAX_VIDEOS)
            for sheet, count in timeline(clip, folder, slots):
                keep(sheet, final, page, "frame", count)
        except (OSError, ValueError, subprocess.SubprocessError):
            note(final, "Could not sample the full video timeline")
        finally:
            clip.unlink(missing_ok=True)
            shutil.rmtree(folder, ignore_errors=True)

    tried = 0
    for url, page in dict.fromkeys(images):
        if len(pictures) >= MAX_PICTURES or tried >= MAX_IMAGE_TRIES:
            break
        if DECOR.search(urlsplit(url).path.rsplit("/", 1)[-1]):
            continue
        tried += 1
        final, reply = fetch(url, IMAGE_LIMIT)
        if reply is not None and len(reply.body) >= fetcher._MIN_IMAGE_BYTES:
            keep(reply.body, final, page, "image")
    return pictures
