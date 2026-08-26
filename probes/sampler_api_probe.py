"""Run from Sampler's Scripts panel; results are printed to the Sampler log."""

import json
import platform

import substance_sampler as ssa


def describe(value):
    result = {}
    for name in dir(value):
        if name.startswith("_"):
            continue
        try:
            item = getattr(value, name)
            result[name] = {"type": type(item).__name__, "callable": callable(item), "repr": repr(item)[:300]}
        except Exception as exc:
            result[name] = {"error": str(exc)}
    return result


def main():
    asset = ssa.get_selected_asset()
    layers = list(asset.get_layers()) if asset is not None else []
    report = {
        "runtime": {"python": platform.python_version()},
        "module": describe(ssa),
        "selected_asset": describe(asset) if asset is not None else None,
        "layers": [
            {
                "object": describe(layer),
                "parameters": [describe(parameter) for parameter in layer.parameters],
            }
            for layer in layers
        ],
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))


ssa.run_in_main_thread(main)
