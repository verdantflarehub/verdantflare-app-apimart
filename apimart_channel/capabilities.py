"""Static capability catalog published on GET /v1/capabilities."""
from __future__ import annotations

from . import __version__

ASPECT_RATIOS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3"]
SPEEDS = ["fast", "relax", "turbo"]

MODEL_SPECS = {
    "midjourney-v9": {
        "display_name": "Midjourney v9",
        "card_title": "Midjourney v9",
        "card_group": "midjourney-v9",
    },
    "midjourney-v8.2": {
        "display_name": "Midjourney v8.2",
        "card_title": "Midjourney v8.2",
        "card_group": "midjourney-v8.2",
    },
    "midjourney-niji-8": {
        "display_name": "Midjourney Niji 8",
        "card_title": "Midjourney Niji 8",
        "card_group": "midjourney-niji-8",
    },
}


def capabilities_document(models: set[str]) -> dict:
    entries = []
    for model_id in ("midjourney-v9", "midjourney-v8.2", "midjourney-niji-8"):
        if model_id not in models:
            continue
        spec = MODEL_SPECS[model_id]
        ops = (("image.generate", "generate"),) if model_id == "midjourney-v9" else (("image.generate", "generate"), ("image.edit", "edit"))
        for operation, cap_suffix in ops:
            props = {
                "prompt": {"type": "string", "minLength": 1, "maxLength": 16000},
                "aspect_ratio": {"type": "string", "enum": ASPECT_RATIOS, "default": "1:1"},
                "speed": {"type": "string", "enum": SPEEDS, "default": "fast"},
                "stylize": {"type": "integer", "minimum": 0, "maximum": 1000},
                "chaos": {"type": "integer", "minimum": 0, "maximum": 100},
                "weird": {"type": "integer", "minimum": 0, "maximum": 3000},
                "seed": {"type": "integer", "minimum": 0, "maximum": 4294967295},
                "negative_prompt": {"type": "string", "maxLength": 2000},
                "style_references": {"type":"array","minItems":1,"maxItems":4,"items":{"type":"object","additionalProperties":False,"required":["artifact_id","weight"],"properties":{"artifact_id":{"type":"string","pattern":"^art-[0-9a-f]{16}$"},"weight":{"type":"integer","minimum":1,"maximum":100}}}},
                "sref": {"type": "string"},
                "iw": {"type": "number", "minimum": 0, "maximum": 2 if model_id == "midjourney-niji-8" else 3},
                "sw": {"type": "integer", "minimum": 0, "maximum": 1000},
                "cref": {"type": "string", "format": "uri"},
                "cw": {"type": "integer", "minimum": 0, "maximum": 100},
                "personalize": {"type": "string", "maxLength": 512},
                "hd": {"type": "boolean", "default": False},
                "raw": {"type": "boolean", "default": False},
                "upscale": {"type": "boolean", "default": False},
                "upscale_index": {"type": "integer", "minimum": 1, "maximum": 4, "default": 1},
            }
            if model_id == "midjourney-v9":
                props["thinking"] = {"type": "boolean", "default": False}
            entries.append({
                "capability_id": f"image.{cap_suffix}.{model_id.replace('-', '_').replace('.', '_')}",
                "type": "image",
                "model_id": model_id,
                "display_name": spec["display_name"],
                "card_title": spec["card_title"],
                "card_group": spec["card_group"],
                "operation": operation,
                "parameter_schema": {
                    "type": "object",
                    "properties": props,
                    "required": ["prompt"],
                },
                "execution_state": "enabled",
            })
    return {
        "schema_version": 1,
        "channel_id": "apimart",
        "channel_name": "APIMart",
        "version": __version__,
        "capabilities": entries,
    }
