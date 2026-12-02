"""Rule-based and phonetic name variation.

Nigerian names are orthographically noisy (Chukwu / Chuku / Chukwuka,
Olawale / Olaolu, Ijeoma / Ijeoma) but phonetically stable. Instead of a
model, this module applies a small set of tunable spelling rules and
phonetic encodings. No personal names are hardcoded here.
"""

from __future__ import annotations

import re

import jellyfish

import config

# Single-position consonant swaps. Each group is interchangeable.
CONSONANT_GROUPS = (
    ("d", "t"),
    ("b", "p"),
    ("k", "c", "q"),
    ("s", "z"),
    ("f", "v"),
    ("g", "j"),
)

# Vowel digraph swaps, applied in both directions.
VOWEL_DIGRAPHS = (
    ("u", "oo"),
    ("i", "ee"),
    ("e", "ae"),
    ("o", "au"),
)

# Suffix expansions, applied in both directions.
SUFFIX_PAIRS = (
    ("du", "dum"),
    ("chu", "chukwu"),
    ("chuku", "chukwuka"),
    ("nne", "nneka"),
    ("ola", "olami"),
)

_USERNAME_ALLOWED = re.compile(r"[^a-z0-9._]")


def split_name(full_name) -> tuple[str, str]:
    """Split a full name into (first, last).

    The last whitespace token is the surname; everything before it is the
    first name. Raises ValueError on empty input.
    """
    if full_name is None or not str(full_name).strip():
        raise ValueError("A full name is required.")
    tokens = str(full_name).strip().split()
    if len(tokens) == 1:
        return tokens[0], ""
    return " ".join(tokens[:-1]), tokens[-1]


def _phonetic_match(a: str, b: str) -> bool:
    """True when soundex, metaphone or nysiis agree for both tokens."""
    if not a or not b:
        return False
    for encoder in (jellyfish.soundex, jellyfish.metaphone, jellyfish.nysiis):
        try:
            left, right = encoder(a), encoder(b)
        except Exception:
            continue
        if left and left == right:
            return True
    return False


def _orthographic_variants(token: str) -> set[str]:
    """Apply the tunable spelling rules to one token."""
    base = (token or "").strip().lower()
    if not base:
        return set()

    variants: set[str] = set()

    for index, char in enumerate(base):
        for group in CONSONANT_GROUPS:
            if char not in group:
                continue
            for replacement in group:
                if replacement == char:
                    continue
                variants.add(base[:index] + replacement + base[index + 1 :])

    for short, long_ in VOWEL_DIGRAPHS:
        if short in base:
            variants.add(base.replace(short, long_))
        if long_ in base:
            variants.add(base.replace(long_, short))

    collapsed = re.sub(r"(.)\1+", r"\1", base)
    if collapsed != base:
        variants.add(collapsed)

    for short, long_ in SUFFIX_PAIRS:
        if short in base:
            variants.add(base.replace(short, long_))
        if long_ in base:
            variants.add(base.replace(long_, short))

    variants.discard(base)
    return variants


def _lev_ratio(a: str, b: str) -> float:
    """Normalized Levenshtein similarity in pure Python (0.0 - 1.0)."""
    a, b = (a or "").lower(), (b or "").lower()
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0

    previous = list(range(len(b) + 1))
    for i, char_a in enumerate(a, start=1):
        current = [i]
        for j, char_b in enumerate(b, start=1):
            cost = 0 if char_a == char_b else 1
            current.append(
                min(
                    previous[j] + 1,  # deletion
                    current[j - 1] + 1,  # insertion
                    previous[j - 1] + cost,  # substitution
                )
            )
        previous = current

    distance = previous[-1]
    return 1.0 - (distance / max(len(a), len(b)))


def _rank_tokens(original: str, candidates, limit: int) -> list[str]:
    """Return [original] plus the best-scoring candidates, best first."""
    original = (original or "").strip().lower()
    if not original:
        return []

    scored: list[tuple[float, str]] = []
    seen = {original}

    for candidate in candidates or ():
        candidate = (candidate or "").strip().lower()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)

        jw = jellyfish.jaro_winkler_similarity(original, candidate)
        score = max(jw, _lev_ratio(original, candidate) * 0.9)
        phonetic = _phonetic_match(original, candidate)
        if phonetic:
            score += 0.15

        if score >= config.FUZZY_THRESHOLD or (phonetic and jw > 0.7):
            scored.append((score, candidate))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [original] + [candidate for _, candidate in scored[: max(0, limit)]]


