"""Rule-based support check: figures, currencies, units, commitment wording, quotes."""

from __future__ import annotations

import pytest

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


@pytest.mark.parametrize("words, unit", [
    ("sec secs second seconds Sekunde Sekunden segundo segundos seconde secondes", "second"),
    ("min mins minute minutes Minute Minuten minuto minutos", "minute"),
    ("ms millisecond milliseconds Millisekunden milisegundos millisecondes", "millisecond"),
    ("hour hours hrs Stunde Stunden hora horas heure heures", "hour"),
    ("day days Tag Tage Tagen día días jour jours", "day"),
    ("week weeks Woche Wochen semana semanas semaine semaines", "week"),
    ("month months Monat Monate Monaten mes meses mois", "month"),
    ("year years Jahr Jahre Jahren año años an ans année années", "year"),
])
def test_time_units_are_recognised_in_every_form(words, unit):
    for word in words.split():
        assert figures(f"within 10 {word}.")[1] == {("10", unit)}, word


def test_business_days_singular_and_plural():
    for word in ("business days", "Werktage", "día hábil", "días hábiles", "días laborables", "jours ouvrés"):
        assert figures(f"5 {word}")[1] == {("5", "business day")}, word


def test_written_out_units_are_compared():
    source = "Return a 2xx HTTP status within 10 seconds."
    for claim in ("Answer within 10 minutes.", "Innerhalb von 10 Minuten antworten.", "En 10 minutos.", "In 10 ms."):
        assert any("unit differs" in r for r in unsupported_wording(claim, source)), claim
    for claim in ("Answer within 10 sec.", "Innerhalb von 10 Sekunden antworten.", "En 10 segundos.", "En 10 secondes.",
                  "There is a 10-second limit.", "Use 10 secondary keys."):
        assert unsupported_wording(claim, source) == [], claim
    assert unsupported_wording("You have 10 minutes.", "There is a 10-minute window.") == []


@pytest.mark.parametrize("claim, passage", [
    ("Old keys are accepted after the rotation.", "Old keys are not accepted after the rotation."),
    ("Your exports won't include archived projects.", "Exports include archived projects."),
    ("Press Rotate, so the old key stays valid.", "Press Rotate; the old key never stays valid."),
    ("Der alte Schlüssel bleibt gültig.", "Der alte Schlüssel bleibt nicht gültig."),
])
def test_reversed_negation_is_flagged(claim, passage):
    assert any("negation differs" in r for r in unsupported_wording(claim, passage))


@pytest.mark.parametrize("claim, passage", [
    ("Old keys aren’t accepted after the rotation.", "Old keys are not accepted after the rotation."),
    ("The old key no longer works.", "The old key stops at once."),  # other words: left to the AI check
    ("The invitation is not accepted yet, so it stays pending.", "The invitation stays pending until accepted."),
    ("Only owners can delete a project.", "Administrators cannot delete a project."),
    ("Owners can delete a project.", "Administrators cannot delete a project. Owners can delete a project."),
    ("Nothing similar here.", "Keys do not expire."),
    ("Keys do not expire.", ""),
])
def test_negation_that_keeps_the_meaning_is_not_flagged(claim, passage):
    assert unsupported_wording(claim, passage) == []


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
