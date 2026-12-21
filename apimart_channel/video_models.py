"""Closed APIMart video wire formats. References come from the trusted Video resolver."""
import re
from decimal import Decimal
from urllib.parse import urlsplit
import ipaddress

from . import __version__

PIX = "pixverse-v7"
MUSE = "muse-video-2-ext"
SOURCES = {"edit", "extend", "video_to_video"}
BASE = ["text_to_video", "frame", "reference"]
RATIOS = ["16:9", "4:3", "3:2", "21:9", "1:1", "9:16", "3:4", "2:3"]
KINDS = ("images", "videos", "audios", "documents")
FORMATS = {
    "images": {"jpeg", "jpg", "png", "webp"},
    "videos": {"mp4", "mov"},
    "audios": {"mp3", "m4a", "wav", "aac"},
    "documents": {"pdf"},
}
MIB = 1024 * 1024


def require(ok, code="invalid_video_parameters"):
    if not ok:
        raise ValueError(code)


def directory(enabled=()):
    entries = []
    for model, name in ((PIX, "PixVerse V7"), (MUSE, "Muse Video 2.0 Ext")):
        pix = model == PIX
        props = {
            "mode": {"type": "string", "enum": BASE if pix else BASE + [
                "first_last", "image_to_video", *sorted(SOURCES)]},
            "duration_seconds": {"type": "integer", "minimum": 3 if pix else 4,
                                 "maximum": 60 if pix else 30},
            "resolution": {"type": "string", "default": "720p",
                           "enum": ["480p", "720p", "1080p", "2k"] if pix else ["720p", "auto"]},
            "aspect_ratio": {"type": "string", "enum": RATIOS + ["auto"]},
            "prompt": {"type": "string", "minLength": 0 if pix else 1},
            "generate_audio": {"type": "boolean", "default": not pix},
        }
        if not pix:
            props["source_video_task_id"] = {"type": "string"}
        limits = [30, 5, 5, 0] if pix else [10] * 4
        props["references"] = {"type": "object", "additionalProperties": False, "properties": {
            k: {"type": "array", "maxItems": n} for k, n in zip(KINDS, limits)}}
        entries.append({
            "capability_id": "video.generate." + model.replace("-", "_"),
            "model_id": model, "display_name": name, "operation": "video.generate", "type": "video",
            "execution_state": "enabled" if model in enabled else "catalog_only",
            "input_summary": "30 images, 5 videos, 5 audios" if pix else "10 attachments, 100 MiB incl. PDF",
            "parameter_schema": {"type": "object", "properties": props,
                                 "required": ["mode", "duration_seconds", "aspect_ratio"],
                                 "additionalProperties": False},
        })
    return {"schema_version": 1, "version": __version__, "channel_id": "apimart",
            "channel_name": "APIMart", "capabilities": entries}


def trusted_url(value, hosts):
    require(isinstance(value, str) and value.isascii() and all(32 < ord(c) < 127 for c in value))
    u = urlsplit(value)
    require(u.scheme == "https" and u.hostname in hosts and u.port in (None, 443)
            and not u.username and not u.password and not u.fragment and chr(92) not in value,
            "untrusted_media_origin")
    try:
        address = ipaddress.ip_address(u.hostname)
    except ValueError:
        require("." in u.hostname and not u.hostname.endswith((".local", ".localhost", ".internal")),
                "untrusted_media_origin")
    else:
        require(address.is_global, "untrusted_media_origin")
    return value


