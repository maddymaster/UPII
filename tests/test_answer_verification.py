"""Answer verification: a citation marker is not evidence, and no invented index survives.

These tests need no model, store or embedder.
"""
import random

import pytest

from upii.analysis.verification import (
    extract_citation_numbers,
    sanitize_citations,
    split_sentences,
    verify_answer,
)
from upii.core.types import Chunk

TEXTS = [
    "CI runners are the bulk of cloud spend at roughly $900/month.",
    "Our monthly cloud spend is capped at $1,500; anything above that needs sign-off.",
]


def _chunks():
    return [Chunk(doc_hash=f"d{i}", chunk_hash=f"c{i}", text=t, start_char=0, end_char=len(t))
            for i, t in enumerate(TEXTS, 1)]


def _verify(text):
    cleaned, cited, stripped = sanitize_citations(text, len(TEXTS))
    return verify_answer(cleaned, _chunks(), found=True, cited=cited, stripped_citations=stripped)


# -- a bare marker never verifies a claim --------------------------------------

@pytest.mark.parametrize("text", [
    "[1]",
    "[1].",
    "[1] [2]",
    "The moon is made of green cheese. [1]",
    "The moon is made of green cheese.\n[1]",
    "The moon is made of green cheese.\n\n- [1]\n- [2]",
    "The moon is made of green cheese. [1] [2]",
    "The moon is made of green cheese. [1]. [2].",
    "It is [1].",
    "The moon is made of green cheese. It is [1].",
])
def test_bare_marker_does_not_verify(text):
    v = _verify(text)
    assert v.verified is False
    assert v.groundedness_score == 0.0
    assert not any(s.supported for s in v.sentences)


def test_marker_after_full_stop_is_checked_against_its_own_sentence():
    v = _verify("CI runners are the bulk of cloud spend. [1] Monthly cloud spend is capped at $1,500. [2]")
    assert [s.cited for s in v.sentences] == [[1], [2]]
    assert v.verified is True
    assert v.groundedness_score == 1.0


def test_marker_after_full_stop_does_not_credit_the_next_sentence():
    v = _verify("CI runners are the bulk of cloud spend. [1] The moon is made of green cheese.")
    assert [(s.cited, s.reason) for s in v.sentences] == [([1], "supported"), ([], "uncited")]


def test_leading_markers_stay_with_the_sentence_they_open():
    assert split_sentences("[1] Runners cost most. [2] Spend is capped.") == [
        "[1] Runners cost most.", "[2] Spend is capped."]


def test_sentence_without_checkable_words_is_reported():
    v = _verify("CI runners are the bulk of cloud spend [1]. It is [1].")
    assert [s.reason for s in v.sentences] == ["supported", "no_content"]
    assert v.sentences[1].overlap == 0.0
    assert v.ungrounded_count == 1


# -- out-of-range indices of any length are stripped ----------------------------

@pytest.mark.parametrize("marker,recorded", [
    ("[99]", 99),
    ("[1234]", 1234),
    ("[10001]", 10001),
    ("[ 1234 ]", 1234),
    ("[1234567890123]", 1234567890123),
    ("[000000001000]", 1000),
    ("[" + "0" * 5000 + "99]", 99),
    ("[00]", 0),
    pytest.param("[" + "9" * 5000 + "]", 10 ** 15, id="5000 digits"),
    pytest.param("[1" + "0" * 5000 + "]", 10 ** 15, id="1 and 5000 zeros"),
])
def test_out_of_range_index_is_stripped(marker, recorded):
    cleaned, valid, invalid = sanitize_citations(f"CI runners cost $900/month [1] {marker}.", 2)
    assert cleaned == "CI runners cost $900/month [1]."
    assert valid == [1]
    assert invalid == [recorded]


def test_long_index_inside_a_multi_citation_is_stripped():
    cleaned, valid, invalid = sanitize_citations("Spend is capped [2, 1234].", 2)
    assert (cleaned, valid, invalid) == ("Spend is capped [2].", [2], [1234])
    assert extract_citation_numbers("Spend is capped [2, 1234].") == [2, 1234]


def test_leading_zeros_do_not_turn_an_invented_index_into_a_real_one():
    v = _verify("CI runners are the bulk of cloud spend [000000001000].")
    assert (v.verified, v.cited_count, v.stripped_citations) == (False, 0, [1000])
    cleaned, valid, invalid = sanitize_citations("CI runners cost most [1, 000000001000].", 2)
    assert (cleaned, valid, invalid) == ("CI runners cost most [1].", [1], [1000])


def test_padded_index_in_range_keeps_its_value():
    assert sanitize_citations("Spend is capped [" + "0" * 40 + "2].", 2) == ("Spend is capped [2].", [2], [])


def test_long_index_lowers_citation_validity():
    v = _verify("CI runners are the bulk of cloud spend [1] [1234].")
    assert v.stripped_citations == [1234]
    assert v.citation_validity == pytest.approx(0.5)


