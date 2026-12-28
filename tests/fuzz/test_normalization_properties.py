"""Properties of the normalizations the blacklist and the identity rely on."""

import json
import unicodedata

from hypothesis import assume, given
from hypothesis import strategies as st

from app.services.exclusions import canonical_exclusions, exclusion_id, normalized_pair
from app.services.prepared_rankings import _candidates
from app.services.search_text import normalize_search
from app.services.track_identity import identity

# Accents, apostrophes of both kinds, spaces of several kinds, case, any Unicode.
NAMES = st.one_of(
    st.text(max_size=40),
    st.text(alphabet="aAéÉèçÇœŒßẞ'’ \t\u00a0-–·.", max_size=20),
)


def folds_once(value):
    """Known limit: decorative letters (𝕊) unfold to a capital. Folding them again would
    change identities already stored, hence split the history of such titles."""
    folded = [(c, unicodedata.normalize("NFKC", c)) for c in value]
    return all(new.islower() or not new.isupper() or new == c for c, new in folded)


TITLES = NAMES.filter(lambda value: value.strip())


@given(NAMES, TITLES)
def test_restoring_finds_every_play_of_a_hidden_title(artist, title):
    """The identity of any spelling is among the candidates of its blacklist pair.

    This is what makes restoring a title exact without reading the whole history."""
    pair = normalized_pair(artist, title)
    candidates = _candidates(pair)
    assume(candidates is not None)  # More than six apostrophes: the preparer recounts.
    assert identity(artist, title) in candidates
    assert identity(artist or None, title) in candidates


@given(NAMES, TITLES)
def test_a_normalized_spelling_has_the_same_blacklist_key_and_identity(artist, title):
    """An admin typing the folded form hides every spelling of the title."""
    folded = normalize_search(artist), normalize_search(title)
    assert exclusion_id(*folded) == exclusion_id(artist, title)
    assert identity(*folded) == identity(artist, title)
    assert identity(artist, title) == identity(f"  {artist} ", f"{title}  ")


@given(st.text(max_size=100))
def test_normalization_is_idempotent(value):
    assume(folds_once(value))
    once = normalize_search(value)
    assert normalize_search(once) == once


@given(
    st.one_of(
        st.text(max_size=300),
        st.lists(
            st.fixed_dictionaries(
                {"title": st.text(max_size=60)},
                optional={"artist": st.one_of(st.none(), st.text(max_size=60))},
            ),
            max_size=60,
        ).map(json.dumps),
    )
)
def test_visitor_exclusions_are_validated_and_canonical(value):
    try:
        canonical = canonical_exclusions(value)
    except ValueError:
        return  # Pydantic's ValidationError is a ValueError: a 422 for the visitor.
    if not canonical:
        return
    entries = json.loads(canonical)
    assume(all(folds_once(t["title"] + (t.get("artist") or "")) for t in json.loads(value)))
    assert 1 <= len(entries) <= 50
    assert canonical_exclusions(canonical) == canonical
