import unicodedata
from functools import lru_cache


# Every artist and title of the catalogue: a search normalizes them all.
@lru_cache(maxsize=65536)
def normalize_search(value):
    return "".join(
        character
        for character in unicodedata.normalize("NFKD", (value or "").casefold())
        if not unicodedata.combining(character)
    )


def register_search(connection, _):
    connection.create_function("fold_text", 1, normalize_search, deterministic=True)