@pytest.mark.parametrize("text", [
    "[[99]1]", "[1[99]]", "[[99] 1 ]", "[[[99]98]1]", "[[99]1, 2]", "[1, [99]]", "[[99]7]", "[\x001]", "[\x011\x01]",
])
def test_removing_a_marker_never_leaves_one_the_model_did_not_give(text):
    cleaned, valid, invalid = sanitize_citations(f"Cloud spend is capped {text}", 2)
    assert (extract_citation_numbers(cleaned), valid) == ([], [])
    assert set(invalid) <= {98, 99}
    v = _verify(f"Our monthly cloud spend is capped {text}")
    assert (v.verified, v.cited_count, v.groundedness_score) == (False, 0, 0.0)
    kept, valid, _ = sanitize_citations(f"Spend is capped [2] {text}.", 2)
    assert (extract_citation_numbers(kept), valid) == ([2], [2])


def test_valid_citations_are_exactly_those_the_model_gave():
    rng = random.Random(42)
    pieces = ["[", "]", "[[", "]]", "1", "2", "99", "[1]", "[2]", "[99]", "[0]", ",", " ", "\n", ".", "a", "\x00", "\x01"]
    for _ in range(20000):
        text = "".join(rng.choices(pieces, k=rng.randint(1, 14)))
        given = {n for n in extract_citation_numbers(text) if 1 <= n <= 2}
        cleaned, valid, invalid = sanitize_citations(text, 2)
        assert set(valid) == given == set(extract_citation_numbers(cleaned)), text
        assert not given & set(invalid)


def test_removing_a_marker_closes_only_its_own_gap():
    text = "Run it [99] like this [1]:\n\n    def f():\n        return  1\n\nDone [12345]."
    cleaned, valid, stripped = sanitize_citations(text, 2)
    assert cleaned == "Run it like this [1]:\n\n    def f():\n        return  1\n\nDone."
    assert (valid, stripped) == ([1], [99, 12345])


def test_text_without_invented_markers_is_unchanged():
    text = "Steps:\n  1.  first  [1]\n      a : b"
    assert sanitize_citations(text, 1)[0] == text


# -- a sentence in any script counts ----------------------------------------------

ZH_MOON = "\u6708\u7403\u8f66\u91cd\u56db\u5341\u4e8c\u516c\u65a4\u3002"  # the lunar rover weighs 42 kg
ZH_CAP = "\u6211\u4eec\u6bcf\u6708\u7684\u4e91\u652f\u51fa\u4e0a\u9650\u4e3a1500\u7f8e\u5143"  # our monthly cloud spend cap is $1500
KN_CAP = "\u0ca8\u0cae\u0ccd\u0cae \u0cae\u0cbe\u0cb8\u0cbf\u0c95 \u0cb5\u0cc6\u0c9a\u0ccd\u0c9a\u0ca6 \u0cae\u0cbf\u0ca4\u0cbf 1500"
KN_MOON = "\u0c9a\u0c82\u0ca6\u0ccd\u0cb0 \u0cb9\u0cb8\u0cbf\u0cb0\u0cc1 \u0c9a\u0cc0\u0cb8\u0ccd\u200c\u0ca8\u0cbf\u0c82\u0ca6 \u0cae\u0cbe\u0ca1\u0cb2\u0ccd\u0caa\u0c9f\u0ccd\u0c9f\u0cbf\u0ca6\u0cc6"
HI_CAP = "\u0939\u092e\u093e\u0930\u093e \u092e\u093e\u0938\u093f\u0915 \u0915\u094d\u0932\u093e\u0909\u0921 \u0916\u0930\u094d\u091a \u0938\u0940\u092e\u093f\u0924 \u0939\u0948"
HI_MOON = "\u091a\u0902\u0926\u094d\u0930\u092e\u093e \u0939\u0930\u0947 \u092a\u0928\u0940\u0930 \u0938\u0947 \u092c\u0928\u093e \u0939\u0948"
JA_MOON = "\u6708\u9762\u8eca\u306e\u91cd\u3055\u306f42\u30ad\u30ed\u3067\u3059\u3002"
KO_MOON = "\ub2ec \ud0d0\uc0ac\ucc28\uc758 \ubb34\uac8c\ub294 42\ud0ac\ub85c\uc785\ub2c8\ub2e4."
TH_MOON = "\u0e23\u0e16\u0e2a\u0e33\u0e23\u0e27\u0e08\u0e14\u0e27\u0e07\u0e08\u0e31\u0e19\u0e17\u0e23\u0e4c\u0e2b\u0e19\u0e31\u0e01 42 \u0e01\u0e34\u0e42\u0e25\u0e01\u0e23\u0e31\u0e21"
RU_MOON = "\u041b\u0443\u043d\u043e\u0445\u043e\u0434 \u0432\u0435\u0441\u0438\u0442 42 \u043a\u0438\u043b\u043e\u0433\u0440\u0430\u043c\u043c\u0430."
AR_MOON = "\u0627\u0644\u0642\u0645\u0631 \u0645\u0635\u0646\u0648\u0639 \u0645\u0646 \u0627\u0644\u062c\u0628\u0646."
ALL_MOONS = [ZH_MOON, KN_MOON, HI_MOON, JA_MOON, KO_MOON, TH_MOON, RU_MOON, AR_MOON]


