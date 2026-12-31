"""``ChatBedrockConverse`` with tool schemas that Claude on Bedrock accepts."""

import json
from typing import Any

from langchain_aws import ChatBedrockConverse

_ROOT_COMBINATORS = ("oneOf", "anyOf", "allOf", "not")


def _without_root_combinators(spec: dict) -> dict:
    """Move a schema's root combinators into the description, keeping every argument.

    Bedrock refuses them at the root and accepts them below it. The tool keeps its
    own schema and validates its arguments as before.
    """
    schema = spec["inputSchema"]["json"]
    found = {key: schema[key] for key in _ROOT_COMBINATORS if key in schema}
    if not found:
        return spec

    definitions = {"$defs": schema.get("$defs", {}), "definitions": schema.get("definitions", {})}
    declared = schema.get("properties", {})
    branch_properties: dict[str, list] = {}
    required = list(schema.get("required", []))
    for key in ("oneOf", "anyOf", "allOf"):
        for branch in found.get(key, []):
            if "$ref" in branch:
                _, section, name = branch["$ref"].split("/", 2)
                branch = definitions.get(section, {}).get(name, {})
            for name, value in branch.get("properties", {}).items():
                variants = branch_properties.setdefault(name, [])
                if value not in variants:
                    variants.append(value)
            if key == "allOf":
                required += [name for name in branch.get("required", []) if name not in required]

    merged = {name: variants[0] if len(variants) == 1 else {"anyOf": variants} for name, variants in branch_properties.items()}
    cleaned = {key: value for key, value in schema.items() if key not in _ROOT_COMBINATORS}
    cleaned.update(type="object", properties={**merged, **declared})
    if required:
        cleaned["required"] = required
    description = f"{spec['description']}\n\nArgument constraints (JSON Schema): {json.dumps(found)}"
    return {**spec, "description": description, "inputSchema": {"json": cleaned}}


class GuardedChatBedrockConverse(ChatBedrockConverse):
    def _converse_params(self, **kwargs: Any) -> dict[str, Any]:
        # Every request passes here, whichever way its tools were bound.
        params = super()._converse_params(**kwargs)
        config = params.get("toolConfig")
        if config:
            tools = [{**tool, "toolSpec": _without_root_combinators(tool["toolSpec"])} if "toolSpec" in tool else tool for tool in config["tools"]]
            params["toolConfig"] = {**config, "tools": tools}
        return params
