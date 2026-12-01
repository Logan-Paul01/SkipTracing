"""Deterministic confidence scoring for candidate profiles.

No model calls: every point comes from an explicit, auditable rule and
each applied rule appends a human-readable reason.
"""

from __future__ import annotations

import re

import jellyfish

import config
import extract

# A token on the page counts as the debtor's name token from this Jaro-Winkler
# score upwards; below it, the page simply does not carry that part of the name.
TOKEN_MATCH = 0.80


def _tokens(value) -> list[str]:
    """Split names and handles into comparable words.

    Handles use dots/underscores as separators (chinedu.okafor) and often pack
    both names into one token (chineduokafor), so whitespace alone is not
    enough to compare a full name against a handle.
    """
    return [
        token
        for token in re.split(r"[\s._\-@]+", str(value or "").strip().lower())
        if token
    ]


def _name_similarity(input_name, profile_name) -> float:
    """The share of the debtor's name that the page carries, 0.0 - 1.0.

    Each token of the *input* name is scored against its best match on the
    page, and the average is taken over the input tokens only. Dividing by the
    page's token count made a job title or site suffix dilute a correct name:
    "Chinedu Okafor - Engineer | LinkedIn" scored 0.50, under the 0.55 floor,
    so the real profile was thrown away. Extra words on the page must not cost
    anything, while a page that carries only the surname still does: the token
    it lacks scores nothing, which keeps the namesake noise out.
    """
    left = _tokens(input_name)
    right = _tokens(profile_name)
    if not left or not right:
        return 0.0

    # With a single input token (a collector typed only a first name), a
    # handle like chinedu.okafor should still match strongly.
    if len(left) == 1:
        return max(
            jellyfish.jaro_winkler_similarity(left[0], token) for token in right
        )

    # A page title or handle may pack the whole name into one token
    # (chineduokafor, chineduokafor_official), even alongside other words.
    packed = max(
        (
            sum(1 for token in left if len(token) >= 3 and token in other)
            / len(left)
            for other in right
        ),
        default=0.0,
    )

    covered = 0.0
    for token in left:
        best = max(
            jellyfish.jaro_winkler_similarity(token, other) for other in right
        )
        if best >= TOKEN_MATCH:
            covered += best
    return max(covered / len(left), packed)


def _phone_in_text(phone_variants, text):
    """Return the first phone variant (digits) found in text, else None."""
    text_digits = re.sub(r"\D", "", str(text or ""))
    if not text_digits:
        return None

    for variant in phone_variants or ():
        digits = re.sub(r"\D", "", str(variant or ""))
        if len(digits) >= 7 and digits in text_digits:
            return variant
    return None


def _normalize_gender(value) -> str:
    value = str(value or "").strip().lower()
    if value in {"m", "male", "man"}:
        return "male"
    if value in {"f", "female", "woman"}:
        return "female"
    return ""


def _profile_is_walled(profile: dict, hit: dict) -> bool:
    if profile.get("login_wall") or profile.get("private"):
        return True
    markers = ("login", "sign in", "sign up", "private account", "log in")
    haystack = " ".join(
        str(profile.get(key) or "").lower()
        for key in ("bio", "location", "display_name")
    )
    return any(marker in haystack for marker in markers)


def _location_points(profile_location: str, region: str) -> tuple[int, str]:
    location = str(profile_location or "").strip().lower()
    region = str(region or "").strip().lower()
    if not location or not region:
        return 0, ""

    if region in location or location in region:
        return 10, f"Location matches ({profile_location})"

    region_tokens = [token for token in re.split(r"\W+", region) if len(token) > 3]
    if any(token in location for token in region_tokens):
        return 3, f"Location partially matches ({profile_location})"
    return 0, ""


