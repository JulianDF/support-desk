"""Rule-based support check: figures, currencies, units, commitment wording, quotes."""

from __future__ import annotations

from support_desk.rules.support_check import (
    clean_quote,
    figures,
    is_verbatim,
    locate_support,
    same_text,
    unsupported_wording,
)

PASSAGE = "Select Rotate to issue a new key; the old key stops at once. Keys expire after 90 days."


def test_fabricated_refund_and_amount_are_flagged():
    reasons = unsupported_wording("Hi Pat, we will refund you 500 EUR today.", PASSAGE)
    text = " ".join(reasons)
    assert "500" in text and "EUR" in text and "refund" in text and "we will" in text


def test_supported_claim_is_clean():
    assert unsupported_wording("Hi Pat, select Rotate to issue a new key.", PASSAGE) == []
    assert unsupported_wording("Keys expire after 90 days.", PASSAGE) == []


def test_unit_mismatch_and_percent():
    assert any("unit differs" in r for r in unsupported_wording("Keys expire after 90 hours.", PASSAGE))
    assert any("unit differs" in r for r in unsupported_wording("You get 90% off.", PASSAGE))
    reply, source = "Return a 2xx status within 10 seconds.", "Return a 2xx HTTP status within 10 seconds."
    assert unsupported_wording(reply, source) == []


def test_number_formats_are_normalised():
    assert figures("1,000 and 1.000 and 007")[0] == {"1000", "7"}
    assert unsupported_wording("It costs €1,000.", "The plan costs €1000 a year.") == []
    assert any("currency" in r for r in unsupported_wording("It costs $1000.", "The plan costs 1000 a year."))


def test_german_and_spanish_commitments():
    de = unsupported_wording("Wir erstatten den Betrag.", "Rechnungen finden Sie unter Billing.")
    assert any("erstatt" in r for r in de)
    es = unsupported_wording("Le reembolsamos el cargo.", "Las facturas están en Billing.")
    assert any("reembols" in r for r in es)


def test_word_list_is_configurable():
    assert unsupported_wording("We will look into it.", "Nothing here.", words=[]) == []
    assert unsupported_wording("A goodwill gesture.", "Nothing here.", words=["goodwill"])


def test_passage_wording_counts_as_support():
    passage = "Questions about duplicate charges, credits, refunds, or prorations must be reviewed by the billing team."
    assert unsupported_wording("The billing team reviews refunds and credits.", passage) == []


def test_sign_off_without_source():
    assert unsupported_wording("Best,\nAnna", "") == []
    assert unsupported_wording("Best,\nAnna\nWe'll credit 20 EUR.", "")


def test_quotes_must_be_verbatim():
    assert is_verbatim("the old key  stops at once.", PASSAGE)
    assert not is_verbatim("the old key stops immediately", PASSAGE)
    assert not is_verbatim("", PASSAGE)
    assert clean_quote("“Keys expire after 90 days.”") == "Keys expire after 90 days."
    assert clean_quote("a &lt;b&gt; c…") == "a <b> c"


def test_locate_support_points_at_sentences():
    assert locate_support("Your keys expire after ninety days.", PASSAGE) == ["Keys expire after 90 days."]
    assert locate_support("Unrelated words only.", PASSAGE) == []
    assert locate_support("Keys rotate.", "Single sentence about keys rotate.") == []


def test_same_text_ignores_whitespace_only():
    assert same_text("a  b\nc", "a b c")
    assert not same_text("a b", "A b")
    assert same_text(None, None) and not same_text("a", None)
