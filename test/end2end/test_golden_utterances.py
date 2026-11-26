"""Golden rows in every locale route to their intent on the m2v pipeline.

For each ``golden_utterances_<lang>.jsonl`` in this directory, one MiniCroft
loads the real skill in that language on the m2v prototype pipeline, the
model2vec engine built at boot from the skill's own ``.intent`` files. Each
row's utterance goes through that pipeline's high, medium and low tiers in
order, and the row passes when the first tier to match names its
``intent_label``. The engine embeds the utterance, so a row that no template
spells out word for word still matches when it means the same thing.

Each locale must pass at least ``MIN_MATCH_RATE`` of its rows, or stay above
the floor of its ``GOLDEN_LOCALE_GAPS`` entry, and each
intent at least ``MIN_MATCHED_ROWS_PER_INTENT`` of its own rows. All rows run,
including rows marked ``needs_manual`` or ``machine_generated``, and the test
prints every row that misses with the intent that matched instead.

``negative_utterances_<lang>.jsonl`` holds requests for other skills (weather,
timers, music, people, places, jokes). In a MiniCroft of their own, each one
must match none of this skill's intents. Each claim that
``NEGATIVE_KNOWN_CLAIMS`` names runs as a strict expected failure.
"""
import functools
import json
import warnings
from collections import Counter
from pathlib import Path

import pytest
from ovos_bus_client.message import Message
from ovos_bus_client.session import SessionManager
from ovoscope import M2V_PUBLISHED_MODEL, get_m2v_minicroft
from ovoscope.golden_minicroft import warm_m2v_models

SKILL_ID = "ovos-skill-personal.openvoiceos"
M2V_PROTOTYPE = "ovos-m2v-prototype-pipeline"
TIERS = ("high", "medium", "low")
# m2v gives some rows a different answer on each boot, so the test gates on
# the share of rows that match per locale, not on each row.
MIN_MATCH_RATE = 0.8
# Every intent with rows in a locale must match at least this many of them,
# so the locale rate cannot hide an intent that never matches.
MIN_MATCHED_ROWS_PER_INTENT = 1
# A negative row that m2v claims, measured in three runs, as
# {lang: {utterance: claimed_intent}}. Each one runs as a strict expected
# failure that names the utterance, so the claim stays visible and the entry
# goes red once the claim stops. Any other claim fails the locale.
NEGATIVE_KNOWN_CLAIMS = {
    "da-DK": {"hvem er Albert Einstein?": "who_are_you"},
    "de-DE": {"erzähl mir einen Witz": "who_are_you"},
    "sv-SE": {"berätta ett skämt": "who_are_you"},
}
# A locale that the published model cannot lift to MIN_MATCH_RATE has a floor:
# the rate measured in three runs minus RATE_TOLERANCE. Below the floor the
# locale fails. Between the floor and MIN_MATCH_RATE it runs as a non-strict
# expected failure. At MIN_MATCH_RATE or above it passes and warns that the
# entry is stale. RATE_TOLERANCE is 3 rows of a 20-row locale, so a model
# update that moves a few rows does not break the gate, but a lost intent does.
RATE_TOLERANCE = 0.15
MODEL_BELOW_THRESHOLD = "the published m2v model scores most rows below the prototype threshold"
GOLDEN_LOCALE_GAPS = {
    "ca-ES": (0.200, MODEL_BELOW_THRESHOLD),
    "da-DK": (0.600, MODEL_BELOW_THRESHOLD),
    "de-DE": (0.450, MODEL_BELOW_THRESHOLD),
    "es-ES": (0.550, MODEL_BELOW_THRESHOLD),
    "eu-ES": (0.350, MODEL_BELOW_THRESHOLD),
    "fr-FR": (0.700, MODEL_BELOW_THRESHOLD),
    "gl-ES": (0.400, MODEL_BELOW_THRESHOLD),
    "hu-HU": (0.250, MODEL_BELOW_THRESHOLD),
    "it-IT": (0.400, MODEL_BELOW_THRESHOLD),
    "kab": (0.533, MODEL_BELOW_THRESHOLD),
    "nl-NL": (0.400, MODEL_BELOW_THRESHOLD),
    "pt-BR": (0.500, MODEL_BELOW_THRESHOLD),
    "pt-PT": (0.200, MODEL_BELOW_THRESHOLD),
    "ru-RU": (0.250, MODEL_BELOW_THRESHOLD),
    "sv-SE": (0.350, MODEL_BELOW_THRESHOLD),
}
# An intent with no matched row in one locale, in three runs, is exempt from
# the per-intent floor there, with the measured reason. An entry whose intent
# matches a row gives a warning that the entry is stale.
NO_MATCH = "no row matches in three runs"
GOLDEN_INTENT_GAPS = {
    "ca-ES": {"what_are_you": NO_MATCH, "when_were_you_born": NO_MATCH},
    "de-DE": {"who_made_you": NO_MATCH},
    "gl-ES": {"what_are_you": NO_MATCH},
    "hu-HU": {"who_are_you": NO_MATCH, "who_made_you": NO_MATCH},
    "kab": {"where_were_you_born": NO_MATCH},
    "nl-NL": {"who_made_you": NO_MATCH},
    "pt-PT": {"what_are_you": NO_MATCH},
    "ru-RU": {"what_are_you": NO_MATCH, "when_were_you_born": NO_MATCH},
    "sv-SE": {"who_are_you": NO_MATCH},
}
END2END_DIR = Path(__file__).parent
LOCALE_ROOT = END2END_DIR.parents[1] / "locale"
DEFAULT_LANG_AT_IMPORT = SessionManager.get_default_session().lang


