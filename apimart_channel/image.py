import base64
import io
import re
from PIL import Image, ImageOps

MAX_BYTES = 32 * 1024 * 1024
MAX_INLINE_DATA_URL_BYTES = 2_700_000
_DATA_URL_RE = re.compile(r'^data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\s]+)$', re.ASCII)


def image(value, *, source=False):
    if not isinstance(value, dict) or set(value) != {'mime_type', 'data'}:
        raise ValueError('invalid_image')
    if value['mime_type'] not in {'image/png', 'image/jpeg', 'image/webp'}:
        raise ValueError('invalid_image')
    if not isinstance(value['data'], str) or len(value['data']) > MAX_BYTES * 4 // 3 + 4:
        raise ValueError('invalid_image')
    data = base64.b64decode(value['data'], validate=True)
    if not data or len(data) > (10 * 1024 * 1024 if source else MAX_BYTES):
        raise ValueError('image_size_exceeded')
    try:
        with Image.open(io.BytesIO(data)) as im:
            if (im.format not in {'PNG', 'JPEG', 'WEBP'} or getattr(im, 'n_frames', 1) != 1
                    or im.width * im.height > 16 * 1024 * 1024 or Image.MIME[im.format] != value['mime_type']):
                raise ValueError('invalid_image')
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            width, height = ImageOps.exif_transpose(im).size
    except (OSError, Image.DecompressionBombError) as error:
        raise ValueError('image_integrity_failed') from error
    return {**value, 'width': width, 'height': height}


def parse_data_url(data_url: str, *, source: bool = False) -> dict:
    if not isinstance(data_url, str):
        raise ValueError('invalid_image')
    match = _DATA_URL_RE.match(data_url.strip())
    if not match:
        raise ValueError('invalid_image')
    mime_type = match.group(1)
    clean_b64 = re.sub(r'\s+', '', match.group(2))
    return image({'mime_type': mime_type, 'data': clean_b64}, source=source)


def _normalize_pil_mode(im: Image.Image) -> Image.Image:
    im = ImageOps.exif_transpose(im)
    if im.mode in ('RGB', 'RGBA'):
        return im
    has_alpha = 'A' in im.getbands() or im.info.get('transparency') is not None
    return im.convert('RGBA' if has_alpha else 'RGB')


def make_webp_thumb(raw_or_b64: bytes | str, *, max_edge: int = 360, quality: int = 82) -> str:
    raw = base64.b64decode(raw_or_b64) if isinstance(raw_or_b64, str) else raw_or_b64
    with Image.open(io.BytesIO(raw)) as src:
        src.load()
        im = _normalize_pil_mode(src)
        if max(im.width, im.height) > max_edge:
            im = im.copy()
            im.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format='WEBP', quality=quality, method=4)
    return 'data:image/webp;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')


def encode_bounded_media(image_obj: dict, *, max_data_url_bytes: int = MAX_INLINE_DATA_URL_BYTES) -> dict:
    if not isinstance(image_obj, dict) or 'mime_type' not in image_obj or 'data' not in image_obj:
        raise ValueError('invalid_image')
    mime_type = image_obj['mime_type']
    b64_data = image_obj['data']
    orig_data_url = f'data:{mime_type};base64,{b64_data}'
    raw = base64.b64decode(b64_data)
    if len(orig_data_url) <= max_data_url_bytes:
        width = image_obj.get('width')
        height = image_obj.get('height')
        if not (isinstance(width, int) and isinstance(height, int) and width > 0 and height > 0):
            with Image.open(io.BytesIO(raw)) as im:
                im.load()
                width, height = ImageOps.exif_transpose(im).size
        return {'mime_type': mime_type, 'width': width, 'height': height, 'data_url': orig_data_url}
    with Image.open(io.BytesIO(raw)) as src:
        src.load()
        base_im = _normalize_pil_mode(src)
        last = None
        for edge, quality in ((None, 93), (2048, 93), (2048, 82), (1600, 76), (1280, 70), (1024, 64)):
            work = base_im.copy()
            if edge is not None and max(work.width, work.height) > edge:
                work.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            work.save(buf, format='WEBP', quality=quality, method=4)
            candidate_url = 'data:image/webp;base64,' + base64.b64encode(buf.getvalue()).decode('ascii')
            last = {'mime_type': 'image/webp', 'width': work.width, 'height': work.height, 'data_url': candidate_url}
            if len(candidate_url) <= max_data_url_bytes:
                return last
        return last
