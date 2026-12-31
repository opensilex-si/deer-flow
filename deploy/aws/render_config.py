#!/usr/bin/env python3
"""Write config.yaml from config.example.yaml, config.overlay.yaml and models.json.

A mapping in the overlay updates the base mapping one level deep. Every other
value replaces the base value.
"""

import argparse
import json
import os
import re
import sys
from pathlib import Path

import registry
import yaml

# lib.sh checks the same shape before a deploy changes anything.
DOMAIN = r"([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"


def render(base_text: str, overlay_text: str, values: dict[str, str], model_arns: dict[str, str]) -> str:
    # An empty value would render an empty list, which lets an account change its
    # email to any domain.
    if "__ALLOWED_EMAIL_DOMAIN__" in overlay_text and not re.fullmatch(DOMAIN, values.get("ALLOWED_EMAIL_DOMAIN", "")):
        raise ValueError("ALLOWED_EMAIL_DOMAIN must be one domain name")
    for name, value in values.items():
        overlay_text = overlay_text.replace(f"__{name}__", value)
    missing = sorted(set(re.findall(r"__([A-Z0-9_]+)__", re.sub(r"(?m)^\s*#.*$", "", overlay_text))))
    if missing:
        raise ValueError(f"no value for: {', '.join(missing)}")
    config = yaml.safe_load(base_text)
    for key, value in yaml.safe_load(overlay_text).items():
        if isinstance(value, dict) and isinstance(config.get(key), dict):
            config[key] = {**config[key], **value}
        else:
            config[key] = value
    config["models"] = registry.config_models(model_arns)
    return yaml.safe_dump(config, sort_keys=False, allow_unicode=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", type=Path, required=True)
    parser.add_argument("--overlay", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE")
    parser.add_argument("--model-arns", required=True, help="JSON {model key: application profile ARN}")
    args = parser.parse_args()
    values = dict(item.split("=", 1) for item in args.set)
    try:
        text = render(args.base.read_text(encoding="utf-8"), args.overlay.read_text(encoding="utf-8"), values, json.loads(args.model_arns))
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1
    temporary = args.out.with_name(args.out.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