def _rows_by_lang(prefix):
    rows = {}
    for path in sorted(END2END_DIR.glob(f"{prefix}_*.jsonl")):
        lang = path.stem.removeprefix(f"{prefix}_")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.strip():
                row = json.loads(line)
                assert row.get("lang", lang) == lang, f"{path.name}:{number} has lang {row.get('lang')!r}"
                rows.setdefault(lang, []).append(row)
    return rows


ROWS = _rows_by_lang("golden_utterances")
NEGATIVES = _rows_by_lang("negative_utterances")


def _matched_intent(engine, utterance, lang):
    message = Message("recognizer_loop:utterance",
                      {"utterances": [utterance], "lang": lang}, {"lang": lang})
    match = next(filter(None, (getattr(engine, f"match_{tier}")([utterance], lang, message)
                               for tier in TIERS)), None)
    return match.match_type if match else None


def _boot(lang):
    minicroft = get_m2v_minicroft([SKILL_ID], model=M2V_PUBLISHED_MODEL,
                                  lang=lang, classifier=False)
    warm_m2v_models(minicroft)
    return minicroft, minicroft.intents.pipeline_plugins[M2V_PROTOTYPE]


@pytest.mark.timeout(900)
@pytest.mark.parametrize("lang", sorted(ROWS))
def test_golden_rows_match_their_intent(lang):
    minicroft, engine = _boot(lang)
    try:
        misses = []
        matched = Counter()
        for row in ROWS[lang]:
            expected = f"{SKILL_ID}:{row['intent_label']}"
            got = _matched_intent(engine, row["utterance"], lang)
            if got == expected:
                matched[row["intent_label"]] += 1
            else:
                misses.append(f"{row['utterance']!r}: expected {row['intent_label']}, got {got}")
    finally:
        minicroft.stop()
    rate = 1 - len(misses) / len(ROWS[lang])
    print(f"[{lang}] {rate:.1%} of {len(ROWS[lang])} rows match", *misses, sep="\n  ")
    exempt = GOLDEN_INTENT_GAPS.get(lang, {})
    labels = {row["intent_label"] for row in ROWS[lang]}
    starved = sorted(label for label in labels
                     if matched[label] < MIN_MATCHED_ROWS_PER_INTENT and label not in exempt)
    stale = sorted(label for label in exempt
                   if label not in labels or matched[label] >= MIN_MATCHED_ROWS_PER_INTENT)
    if stale:
        warnings.warn(f"[{lang}] stale GOLDEN_INTENT_GAPS entries, these intents match: {stale}")
    assert not starved, (
        f"[{lang}] intents with fewer than {MIN_MATCHED_ROWS_PER_INTENT} matched rows: {starved}"
    )
    if lang in GOLDEN_LOCALE_GAPS:
        measured, reason = GOLDEN_LOCALE_GAPS[lang]
        floor = measured - RATE_TOLERANCE
        assert rate >= floor - 1e-9, (
            f"[{lang}] {rate:.1%} of rows match, below the floor {floor:.1%} "
            f"(measured {measured:.1%} minus {RATE_TOLERANCE:.0%}):\n  " + "\n  ".join(misses)
        )
        if rate >= MIN_MATCH_RATE:
            warnings.warn(f"[{lang}] {rate:.1%} reaches {MIN_MATCH_RATE:.0%}: "
                          "the GOLDEN_LOCALE_GAPS entry is stale")
            return
        pytest.xfail(f"[{lang}] {rate:.1%}, floor {floor:.1%}: {reason}")
    assert rate >= MIN_MATCH_RATE, (
        f"[{lang}] {rate:.1%} of rows match, below {MIN_MATCH_RATE:.0%}:\n  " + "\n  ".join(misses)
    )