def _check(source, text):
    chunk = Chunk(doc_hash="d", chunk_hash="c", text=source, start_char=0, end_char=len(source))
    cleaned, cited, stripped = sanitize_citations(text, 1)
    return verify_answer(cleaned, [chunk], found=True, cited=cited, stripped_citations=stripped)


@pytest.mark.parametrize("moon", ALL_MOONS)
@pytest.mark.parametrize("joint", ["\n", " ", "\n- "])
def test_uncited_sentence_in_any_script_is_counted(moon, joint):
    v = _verify("Cloud spend is capped at $1,500 [2]." + joint + moon)
    assert [s.reason for s in v.sentences] == ["supported", "uncited"]
    assert (v.uncited_count, v.groundedness_score) == (1, 0.5)


@pytest.mark.parametrize("moon", ALL_MOONS)
def test_cited_but_unsupported_sentence_in_any_script_fails(moon):
    v = _check(TEXTS[1], moon + " [1]")
    assert (v.verified, [s.reason for s in v.sentences]) == (False, ["low_overlap"])


@pytest.mark.parametrize("claim", [ZH_CAP, KN_CAP, HI_CAP])
def test_claim_copied_from_a_source_in_the_same_script_is_supported(claim):
    v = _check(claim + "\u3002", claim + " [1].")
    assert (v.verified, v.sentences[0].overlap) == (True, 1.0)


@pytest.mark.parametrize("claim,other", [(ZH_CAP, ZH_MOON), (KN_CAP, KN_MOON), (HI_CAP, HI_MOON)])
def test_other_claim_in_the_same_script_is_not_supported(claim, other):
    assert _check(claim, other + " [1]").verified is False


@pytest.mark.parametrize("text", [
    ZH_CAP + "[1]\u3002" + ZH_MOON,
    ZH_CAP + "\u3002[1]" + ZH_MOON,
    ZH_CAP + " [1]." + ZH_MOON,
    ZH_CAP + "\u3002 [1] " + ZH_MOON,
])
def test_sentences_with_no_space_between_them_are_split(text):
    v = _check(ZH_CAP, text)
    assert [(s.cited, s.reason) for s in v.sentences] == [([1], "supported"), ([], "uncited")]


def test_danda_ends_a_sentence():
    v = _check(HI_CAP, HI_CAP + " [1]\u0964 " + HI_MOON + "\u0964")
    assert [s.reason for s in v.sentences] == ["supported", "uncited"]


@pytest.mark.parametrize("text", [
    "CI runners are the bulk of cloud spend.[1] The moon is made of green cheese.",
    "CI runners are the bulk of cloud spend.[1] the moon is made of green cheese.",
    "CI runners are the bulk of cloud spend.[1]the moon is made of green cheese.",
    "CI runners are the bulk of cloud spend [1].\nNo memory provided.",
    "CI runners are the bulk of cloud spend [1]. It was not them.",
    "CI runners are the bulk of cloud spend [1]. the moon is made of green cheese.",
    "CI runners are the bulk of cloud spend [1].The moon is made of green cheese.",
    "CI runners are the bulk of cloud spend [1].the moon is made of green cheese.",
    "**CI runners are the bulk of cloud spend [1].** The moon is made of green cheese.",
    "(CI runners are the bulk of cloud spend [1].) The moon is made of green cheese.",
])
def test_uncited_sentence_is_not_carried_by_the_one_before_it(text):
    v = _verify(text)
    assert [(s.cited, s.reason) for s in v.sentences] == [([1], "supported"), ([], "uncited")]


def test_decimals_versions_and_file_names_do_not_split():
    for text in ("Version 2.0 costs $1.5 per run [1].", "See config.yaml or node.js for details [1]."):
        assert split_sentences(text) == [text]


def test_composed_and_decomposed_accents_match():
    v = _check("Le caf\u00e9 co\u00fbte trois euros", "Le cafe\u0301 cou\u0302te trois euros [1].")
    assert (v.verified, v.sentences[0].overlap) == (True, 1.0)


def test_native_digits_match_ascii_digits():
    assert _check("1500", "\u0ce7\u0ceb\u0ce6\u0ce6 [1]").verified is True


@pytest.mark.parametrize("opening,closing", [('"', '"'), ("\u201c", "\u201d"), ("\u300c", "\u300d")])
def test_invented_quote_in_an_unspaced_script_is_caught(opening, closing):
    quote = lambda q: f"{ZH_CAP}\uff0c{opening}{q}{closing} [1]\u3002"  # noqa: E731
    assert _check(ZH_CAP, quote(ZH_CAP[2:10])).verified is True
    v = _check(ZH_CAP, quote(ZH_MOON[:-1]))
    assert (v.verified, v.sentences[0].reason) == (False, "unverified_quote")


def test_curly_quotes_are_checked_like_straight_ones():
    v = _verify("The cap says \u201canything above that is free of charge\u201d for cloud spend [2].")
    assert v.sentences[0].reason == "unverified_quote"