def score_hit(hit: dict, profile: dict, input_ctx: dict) -> dict:
    """Score one hit from 0-100 and explain every signal that fired."""
    hit = hit or {}
    profile = profile or {}
    input_ctx = input_ctx or {}

    score = 0.0
    reasons: list[str] = []

    # A claimed public profile is a weak lead on its own. Without this an
    # exact name handle scored 30 and was always discarded by the 40 threshold.
    score += 10
    if hit.get("source") in {"exa", "tavily"}:
        reasons.append("Public web page found")
    else:
        reasons.append("Public profile exists")

    # The page title carries the name; the description is compared only when
    # the title has none, so a company page is not matched on its blurb.
    display_name = profile.get("display_name") or hit.get("username") or ""
    similarity = _name_similarity(input_ctx.get("name"), display_name)
    if similarity > 0:
        score += similarity * 30
        reasons.append(f"Name similarity {int(round(similarity * 100))}%")

    if hit.get("source") in {"exa", "tavily"} and similarity < config.WEB_MIN_NAME_SIMILARITY:
        # Search engines happily return docs, blogs and data lists that quote
        # the phone number. Unless the page also resembles the name, it is not
        # a lead about this person.
        return {"score": 0, "reasons": reasons + ["Page does not match the name"]}

    phone_variants = input_ctx.get("phone_variants") or ()
    username_digits = re.sub(r"\D", "", str(hit.get("username") or ""))
    phone_handle = ""
    if len(username_digits) >= 7:
        for variant in phone_variants:
            if re.sub(r"\D", "", str(variant or "")) == username_digits:
                phone_handle = variant
                break

    if phone_handle:
        score += 35
        reasons.append("Username is the debtor's phone number")
    else:
        haystack = " ".join(
            str(part or "")
            for part in (
                profile.get("bio"),
                profile.get("display_name"),
                hit.get("username"),
            )
        )
        matched_phone = _phone_in_text(phone_variants, haystack)
        if matched_phone:
            score += 25
            reasons.append("Phone number appears in profile text")

    wanted_gender = _normalize_gender(input_ctx.get("gender"))
    profile_gender = _normalize_gender(profile.get("gender"))
    if wanted_gender and profile_gender and wanted_gender == profile_gender:
        score += 10
        reasons.append("Gender consistent with debtor details")

    location_points, location_reason = _location_points(
        profile.get("location"), (input_ctx.get("meta") or {}).get("region")
    )
    if location_points:
        score += location_points
        reasons.append(location_reason)

    company = str(input_ctx.get("company") or "").strip().lower()
    bio = str(profile.get("bio") or "").lower()
    if company and company in bio:
        score += 10
        reasons.append(f"Company mentioned in bio ({input_ctx.get('company')})")

    username = str(hit.get("username") or "").strip().lower()
    if username and username in (input_ctx.get("cross_platform_usernames") or set()):
        score += 10
        reasons.append("Same username found on 2+ platforms")

    if display_name and profile.get("bio"):
        score += 5
        reasons.append("Profile has both a display name and a bio")

    if _profile_is_walled(profile, hit):
        score -= 15
        reasons.append("Login wall or private profile (lower confidence)")

    score = int(round(max(0.0, min(100.0, score))))
    return {"score": score, "reasons": reasons}


def _platform_key(hit: dict) -> str:
    """The site a hit came from: LinkedIn, Facebook, or the bare host."""
    return str(hit.get("site") or "").strip().lower() or extract._bare_host(
        hit.get("url") or ""
    )


def rank_hits(hits, profiles_by_url, input_ctx) -> list[dict]:
    """Score and sort hits, dropping anything under the report threshold."""
    # One page arrives more than once (linkedin.com and ng.linkedin.com). Read
    # twice it reported a single namesake as "2 matching profiles", and the
    # two copies of one username counted as "same username on 2+ platforms" -
    # the reason a dossier that found nobody still claimed high confidence.
    unique: list[dict] = []
    seen_pages: set[str] = set()
    for hit in hits or ():
        url = str(hit.get("url") or "").strip()
        page = extract._canonical_url(url) if url else ""
        if page and page in seen_pages:
            continue
        if page:
            seen_pages.add(page)
        unique.append(hit)

    # A cross-platform signal needs different platforms, not different URLs.
    platforms: dict[str, set[str]] = {}
    for hit in unique:
        username = str(hit.get("username") or "").strip().lower()
        if username:
            platforms.setdefault(username, set()).add(_platform_key(hit))

    context = dict(input_ctx or {})
    context["cross_platform_usernames"] = {
        username for username, sites in platforms.items() if len(sites) >= 2
    }

    ranked: list[dict] = []
    for hit in unique:
        profile = (profiles_by_url or {}).get(hit.get("url"), {})
        result = score_hit(hit, profile, context)
        if result["score"] < config.MIN_SCORE_TO_REPORT:
            continue
        item = dict(hit)
        item.update(result)
        ranked.append(item)

    ranked.sort(key=lambda item: (-item["score"], item.get("site", ""), item.get("url", "")))
    return ranked