@functools.cache
def _negative_claims(lang):
    """Map each negative utterance of ``lang`` that this skill claims to the intent."""
    minicroft, engine = _boot(lang)
    try:
        claims = {}
        for row in NEGATIVES[lang]:
            got = _matched_intent(engine, row["utterance"], lang)
            if got and got.startswith(f"{SKILL_ID}:"):
                claims[row["utterance"]] = got.removeprefix(f"{SKILL_ID}:")
    finally:
        minicroft.stop()
    return claims


@pytest.mark.timeout(900)
@pytest.mark.parametrize("lang", sorted(NEGATIVES))
def test_negative_rows_match_no_skill_intent(lang):
    known = NEGATIVE_KNOWN_CLAIMS.get(lang, {})
    claims = _negative_claims(lang)
    claimed = [f"{utterance!r}: claimed by {intent}" for utterance, intent in claims.items()
               if known.get(utterance) != intent]
    print(f"[{lang}] {len(claims)} of {len(NEGATIVES[lang])} negatives claimed",
          *(f"{u!r}: {i}" for u, i in claims.items()), sep="\n  ")
    assert not claimed, f"[{lang}] negatives claimed by this skill:\n  " + "\n  ".join(claimed)


@pytest.mark.timeout(900)
@pytest.mark.parametrize("lang,utterance,intent", [
    pytest.param(lang, utterance, intent, marks=pytest.mark.xfail(
        strict=True, reason=f"[{lang}] {utterance!r} for another skill is claimed by {intent}"))
    for lang, claims in sorted(NEGATIVE_KNOWN_CLAIMS.items())
    for utterance, intent in claims.items()
])
def test_known_negative_claim(lang, utterance, intent):
    assert _negative_claims(lang).get(utterance) != intent


def test_every_negative_file_has_a_golden_file():
    assert set(NEGATIVES) <= set(ROWS), sorted(set(NEGATIVES) - set(ROWS))


def test_every_shipping_locale_has_a_golden_file():
    golden = {p.stem.split("_", 2)[2] for p in END2END_DIR.glob("golden_utterances_*.jsonl")}
    shipping = {d.name for d in LOCALE_ROOT.iterdir() if d.is_dir() and any(d.rglob("*.intent"))}
    assert golden == shipping, f"golden files {sorted(golden ^ shipping)} differ from shipping locales"


def test_every_locale_ships_every_intent_file():
    reference = {p.name for p in (LOCALE_ROOT / "en-US").rglob("*.intent")}
    missing = {d.name: sorted(reference - {p.name for p in d.rglob("*.intent")})
               for d in LOCALE_ROOT.iterdir() if d.is_dir()}
    missing = {lang: names for lang, names in missing.items() if names}
    assert not missing, missing


def test_every_golden_row_names_an_intent_its_locale_ships():
    unknown = [f"{lang}: {row['intent_label']}" for lang, rows in ROWS.items() for row in rows
               if not (LOCALE_ROOT / lang / f"{row['intent_label']}.intent").is_file()]
    assert not unknown, unknown


def test_the_module_leaves_the_process_on_its_default_language():
    """A MiniCroft booted in one locale writes the process default language
    back when it stops. If it did not, every MiniCroft booted later in the
    same pytest process would load the skill in the last locale and route
    nothing. This test runs after every locale and reads that value."""
    assert SessionManager.get_default_session().lang == DEFAULT_LANG_AT_IMPORT