# -- the two thresholds ------------------------------------------------------------

def test_some_overlap_below_the_threshold_is_not_support():
    v = _verify("Cloud penguins migrated south across frozen northern oceans yesterday [1].")
    assert 0.0 < v.sentences[0].overlap < 0.30
    assert (v.verified, v.sentences[0].reason) == (False, "low_overlap")


def test_a_line_of_markers_alone_is_not_a_sentence():
    v = _verify("[1]\n\nCI runners are the bulk of cloud spend [1].")
    assert [(s.text, s.supported) for s in v.sentences] == [("CI runners are the bulk of cloud spend [1].", True)]
    assert (v.groundedness_score, v.ungrounded_count) == (1.0, 0)


def test_one_invented_quote_fails_an_answer_at_any_threshold():
    v = _verify('CI runners are the bulk of cloud spend [1]. '
                'Cloud spend has "no limit at any time of year" [2].')
    assert [s.reason for s in v.sentences] == ["supported", "unverified_quote"]
    assert v.groundedness_score == 0.5
    chunks = _chunks()
    text = " ".join(s.text for s in v.sentences)
    lenient = verify_answer(text, chunks, found=True, cited=[1, 2], min_groundedness=0.5)
    assert lenient.verified is False  # the quote alone fails it
    no_quote = verify_answer(text.replace('"', ""), chunks, found=True, cited=[1, 2], min_groundedness=0.5)
    assert no_quote.verified is True


def test_verified_needs_every_sentence():
    good, bad = "CI runners are the bulk of cloud spend [1].", "The moon is made of green cheese."
    assert _verify(good).verified is True
    assert _verify(f"{good} Monthly cloud spend is capped at $1,500 [2].").verified is True
    half = _verify(f"{good} {bad}")
    assert (half.groundedness_score, half.verified) == (0.5, False)
    most = _verify(" ".join([good] * 9 + [bad]))
    assert (most.groundedness_score, most.verified) == (0.9, False)


@pytest.mark.parametrize("text", [
    "Dr. Smith capped cloud spend [1].",
    "Cloud spend is capped, e.g. $1,500 per month [1].",
    "Spend is $900 vs. $1,500 (Fig. 2) [1].",
])
def test_abbreviations_do_not_split_a_sentence(text):
    assert split_sentences(text) == [text]


# -- another claim inside a cited sentence ---------------------------------------

@pytest.mark.parametrize("text", [
    "CI runners are the bulk of cloud spend on Main Dr. Mars exploded [1].",
    "CI runners are the bulk of cloud spend [1] on Main Dr. Mars exploded.",
    "CI runners are the bulk of cloud spend. the moon exploded [1].",
    "The moon exploded. CI runners are the bulk of cloud spend [1].",
    "CI runners are the bulk of cloud spend etc. mars exploded [1].",
    "CI runners are the bulk of cloud spend... mars exploded [1].",
    "CI runners are the bulk of cloud spend! mars exploded [1].",
    "CI runners are the bulk of cloud spend.Mars exploded [1].",
    "CI runners are the bulk of cloud spend, e.g. Mars exploded [1].",
    "CI runners are the bulk of cloud spend [1] Mars exploded.",
    "CI runners are the bulk of cloud spend [1]; Mars exploded.",
    "CI runners are the bulk of cloud spend [1], Mars exploded.",
    "CI runners are the bulk of cloud spend [1] \u2014 Mars exploded.",
    "CI runners are the bulk of cloud spend [1] and Mars exploded.",
    "\u201cCI runners are the bulk of cloud spend. \u201d Mars exploded [1].",
])
def test_a_supported_part_does_not_carry_an_invented_one(text):
    v = _verify(text)
    assert v.verified is False
    assert v.groundedness_score < 1.0


@pytest.mark.parametrize("text", [
    "Dr. Smith capped the monthly cloud spend at $1,500 [1].",
    "The monthly cloud spend was capped by Dr. Smith [1].",
    "Monthly cloud spend is capped at approx. $1,500 [1].",
    "The cap [1] covers monthly cloud spend.",
    "Monthly cloud spend is capped [1], at $1,500.",
    "Dr. Smith capped monthly cloud spend [1]; the cap is $1,500 [1].",
])
def test_abbreviations_and_inline_markers_still_verify(text):
    v = _check("Dr. Smith capped our monthly cloud spend at $1,500; the cap covers CI.", text)
    assert [s.reason for s in v.sentences] == ["supported"]
    assert v.verified is True


# -- quotations of any length ----------------------------------------------------

QUOTE_SOURCE = "Cloud spend is capped at $1,500. Priya's team calls it \u201cthe cap\u201d. It isn't optional."


