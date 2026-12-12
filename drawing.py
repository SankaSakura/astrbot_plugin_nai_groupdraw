import secrets
from dataclasses import dataclass

SIZES = {"竖图": (832, 1216), "横图": (1216, 832)}
DIRECTIONS = {"横": "横图", "横图": "横图", "横向": "横图", "竖": "竖图", "竖图": "竖图", "竖向": "竖图"}
MODES = {"角色": "character", "画风": "style", "服装": "costume", "角色+画风": "character&style"}


def saved_reference_mode(request):
    """Recover the mode from new snapshots and from pre-beta.6 requests."""
    params = (request or {}).get("parameters", {})
    descriptions = params.get("director_reference_descriptions") or []
    if not descriptions and not params.get("director_reference_images"):
        return None
    item = descriptions[0] if isinstance(descriptions, list) and descriptions else {}
    caption = item.get("caption") if isinstance(item, dict) else None
    code = caption.get("base_caption") if isinstance(caption, dict) else "character"
    if code == "outfit":
        code = "costume"
    return next((name for name, value in MODES.items() if value == code), "角色")


def text_request(request):
    """Drop all reference inputs, including parallel lists and legacy media."""
    params = {name: value for name, value in request["parameters"].items()
              if not name.startswith(("director_reference_", "reference_"))
              and name not in ("image", "images", "mask")}
    return {**{k: request[k] for k in ("input", "action", "model") if k in request},
            "parameters": params}


def history_request(request):
    if request is None:
        return None
    clean = text_request(request)
    mode = saved_reference_mode(request)
    if mode:
        # Store just a canonical mode marker. Never copy the original caption,
        # URL, attachment ID, or image. Rebuild lists from the live reference set.
        clean["parameters"]["director_reference_descriptions"] = [
            {"caption": {"base_caption": MODES[mode], "char_captions": []}}]
    return clean


@dataclass
class Drawing:
    direction: str
    scene: str
    negative: str
    characters: list

def build_request(drawing, original_request=None):
    seed = secrets.randbelow(2**32)
    if original_request is not None:
        old_seed = original_request["parameters"].get("seed")
        if seed == old_seed:
            seed = (seed + 1) % 2**32
        payload = text_request(original_request)
        payload["parameters"]["seed"] = seed
        return payload
    def caption(base, side):
        return {"base_caption": base, "char_captions": [
            {"char_caption": pair[side], "centers": [{"x": 0.5, "y": 0.5}]}
            for pair in drawing.characters
        ]}
    width, height = SIZES[drawing.direction]
    return {
        "input": drawing.scene, "model": "nai-diffusion-5-full", "action": "generate",
        "parameters": {
            "prompt": drawing.scene, "params_version": 4, "width": width, "height": height, "steps": 28,
            "n_samples": 1, "seed": seed, "scale": 7,
            "sampler": "k_euler_ancestral", "noise_schedule": "karras", "cfg_rescale": 0,
            "use_coords": False, "qualityToggle": False, "prefer_brownian": True,
            "negative_prompt": drawing.negative,
            "v4_prompt": {"caption": caption(drawing.scene, 0), "use_coords": False, "use_order": True},
            "v4_negative_prompt": {"caption": caption(drawing.negative, 1), "legacy_uc": False},
        },
    }
