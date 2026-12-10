"""Keep checkpoints written before the package move readable."""
from typing import Any

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
import ormsgpack

_LEGACY_TYPES = frozenset({
    ("astraops.graphs.state", "ReplaceMessages"),
    ("backend.app.astraops.src.graphs.state", "ReplaceMessages"),
})
_CURRENT_TYPE = ("backend.app.agent.graphs.state", "ReplaceMessages")
_LEGACY_MARKERS = tuple(module.encode() for module, _ in _LEGACY_TYPES)
_CONSTRUCTOR_KWARGS = 2
# LangGraph's MessagePack tags whose payload is itself a MessagePack value.
_NESTED_EXTENSIONS = frozenset({0, 1, _CONSTRUCTOR_KWARGS, 3, 4, 5, 7})
_OPTIONS = ormsgpack.OPT_NON_STR_KEYS


def _normalize_messagepack(payload: bytes) -> bytes:
    changed = False

    def remap(code: int, encoded: bytes) -> ormsgpack.Ext:
        nonlocal changed
        if code in _NESTED_EXTENSIONS and any(marker in encoded for marker in _LEGACY_MARKERS):
            normalized = _normalize_messagepack(encoded)
            if code == _CONSTRUCTOR_KWARGS:
                args = ormsgpack.unpackb(
                    normalized, ext_hook=ormsgpack.Ext, option=_OPTIONS,
                )
                if (
                    isinstance(args, (list, tuple))
                    and len(args) == 3
                    and isinstance(args[0], str)
                    and isinstance(args[1], str)
                    and (args[0], args[1]) in _LEGACY_TYPES
                ):
                    normalized = ormsgpack.packb((_CURRENT_TYPE[0], *args[1:]), option=_OPTIONS)
            if normalized != encoded:
                changed = True
                encoded = normalized
        return ormsgpack.Ext(code, encoded)

    value = ormsgpack.unpackb(payload, ext_hook=remap, option=_OPTIONS)
    return ormsgpack.packb(value, option=_OPTIONS) if changed else payload


class _CheckpointSerializer(JsonPlusSerializer):
    def loads_typed(self, data: tuple[str, bytes]) -> Any:
        format_name, payload = data
        if format_name == "msgpack" and any(marker in payload for marker in _LEGACY_MARKERS):
            data = (format_name, _normalize_messagepack(payload))
        return super().loads_typed(data)


def checkpoint_serializer() -> JsonPlusSerializer:
    serializer = _CheckpointSerializer()
    allowlist = getattr(serializer, "with_msgpack_allowlist", None)
    return allowlist([_CURRENT_TYPE]) if allowlist is not None else serializer
