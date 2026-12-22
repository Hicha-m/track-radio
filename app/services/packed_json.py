"""JSON stored compressed on SQLite: large, rarely read, very repetitive values."""

import json
import zlib

from sqlalchemy import JSON, Text
from sqlalchemy.types import TypeDecorator

# Below this size compression saves nothing.
PLAIN_BELOW = 256


def pack(value):
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    data = text.encode()
    return text if len(data) < PLAIN_BELOW else zlib.compress(data, 6)


def unpack(value):
    """Accepts plain JSON text too: small values and rows written by plain SQL."""
    if value is None:
        return None
    return json.loads(zlib.decompress(value) if isinstance(value, bytes) else value)


class PackedJSON(TypeDecorator):
    impl = Text
    cache_ok = True

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(Text() if dialect.name == "sqlite" else JSON())

    def process_bind_param(self, value, dialect):
        # None stays SQL NULL, never the JSON text 'null'.
        return pack(value) if value is not None and dialect.name == "sqlite" else value

    def process_result_value(self, value, dialect):
        return unpack(value) if dialect.name == "sqlite" else value
