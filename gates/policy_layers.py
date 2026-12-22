"""Merge Autoland policy layers, from the built-in defaults to the Owner overrides."""

import json

# Owner overrides add to these lists. Replacing them silently drops what the repository
# allows or protects; an empty list still clears one on purpose.
ADDITIVE_OWNER_LISTS = frozenset({
    "agent_dispatch", "ops_dispatch", "ops_toggle",
    "owner_paths", "red_paths", "funds_paths", "unattended_funds_deny_paths", "required_checks",
})


def _combine(key, current, value, *, from_owner):
    if isinstance(value, dict) and isinstance(current, dict):
        return {**current, **value}
    if from_owner and key in ADDITIVE_OWNER_LISTS and value and isinstance(value, list) and isinstance(current, list):
        return current + [item for item in value if item not in current]
    return value


def merge_layers(defaults, layers, owner_layer_start, *, strict=False):
    """Apply layers in order. Those from owner_layer_start on are Owner overrides."""
    merged = json.loads(json.dumps(defaults))
    for i, layer in enumerate(layers):
        if strict and not isinstance(layer, dict):
            raise ValueError("invalid autoland settings")
        from_owner = i >= owner_layer_start
        for key, value in (layer or {}).items():
            # Only the owner overrides may change whether review is required.
            if key != "require_review" or from_owner:
                merged[key] = _combine(key, merged.get(key), value, from_owner=from_owner)
    return merged
