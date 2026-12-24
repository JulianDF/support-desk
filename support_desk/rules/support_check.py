"""Rule-based support check for drafted claims and the sign-off (no model involved).

A claim cites one knowledge base passage. These rules flag wording that commits
the team to something, or states a figure, that the cited passage does not
contain. A flagged paragraph needs a rep's confirmation before approval, exactly
like an edited claim.

What the rules catch:
- numbers in the claim that do not appear in the passage (thousands separators
  and leading zeros are ignored), and a number whose unit differs from the
  passage (10 days against 10 seconds; units: percent, currency, time spans,
  abbreviated or written out, singular or plural, in the four languages below);
- currency symbols, codes and names the passage does not mention;
- a clause that nearly repeats a clause of the passage but with a negation added
  or dropped ("completed batches are replayed" against "are not replayed");
- promise wording (refund, credit, compensate, guarantee, "we will" and a few
  more) in English, German, Spanish and French, when the passage does not use
  the same stem.

Known limits, on purpose (they keep the check cheap and predictable):
- numbers written as words ("ten days"), month names and relative dates
  ("tomorrow") are not recognised;
- the negation rule needs nearly the same words in the same language: it does not
  see a reversed meaning in other words, and it skips clauses with a condition
  ("until", "only", "unless"), where a negation often keeps the meaning;
- a word list cannot judge meaning: a passage that says "never promise a refund"
  contains the stem "refund", so "we will refund you" citing it is not flagged
  by the word rule (the AI support check and the rep are the safeguards there);
- stems are matched as word prefixes, so a rare unrelated word that starts with
  a listed stem is flagged too; the rep then confirms it;
- other languages get the number, currency and unit rules only.
The words are configurable per team (`commitment_words` in the team file).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence

DEFAULT_COMMITMENT_WORDS: tuple[str, ...] = (
    # English
    "refund", "reimburs", "credit", "compensat", "guarant", "discount", "waive", "free of charge",
    "promise", "we will", "we'll", "i will", "i'll",
    # German
    "erstatt", "gutschrift", "entschädig", "garant", "rabatt", "versprech", "wir werden", "ich werde",
    # Spanish
    "reembols", "crédito", "compens", "descuento", "prometemos",
    # French
    "rembours", "crédit", "dédommag", "promettons",
)

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_CURRENCY_SYMBOLS = "€$£¥₹"
_CURRENCY_WORDS = {
    "eur": "EUR", "euro": "EUR", "euros": "EUR", "€": "EUR",
    "usd": "USD", "dollar": "USD", "dollars": "USD", "$": "USD",
    "gbp": "GBP", "£": "GBP", "chf": "CHF", "franken": "CHF",
    "jpy": "JPY", "yen": "JPY", "¥": "JPY", "inr": "INR", "₹": "INR",
    "cad": "CAD", "aud": "AUD", "sek": "SEK", "nok": "NOK", "dkk": "DKK", "pln": "PLN",
}
_PERCENT = ("%", "percent", "per cent", "prozent", "por ciento", "pour cent", "pourcent")
# Unit stems -> unit class. Matched as a prefix of the word that follows a number.
_TIME_UNITS = {
    "millisec": "millisecond", "millisek": "millisecond", "milliseg": "millisecond", "miliseg": "millisecond",
    "ms": "millisecond",
    "sec": "second", "sek": "second", "seg": "second",
    "second": "second", "sekund": "second", "segundo": "second",
    "min": "minute", "minut": "minute", "minuto": "minute",
    "hour": "hour", "hr": "hour", "stund": "hour", "hora": "hour", "heure": "hour", "h": "hour",
    "business day": "business day", "working day": "business day", "werktag": "business day",
    "arbeitstag": "business day", "día hábil": "business day", "dias hábiles": "business day",
    "días hábiles": "business day", "día laborable": "business day", "días laborables": "business day",
    "jour ouvr": "business day", "jours ouvr": "business day",
    "day": "day", "tag": "day", "día": "day", "dia": "day", "jour": "day",
    "week": "week", "woche": "week", "semana": "week", "semaine": "week",
    "month": "month", "monat": "month", "mes": "month", "mois": "month",
    "year": "year", "jahr": "year", "año": "year", "an": "year", "ann": "year", "année": "year",
}
# Longer stems matched like the short ones, as whole words: "10 secondary keys" is not a time span.
_WHOLE_WORD_UNITS = {"second", "sekund", "segundo", "minut", "minuto"}
_NEGATION = re.compile(
    r"\b(?:not|never|no|cannot|\w+n't|nicht|kein\w*|nie|niemals|nunca|jamás|ne|pas|jamais|aucun\w*)\b"
)
_CONDITION = re.compile(
    r"\b(?:unless|until|only|except|without|if not|bis|nur|außer|ohne|erst|hasta|solo|sólo|salvo|sin"
    r"|sauf|sans|seulement|jusqu\w*)\b"
)
_CLAUSE_END = re.compile(r"[.;:!?,](?:\s|$)|\s(?:so|but|and|because|und|aber|weil|pero|porque|mais)\s")
_FUNCTION_WORDS = frozenset(
    "that this with from your have been when will them they then there which what into does must should would could "
    "also more than each just".split()
)
_SAME_CLAUSE = 0.6  # share of the content words two clauses must have in common to be compared
_UNIT_AFTER = re.compile(r"(?:\s*|[-\u2010])([^\W\d_]+(?:\s[^\W\d_]+)?|%|[" + re.escape(_CURRENCY_SYMBOLS) + r"])")


def normalise(text: str) -> str:
    """NFKC, case-folded, whitespace collapsed: the form every comparison uses."""
    return " ".join(unicodedata.normalize("NFKC", text or "").casefold().split())


def same_text(a: str | None, b: str | None) -> bool:
    """Equal after NFKC and whitespace normalisation (case is kept)."""
    if a is None or b is None:
        return a is b
    return _ws(a) == _ws(b)


def _ws(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text or "").split())


def _canonical_number(raw: str) -> str:
    if re.fullmatch(r"\d{1,3}(?:[.,]\d{3})+", raw):
        raw = re.sub(r"[.,]", "", raw)  # 1,000 / 1.000 -> 1000
    raw = raw.replace(",", ".")
    whole, _, frac = raw.partition(".")
    whole = whole.lstrip("0") or "0"
    frac = frac.rstrip("0")
    return f"{whole}.{frac}" if frac else whole


def _unit_class(text: str) -> str | None:
    t = text.strip()
    if not t:
        return None
    if t in _CURRENCY_SYMBOLS:
        return "currency:" + _CURRENCY_WORDS[t]
    if t == "%":
        return "percent"
    low = normalise(t)
    for p in _PERCENT:
        if low.startswith(p):
            return "percent"
    first = low.split(" ")[0]
    if first in _CURRENCY_WORDS:
        return "currency:" + _CURRENCY_WORDS[first]
    # Longest stems first so "business day" wins over "day".
    for stem in sorted(_TIME_UNITS, key=len, reverse=True):
        if " " in stem:
            if low.startswith(stem):
                return _TIME_UNITS[stem]
        elif len(stem) <= 3 or stem in _WHOLE_WORD_UNITS:
            # Short stems ("mes", "tag", "h") only as a whole word or with a plural ending,
            # so "5 messages" or "3 tags" are not read as months or days.
            if first in {stem, *(stem + s for s in ("s", "e", "en", "es", "ses"))}:
                return _TIME_UNITS[stem]
        elif first.startswith(stem):
            return _TIME_UNITS[stem]
    return None


def figures(text: str) -> tuple[set[str], set[tuple[str, str]]]:
    """Numbers, and (number, unit class) pairs, in the text."""
    numbers: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    text = unicodedata.normalize("NFKC", text or "")
    for m in _NUMBER.finditer(text):
        n = _canonical_number(m.group(0))
        numbers.add(n)
        after = _UNIT_AFTER.match(text, m.end())
        unit = _unit_class(after.group(1)) if after else None
        before = text[max(0, m.start() - 4):m.start()].strip()
        if unit is None and before:
            last = before.split()[-1] if before.split() else ""
            if last and last[-1] in _CURRENCY_SYMBOLS:
                unit = "currency:" + _CURRENCY_WORDS[last[-1]]
            elif normalise(last) in _CURRENCY_WORDS:
                unit = "currency:" + _CURRENCY_WORDS[normalise(last)]
        if unit:
            pairs.add((n, unit))
    return numbers, pairs


def currencies(text: str) -> set[str]:
    found: set[str] = set()
    for ch in _CURRENCY_SYMBOLS:
        if ch in (text or ""):
            found.add(_CURRENCY_WORDS[ch])
    for word in re.findall(r"[^\W\d_]+", normalise(text)):
        if word in _CURRENCY_WORDS and len(word) > 1:
            found.add(_CURRENCY_WORDS[word])
    return found


def _has_stem(norm_text: str, stem: str) -> bool:
    return re.search(r"(?<!\w)" + re.escape(normalise(stem)), norm_text) is not None


def negation_conflicts(claim: str, passage: str) -> list[str]:
    """Passage clauses that the claim repeats almost word for word, except that one of the two is negated."""
    source = [(c, _content(c)) for c in _clauses(passage)]
    found: list[str] = []
    for clause in _clauses(claim):
        words, negated = _content(clause), bool(_NEGATION.search(clause))
        # The most similar clause; between equals, one that agrees with the claim.
        best = max(
            ((len(words & w) / len(words | w), bool(_NEGATION.search(c)) == negated, c)
             for c, w in source if len(words & w) >= 2),
            default=None,
        )
        if best and best[0] >= _SAME_CLAUSE and not best[1] and not _CONDITION.search(f"{clause} {best[2]}"):
            found.append(best[2])
    return list(dict.fromkeys(found))


def _clauses(text: str) -> list[str]:
    return [c.strip() for c in _CLAUSE_END.split(normalise(text).replace("’", "'")) if c.strip()]


def _content(clause: str) -> set[str]:
    """The longer words without negations and function words, cut to six letters so that inflected forms match."""
    return {w[:6] for w in _WORD.findall(_NEGATION.sub(" ", clause)) if w not in _FUNCTION_WORDS}


def unsupported_wording(
    claim: str, passage: str, words: Sequence[str] | None = None
) -> list[str]:
    """Reasons the claim states something the passage does not; empty when nothing trips."""
    words = DEFAULT_COMMITMENT_WORDS if words is None else words
    reasons: list[str] = []
    c_nums, c_pairs = figures(claim)
    p_nums, p_pairs = figures(passage)
    missing = sorted(c_nums - p_nums, key=lambda n: (len(n), n))
    if missing:
        reasons.append("figure " + ", ".join(missing) + (" is" if len(missing) == 1 else " are") + " not in the source")
    unit_mismatch = sorted(
        f"{n} {unit.split(':')[-1]}" for n, unit in c_pairs - p_pairs if n in p_nums
    )
    if unit_mismatch:
        reasons.append("unit differs from the source (" + ", ".join(unit_mismatch) + ")")
    cur = sorted(currencies(claim) - currencies(passage))
    if cur:
        reasons.append("currency " + ", ".join(cur) + " is not in the source")
    if flipped := negation_conflicts(claim, passage):
        reasons.append("negation differs from the source (" + "; ".join(f'"{c}"' for c in flipped) + ")")
    nc, np_ = normalise(claim), normalise(passage)
    promises = [w for w in words if _has_stem(nc, w) and not _has_stem(np_, w)]
    if promises:
        reasons.append("commitment wording not in the source (" + ", ".join(dict.fromkeys(promises)) + ")")
    return reasons


def is_verbatim(quote: str, passage: str) -> bool:
    """True when the quote appears word for word in the passage (whitespace and NFKC normalised)."""
    q = _ws(quote)
    return bool(q) and q in _ws(passage)


def clean_quote(quote: str) -> str:
    """Strip quotation marks and a trailing ellipsis, and undo the prompt's escaping of < and >."""
    q = (quote or "").replace("&lt;", "<").replace("&gt;", ">")
    return q.strip().strip("\"'“”„«»‘’").strip().rstrip("…").strip()


_SENTENCE = re.compile(r"[^.!?]+(?:[.!?]+|$)")
_WORD = re.compile(r"[^\W\d_]{4,}")


def locate_support(claim: str, passage: str) -> list[str]:
    """The passage sentences that share at least two content words with the claim.

    A pointer for the rep, not a proof of support. Empty when the passage has a
    single sentence, when nothing overlaps, or when every sentence does (then the
    whole passage is the pointer). Each result is an exact substring of the passage.
    """
    sentences = [m.group(0).strip() for m in _SENTENCE.finditer(passage or "") if m.group(0).strip()]
    if len(sentences) < 2:
        return []
    claim_words = set(_WORD.findall(normalise(claim)))
    picked = [s for s in sentences if len(claim_words & set(_WORD.findall(normalise(s)))) >= 2]
    return picked if len(picked) < len(sentences) else []
