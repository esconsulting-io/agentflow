def render(rows):
    import json  # expect: LAYER-1/PLC0415

    return json.dumps(rows)


def parse(blob):
    import yaml  # noqa: PLC0415  # expect: LAYER-1/PLC0415

    return yaml.safe_load(blob)


def heavy():
    import torch  # noqa: PLC0415  # LAYER-1: optional heavy dependency, loaded only by the GPU path  # expect: LAYER-1/PLC0415

    return torch


def cycle():
    import other  # noqa: PLC0415  # LAYER-1[cycle]: circular dependency  # expect: LAYER-1/PLC0415

    return other