@pytest.mark.parametrize("quote", [
    '"zero dollars"', "\u201czero dollars\u201d", "\u201ezero dollars\u201c", "\u00abzero\u00bb",
    "'zero dollars'", "\u2018zero\u2019", "\u300czero\u300d", '"500"', '"cap at"',
    '"capped at $1,500. Priya\'s team calls it optional"',
    '"zero dollars',
])
def test_a_quotation_missing_from_the_source_is_never_verified(quote):
    v = _check(QUOTE_SOURCE, f"Cloud spend is capped at $1,500, {quote} [1].")
    assert v.verified is False
    assert [s.reason for s in v.sentences] == ["unverified_quote"]


def test_a_quotation_over_two_lines_is_checked():
    assert _check(QUOTE_SOURCE, 'Cloud spend is "capped at $1,500 [1]\nor zero dollars" [1]').verified is False


@pytest.mark.parametrize("text", [
    'Cloud spend is "capped" [1].',
    'Cloud spend is capped at "1500" [1].',
    "Priya's team calls the cloud spend \u2018the cap\u2019 [1].",
    '"Cloud spend is capped at $1,500. Priya\'s team calls it \'the cap\'" [1]',
    "Cloud spend isn't optional, and Priya's team calls it the cap [1].",
    'Cloud spend is capped at $1,500 for a 19" rack [1].',
])
def test_real_quotations_and_apostrophes_verify(text):
    assert _check(QUOTE_SOURCE, text).verified is True


def test_cleaning_changes_no_other_character():
    odd = "A\x00B\x01 \U000f0000\ue000 c"
    assert sanitize_citations(f"{odd} [1] [99]", 1) == (f"{odd} [1]", [1], [99])


# -- whatever is not checked and supported counts against the answer -------------

CAPPED = "Cloud spend is capped"


def _check_all(text, *sources):
    cleaned, cited, stripped = sanitize_citations(text, len(sources))
    chunks = [Chunk(doc_hash=f"d{i}", chunk_hash=f"c{i}", text=t, start_char=0, end_char=len(t))
              for i, t in enumerate(sources, 1)]
    return verify_answer(cleaned, chunks, found=True, cited=cited, stripped_citations=stripped)


@pytest.mark.parametrize("rest", [
    " [1] 42 people died.", " [1] \u6708\u7403\u7206\u70b8\u3002", " [1] and it doubled.", " [1]; no memory provided.",
    ".mars exploded [1].", ".NASA vanished [1].", "...Mars exploded [1].", "\u2026Mars exploded [1].",
    "!42 died [1].", "?42 died [1].", "\u203cMars exploded [1].", " [1].(Mars exploded).", " [1].$900 disappeared.",
    " [1].- Mars exploded.", " [1], up $500.", " [1], then tripled.", " [1] and it is free.", " [1] is down",
    " [1] (it doubled).", " [1] $1,500 rebate.", " [1] +50%.", " [1] **Mars exploded**.", " [1] _Mars exploded_.",
    " [1] \u2022 Mars exploded.", " [1] / Mars exploded.", " [1] \U0001f680 Mars exploded.", " [1].\n42. [1]", " [1] \u00bd",
])
def test_every_word_and_number_needs_support(rest):
    v = _check(CAPPED, CAPPED + rest)
    assert v.verified is False
    assert v.groundedness_score < 1.0


@pytest.mark.parametrize("source,text", [
    (CAPPED, "It is on Elm Dr. Cloud spend is capped [1]."),
    ("The office is on Main Dr.", "The office [1] is on Main Dr. No memory provided."),
    ("The office is on Main Dr.", "The office is on Main Dr. We are down [1]."),
])
def test_both_sides_of_an_abbreviation_need_support(source, text):
    assert _check(source, text).verified is False


def test_no_invented_piece_is_ever_verified():
    """Any claim that shares nothing with the source, on either side of any separator."""
    rng = random.Random(7)
    claims = ["Mars exploded", "mars exploded", "NASA vanished", "42", "$900", "it doubled", "we are down",
              "no", "\u6708\u7403", "\u091a\u093e\u0901\u0926", "\u00bd", "x", "\u0665\u0660\u0660"]
    stops = [". ", ".", "! ", "?", "; ", ";", "\u2026", "... ", "\u3002", "\n", "\n\n- ", " Dr. ", " e.g. ", " etc. "]
    after_marker = stops + [" ", "", ", ", " and ", " (", " \u2014 ", " / ", " **", " | ", ": ", " \u2192 "]
    for _ in range(4000):
        claim = rng.choice(claims)
        text = rng.choice([
            f"{CAPPED} [1]{rng.choice(after_marker)}{claim}",
            f"{CAPPED}{rng.choice(stops)}{claim} [1]",
            f"{claim}{rng.choice(stops)}{CAPPED} [1].",
            f"{claim} [1]{rng.choice(after_marker)}{CAPPED} [1].",
        ])
        assert _check(CAPPED, text).verified is False, text


def test_each_piece_is_compared_with_the_citation_next_to_it():
    assert _check_all("Cloud spend is capped [1] and Mars exploded [2].", CAPPED, "Mars exploded").verified is True
    assert _check_all("Cloud spend is capped [1] and Mars exploded [2].", "Mars exploded", CAPPED).verified is False
    assert _check_all("Cloud spend is capped [1]; it doubled [2].", "It doubled", CAPPED).verified is False
    assert _check_all("[1] Cloud spend is capped [2] Mars exploded", CAPPED, "Mars exploded").verified is True
    assert _check_all("Cloud spend is capped [1] and [2].", "Mars exploded", CAPPED).verified is True