def wire(model, params, hosts, source=None, moderate=False):
    require(model in (PIX, MUSE) and isinstance(params, dict))
    pix = model == PIX
    props = directory()["capabilities"][0 if pix else 1]["parameter_schema"]["properties"]
    require(not set(params).difference(props))
    mode = params.get("mode")
    seconds = params.get("duration_seconds")
    ratio = params.get("aspect_ratio")
    res = params.get("resolution", "720p")
    audio = params.get("generate_audio", not pix)
    prompt = params.get("prompt", "")
    require(isinstance(mode, str) and mode in props["mode"]["enum"] and res in props["resolution"]["enum"]
            and ratio in RATIOS + ["auto"] and isinstance(audio, bool) and isinstance(prompt, str))
    require(type(seconds) is int and props["duration_seconds"]["minimum"] <= seconds
            <= props["duration_seconds"]["maximum"], "invalid_duration")
    refs = params.get("references", {})
    require(isinstance(refs, dict) and set(refs) <= set(KINDS))
    groups = [refs.get(k, []) for k in KINDS]
    require(all(isinstance(g, list) for g in groups))
    images, videos, audios, documents = groups
    count = sum(map(len, groups)) + int(source is not None)
    require(("source_video_task_id" in params) == (source is not None))
    if source:
        require(not pix and mode in SOURCES and not videos)
    if mode == "text_to_video":
        require(count == 0)
    elif mode == "reference":
        require(count > 0)
    elif mode in SOURCES:
        require(len(videos) + int(source is not None) == 1)
        require(mode == "video_to_video" or count == 1)
    else:
        require(not videos and len(images) >= (2 if mode == "first_last" else 1))
        if mode == "frame":
            require(len(images) == 1 and (not pix or count == 1))
    require(prompt.strip() or (pix and (mode == "frame" or
            (mode == "reference" and audios and not images and not videos))), "prompt_required")
    out = dict(model=model, duration=seconds, resolution=res)
    if moderate:
        out["nsfw_check"] = True
    if prompt.strip():
        out["prompt"] = prompt
    if pix:
        require(not documents)
        out["audio"] = audio
        if mode == "frame":
            require(ratio == "auto")
        else:
            require(ratio != "auto" or images or videos)
            out["aspect_ratio"] = ratio
    else:
        require(count <= 10)
        if ratio == "auto" and mode == "text_to_video":
            ratio = "16:9"
        require(ratio != "auto" or images)
        out.update(generation_type=mode, generate_audio=audio, aspect_ratio=ratio, n=1, output_format="mp4")
        if source:
            out["extend_from_task_id"] = source["task"]
    total = source["bytes"] if source else 0
    if source:
        require(0 < total <= 40 * MIB and 0 < source["duration"] <= 120)
    names = set()
    for kind, items in zip(KINDS, groups):
        require(len(items) <= props["references"]["properties"][kind]["maxItems"])
        duration = Decimal(0)
        for index, ref in enumerate(items, 1):
            error = f"invalid_{kind}_{index}"
            require(isinstance(ref, dict) and set(ref) <= {
                "url", "artifact_id", "version", "bytes", "format", "width", "height",
                "duration", "ref_name"}, error)
            require(all(isinstance(ref.get(k), str) and ref[k] for k in ("artifact_id", "version")), error)
            url = trusted_url(ref.get("url"), hosts)
            size = ref.get("bytes")
            require(type(size) is int and size > 0, error)
            total += size
            fmt = ref.get("format")
            extra = {} if pix else {"videos": {"webm", "3gp"}, "audios": {"ogg", "flac"}}
            require(isinstance(fmt, str) and fmt.lower() in FORMATS[kind] | extra.get(kind, set()), error)
            if pix:
                require(size <= {"images": 20, "videos": 50, "audios": 15}[kind] * MIB, error)
                if kind != "audios":
                    limit = 10000 if kind == "images" else 3839
                    require(all(type(ref.get(k)) is int and 0 < ref[k] <= limit for k in ("width", "height")), error)
            elif kind != "images":
                require(size <= 40 * MIB, error)
            if kind == "videos" or (pix and kind == "audios"):
                raw = ref.get("duration")
                require(type(raw) in (float, int), error)
                length = Decimal(str(raw))
                require(length.is_finite() and 0 < length <= (30 if pix else 120), error)
                duration += length
                require(not pix or (length >= 3 and duration <= 30), error)
            if pix and mode == "reference":
                item = {"url": url}
                if "ref_name" in ref:
                    name = ref["ref_name"]
                    require(isinstance(name, str) and re.fullmatch(r"[^@\s]+", name) and name not in names, error)
                    names.add(name)
                    item["ref_name"] = name
                out.setdefault(kind[:-1] + "_references", []).append(item)
            else:
                require("ref_name" not in ref, error)
                out.setdefault(kind[:-1] + "_urls", []).append(url)
    if pix and mode == "reference":
        for match in re.finditer(r"@([^@\s]+)", prompt):
            require(match[1] in names and prompt[match.end():match.end()+1] == " ", "invalid_reference_name")
    if not pix:
        require(total <= 100 * MIB)
        for label, idx in re.findall(r"@(Image|Video|Audio|File)([0-9]+)", prompt):
            group = dict(Image=images, Video=videos, Audio=audios, File=documents)[label]
            require(1 <= int(idx) <= len(group), "invalid_reference_index")
    return out
