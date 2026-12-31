"""``ChatBedrockConverse`` with the request changes this harness needs."""

import json
from collections.abc import Iterator
from typing import Any

from langchain_aws import ChatBedrockConverse
from langchain_aws.chat_models.bedrock_converse import _snake_to_camel_keys
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult

_ROOT_COMBINATORS = ("oneOf", "anyOf", "allOf", "not")
_REASONING_TYPES = ("thinking", "redacted_thinking", "reasoning_content", "reasoning")


def _is_reasoning(block: Any) -> bool:
    if not isinstance(block, dict):
        return False
    # The adapter renames keys like this before it reads them.
    block = _snake_to_camel_keys(block)
    if block.get("type") == "non_standard":
        block = block.get("value")
    return isinstance(block, dict) and (block.get("type") in _REASONING_TYPES or "reasoningContent" in block)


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
    def _own_reasoning(self, messages: list[BaseMessage]) -> list[BaseMessage]:
        """A copy of the history without the reasoning that other models wrote.

        An answer with no recorded model keeps its reasoning only for Claude.
        """
        model = self.base_model_id or self.model_id
        own = []
        for message in messages:
            if isinstance(message, AIMessage) and isinstance(message.content, list):
                author = message.response_metadata.get("model_name")
                if author != model and (author or self.provider != "anthropic"):
                    message = message.model_copy(update={"content": [block for block in message.content if not _is_reasoning(block)]})
            own.append(message)
        return own

    # The async paths of the parent run these two in a thread.
    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        return super()._generate(self._own_reasoning(messages), *args, **kwargs)

    def _stream(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> Iterator[ChatGenerationChunk]:
        yield from super()._stream(self._own_reasoning(messages), *args, **kwargs)

    def _converse_params(self, **kwargs: Any) -> dict[str, Any]:
        # Every request passes here, whichever way its tools were bound.
        params = super()._converse_params(**kwargs)
        config = params.get("toolConfig")
        if config:
            tools = [{**tool, "toolSpec": _without_root_combinators(tool["toolSpec"])} if "toolSpec" in tool else tool for tool in config["tools"]]
            params["toolConfig"] = {**config, "tools": tools}
        return params
