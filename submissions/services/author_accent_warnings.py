"""Detect suspicious detached accents in extracted author names."""

import unicodedata


# The combining marks found in canonical decompositions of Latin letters.
LATIN_COMBINING_ACCENTS = frozenset(
    "\u0300\u0301\u0302\u0303\u0304\u0306\u0307\u0308\u0309"
    "\u030a\u030b\u030c\u030f\u0311\u031b"
    "\u0323\u0324\u0325\u0326\u0327\u0328\u032d\u032e\u0330\u0331"
)

# Standalone forms. ASCII punctuation and name separators are deliberately
# absent because their presence is not evidence of a detached accent.
SPACING_ACCENTS = frozenset(
    "\u00a8\u00af\u00b4\u00b8"
    "\u02c6\u02c7\u02c9\u02ca\u02cb\u02cd"
    "\u02d8\u02d9\u02da\u02db\u02dc\u02dd"
    "\u02f3\u02f5\u02f6\u02f7"
)


def has_possible_detached_accent(name):
    follows_letter = False
    for character in name:
        if character in SPACING_ACCENTS:
            return True
        if unicodedata.category(character).startswith("M"):
            if character in LATIN_COMBINING_ACCENTS and not follows_letter:
                return True
        else:
            follows_letter = character.isalpha()
    return False