def _clean_username(value: str) -> str:
    value = (value or "").strip().lower()
    value = _USERNAME_ALLOWED.sub("", value)
    return value.strip("._-")


def _name_pairs(tokens) -> list[tuple[str, str]]:
    """The (given, surname) readings of a name typed in any order.

    Collectors usually send three names and the order is not guaranteed:
    ``first middle surname`` and ``surname first middle`` both arrive. The last
    token is the most likely surname, so that reading comes first; every other
    token is then tried as the surname, with the remaining tokens as the given
    name, so a reversed entry still produces handles.
    """
    tokens = [token for token in tokens or () if token]
    if not tokens:
        return []
    if len(tokens) == 1:
        return [(tokens[0], "")]

    pairs = [(" ".join(tokens[:-1]), tokens[-1])]
    for index in range(len(tokens) - 1):
        given = " ".join(
            token for position, token in enumerate(tokens) if position != index
        )
        pairs.append((given, tokens[index]))

    seen: set[tuple[str, str]] = set()
    unique: list[tuple[str, str]] = []
    for pair in pairs:
        if pair not in seen:
            seen.add(pair)
            unique.append(pair)
    return unique


# Handle shapes for the most likely reading of the name, then a shorter set for
# the other readings so the cap is not spent on unlikely combinations.
_PATTERNS_FULL = (
    "{f}{l}",
    "{f}.{l}",
    "{f}_{l}",
    "{l}{f}",
    "{f0}{l}",
    "{f}{l0}",
    "{l}{f0}",
)
_PATTERNS_SHORT = ("{f}{l}", "{f}.{l}", "{l}{f}")


def _pair_usernames(
    add, given, surname, patterns, given_limit, surname_limit, budget
):
    """Add the handles for one (given, surname) reading of the name.

    ``budget`` is how many handles this reading may add, so each reading of a
    three-part name gets its own room under the overall cap instead of the
    first reading filling it.
    """
    given_tokens = [token for token in (given or "").split() if token]
    if not given_tokens or not surname:
        return

    added = 0

    surname_variants = _rank_tokens(
        surname, _orthographic_variants(surname), surname_limit
    )
    # The whole given name first (first-middle as typed), then each token on
    # its own, so a surname-first entry still yields handles.
    candidates = ["".join(given_tokens)] + given_tokens
    for candidate in candidates:
        variants = _rank_tokens(
            candidate, _orthographic_variants(candidate), given_limit
        )
        for first_var in variants:
            if not first_var:
                continue
            for last_var in surname_variants:
                if not last_var:
                    continue
                for pattern in patterns:
                    if add(
                        pattern.format(
                            f=first_var,
                            l=last_var,
                            f0=first_var[0],
                            l0=last_var[0],
                        )
                    ):
                        added += 1
                        if added >= budget:
                            return


def generate_usernames(full_name, phone_variants) -> list[str]:
    """Generate candidate public usernames from a name and phone variants.

    The name may arrive as two or three tokens in either order, so every
    reading of it is used: the bot cannot know which token is the surname for
    that person.
    """
    pairs = _name_pairs(str(full_name or "").strip().split())

    usernames: list[str] = []

    def add(value: str) -> bool:
        cleaned = _clean_username(value)
        if len(cleaned) >= 3 and cleaned not in usernames:
            usernames.append(cleaned)
            return True
        return False

    # Phone-derived handles go first: they are the most specific signal, and
    # the name combinations below would otherwise fill the cap.
    for variant in phone_variants or ():
        digits = re.sub(r"\D", "", str(variant))
        if len(digits) < 3:
            continue
        add(digits)
        if digits.startswith("234"):
            add(digits[3:])
        elif digits.startswith("0"):
            add(digits[1:])

    for index, (given, surname) in enumerate(pairs):
        if not surname:
            for token in given.split():
                for variant in _rank_tokens(
                    token,
                    _orthographic_variants(token),
                    config.MAX_NAME_VARIATIONS,
                ):
                    add(variant)
            continue
        # Split what is left of the cap evenly over the readings that are
        # still to come, so a reversed name still gets its own handles.
        budget = max(1, (config.MAX_USERNAMES - len(usernames)) // (len(pairs) - index))
        if index == 0:
            _pair_usernames(
                add,
                given,
                surname,
                _PATTERNS_FULL,
                config.MAX_NAME_VARIATIONS,
                config.MAX_SURNAME_VARIATIONS,
                budget,
            )
        else:
            _pair_usernames(add, given, surname, _PATTERNS_SHORT, 1, 2, budget)

    return usernames[: config.MAX_USERNAMES]