@pytest.mark.parametrize("quote", [
    "\u2039zero dollars\u203a", "\u00bbzero dollars\u00ab", "\u2019zero dollars\u2019", "\uff07zero dollars\uff07",
    "\u3008zero dollars\u3009", "\u300azero dollars\u300b", "\u301dzero dollars\u301e", '2"zero dollars"', "`zero`",
    "'zero dollars", "\u2018zero dollars", "\u00abzero dollars", "\u300czero dollars", '"$500', "\u201c$500",
    '" zero dollars', "zero\u201d", '"\u2014"', '""',
])
def test_every_quotation_mark_has_to_belong_to_a_quotation_in_the_source(quote):
    v = _check(CAPPED, f"{CAPPED} at {quote} [1].")
    assert v.verified is False
    assert v.sentences[0].quoted_spans_ok is False


@pytest.mark.parametrize("quote", ["-500", "\u2212500", "$-500", "500%", "\u20ac500", "500k", "50", ">500"])
def test_a_quoted_amount_keeps_its_sign_currency_and_unit(quote):
    assert _check("Cloud spend is capped at $500.", f'Cloud spend is capped at "{quote}" [1].').verified is False


@pytest.mark.parametrize("quote", ["$500", "500", "capped at $500"])
def test_a_quoted_amount_from_the_source_verifies(quote):
    assert _check("Cloud spend is capped at $500.", f'Cloud spend is capped at "{quote}" [1].').verified is True


def test_a_quotation_is_not_put_together_from_two_passages():
    assert _check_all('Cloud spend is capped at "zero dollars" [1][2].',
                      "Cloud spend is capped at zero", "Dollars are used.").verified is False
    assert _check_all("Cloud spend is \u201ccapped at zero\u201d [1][2].", CAPPED, "at zero risk.").verified is False


def test_a_closing_mark_on_the_next_line_is_left_over():
    v = _check("Cloud spend is capped at 900.",
               "Cloud spend is \u201ccapped [1]\nat 500\u201d and cloud spend is capped [1].")
    assert [s.reason for s in v.sentences] == ["unverified_quote", "unverified_quote"]


@pytest.mark.parametrize("source,text", [
    ("The cap is approx. 500", "The cap is approx. 500 [1]."),
    ("The deadline is Jan. 1", "The deadline is Jan. 1 [1]."),
    ("See pp. 4\u20135", "See pp. 4\u20135 [1]."),
    ("U.S. Treasury bills", "U.S. Treasury bills [1]."),
    ("The address is 123 Main St. Suite 5", "The address is 123 Main St. Suite 5 [1]."),
    ("It is on", "It is on [1]."),
    (CAPPED, "According to [1], cloud spend is capped."),
    (CAPPED, "**Cloud spend** is _capped_ [1]."),
    ("Priya's team isn't on a 19\" rack in '26", "Priya's team isn't on a 19\" rack in '26 [1]."),
    ("Run `upii ask` with config.yaml", "Run `upii ask` with config.yaml [1]."),
    ("Spend is \u2018capped\u2019 now", "\u201cSpend is \u2018capped\u2019 now\u201d [1]."),
])
def test_text_as_the_source_has_it_verifies(source, text):
    assert _check(source, text).verified is True


A = "CI runners drive cloud spend"
A_SOURCE = "CI runners are the bulk of cloud spend at roughly $900/month."
C = "Cloud spend is capped"


@pytest.mark.parametrize("answer", [A + tail for tail in (
    " [1]; both files provided.", " [1]; files provided.", " [1]; memory provided.", " [1]. Files provided.",
    " in Jan. Documents provided [1].", " in Jan. Cloud spend doubled [1].",
    "\U00011047Mars exploded [1].", "\ufe54Mars exploded [1].",
    ' at "\u2212 900" [1].', " at \u201c$\u2212 900\u201d [1].", ' at ".900" [1].', ' at "900\u2031" [1].',
    ' at "900-" [1].', ' at "90" [1].', " at \u2e42zero dollars\u2e42 [1].", " at \u275fzero dollars\u275f [1].",
    " at \u276ezero dollars\u276f [1].", " [1]. [1] \u201c", ' [1]. [1] "\u2014"', '\n"\u2014"',
)] + ["\u201c\n" + A + " [1]."])
def test_statement_or_quotation_is_not_dropped_before_the_check_all(answer):
    assert not _check_all(answer, A_SOURCE).verified


@pytest.mark.parametrize("answer, source", [
    (C + " in U.S. Documents provided [1].", C),
    (C + " in Sept. Documents provided [1].", C),
    ("The company is Acme Inc. Revenue grew [1].", "The company is Acme Inc. Revenue grew"),
])
def test_abbreviation_before_a_capital_letter_does_not_hide_a_statement(answer, source):
    assert not _check_all(answer, source).verified


@pytest.mark.parametrize("quote", ["- 500", "$- 500", ".500", "500\u207b", "500\u2031", "(500)", "-500", "500%",
                                   "500k", "\u20ac500", "$5"])
def test_quoted_amount_differs_from_the_source(quote):
    assert not _check_all(f'{C} at "{quote}" [1].', f"{C} at $500.").verified


@pytest.mark.parametrize("amount", ["- 500", ".500", "500  %", "-500", "500%", "500k", "-$500", "($500)", "$1,500",
                                    "500.5", "500,000"])
def test_source_amount_differs_from_the_quotation(amount):
    assert not _check_all(f'{C} at "500" [1].', f"{C} at {amount}.").verified


@pytest.mark.parametrize("answer, source", [
    (C + ' at "500" [1].', C + " at $500."),
    (C + ' at "$500." [1]', C + " at $500."),
    (C + ' at "$1500 Per  Month" [1].', C + " at $1,500 per month."),
    ("The gate is \u201cM3 by 15 Jan\u201d [1].", "Gate: M3 by 15 Jan, then M4."),
    ("Documents provided [1].", "Documents provided"),
    ("According to the provided context [1], cloud spend is capped.", C),
    (C + " [1] and [1].", C),
    ("\u8cbb\u7528\u3001\u6642\u9593\u90fd\u6709\u4e0a\u9650 [1]\u3002", "\u8cbb\u7528\u3001\u6642\u9593\u90fd\u6709\u4e0a\u9650\u3002"),
])
def test_matching_answers_still_match(answer, source):
    assert _check_all(answer, source).verified


@pytest.mark.parametrize("amount, quote", [
    ("500 000", "500"), ("500 000", "000"), ("1\u202f500", "500"), ("1 500", "500"), ("$1 500", "$1"),
    ("1\u2019500", "500"), ("1\u066b500", "500"), ("1\u066c500", "500"), ("500\u066b99", "500"),
    ("102", "10\u00b2"), ("10\u00b2", "102"), ("10\u00b2", "10"), ("25", "2\u2075"), ("2^5", "2"),
    ("10:30", "10"), ("10:30", "30"), ("1\u00bd", "1"), ("500 million", "500"), ("5 percent", "5"),
])
def test_quoted_amount_is_not_part_of_another_figure(amount, quote):
    assert not _check_all(f'{C} at "{quote}" [1].', f"{C} at {amount}.").verified


@pytest.mark.parametrize("amount, quote", [
    ("500 kg", "500"), ("500 000", "500 000"), ("1\u2019500", "1'500"), ("10\u00b2", "10\u00b2"),
    ("500 in 2027", "500"), ("$900 per month", "$900"), ("2 500", "2 500"),
])
def test_quoted_amount_may_leave_out_a_separate_unit(amount, quote):
    assert _check_all(f'{C} at "{quote}" [1].', f"{C} at {amount}.").verified


@pytest.mark.parametrize("stop", ["!", "?", "?!", "."])
def test_uncited_sentence_does_not_borrow_the_next_citation(stop):
    v = _check_all(f"{C}{stop} cloud spend is capped [1].", C)
    assert not v.verified
    assert (len(v.sentences), v.uncited_count) == (2, 1)


def test_question_inside_a_quotation_does_not_end_the_sentence():
    assert _check_all('The note asks "Is it capped?" and says yes [1].',
                      "The note asks: Is it capped? It says yes.").verified


def test_overlap_exactly_at_the_limit_counts():
    source = "alpha beta gamma"
    words = "alpha beta gamma delta epsilon zeta eta theta iota kappa"
    at_limit = _check_all(f"{words} [1].", source)
    assert at_limit.sentences[0].overlap == 0.3
    assert at_limit.verified
    assert not _check_all(f"{words} lambda [1].", source).verified


@pytest.mark.parametrize("source, short, full", [
    ("Cloud spend is capped at **$500** million.", 'Cloud spend is capped at "$500" [1].',
     'Cloud spend is capped at "$500 million" [1].'),
    ("The budget is $5 **million**.", 'The budget is "$5" [1].', 'The budget is "$5 million" [1].'),
    ("El presupuesto es de 500 millones de euros.", 'El presupuesto es de "500" euros [1].',
     'El presupuesto es de "500 millones" de euros [1].'),
    ("The recipe calls for 1 1/2 cups of flour.", 'The recipe calls for "1" cup of flour [1].',
     'The recipe calls for "1 1/2" cups of flour [1].'),
    ("The recipe calls for 1 1/2 cups of flour.", 'The recipe calls for "1/2" cups of flour [1].',
     'The recipe calls for "1 1/2 cups" of flour [1].'),
    ("The balance is -USD 500.", 'The balance is "500" USD [1].', 'The balance is "-USD 500" [1].'),
])
def test_quoted_amount_keeps_what_changes_it(source, short, full):
    v = _check_all(short, source)
    assert not v.verified
    assert not v.sentences[0].quoted_spans_ok
    assert _check_all(full, source).verified


@pytest.mark.parametrize("amount, short, full", [
    ("__$500__ million", "$500", "$500 million"), ("***$500*** million", "$500", "**$500** million"),
    ("`$500` million", "$500", "$500 million"), ("<b>$500</b> million", "$500", "$500 million"),
    ("[$500](https://example.com/a) million", "$500", "$500 million"), ("**$500**k", "$500", "$500k"),
    ("**$500**\nmillion", "$500", "$500 million"), ("-**$500**", "$500", "-$500"), ("**1** 500", "1", "1 500"),
    ("10**6", "10", "10**6"), ("1 \u00bd cups", "1", "1 \u00bd"), ("1 \u00bd cups", "\u00bd", "1 \u00bd"),
    ("-US$500", "$500", "-US$500"), ("-USD 500", "USD 500", "-USD 500"), ("minus $500", "$500", "minus $500"),
    ("5 Millionen Euro", "5", "5 Millionen"), ("5 Milliarden Euro", "5", "5 Milliarden"),
    ("5 milh\u00f5es", "5", "5 milh\u00f5es"), ("500 mil euros", "500", "500 mil"),
])
def test_quoted_amount_loses_a_mark_or_multiplier(amount, short, full):
    source = f"{C} at {amount}."
    assert not _check_all(f'{C} at "{short}" [1].', source).verified
    assert _check_all(f'{C} at "{full}" [1].', source).verified


@pytest.mark.parametrize("amount, quote", [
    ("**$500**", "$500"), ("$**500**", "$500"), ("**500** kg", "500"), ("**$500** per month", "$500"),
    ("USD 500", "500"), ("USD 500", "USD 500"), ("(USD 500)", "USD 500"), ("500 milligrams", "500"),
    ("500 billing codes", "500"), ("500 12/31/2026", "500"), ("3 * 500", "500"), ("1/2", "1/2"),
    ("$500 million", "$500 million"), ("500_000", "500_000"),
])
def test_markdown_and_separate_words_do_not_block_a_quoted_amount(amount, quote):
    assert _check_all(f'{C} at "{quote}" [1].', f"{C} at {amount}.").verified


def test_bold_figure_in_a_list_item_is_not_negative():
    source = f"{C} as follows:\n- **$500** for storage\n- **$900** for compute"
    assert _check_all(f'{C} at "$500" for storage [1].', source).verified
    assert not _check_all(f'{C} at "$500" [1].', f"{C} at - **$500**.").verified


CUPS = "Measuring cups available:\n- {}1{}\n- {}1/2{}"
DISKS = "Storage options (GB):\n- {}100{}\n- {}500{}"


@pytest.mark.parametrize("mark", ["", "**", "*", "`"])
def test_amounts_in_separate_list_items_stay_separate(mark):
    cups, disks = CUPS.format(*[mark] * 4), DISKS.format(*[mark] * 4)
    cup = 'A "{}" cup is available among the measuring cups [1].'
    assert not _check_all(cup.format("1 1/2"), cups).verified
    assert _check_all(cup.format("1/2"), cups).verified
    assert _check_all(cup.format("1"), cups).verified
    for size in ("100", "500"):
        assert _check_all(f'Storage options include "{size}" GB [1].', disks).verified
    assert not _check_all('Storage options include "100 500" GB [1].', disks).verified


@pytest.mark.parametrize("start", ["\n- ", "\n* ", "\n+ ", "\n\u2022 ", "\n  - ", "\r\n- ", "\n\n", "\n"])
@pytest.mark.parametrize("first, second", [
    ("1", "1/2"), ("100", "500"), ("$25", "3/4"), ("$5", "$500"), ("5%", "100"), ("500 GB", "500"),
    ("-500", "100"), ("1 1/2", "1/2"), ("2", "\u00bd"), ("10:30", "500"),
])
def test_each_listed_amount_can_be_quoted_and_no_two_join(start, first, second):
    source = f"{C}. Options:{start}{first}{start}{second}"
    for quote in (first, second):
        assert _check_all(f'{C} at "{quote}" [1].', source).verified
    if first != "500 GB" or start != "\n":  # a plain line can go on in the next one
        assert not _check_all(f'{C} at "{first} {second}" [1].', source).verified


@pytest.mark.parametrize("source, quote, matches", [
    (f"{C}.\n3/3: $25\n3/4: $18", "$25", True),
    (f"{C} at\n$500 per month", "capped at $500 per month", True),
    (f"{C} at $500\nmillion", "$500 million", True),
    (f"{C} at $500\nmillion", "$500", False),
    (f"{C} at minus\n$500", "$500", False),
    (f"{C}:\n-500\n-600", "500", False),
    (f"{C}:\n- $5\n- Million dollar idea", "$5", True),
    (f"{C}:\n- $5\n- Million dollar idea", "$5 million", False),
    (f"{C}:\n1. 500\n2. 900", "500", True),
    (f"{C} at 500 GB 1/2 price", "500 GB", True),
])
def test_line_ends_and_quoted_amounts(source, quote, matches):
    assert _check_all(f'{C} at "{quote}" [1].', source).verified is matches
