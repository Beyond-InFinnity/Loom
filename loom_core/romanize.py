# app/romanize.py
"""
Romanization factory for Loom.

Public API
----------
get_romanizer(lang_code) -> callable | None
    Returns a (str) -> str function that converts subtitle text to a phonetic
    Roman-script representation, or None if romanization is not available for
    the given language.

get_annotation_func(lang_code) -> callable | None
    Returns a (str) -> list[(str, str|None)] function that produces
    character/token-aligned annotation span data.  Each tuple is
    (original_chars, reading).  reading is non-None only for tokens that
    need annotation (kanji in Japanese, hanzi in Chinese).
    Returns None for languages without character-aligned annotations.

build_annotation_html(spans) -> str
    Converts a spans list from get_annotation_func into <ruby> HTML for the
    composite preview.  Browser-native ruby layout handles centering.

get_hiragana(lang_code, text) -> str
    Debug/probe helper: returns hiragana readings for Japanese text.

detect_preexisting_furigana(source) -> (bool, str)
    Heuristic scan for pre-positioned ASS furigana in a subtitle track.

_extract_inline_furigana(text) -> dict[str, str]
    Extracts author-annotated kanji→hiragana pairs: 奴(やつ) → {"奴": "やつ"}.

Implementation status
---------------------
Chunk R1 — scaffold only.  All codes return None.                            ✅
Chunk R2 — Chinese (pypinyin, tone-marked pinyin)                            ✅
Chunk R3 — Japanese (MeCab/fugashi, token-aligned Hepburn romaji)            ✅
Chunk R3-hotfix — inline furigana stripping (奴(やつ) doubled romanization)  ✅
Chunk R3b — Japanese furigana layer (get_furigana_func, build_furigana_html) ✅
Chunk R3c — resolved-kana romaji pipeline + kana→romaji lookup table         ✅
Chunk R4 — Korean (korean-romanizer), Russian/Cyrillic (cyrtranslit), Thai (pythainlp)  ✅
  Thai phonetic systems: RTGS (royin), Paiboon+ (tone diacritics), IPA
Chunk R5 — Indic scripts (indic-transliteration), Arabic/Persian/Urdu (experimental)

Character-aligned \pos() generation (R2b)
-----------------------------------------
Chinese pinyin: per-character \pos() via _make_annotation_events() in
processing.py.  Japanese furigana: token-aligned \pos() via the same function.
Both use get_annotation_func() → span pairs → _make_annotation_events().

Furigana data path (R3b) — THREE-TIER SOURCING
-----------------------------------------------
Priority order for the hiragana reading of each kanji token:
  1. Author inline annotation — _extract_inline_furigana() extracts kanji(hiragana)
     pairs from the raw source text.  Ground-truth: the author's annotated
     reading is correct for that specific line, especially for unusual readings
     and character names where MeCab errs most often.
  2. Pre-existing ASS \pos() furigana — detect_preexisting_furigana() detects
     whole-track inline furigana; when found the caller disables the Furigana
     style slot to avoid double annotation (per-event extraction deferred).
  3. MeCab morpheme reading — generated fallback for unannotated kanji tokens.
"""

import contextlib
import functools
import re
import threading
import time

from . import ja_words, zh_words

# ---------------------------------------------------------------------------
# Engine versions — cache-key discipline (ROMANIZATION_CACHE.md gotcha #1)
# ---------------------------------------------------------------------------
# The API's content-addressed result cache (loom_api/result_cache.py) stamps
# every cached romanization/annotation with the engine version of its primary
# language.  BUMP THE LANGUAGE'S VERSION whenever a change to this module (or
# styles.py's system resolution) alters romanize/annotation OUTPUT for that
# language — e.g. fixing a documented failure mode like ברוך → varokh or
# Pākistān → Pākasatān.  Old cache rows then simply stop matching; no
# invalidation logic exists or is needed.  Refactors that don't change output
# must NOT bump (that would needlessly cold-start the cache).
_ENGINE_VERSION_DEFAULT = 1
def normalize_phonetic_system(system: str | None) -> str | None:
    """Canonical form of a `phonetic_system` request value.

    LOAD-BEARING for cache integrity.  The result cache keys a row on the
    resolved system NAME (styles._annotation_system_name / romanization_name),
    but the OUTPUT comes from get_annotation_func / get_romanizer.  Those two
    resolvers must agree about which system was requested, or one writes engine
    A's output into engine B's row and every later reader gets the wrong
    reading until an ENGINE_VERSIONS bump.

    They didn't: the name side lowercased while the engine side matched
    case-sensitively, so `phonetic_system:"Pinyin"` on zh-Hant was named Pinyin
    but computed ZHUYIN — poisoning the hottest zh-Hant key (the extension
    defaults zh-Hant to Pinyin) from one unauthenticated request.

    Both sides now route every value through here, so they agree by
    construction rather than by both remembering to lowercase.
    """
    if not system:
        return None
    return system.strip().lower() or None


# The phonetic systems each language's ENGINE actually honours — enumerated
# from the engines, not from any UI list:
#   Chinese (zh-Hans / zh-Hant / yue)  get_romanizer + get_annotation_func
#                                      branch on pinyin / zhuyin / jyutping
#   Thai                               _make_thai_{,paiboon_,ipa_}romanizer
#   Arabic / Persian / Urdu            the keys of _ARABIC_TABLES /
#                                      _PERSIAN_TABLES / _URDU_TABLES
#                                      (anything else silently -> "learner")
# Every other language (ja, ko, Cyrillic, Indic, Hebrew, Latin, ...) offers
# no choice at all — its engine ignores the value.
_CHINESE_PHONETIC_SYSTEMS = frozenset({"pinyin", "zhuyin", "jyutping"})
_THAI_PHONETIC_SYSTEMS = frozenset({"rtgs", "paiboon", "ipa"})


def _phonetic_systems_for(clang: str):
    """The systems the engine for cache_lang *clang* honours (supports `in`).

    The Arabic-script tables are defined further down this module; they are
    looked up at call time, so the valid set can never drift from the tables
    the romanizer actually selects from."""
    if clang in ("zh-Hans", "zh-Hant", "yue"):
        return _CHINESE_PHONETIC_SYSTEMS
    if clang == "th":
        return _THAI_PHONETIC_SYSTEMS
    if clang == "ar":
        return _ARABIC_TABLES      # learner / din / loose
    if clang == "fa":
        return _PERSIAN_TABLES     # learner / dmg
    if clang == "ur":
        return _URDU_TABLES        # learner / ala-lc
    return ()


def effective_phonetic_system(lang_code: str | None, system: str | None) -> str | None:
    """The phonetic system a request ACTUALLY selects for *lang_code*: the
    normalized *system* when that language's engine offers it, else None (=
    the language's default).

    LOAD-BEARING for cache integrity — the second half of what
    normalize_phonetic_system started.  The cache key NAMES the system
    (styles romanization_name / _annotation_system_name) while the engines
    compute the output, and both used to accept ANY value: a system from
    another family fell back to the language's default NAME on the key side
    but to the engine's own auto-resolution on the compute side.  So th +
    "pinyin" was named "Paiboon+ (with tones)" (the key every Thai viewer
    reads) but computed tone-less RTGS; zh-Hant + "rtgs" was named "Pinyin" but
    computed Zhuyin; zh-HK + "x" was named "Pinyin" but computed Jyutping —
    insert-first-wins, no TTL.  Organic, not just hostile: the extension sends
    ONE global phonetic-system override to every language, so a user who chose
    Zhuyin for Chinese sends "zhuyin" with every Thai request.

    get_lang_config, get_romanizer and get_annotation_func all resolve through
    here, so the name and the engine are derived from the same effective value
    by construction.  Family is decided by `cache_lang` (alias- and variant-
    normalized), the same identity the cache key uses.
    """
    system = normalize_phonetic_system(system)
    if system is None:
        return None
    from .styles import cache_lang  # lazy: styles imports this module

    return system if system in _phonetic_systems_for(cache_lang(lang_code or "")) else None


_LANG_SUBTAG_SPLIT = re.compile(r"[-_]")


def classify_chinese_variant(lang_code: str | None) -> str | None:
    """Classify a lang code into its Chinese script variant: "zh-Hans"
    (Simplified — Pinyin default), "zh-Hant" (Traditional — also Pinyin by
    default, Zhuyin opt-in; drives the Traditional->Simplified bridge in front
    of jieba), "yue"
    (Cantonese — Jyutping), or None for non-Chinese.

    THE one classifier: styles (cache_lang, names, default font) and this
    module (get_romanizer, get_annotation_func, word tokens) all ask it.  They
    used to each carry an exact-string check (`lc in ("zh-hant", "zh-tw")`,
    `lc == "zh-hk"`), so any tag with an extra subtag — zh-Hant-TW, zh-Hant-HK,
    zh-MO, zh_TW — fell through every one of them to Simplified: Pinyin, the
    zh-Hans cache key, and jieba on Traditional text without the bridge
    (臺|灣的|颱|風季節).

    Parses subtags (either separator; stops at a singleton, after which come
    extensions / private use):
      yue…                        -> yue
      zh + script Hant            -> zh-Hant   (a script subtag beats a region)
      zh + script Hans            -> zh-Hans
      zh + region TW / MO         -> zh-Hant
      zh + region HK, no script   -> yue       (HK subtitle tracks are Cantonese
                                                in practice — see language.py's
                                                Cantonese discriminator; callers
                                                wanting Mandarin pass
                                                phonetic_system pinyin/zhuyin)
      any other zh                -> zh-Hans
    Every code the old exact-string checks classified keeps its class — incl.
    `zh-yue`, which has always been Simplified here (extlang subtags are not
    read).  Expects an alias-normalized code (styles._normalize_lang_code maps
    cht/cmn-Hant/… first); raw 3-letter primaries are not Chinese to it.

    The PRIMARY subtag is read exactly as every engine-side extraction reads it
    (`lower().split("-")[0].split("_")[0]` — no strip, no skipping a leading
    empty subtag).  Stripping made ' zh-TW' / '-zh' Chinese to cache_lang but
    unknown to the engines, which then wrote empty output under the (zh-*,
    "Annotation") keys — a cache_lang-vs-engine divergence.
    """
    subtags = _LANG_SUBTAG_SPLIT.split((lang_code or "").lower())
    if subtags[0] == "yue":
        return "yue"
    if subtags[0] != "zh":
        return None
    script = region = None
    for sub in (s for s in subtags[1:] if s):
        if len(sub) == 1:
            break
        if len(sub) == 4 and sub.isalpha():
            script = script or sub
        elif (len(sub) == 2 and sub.isalpha()) or (len(sub) == 3 and sub.isdigit()):
            region = region or sub
    if script == "hant":
        return "zh-Hant"
    if script == "hans":
        return "zh-Hans"
    if region in ("tw", "mo"):
        return "zh-Hant"
    if region == "hk":
        return "yue"
    return "zh-Hans"


def _mandarin_script(lang_code: str | None) -> str:
    """Script of the TEXT, for the Mandarin (Pinyin / Zhuyin) engines' t2s
    bridge: "zh-Hant" for the Traditional-script classes — zh-Hant AND yue
    (zh-HK / Cantonese tracks are written in Traditional characters too, and
    reach these engines via an explicit pinyin/zhuyin) — else "zh-Hans".

    Shared by get_romanizer and get_annotation_func: the ruby and the line
    read the same syllables only if they read the same text, and both are
    cached under cache_lang, so the decision is made FROM cache_lang (alias-
    normalized; identical to classify_chinese_variant for every zh-* code).
    """
    from .styles import cache_lang  # lazy: styles imports this module

    return 'zh-Hant' if cache_lang(lang_code or "") in ('zh-Hant', 'yue') else 'zh-Hans'


ENGINE_VERSIONS: dict[str, int] = {
    #   fr/it v4: an elided proclitic's LEMMA is now the full word it stands
    #       for (qu'->que, l'->le, d'->di) instead of the bare letter, which
    #       was a real headword and answered confidently wrong ('qu' ->
    #       "alternative spelling of ku").  Cached `tokens` change, so old
    #       rows must not be served.
    # primary lang code -> version; unlisted languages use the default.
    # Bumped when the /annotate `tokens` output format changes so old cache
    # rows (an earlier token shape) can't be served — the version is part of
    # the key.  Shared with romanize (same key fn); those langs recompute once.
    #   v2: tokens added (Phase 0).
    #   v3: JA tokens merged into words + `reading` field on every token
    #       (Phase 2 §1/§2); ZH token tuple gained the same `reading` slot.
    #   v4: JA tokens strip leading/trailing punctuation from the clickable
    #       surface (は… → は), so the token's word/start/length can change.
    #   ko v2: Korean word tokens added (Phase 3, kiwipiepy) — was [] at the
    #       default v1, so old ko cache rows must be invalidated.
    #   generic v2: es/fr/de/it/pt/sv/nl word tokens added (simplemma path +
    #       Romance elision split) — each was [] at the default v1, so any old
    #       annotate cache row for these langs must be invalidated too.
    #   generic v2 (Tier-2): ru/pl/ro/da/cs/uk/hi/tr/id word tokens added.
    #       hi ALSO changes an existing cached shape — it had ruby spans at v1
    #       (matra-truncated tokens would have been [] anyway), so the bump
    #       invalidates any hi annotate row too.
    #   v3 (Brahmic + Cyrillic): languages whose generic word tokens are now
    #       remapped from codepoint offsets to SPAN indices (build_word_tokens →
    #       _remap_char_offsets_to_spans) so per-word vocab lookup lights up.
    #       Only the langs with an annotation_func need the bump — Brahmic (hi,
    #       and future bn/ta/te/gu/pa) + Cyrillic (ru/uk).  Latin generics keep
    #       codepoint offsets (no spans), so they stay at v2.
    #   ja v5 / zh v4 / yue v4 / ko v3 (finding ①): a leading （名） speaker/SFX label
    #       no longer contributes a clickable word-token AND is stripped before the
    #       romaji line.
    #   ja v6 / zh v5 / yue v5 / ko v4 (finding ②): generalized to ALL speaker-turn
    #       markers — the mid-cue dashes/labels of a multi-speaker cue
    #       (-[名]…\n-[名]…) are now dropped too, so tokens + romaji change again for
    #       multi-speaker lines → the ① (v5/…) cache rows must be re-invalidated.
    #   GENERIC LATIN v3 (es/fr/de/it/pt/sv/nl/pl/ro/da/cs/tr/id/en): speaker markup
    #       (①+② labels/dashes) now drops clickable tokens on the Latin path too
    #       (_drop_speaker_markup_tokens_cp) — es/fr especially (10%+ each) — a NEW
    #       token-output change, so bump v2→v3.
    #   BRAHMIC/CYRILLIC v4 (hi/ru/uk): ①/② applied the span-path drop to these
    #       WITHOUT a version bump when it shipped; bump now (v3→v4) to flush any
    #       stale pre-①/② token/romaji rows for their labelled/multi-speaker lines.
    #   ja v7 (polite-auxiliary word grouping): the clickable WORD tokens now
    #       absorb a trailing 助動詞 ます/です into the preceding predicate
    #       (聞こえてます → one 聞こえる token + 'polite' grammar), instead of
    #       leaving a bare ます that dead-ended into 枡 (masu, "measuring box",
    #       noun).  Spans + romaji are byte-identical; only the annotate `tokens`
    #       change, so bump to flush stale token rows.
    #   2026-09 server fixes (review 2026-09-26):
    #   ja v8: annotation spans keep the source's interior whitespace/newlines
    #       (MeCab's white_space was dropped, so two-line cues fused and
    #       embedded English ran together); spans/tokens/romaji change for any
    #       line with interior whitespace.  Whitespace-free lines are
    #       byte-identical.
    #   yue v6: same whitespace fix for the Jyutping annotator (spaced lines had
    #       ZERO tokens), plus word-grouped Jyutping under pycantonese 5 (prod's
    #       pin split syllables inside a word); also flushes (yue, 'Pinyin') rows
    #       that zh-HK + a foreign phonetic_system poisoned with Jyutping.
    #   th v2: flushes (th, 'Paiboon+ (with tones)') rows poisoned with tone-less
    #       RTGS by a phonetic_system that isn't a Thai system (the extension
    #       sends one global override to every language), and (th, 'IPA') rows
    #       written while the IPA probe's failure was memoized.
    #   fr v5 / it v5: elided-clitic lemmas — it m'/t'/s'/n'/v' -> mi/ti/si/ne/
    #       vi (was the bare letter), fr s' before a word merely starting 'il'
    #       (s'illumine) -> se (was si).
    #   zh v6 / yue v7 (2026-09-30): Mandarin readings come from the WORD, not
    #       the lone character.  The per-character ruby (and the zh-Hant line)
    #       read each hanzi alone, so polyphones were wrong: 銀行 yín xíng
    #       (háng), 音樂 lè (yuè), 睡覺 jué (jiào); ordinal 一 keeps its citation
    #       tone (第一个 dì yī gè).  yue too: explicit pinyin/zhuyin on yue/zh-HK
    #       codes runs the same Mandarin code and is cached under 'yue'.
    #   2026-12-30 word tokenization (ja_words.py / zh_words.py):
    #   ja v9: words are joined where a learner reads one word (三|時, お|金,
    #       日曜|日, 何|か, 行け|ば, 泣き|出す); lemmas are the word as written,
    #       not UniDic's merged heading (帰る was 返る, 撮る was 取る); readings
    #       that depend on the neighbour (四時 よじ, 三本 さんぼん, お母さん,
    #       何を なに, 日本人 じん), so spans and romaji change too.
    #   zh v7 / yue v8: words jieba invents or lists as phrases are split
    #       (我要, 我爱你, 很多人), patterns it cuts wrong are repaired (星期|三,
    #       是不是, 睡|着|了), and Traditional forms its t2s bridge missed (甚麼,
    #       著 as the aspect particle: zhe, not zhù).
    #   (zh-Hant +1 lives in _ENGINE_VERSION_VARIANT_BUMPS below: poisoned
    #   (zh-Hant, 'Pinyin') rows, without cold-starting zh-Hans.  Explicit-
    #   Jyutping rows under zh-Hans are NOT flushed — their only change is
    #   syllable grouping/whitespace, and a 'zh' bump would recompute every
    #   Mandarin row to fix a niche setting.)
    "ja": 9,
    "zh": 7,
    "yue": 8,
    "th": 2,
    "ko": 4,
    "es": 3,
    "fr": 5,
    "de": 3,
    "it": 5,
    "pt": 3,
    "sv": 3,
    "nl": 3,
    "ru": 4,
    "pl": 3,
    "ro": 3,
    "da": 3,
    "cs": 3,
    "uk": 4,
    "hi": 4,
    "tr": 3,
    "id": 3,
    "en": 3,
}

# cache_lang VARIANT -> extra versions ADDED on top of its primary's
# ENGINE_VERSIONS entry.  cache_lang keeps the Chinese script variants apart
# (zh-Hans / zh-Hant / yue), but ENGINE_VERSIONS is keyed by primary subtag, so
# a fix confined to ONE variant (e.g. flushing rows poisoned under zh-Hant's
# "Pinyin" key) could otherwise only be flushed by bumping `zh` — cold-starting
# every zh-Hans row as well.  An entry here moves just that variant.
#
# ADDITIVE, NOT AN OVERRIDE — load-bearing.  An absolute per-variant version
# would SHADOW its primary: with zh-Hant pinned at 6, a later Mandarin-wide fix
# bumping zh 5->6 would leave zh-Hant at 6 and every Traditional-Chinese row
# stale (zh-Hant shares the pinyin/zhuyin/jieba code) — silently, the "why
# didn't my fix take?" this table exists to prevent.  primary + bump moves
# whenever EITHER moves.
#
# Rules (tests/test_result_cache.py enforces the checkable ones):
#   - keys are spelled exactly as cache_lang returns them ("zh-Hant", never
#     "zh-hant" — a mis-cased key silently never matches), and are genuine
#     variants; primaries (yue, th, ...) are bumped in ENGINE_VERSIONS;
#   - a variant key must never be put in ENGINE_VERSIONS itself — the lookup
#     there is by primary only, so it would be silently IGNORED;
#   - values only go UP and entries are never removed: either would move the
#     version back onto rows written by older code.
_ENGINE_VERSION_VARIANT_BUMPS: dict[str, int] = {
    # +1 (2026-09): flush (zh-Hant, 'Pinyin') romanize rows poisoned with
    # Zhuyin by a phonetic_system that isn't a Chinese system.
    "zh-Hant": 1,
}


def engine_version(lang_code: str) -> int:
    """Cache-key version for *lang_code*.

    Canonicalized through the SAME `cache_lang` the other half of the cache key
    uses.  Splitting the raw code instead made alias codes immune to version
    bumps: `cache_lang` aliases jpn->ja, but a raw split left `jpn` on the
    DEFAULT version while `ja` moved to 7 — and since the version is part of
    the key, those rows were never invalidated.  A `jpn` row written before the
    ja v5/v6/v7 fixes still served the output those bumps existed to flush.
    ffprobe hands the desktop/web paths exactly these 3-letter codes.

    Chinese collapses back to the ENGINE_VERSIONS key: cache_lang returns the
    script variant (zh-Hans/zh-Hant/yue), the version table is keyed zh / yue.
    That also fixes zh-HK, whose version previously came from `zh` even though
    it romanizes as Cantonese.

    A single script variant can additionally be bumped on its own via
    _ENGINE_VERSION_VARIANT_BUMPS (e.g. "zh-Hant", without cold-starting every
    zh-Hans row), ADDED to the primary's version so it still moves with every
    later primary bump — see that table for why it must not be an override.
    With no variant entries the result is exactly the primary-subtag lookup.
    """
    from .styles import cache_lang  # lazy: styles imports this module

    clang = cache_lang(lang_code or "")
    primary = ENGINE_VERSIONS.get(clang.split("-")[0].lower(), _ENGINE_VERSION_DEFAULT)
    return primary + _ENGINE_VERSION_VARIANT_BUMPS.get(clang, 0)


# Matches ASS override tag blocks: {...}
# Stripped before romanization so tags don't pollute the phonetic output.
_ASS_TAG_RE = re.compile(r'\{[^}]*\}')

# Matches HTML-style tags: <font ...>, </font>, <b>, </i>, etc.
# Some SRT files (e.g. Three Body Problem Amazon release) wrap every line in
# <font face="Serif" size="18">...</font>.  Without stripping, "font", "Serif",
# "size" get fed to romanizers as text.
_HTML_TAG_RE = re.compile(r'<[^>]+>')

# Kana-only pattern used by detect_preexisting_furigana.
# Matches strings composed entirely of hiragana, katakana, prolonged sound
# mark, and common kana punctuation — i.e. phonetic-only text with no kanji.
_KANA_ONLY_RE = re.compile(r'^[\u3040-\u30ff\u30fc\uff65\uff9e\uff9f\s]+$')

# ASS \pos() tag pattern — used to identify absolutely-positioned events.
_POS_TAG_RE = re.compile(r'\\pos\(')

# Matches speaker label parentheticals in romaji output with surrounding whitespace.
# Captures: optional leading space + paren + optional space + content + optional space
# + paren + optional trailing space.  Both full-width （） and half-width () supported.
# Used to clean up "（ arumin ） sono nichi" → "（Arumin）sono nichi".
_SPEAKER_LABEL_RE = re.compile(r'\s*([（(])\s*(\S+?)\s*([）)])\s*')

# Matches plain-text inline furigana: CJK character(s) immediately followed by
# a kana reading in parentheses, e.g. 奴(やつ), 支配（しはい）, or
# 重力(グラビティ) (katakana gloss for a loanword/slang reading).
#
# Safety properties that make the false-positive rate effectively zero:
#   • Requires at least one CJK unified ideograph ([\u4e00-\u9fff\u3400-\u4dbf])
#     IMMEDIATELY before the opening paren — no whitespace allowed.  This rules
#     out speaker labels like （アルミン） which are not glued to a kanji.
#   • Requires kana-only ([ぁ-んァ-ヶー]+) inside the parens — accepts:
#       - hiragana readings:  奴(やつ), 支配(しはい)
#       - katakana readings:  重力(グラビティ), 本気(マジ), 宇宙(スペース)
#       - mixed + chōon:      魔女(まじょー) / 心(ハート) / etc.
#     Rejects:
#       - （笑）   laugh marker — kanji, not kana
#       - （注）   editorial note — kanji, not kana
#   • Kana-only content inside parens that is glued to kanji is a reserved
#     typographic pattern in Japanese; it has no other usage in subtitle text.
#     Authors use katakana specifically to mark loanword / slang / stylized
#     readings where the kanji's standard reading is overridden — preserved
#     as katakana in the annotation layer so the author's intent is visible.
#
# Group 1 = kanji compound, Group 2 = kana reading (hiragana or katakana).
INLINE_FURIGANA_RE = re.compile(
    r'([\u4e00-\u9fff\u3400-\u4dbf]+)[（(]([ぁ-んァ-ヶー]+)[）)]'
)


def _strip_inline_furigana(text: str) -> str:
    """Remove plain-text inline furigana annotations, keeping only the kanji.

    Converts ``奴(やつ)らに支配(しはい)された`` →
              ``奴らに支配された``

    This is a required preprocessing step for the Japanese romanizer: without
    it MeCab romanizes both the kanji *and* the parenthetical hiragana
    reading, producing doubled output (e.g. "yatsu yatsu" instead of "yatsu").

    Only hiragana-inside-parens-glued-to-kanji matches are affected.
    Speaker labels like （アルミン） and laugh markers like （笑） are not touched.
    """
    return INLINE_FURIGANA_RE.sub(r'\1', text)


def _extract_inline_furigana(text: str) -> dict:
    """Extract author-annotated kanji→kana reading pairs from *text*.

    Returns a dict mapping each kanji compound to its annotated reading::

        "奴(やつ)らに支配(しはい)されていた"
        → {"奴": "やつ", "支配": "しはい"}

        "重力(グラビティ)を操る"
        → {"重力": "グラビティ"}

    Readings may be hiragana (standard furigana) or katakana (loanword /
    slang / stylized glosses such as 重力(グラビティ) or 本気(マジ)).
    Katakana readings are preserved as katakana downstream: the romaji
    pipeline handles both kana via _kana_to_romaji, and the annotation
    layer keeps the author's typographic choice visible to the reader.

    This is the R3b data source for the furigana layer.  Author-annotated
    readings are the highest-confidence source — the author knew the correct
    reading for that specific line, including unusual and context-dependent
    readings where MeCab is most likely to err.

    The function is intentionally stateless and cheap (a single regex scan).
    R3b should call it fresh on each source line rather than caching results,
    keeping the romanizer's single responsibility clean.

    Returns an empty dict when no inline annotations are present.
    """
    return dict(INLINE_FURIGANA_RE.findall(text))


def _clean_speaker_labels(romaji: str) -> str:
    """Remove whitespace around speaker label parentheticals and capitalize.

    Romaji assembly joins every token with spaces, which produces
    ``（ arumin ） sono nichi`` for input ``（アルミン）その日``.
    This post-processing step collapses to ``（Arumin）sono nichi``.

    Only runs on romaji output — never on the Japanese text layer.
    """
    def _repl(m):
        open_p, name, close_p = m.group(1), m.group(2), m.group(3)
        return f'{open_p}{name.capitalize()}{close_p}'
    return _SPEAKER_LABEL_RE.sub(_repl, romaji)


# Matches the reverse furigana convention: hiragana followed by (kanji) as a
# meaning-clarification annotation, e.g. とりかご(鳥籠).  The {2,} minimum
# avoids matching single-kanji markers like （注） and （笑）.
REVERSE_FURIGANA_RE = re.compile(
    r'[（(][\u4e00-\u9fff\u3400-\u4dbf]{2,}[）)]'
)


def _strip_reverse_furigana(text: str) -> str:
    """Remove (kanji) meaning-clarification annotations entirely.

    Converts ``とりかご(鳥籠)`` → ``とりかご``

    The reverse convention puts hiragana first and kanji in parens as a
    decorative meaning hint — the opposite of standard inline furigana.
    The parenthetical kanji is redundant in a resolved-kana pipeline and
    should be dropped rather than romanized.

    Only a parenthetical GLUED to a preceding word is one.  The convention
    glosses the word it follows, so a (kanji) with no word before it — at the
    start of the line, after whitespace/a newline, behind a speaker-turn dash,
    or right after another bracket — glosses nothing: it is a kanji speaker /
    SFX label or stage direction — （金田）, （藤沼弟）, （足音）, （金田(かなだ)）
    once the inline reading is stripped, the （小声） of "（金田）（小声）" — the
    same markup as a katakana （フリーレン）, and it is KEPT, exactly like the
    katakana one.  The extension renders the Top line from the spans this text
    becomes, so deleting it erased the label from the display (and a mid-cue
    "\\n（金田）\\n" left a blank row behind).  Downstream it is handled as
    markup, not vocabulary: build_word_tokens drops its tokens and
    strip_speaker_markup drops it from the romaji line.  (The romaji route runs
    on strip_speaker_markup's output, where "（小声）おい" opens the line — so
    the display must keep the bracket-adjacent case too, or the romaji line
    spells a label the Top line doesn't show.)
    """
    markers = None

    def _repl(m):
        nonlocal markers
        s = m.start()
        if s == 0 or text[s - 1].isspace() or text[s - 1] in '）)】]':
            return m.group(0)          # nothing to gloss: a label / SFX
        if markers is None:
            markers = [mm.span() for mm in _SPEAKER_TURN_MARKER.finditer(text)]
        if any(a <= s < b for a, b in markers):
            return m.group(0)          # a label behind a turn dash: -（金田）
        return ''

    return REVERSE_FURIGANA_RE.sub(_repl, text)


def _apply_macrons(romaji: str) -> str:
    """Replace doubled-vowel sequences with macron characters.

    Standard modified Hepburn: ou→ō, oo→ō, uu→ū, aa→ā, ii→ī, ee→ē.
    The ei sequence is intentionally NOT collapsed — strict Hepburn treats
    えい as "ei" (e.g. 先生 → sensei, not sensē).
    """
    r = romaji
    r = r.replace('ou', 'ō').replace('oo', 'ō')
    r = r.replace('uu', 'ū')
    r = r.replace('aa', 'ā')
    r = r.replace('ii', 'ī')
    r = r.replace('ee', 'ē')
    return r


def _collapse_long_vowels(romaji: str) -> str:
    """Remove doubled-vowel length — ou→o, oo→o, uu→u, aa→a, ii→i, ee→e."""
    r = romaji
    r = r.replace('ou', 'o').replace('oo', 'o')
    r = r.replace('uu', 'u')
    r = r.replace('aa', 'a')
    r = r.replace('ii', 'i')
    r = r.replace('ee', 'e')
    return r


# ---------------------------------------------------------------------------
# Kana → Romaji lookup table (R3c)
# ---------------------------------------------------------------------------
# Hiragana-only table.  Katakana input is normalized to hiragana before lookup
# (Unicode offset 0x60), except for katakana-only loanword combinations which
# have their own entries.  Digraphs (2-char) must be checked before single
# chars in the greedy scan.

_KANA_TABLE = {
    # --- Digraphs (2-char) — checked first in greedy scan ---
    # K-row
    'きゃ': 'kya', 'きゅ': 'kyu', 'きょ': 'kyo',
    # S-row
    'しゃ': 'sha', 'しゅ': 'shu', 'しょ': 'sho',
    # T-row
    'ちゃ': 'cha', 'ちゅ': 'chu', 'ちょ': 'cho',
    # N-row
    'にゃ': 'nya', 'にゅ': 'nyu', 'にょ': 'nyo',
    # H-row
    'ひゃ': 'hya', 'ひゅ': 'hyu', 'ひょ': 'hyo',
    # M-row
    'みゃ': 'mya', 'みゅ': 'myu', 'みょ': 'myo',
    # R-row
    'りゃ': 'rya', 'りゅ': 'ryu', 'りょ': 'ryo',
    # Voiced K (G-row)
    'ぎゃ': 'gya', 'ぎゅ': 'gyu', 'ぎょ': 'gyo',
    # Voiced S (Z/J-row)
    'じゃ': 'ja', 'じゅ': 'ju', 'じょ': 'jo',
    # Voiced T (D-row) — rare, same sound as じゃ etc.
    'ぢゃ': 'ja', 'ぢゅ': 'ju', 'ぢょ': 'jo',
    # Voiced H (B-row)
    'びゃ': 'bya', 'びゅ': 'byu', 'びょ': 'byo',
    # Semi-voiced H (P-row)
    'ぴゃ': 'pya', 'ぴゅ': 'pyu', 'ぴょ': 'pyo',

    # --- Katakana-only loanword digraphs (not normalized to hiragana) ---
    'ヴァ': 'va', 'ヴィ': 'vi', 'ヴェ': 've', 'ヴォ': 'vo',
    'ファ': 'fa', 'フィ': 'fi', 'フェ': 'fe', 'フォ': 'fo',
    'ティ': 'ti', 'ディ': 'di', 'トゥ': 'tu', 'ドゥ': 'du',
    'ウィ': 'wi', 'ウェ': 'we', 'ウォ': 'wo',
    'ツァ': 'tsa', 'ツィ': 'tsi', 'ツェ': 'tse', 'ツォ': 'tso',
    'シェ': 'she', 'チェ': 'che', 'ジェ': 'je',

    # --- Single hiragana ---
    # Vowels
    'あ': 'a', 'い': 'i', 'う': 'u', 'え': 'e', 'お': 'o',
    # K-row
    'か': 'ka', 'き': 'ki', 'く': 'ku', 'け': 'ke', 'こ': 'ko',
    # S-row
    'さ': 'sa', 'し': 'shi', 'す': 'su', 'せ': 'se', 'そ': 'so',
    # T-row
    'た': 'ta', 'ち': 'chi', 'つ': 'tsu', 'て': 'te', 'と': 'to',
    # N-row
    'な': 'na', 'に': 'ni', 'ぬ': 'nu', 'ね': 'ne', 'の': 'no',
    # H-row
    'は': 'ha', 'ひ': 'hi', 'ふ': 'fu', 'へ': 'he', 'ほ': 'ho',
    # M-row
    'ま': 'ma', 'み': 'mi', 'む': 'mu', 'め': 'me', 'も': 'mo',
    # Y-row
    'や': 'ya', 'ゆ': 'yu', 'よ': 'yo',
    # R-row
    'ら': 'ra', 'り': 'ri', 'る': 'ru', 'れ': 're', 'ろ': 'ro',
    # W-row
    'わ': 'wa', 'ゐ': 'wi', 'ゑ': 'we', 'を': 'wo',
    # Voiced K (G-row)
    'が': 'ga', 'ぎ': 'gi', 'ぐ': 'gu', 'げ': 'ge', 'ご': 'go',
    # Voiced S (Z-row)
    'ざ': 'za', 'じ': 'ji', 'ず': 'zu', 'ぜ': 'ze', 'ぞ': 'zo',
    # Voiced T (D-row)
    'だ': 'da', 'ぢ': 'ji', 'づ': 'zu', 'で': 'de', 'ど': 'do',
    # Voiced H (B-row)
    'ば': 'ba', 'び': 'bi', 'ぶ': 'bu', 'べ': 'be', 'ぼ': 'bo',
    # Semi-voiced H (P-row)
    'ぱ': 'pa', 'ぴ': 'pi', 'ぷ': 'pu', 'ぺ': 'pe', 'ぽ': 'po',
    # Small vowels (rare, used in loanword katakana combos)
    'ぁ': 'a', 'ぃ': 'i', 'ぅ': 'u', 'ぇ': 'e', 'ぉ': 'o',
    # Small ya/yu/yo (used in digraphs, but also standalone in some contexts)
    'ゃ': 'ya', 'ゅ': 'yu', 'ょ': 'yo',

    # --- Katakana singles not covered by normalization ---
    'ヴ': 'vu',
}

# Kana that trigger n' apostrophe disambiguation after ん/ン.
# If ん is followed by a vowel kana or y-kana, an apostrophe separates them
# to prevent ambiguity: しんあい → shin'ai (not shinai).
_N_APOSTROPHE_TRIGGERS = frozenset(
    'あいうえおやゆよアイウエオヤユヨ'
    'ぁぃぅぇぉァィゥェォ'
)


def _normalize_kata_char(ch: str) -> str:
    """Convert a single katakana character to its hiragana equivalent.

    Preserves chōon (ー), katakana-only characters (ヴ), and non-katakana
    characters as-is.  Only standard katakana ァ(U+30A1)–ヶ(U+30F6) are
    converted.
    """
    cp = ord(ch)
    if 0x30A1 <= cp <= 0x30F6:   # Katakana ァ–ヶ
        return chr(cp - 0x60)
    return ch


def _kana_to_romaji(kana_string: str, long_vowel_mode: str = "macrons") -> str:
    """Convert a kana string to romaji using a deterministic lookup table.

    Handles all standard hiragana/katakana, digraphs, gemination (っ/ッ),
    chōon (ー), and moraic nasal disambiguation (ん before vowels → n').

    Parameters
    ----------
    kana_string : str
        Pure kana string (may contain non-kana passthrough chars like
        punctuation, spaces, Latin).
    long_vowel_mode : str
        One of "macrons" (ō, ū, etc.), "doubled" (ou, uu — no change),
        or "unmarked" (o, u — collapsed).  Applied to the romaji the kana
        table PRODUCED only — passthrough text is never rewritten.
    """
    parts: list[str] = []
    # Indices of `parts` that are SOURCE text copied through verbatim (the
    # passthrough branch below) rather than romaji the kana table produced.
    passthrough: set[int] = set()
    n = len(kana_string)
    i = 0

    while i < n:
        ch = kana_string[i]

        # --- Gemination: っ/ッ doubles the following consonant ---
        if ch in ('っ', 'ッ'):
            # Peek ahead to find the leading consonant of the next kana
            if i + 1 < n:
                # Try 2-char digraph first (e.g. っちゃ → tcha)
                nxt = kana_string[i + 1]
                nxt_h = _normalize_kata_char(nxt)
                rom = None
                if i + 2 < n:
                    pair = _normalize_kata_char(kana_string[i + 1]) + _normalize_kata_char(kana_string[i + 2])
                    # Also check raw katakana pairs for loanword combos
                    raw_pair = kana_string[i + 1:i + 3]
                    rom = _KANA_TABLE.get(pair) or _KANA_TABLE.get(raw_pair)
                if rom is None:
                    rom = _KANA_TABLE.get(nxt_h) or _KANA_TABLE.get(nxt)
                if rom and rom[0].isalpha() and rom[0] not in 'aeiou':
                    parts.append(rom[0])  # double the consonant
                elif rom:
                    parts.append('t')     # before vowel kana (mid-word glottal stop)
                else:
                    parts.append("'")     # before punctuation/non-kana — utterance-final
            else:
                parts.append("'")         # っ at end of string
            i += 1
            continue

        # --- Chōon: ー extends the preceding vowel ---
        if ch == 'ー':
            if parts:
                # Find the last vowel in the accumulated romaji
                for c in reversed(parts[-1]):
                    if c in 'aeiouāīūēō':
                        # Append the base vowel (strip macron if already applied)
                        base = {'ā': 'a', 'ī': 'i', 'ū': 'u', 'ē': 'e', 'ō': 'o'}.get(c, c)
                        # ー is KANA: the length it gives a source Latin vowel
                        # ("Noー！", "cafeー") is Japanese pronunciation, so that
                        # vowel joins the kana-derived run and the pair is
                        # marked like any long vowel — "Nō!" / "Noo!" / "No!".
                        passthrough.discard(len(parts) - 1)
                        parts.append(base)
                        break
            i += 1
            continue

        # --- Moraic nasal: ん/ン with apostrophe disambiguation ---
        if ch in ('ん', 'ン'):
            parts.append('n')
            if i + 1 < n and kana_string[i + 1] in _N_APOSTROPHE_TRIGGERS:
                parts.append("'")
            i += 1
            continue

        # --- Greedy 2-char digraph lookup ---
        if i + 1 < n:
            # Try normalized (hiragana) pair first, then raw katakana pair
            pair_h = _normalize_kata_char(ch) + _normalize_kata_char(kana_string[i + 1])
            raw_pair = ch + kana_string[i + 1]
            rom = _KANA_TABLE.get(pair_h) or _KANA_TABLE.get(raw_pair)
            if rom is not None:
                parts.append(rom)
                i += 2
                continue

        # --- Single char lookup ---
        ch_h = _normalize_kata_char(ch)
        rom = _KANA_TABLE.get(ch_h) or _KANA_TABLE.get(ch)
        if rom is not None:
            parts.append(rom)
            i += 1
            continue

        # --- Passthrough (punctuation, spaces, Latin, etc.) ---
        passthrough.add(len(parts))
        parts.append(ch)
        i += 1

    # Apply long vowel mode post-processing — to KANA-DERIVED romaji only.
    # The macron / unmarked passes are blind string rewrites (ou→ō, oo→ō, ee→ē
    # …), so run over the whole token they also rewrote text that was ALREADY
    # Latin in the source: "Thank you って言った" → "Thank yō", "Loom" → "Lōm",
    # "Good morning" → "Gōd morning" / "God morning".  Source Latin has no
    # Japanese long vowels to mark; only runs the kana table produced do.  Each
    # maximal run of table output is transformed on its own (so a long vowel
    # spanning two kana — と+う → "tou" → "tō" — still collapses), and
    # passthrough runs are copied verbatim.
    if long_vowel_mode == "macrons":
        mark = _apply_macrons
    elif long_vowel_mode == "unmarked":
        mark = _collapse_long_vowels
    else:
        # "doubled" — return raw (ou, oo, etc. preserved as-is)
        return ''.join(parts)
    out: list[str] = []
    run: list[str] = []
    run_is_source = False
    for k, part in enumerate(parts):
        is_source = k in passthrough
        if run and is_source != run_is_source:
            out.append(''.join(run) if run_is_source else mark(''.join(run)))
            run = []
        run.append(part)
        run_is_source = is_source
    if run:
        out.append(''.join(run) if run_is_source else mark(''.join(run)))
    return ''.join(out)


def _strip_ass(text: str) -> str:
    """Remove ASS override tags, HTML tags, and line-break markers from *text*."""
    clean = _ASS_TAG_RE.sub('', text)
    clean = _HTML_TAG_RE.sub('', clean)
    # \N = hard line break, \n = soft line break in ASS
    clean = clean.replace(r'\N', ' ').replace(r'\n', ' ')
    return clean


def _is_cjk_punct(char: str) -> bool:
    """Return True if *char* is a CJK or fullwidth punctuation character.

    Covers:
    - U+3000–U+303F  CJK Symbols and Punctuation (。、「」etc.)
    - U+FF00–U+FF0F  Fullwidth digits/symbols prefix (！＂＃)
    - U+FF1A–U+FF20  Fullwidth colon–at (：；＜＝＞？＠)
    - U+FF3B–U+FF40  Fullwidth brackets (［＼］＾＿｀)
    - U+FF5B–U+FF65  Fullwidth braces + halfwidth CJK punct (｛｜｝～｟｠)
    - U+FE30–U+FE4F  CJK Compatibility Forms (︰︱etc.)
    - U+2000–U+206F  General Punctuation (en-dash, em-dash, ellipsis, etc.)
    """
    cp = ord(char)
    return (0x3000 <= cp <= 0x303F or
            0xFF01 <= cp <= 0xFF0F or
            0xFF1A <= cp <= 0xFF20 or
            0xFF3B <= cp <= 0xFF40 or
            0xFF5B <= cp <= 0xFF65 or
            0xFE30 <= cp <= 0xFE4F or
            0x2000 <= cp <= 0x206F)


def _is_cjk_punct_segment(seg: str) -> bool:
    """Return True if *seg* consists entirely of CJK/fullwidth punctuation or whitespace."""
    return all(_is_cjk_punct(c) or c.isspace() for c in seg)


# ---------------------------------------------------------------------------
# Universal romanization polish
# ---------------------------------------------------------------------------
#
# Applied at the tail of every romanization factory.  Romanization output is
# Latin-script, so fullwidth CJK punctuation visually clashes with it — we
# convert to ASCII equivalents.  The space-before-punct artifact comes from
# token-wise space joining (`' '.join(parts)`) in the Chinese / Japanese /
# Cantonese / Thai pipelines, where a punctuation token gets a leading space
# from the join just like any other token.  Capitalization is opt-in per
# language: on for scripts without source case (ja / zh / yue / ko); off for
# Cyrillic (cyrtranslit preserves source case, which is the correct signal
# for continuation vs. sentence-start lines) and Thai (no caps convention).

# Fullwidth CJK punctuation → Latin equivalent.  The middle-dot ・ is common
# in katakana (separates foreign first/last names) and maps to a space rather
# than a dot, since in Latin-script output the separation is the signal.
_CJK_TO_LATIN_PUNCT = {
    '。': '.', '、': ',', '，': ',', '！': '!', '？': '?',
    '；': ';', '：': ':', '（': '(', '）': ')',
    '【': '[', '】': ']', '「': '"', '」': '"',
    '『': '"', '』': '"', '・': ' ',
}
_CJK_PUNCT_TRANSLATE = str.maketrans(_CJK_TO_LATIN_PUNCT)

# One or more whitespace characters followed by a closing-side punctuation
# mark.  Matches the artifact produced by space-joining punctuation tokens
# in the tokenized pipelines (e.g. "hello ." → "hello.").
_SPACE_BEFORE_CLOSE_PUNCT_RE = re.compile(r'\s+([,.!?;:)\]}"])')

# Sentence-ending punctuation + whitespace + any non-space character.  Used
# to uppercase the first alphabetic character of the next sentence.
_SENTENCE_END_RE = re.compile(r'([.!?])(\s+)(\S)')


def _capitalize_first_letter(s: str) -> str:
    """Uppercase the first alphabetic character in *s* in place.

    Leading whitespace and punctuation are preserved.  Returns *s* unchanged
    when it contains no cased characters (e.g. pure Thai script, numerals).
    ``str.upper()`` on a single char handles Unicode (e.g. ``ō`` → ``Ō``).
    """
    for i, c in enumerate(s):
        if c.isalpha():
            return s[:i] + c.upper() + s[i + 1:]
    return s


def _polish_romaji(text: str, *, capitalize: bool = True) -> str:
    """Normalize the final string produced by a romanization factory.

    Three passes, each independently safe and idempotent:

    1. Fullwidth CJK punctuation → ASCII equivalents.
    2. Strip whitespace before closing punctuation (``.,!?;:)]"}``).
    3. When ``capitalize`` is True, uppercase the first alphabetic character
       of the line and the first alphabetic character after any sentence
       terminator (``.!?``).

    Parameters
    ----------
    text : str
        Joined romanization output.  Empty strings pass through unchanged.
    capitalize : bool
        True for scripts without source case (ja, zh, yue, ko).  False for
        Cyrillic (source case is meaningful and preserved by cyrtranslit)
        and Thai (no caps convention).  IPA output is also capitalize=False
        since IPA has no sentence-case tradition.
    """
    if not text:
        return text
    out = text.translate(_CJK_PUNCT_TRANSLATE)
    out = _SPACE_BEFORE_CLOSE_PUNCT_RE.sub(r'\1', out)
    if capitalize:
        out = _capitalize_first_letter(out)
        out = _SENTENCE_END_RE.sub(
            lambda m: m.group(1) + m.group(2) + m.group(3).upper(),
            out,
        )
    return out


def hepburn_from_kana(kana: str) -> tuple[str, str]:
    """Romanize a kana READING string to Hepburn, both long-vowel styles.

    Returns ``(macron, doubled)`` — e.g. とうきょう → ("Tōkyō", "Toukyou"),
    しゅうまつ → ("Shūmatsu", "Shuumatsu").  When the reading has no long vowel
    the two are identical (みた → ("Mita", "Mita")); the caller can collapse the
    redundant second form.  Katakana readings are handled (フリーレン →
    ("Furīren", "Furiiren")).  Blank input → ``("", "")``.

    Reuses the same tested kana→romaji table + polish as the romaji caption
    line, so the vocab card's Hepburn can't drift from the overlay's.
    """
    if not kana or not kana.strip():
        return ("", "")
    return (
        _polish_romaji(_kana_to_romaji(kana, "macrons")),
        _polish_romaji(_kana_to_romaji(kana, "doubled")),
    )


def _make_mandarin_romanizer(variant, style_name: str, joiner: str, capitalize: bool):
    """Shared body of the Pinyin and Zhuyin line romanizers.

    Word boundaries AND every syllable come from _mandarin_readings — the SAME
    per-character readings the ruby (_make_chinese_annotation_func /
    _make_zhuyin_annotation_func) shows, so the line and the ruby can never
    read one character two ways.  Only the formatting differs: a word's
    syllables are glued with *joiner*, words are space-separated.

    * ASS override tags and line-break markers are stripped before processing.
    * CJK punctuation segments pass through so the Romanized layer preserves
      sentence boundaries; _polish_romaji() converts them to Latin equivalents
      (。 → ., ， → ,, etc.) at the tail.
    * Non-CJK segments (Latin, numerals) pass through unchanged; a non-hanzi
      run INSIDE a jieba word (A股) is rendered by pypinyin exactly as when
      the whole word was handed to it.
    """
    from pypinyin import Style  # lazy import
    import jieba  # noqa: F401 — lazy import; a missing dep fails here, as before

    style = getattr(Style, style_name)
    traditional = variant == 'zh-Hant'
    if traditional:
        _get_t2s()  # build the bridge now: a missing opencc fails here, as before

    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _strip_ass(text)
        words, readings = _mandarin_readings(clean, traditional=traditional, style=style)
        parts = []
        end = 0
        for word in words:
            start, end = end, end + len(word)
            if not word.strip():
                continue
            if _is_cjk_punct_segment(word):
                # Preserve punctuation so the polish pass can carry
                # sentence boundaries through to Latin equivalents.
                parts.append(word)
                continue
            if any(_is_cjk(c) for c in word):
                parts.append(joiner.join(
                    _mandarin_word_syllables(word, readings[start:end], style)))
            else:
                parts.append(word.strip())
        return _polish_romaji(' '.join(p for p in parts if p), capitalize=capitalize)

    return romanize


def _make_pinyin_romanizer(variant: str = None):
    """Return a Chinese pinyin romanizer with word-segmented output.

    Uses jieba for word segmentation so that multi-character words are grouped
    (e.g. "nǐhǎo shìjiè" instead of "nǐ hǎo shì jiè"), and reads every
    character in its word's context (银行 → yínháng, not yínxíng).

    Parameters
    ----------
    variant : str | None
        Chinese variant: ``"zh-Hant"`` for Traditional, ``"zh-Hans"`` or None
        for Simplified.  When Traditional, the line is segmented AND read on
        its OpenCC Simplified form — jieba's dictionary and pypinyin's phrase
        data are both Simplified-oriented; reading the Traditional characters
        themselves gave 銀行 → Yínxíng, 重慶 → Zhòngqìng — with every bridged
        reading checked against the original character (_mandarin_readings).

    Syllables within a word are joined without spaces, words are joined with
    spaces; see _make_mandarin_romanizer for punctuation / non-CJK handling.
    """
    return _make_mandarin_romanizer(variant, 'TONE', '', capitalize=True)


def _make_zhuyin_romanizer(variant: str = None):
    """Return a Chinese Zhuyin (Bopomofo) romanizer with word-segmented output.

    Sibling of ``_make_pinyin_romanizer`` — same pipeline (jieba segmentation
    + optional Trad→Simp bridge, same context-aware syllables), but emits
    Style.BOPOMOFO so the Romanized layer renders with bopomofo glyphs (e.g.
    "ㄋㄧˇ ㄏㄠˇ ㄕˋ ㄐㄧㄝˋ" for "你好世界").

    Parameters
    ----------
    variant : str | None
        ``"zh-Hant"`` for Traditional, anything else for Simplified.  Zhuyin
        is opt-in via ``phonetic_system="zhuyin"`` for any Mandarin variant;
        Traditional Chinese defaults to Pinyin (Taiwan uses Pinyin now).

    Output convention
    -----------------
    Syllables within a jieba-segmented word are space-separated rather than
    glued.  Bopomofo syllables render as vertical stacks in CJK fonts; no
    space between two syllables collapses them into one ambiguous stack.
    Spaces between words and within words look identical when rendered, so
    no information loss — readers parse word boundaries from context.

    ``capitalize=False`` because bopomofo has no case.  ``_polish_romaji``
    still runs to convert CJK punctuation (。 → ., ， → ,) and tidy
    whitespace before closing punctuation.
    """
    return _make_mandarin_romanizer(variant, 'BOPOMOFO', ' ', capitalize=False)


_shared_ja_tagger = None
_shared_ja_tagger_tried = False
# Guards the shared tagger.  RLock so a nested borrow on one thread can't
# self-deadlock; different threads still serialize, which is the point.
_ja_tagger_lock = threading.RLock()


@contextlib.contextmanager
def borrow_ja_tagger():
    """Borrow the process-wide MeCab tagger for the duration of the block.

    HOLD IT UNTIL EVERY FIELD YOU NEED IS COPIED OUT.  MeCab is not reentrant
    and fugashi Nodes are VIEWS over the tagger's lattice — `.surface` is
    copied eagerly but `.feature` is parsed lazily from lattice memory, so
    reading it after another thread re-parses yields THAT parse's data.  It is
    therefore not enough to lock around `tagger(text)`; the materialization
    loop must be inside the block too.

    Every API route is a sync `def`, so FastAPI runs it in anyio's ~40-thread
    pool: this is genuinely concurrent.  Measured on the unlocked code, 20 of
    6000 concurrent parses were corrupted (今日 read as おみな instead of きょう) —
    and a wrong reading doesn't just render, it is written into the shared
    Postgres result cache and served to everyone until an ENGINE_VERSIONS bump.

    Cost is negligible: a per-line parse is sub-millisecond and the worker is
    GIL-bound anyway, so serializing these is far cheaper than one tagger per
    thread would be in RAM.
    """
    tagger = get_shared_ja_tagger()
    if tagger is None:
        yield None
        return
    with _ja_tagger_lock:
        yield tagger


def japanese_word_pieces(words) -> dict:
    """word → its pieces (ja_words.word_pieces) for the *words* that are
    compounds.  {} when MeCab isn't installed."""
    out = {}
    with borrow_ja_tagger() as tagger:
        if tagger is None:
            return out
        for word in words:
            pieces = ja_words.word_pieces([ja_words.read_morph(m) for m in tagger(word)])
            if pieces:
                out[word] = pieces
    return out


def get_shared_ja_tagger():
    """Lazily build ONE module-level fugashi (MeCab) Tagger, shared by the
    furigana/romaji pipeline and the grammar analyzer — MeCab is heavy (~tens of
    MB), so a single instance per process is worth it.  Returns None if
    fugashi/unidic-lite isn't installed (callers degrade gracefully)."""
    global _shared_ja_tagger, _shared_ja_tagger_tried
    if _shared_ja_tagger is not None:
        return _shared_ja_tagger
    if _shared_ja_tagger_tried:
        return None
    _shared_ja_tagger_tried = True
    try:
        import fugashi  # lazy import
        _shared_ja_tagger = fugashi.Tagger()
    except Exception:
        _shared_ja_tagger = None
    return _shared_ja_tagger


def _surface_offsets(text: str, surfaces: list) -> "list | None":
    """Start offset of each of *surfaces* in *text*, in order — or None.

    For re-inserting what a tokenizer consumed but never surfaced (MeCab
    reports inter-token whitespace only in fugashi's ``white_space``).  Every
    gap BEFORE a surface must be whitespace-only — anything else means the
    surfaces are not the text's own slices, and the caller must not guess at
    positions.  The tail after the last surface is unconstrained (MeCab stops
    reading at a NUL, so it can be real text)."""
    starts = []
    cur = 0
    for s in surfaces:
        pos = text.find(s, cur) if s else -1
        if pos < 0 or (pos > cur and not text[cur:pos].isspace()):
            return None
        starts.append(pos)
        cur = pos + len(s)
    return starts


# UniDic pos1 of the morphemes that INFLECT: a katakana run built on them may be
# a predicate written in katakana (ワカリマシタ, ダメダ) rather than a shredded
# unknown word (see _merge_katakana_fragments / _ja_katakana_run_is_predicate).
_JA_CONJUGATING_POS = frozenset({'動詞', '形容詞', '助動詞'})

# 助動詞 lemmas a predicate written IN KATAKANA actually inflects with — modern
# colloquial speech (the robot / foreigner / shouted stylization).  UniDic also
# carries the CLASSICAL auxiliaries (む, り, けり, べし …), and an unknown name's
# last syllable is exactly what gets misread as one: オサム → 押す + む, ヒマリ →
# 暇 + り.  (ず is here because UniDic lemmatizes the negative ん / ぬ to it:
# ワカラン → 分かる + ず.)
_JA_KATAKANA_AUX = frozenset({
    'た', 'だ', 'です', 'ます', 'ない', 'ず', 'れる', 'られる', 'せる', 'させる',
    'たい', 'う', 'よう', 'まい', 'らしい', 'てる', 'ちゃう', 'へん',
})
_JA_COPULA = frozenset({'だ', 'です'})
# What the copula attaches to: a noun-like head (ダメダ, ホントウダ, ソウデス,
# ハイデス) — and, for です only, an i-adjective or auxiliary (イイデス, ナイデス).
_JA_COPULA_HOSTS = frozenset({'名詞', '代名詞', '形状詞', '副詞', '感動詞'})
_JA_DESU_EXTRA_HOSTS = frozenset({'形容詞', '助動詞'})
# Verbs that attach straight to a noun: the light verb of a suru-noun (ゲットスル),
# incl. its honorific / humble forms (ゴメンナサイ = 御免 + 為さる, シツレイイタシマス).
_JA_LIGHT_VERBS = frozenset({'為る', '出来る', '為さる', '致す'})


def _ja_katakana_run_is_predicate(frags: list) -> bool:
    """Whether a katakana run MeCab split into ``frags`` — (pos1, pos2, lemma)
    per fragment — reads as one predicate: a head plus inflection each piece of
    which can GRAMMATICALLY follow the piece before it.

    Containing an inflecting morpheme is not enough: MeCab will read a name's
    last syllable as one, and the run then kept its first fragment's lemma — the
    wrong word.  ヒナタ → 雛 ("chick") + た, カナタ → 仮名 + た, イツキ → 何時 + 来る,
    ソノダ → 其の + だ, イケダ → 行く + だ.  Each has a piece that cannot attach where
    it sits: past た needs a predicate before it, never a noun / adverb /
    interjection; the copula follows a noun-like word, never a verb or 其の; a
    verb follows a noun only as the light verb of a suru-noun.  Real katakana
    predicates attach cleanly all the way — ワカリ|マシ|タ (verb, ます, た), ダメ|ダ
    (noun, copula), ソウ|デス|ネ (adverb, です, particle), ヨカッ|タ, イイ|デス."""
    if not any(p in _JA_CONJUGATING_POS for p, _, _ in frags):
        return False
    for k in range(1, len(frags)):
        pos1, _pos2, lemma = frags[k]
        if pos1 not in _JA_CONJUGATING_POS:
            continue                     # a particle / noun tail attaches anywhere
        prev_pos1, prev_pos2, _ = frags[k - 1]
        if pos1 == '助動詞':
            if lemma not in _JA_KATAKANA_AUX:
                return False
            if lemma in _JA_COPULA:
                ok = prev_pos1 in _JA_COPULA_HOSTS or (
                    lemma == 'です' and prev_pos1 in _JA_DESU_EXTRA_HOSTS)
            else:
                ok = prev_pos1 in _JA_CONJUGATING_POS
        elif pos1 == '動詞':
            ok = (prev_pos1 == '動詞'                                  # compound verb
                  or (prev_pos1 == '助詞' and prev_pos2 == '接続助詞')  # テ + イル
                  or (prev_pos1 == '名詞' and lemma in _JA_LIGHT_VERBS))
        else:  # 形容詞 after the head: negative ナイ on a verb / auxiliary / particle
            ok = prev_pos1 in ('動詞', '助動詞', '助詞')
        if not ok:
            return False
    return True


def _count_covering(morphs: list, start: int, length: int) -> int:
    """How many morphemes from *start* on make up *length* characters."""
    k = start
    while length > 0 and k < len(morphs):
        length -= len(morphs[k].surface)
        k += 1
    return k - start


def _make_japanese_pipeline():
    """Shared Japanese pipeline — one MeCab tagger instance, two consumers.

    Returns ``(resolve_spans, spans_to_romaji)`` where:

    resolve_spans(text: str) -> list[(str, str|None)]
        The shared core.  Extracts inline author annotations, strips ASS tags
        and both furigana conventions, runs MeCab (via fugashi) once, and
        merges readings with three-tier priority (inline > MeCab > passthrough).
        This IS the furigana function — same object, same output.

        Also computes romaji metadata (particle-は indices, verb-chain merge
        mask) stored in the closure and consumed by spans_to_romaji.

    spans_to_romaji(spans: list, long_vowel_mode: str) -> str
        Converts resolved spans to romaji.  Uses merge metadata from the
        paired resolve_spans call to join verb/auxiliary chains and convert
        particle は → wa.  Then converts via the deterministic
        _kana_to_romaji() lookup table.  The long_vowel_mode parameter is
        passed at call time (not baked into the closure) so the UI can toggle
        modes without recreating the pipeline.

    The single fugashi Tagger instance is captured in the closure and shared
    by resolve_spans.  spans_to_romaji never touches MeCab — it only
    consumes the output of resolve_spans.

    Imported lazily so users who never select a Japanese track are not affected
    by a missing fugashi/unidic-lite installation.
    """
    import fugashi  # lazy import (kept so a missing dep raises here as before)

    # Share the process-wide tagger with the grammar analyzer; fall back to a
    # fresh instance if the shared accessor somehow returns None.
    tagger = get_shared_ja_tagger() or fugashi.Tagger()

    # Closure state: merge metadata populated by resolve_spans, consumed by
    # spans_to_romaji.  Always read before the next resolve_spans overwrites.
    _romaji_meta = {'merge_mask': [], 'particle_ha': set()}

    def _kata_to_hira(text: str) -> str:
        """Convert katakana string to hiragana."""
        return ''.join(_normalize_kata_char(c) for c in text)

    def _is_katakana_token(text: str) -> bool:
        """True if text is entirely katakana (incl. chōon/middle dot)."""
        if not text:
            return False
        has_letter = False
        for c in text:
            cp = ord(c)
            if 0x30A1 <= cp <= 0x30F6:
                has_letter = True
            elif not (0x30A0 <= cp <= 0x30FF):
                return False
        return has_letter

    def _merge_katakana_fragments(tokens: list, breaks=frozenset()) -> list:
        """Merge adjacent katakana-only token fragments into single tokens.

        MeCab splits unknown katakana names (e.g. ミカサ → ミカ+サ).
        Re-joining consecutive katakana fragments restores the original name.
        Tokens are 5-tuples: (surface, kana, pos1, pos2, lemma).

        ``breaks`` holds the indices of tokens that source WHITESPACE precedes.
        A fragment never merges across one: "エレン ミカサ" is two names, and
        the merged span has to be a contiguous slice of the line for the
        annotation spans to reconstruct it (see resolve_spans Phase 4).

        LEMMA of a merged run: the fragments MeCab shreds an unknown word into
        are themselves real headwords — アルミン → アルミ ("aluminium") + ン (a
        particle), ミカサ → ミ (the honorific prefix 御) + カサ ("umbrella"),
        リヴァイ → リ + ヴァ + イ (symbols) — so inheriting the FIRST fragment's
        lemma made the word token look up the wrong word, and /define answered
        it with confidence (the extension tries the lemma before the surface).
        A re-joined unknown word's lemma is therefore the merged surface itself
        (a JMdict miss then gives an honest empty card).  The one exception is a
        PREDICATE written in katakana — ワカリマシタ (分かる+ます+た), ダメダ (駄目 +
        copula), ソウデスネ (そう+です+ね): a run containing a conjugating morpheme
        (verb / i-adjective / auxiliary) is a real inflection chain, and its
        head's dictionary form is the right lookup exactly as for the same word
        in kana or kanji, so it keeps the head lemma.  Containing an inflecting
        morpheme is not proof of a predicate, though: MeCab reads a name's last
        syllable as one too — ヒナタ → 雛 + past た, イツキ → 何時 + 来る — so the
        chain must also be one that GRAMMAR allows, each inflecting piece
        attaching to the piece before it (_ja_katakana_run_is_predicate).  The
        lemma feeds only the word tokens: the romaji merge rules read POS, and
        their one lemma check (ます/です) only looks at a token whose pos1 is 助動詞
        — a run this never re-lemmatizes — so the romaji line is unchanged.
        """
        if not tokens:
            return tokens
        merged = []
        i = 0
        while i < len(tokens):
            surface, kana, pos1, pos2, lemma = tokens[i]
            if _is_katakana_token(surface):
                group_s = [surface]
                group_k = [kana if kana else surface]
                group_f = [(pos1, pos2, lemma)]
                j = i + 1
                while j < len(tokens) and j not in breaks:
                    ns, nk, np1, np2, nl = tokens[j]
                    if _is_katakana_token(ns):
                        group_s.append(ns)
                        group_k.append(nk if nk else ns)
                        group_f.append((np1, np2, nl))
                        j += 1
                    else:
                        break
                if len(group_s) > 1:
                    word = ''.join(group_s)
                    # A run headed by an auxiliary keeps its lemma: the romaji
                    # merge rules read an auxiliary's lemma (ます/です), and there
                    # is no head word to look up in such a misparse anyway.
                    keep = pos1 == '助動詞' or _ja_katakana_run_is_predicate(group_f)
                    merged.append((word, ''.join(group_k), pos1, pos2,
                                   lemma if keep else word))
                else:
                    merged.append(tokens[i])
                i = j
            else:
                merged.append(tokens[i])
                i += 1
        return merged

    def _should_merge_for_romaji(kana, pos1, pos2, next_surface, next_pos1, next_pos2, next_lemma):
        """Whether current token should merge with next in romaji output.

        Merges verb/auxiliary chains into single phonological words so that
        sokuon (っ) gemination, te-form auxiliaries, and tense suffixes
        produce natural romaji (e.g. 'sareteita' not 'sa re te i ta').

        Keeps noun+verb boundaries and subsidiary verb boundaries separate
        for readability (e.g. 'shihai sareteita' not 'shihaisareteita',
        'kaette kita' not 'kaettekita').
        """
        # Rule 0: a numeral ending in っ geminates into its counter (いっ+かい).
        if kana and kana[-1] == 'ッ' and pos2 == '数詞':
            return True
        # Rule 1: Auxiliary verb (た, だ, れる, etc.) after verb/aux/adj/suffix
        # or after conjunctive particle (て+た).
        # EXCEPTION: ます/です are sentence-enders — keep separate for readability
        # (e.g. 'kizuku deshō' not 'kizukudeshō', 'torikaesemasendeshita' → split).
        if next_pos1 == '助動詞':
            if next_lemma in ('ます', 'です'):
                return False
            if pos1 in ('動詞', '助動詞', '形容詞', '接尾辞'):
                return True
            if pos1 == '助詞' and pos2 == '接続助詞':
                return True
        # Rule 2: Conjunctive particle て/で ONLY after verb/aux/adj/suffix.
        # Other conjunctive particles (から, ば, etc.) stay separate.
        if next_pos1 == '助詞' and next_pos2 == '接続助詞':
            if next_surface in ('て', 'で'):
                if pos1 in ('動詞', '助動詞', '形容詞', '接尾辞'):
                    return True
        # Rule 3: Progressive いる after conjunctive particle (ている/ていた)
        # Only merge い or いる (progressive aspect marker), NOT き(くる),
        # くれ(くれる), いき(いく), おき(おく) etc.  MeCab sometimes produces
        # いる as a single token (決まっている) and sometimes splits い+た
        # (支配されていた) — handle both forms.
        if next_pos1 == '動詞' and next_pos2 == '非自立可能':
            if pos1 == '助詞' and pos2 == '接続助詞':
                if next_surface in ('い', 'いる'):
                    return True
        # Rule 4: Suffix merges BACKWARD — if next token is a suffix (接尾辞),
        # merge it onto the current token (e.g. 奴+ら → yatsura, 人+たち → hitotachi).
        # Old forward-chaining rule (suffix → verb/aux/particle) was wrong —
        # it caused 君+落ち着いて → "kun'ochitsuite".
        if next_pos1 == '接尾辞':
            return True
        # Rule 5: Supplementary symbol っ (standalone sokuon) merges with
        # whatever precedes it (e.g. 酒臭+っ → sake-shū')
        if next_pos1 == '補助記号' and next_pos2 == '一般':
            return True
        # Rule 6: Contracted nominalizer ん (only ん, not の) after verb chain
        if next_pos1 == '助詞' and next_pos2 == '準体助詞':
            if next_surface == 'ん':
                if pos1 in ('動詞', '助動詞'):
                    return True
        return False

    def resolve_spans(text: str) -> list:
        """Resolve text into (original, reading) span pairs.

        Three-tier sourcing:
          1. Author inline annotations (ground-truth, highest confidence)
          2. Pre-existing ASS furigana (handled at track level by caller)
          3. MeCab morpheme reading (generated fallback)

        Also populates _romaji_meta with merge mask and particle-は indices
        for the paired spans_to_romaji call.

        The spans TILE the cleaned line: ``''.join(s for s, _ in spans)`` is the
        ASS/furigana-stripped input, interior whitespace and newlines included
        (edge whitespace is dropped — see Phase 4).  MeCab never surfaces
        whitespace — fugashi only records it in ``white_space`` — so it comes
        back as plain LAYOUT spans (reading None) interleaved at its source
        position.  Every index-keyed consumer (merge mask, particle-は, token
        metadata, the speaker-markup detector, the word grouping) sees the same
        interleaved index space; see Phase 4.

        Over a speaker label only the AUTHOR's reading is shown (Phase 5).
        """
        if not text:
            _romaji_meta['merge_mask'] = []
            _romaji_meta['particle_ha'] = set()
            _romaji_meta['token_meta'] = []
            _romaji_meta['layout'] = frozenset()
            _romaji_meta['morphs'] = []
            _romaji_meta['markup_kana'] = {}
            return []
        # Tier 1: extract author annotations from the raw text (before stripping).
        inline_map = _extract_inline_furigana(text)
        clean = _strip_reverse_furigana(_strip_inline_furigana(_strip_ass(text)))
        # Phase 1: Extract structured tokens from MeCab.  Parse AND read every
        # field inside the borrow — fugashi's `.feature` is a lazy view over the
        # tagger's lattice, so materializing outside the lock races with any
        # other thread's parse (see borrow_ja_tagger).
        # Tokens are 5-tuples: (surface, kana, pos1, pos2, lemma)
        #
        # Speaker markup is parsed ON ITS OWN (_split_off_speaker_markup).  A
        # label is metadata, not part of the sentence, but MeCab reads the
        # line as one sentence and takes the word after "）" as a clause
        # continuation: （虎杖）は？ read は as the topic particle instead of
        # "huh?", （新田）ん？ as the nominalizer の, （武田）ある日 as the verb
        # 有る.  Parsed separately, the dialogue gets exactly the analysis it
        # has with no label — the same text the romaji line is built from (the
        # routes strip the markup first).  A line without markup is one parse,
        # as before.  Each segment's words are materialized before the next
        # parse (a new parse invalidates the previous Nodes).
        raw_morphs = []
        with borrow_ja_tagger() as shared:
            for segment in _split_off_speaker_markup(clean):
                words = (shared or tagger)(segment)
                # Copied to plain strings here, then corrected for context
                # (counters, 何, お母さん …) within the segment.
                raw_morphs.extend(ja_words.fix_readings(
                    [ja_words.read_morph(word) for word in words if word.surface]))
        raw_tokens = [(m.surface, m.kana, m.pos1, m.pos2, m.lemma) for m in raw_morphs]

        # Phase 2: Merge adjacent katakana fragments (fixes name splitting) —
        # but never across source whitespace (a gap before token j).
        raw_starts = _surface_offsets(clean, [t[0] for t in raw_tokens])
        breaks = frozenset() if raw_starts is None else frozenset(
            j for j in range(1, len(raw_tokens))
            if raw_starts[j] > raw_starts[j - 1] + len(raw_tokens[j - 1][0])
        )
        tokens = _merge_katakana_fragments(raw_tokens, breaks)
        # The full morpheme behind each token, for the word grouping; a merged
        # katakana run keeps its first fragment's with the run's surface + lemma.
        token_morphs = []
        k = 0
        for surface, kana, _pos1, _pos2, lemma in tokens:
            m = raw_morphs[k]
            if m.surface != surface:
                k += _count_covering(raw_morphs, k, len(surface)) - 1
                m = m._replace(surface=surface, kana=kana, lemma=lemma, orth_base='')
            token_morphs.append(m)
            k += 1

        # Phase 3: Build spans + compute romaji metadata
        result = []
        token_meta = []  # per-span (lemma, pos1) for word-level vocab tokens
        particle_ha = set()
        merge_mask = []
        author_read = set()  # spans whose reading is the author's (tier 1)

        for idx, (surface, kana, pos1, pos2, lemma) in enumerate(tokens):
            has_kanji = any(_is_cjk(c) for c in surface)

            if not has_kanji:
                # Track particle は for romaji wa conversion.
                # Guard against は？ interjection overcorrection: when は is
                # tagged as 助詞 but contextually an interjection (e.g. after
                # closing bracket/paren followed by ？), keep as 'ha'.
                if surface == 'は' and pos1 == '助詞':
                    is_interjection = False
                    # Check if preceded by closing bracket/paren
                    if idx > 0:
                        prev_s = tokens[idx - 1][0]
                        if prev_s and prev_s[-1] in '）)】」』〉》':
                            # Check if followed by ？ or nothing (sentence-final)
                            if idx + 1 < len(tokens):
                                next_s = tokens[idx + 1][0]
                                if next_s and next_s[0] in '？?':
                                    is_interjection = True
                            else:
                                is_interjection = True
                    if not is_interjection:
                        particle_ha.add(len(result))
                result.append((surface, None))
            elif surface in inline_map:
                author_read.add(len(result))
                result.append((surface, inline_map[surface]))   # tier 1: author wins
            else:
                # tier 3: MeCab reading (katakana → hiragana)
                if kana:
                    hira = _kata_to_hira(kana)
                    if hira != surface:
                        result.append((surface, hira))
                    else:
                        result.append((surface, None))
                else:
                    result.append((surface, None))

            # Per-span token metadata (dictionary lemma + POS) — appended once
            # per iteration so it stays 1:1 with `result`. Consumed by
            # build_word_tokens() for the /annotate `tokens` field; stashed in
            # the closure like merge_mask/particle_ha (VOCAB_LOOKUP.md Phase 0).
            token_meta.append((lemma or None, pos1 or ''))

            # Compute merge mask for romaji
            should_merge = False
            if idx + 1 < len(tokens):
                next_surface, _, next_pos1, next_pos2, next_lemma = tokens[idx + 1]
                should_merge = _should_merge_for_romaji(
                    kana, pos1, pos2, next_surface, next_pos1, next_pos2, next_lemma)
            merge_mask.append(should_merge)

        # Phase 4: Put back the text MeCab never surfaced.  Phases 1-3 run in
        # MORPHEME space exactly as before; this interleaves the source's
        # whitespace (and newlines) as plain LAYOUT spans, so the span list
        # tiles `clean`.  It is load-bearing for display, not cosmetic: the
        # extension renders the Top line FROM these spans (rawText is ignored
        # whenever spans exist), so a dropped "\n" fused every two-line cue, a
        # dropped " " fused embedded English ("Thankyouverymuchって言った"), and
        # the newline-anchored speaker-turn detector never saw the second
        # speaker's （名）.
        #
        # Every per-span side table is re-keyed into the interleaved index
        # space so its consumers stay aligned:
        #   * token_meta   — layout spans get (None, '') (no lemma, no POS), and
        #     token_morphs None;
        #   * particle_ha  — shifted to the は's new span index;
        #   * merge_mask   — a layout span inherits the mask of the morpheme
        #     BEFORE it, so it is TRANSPARENT to the verb-chain merge: MeCab
        #     analyses straight through whitespace (言っ|た is still one
        #     predicate), and the romaji line and the word grouping follow it;
        #   * layout       — the set of layout indices, which spans_to_romaji
        #     reads as empty kana (so the romaji line is exactly what it was:
        #     whitespace is layout, not pronunciation — a newline reads as the
        #     ordinary word gap, as on the Pinyin line) and _japanese_tokens
        #     keeps out of a word's surface/reading.
        # If the surfaces somehow don't tile `clean` in order, fall back to the
        # morpheme-only list rather than guess at positions.
        #
        # Only INTERIOR whitespace comes back.  Whitespace at the EDGES of the
        # line is dropped, as it always was: the routes strip the input
        # (normalize_text), so edge whitespace only ever reaches this point as
        # the remnant of content a stripper removed — an ASS override block or
        # \N (_strip_ass turns it into a space).  (Kanji （名）/（SFX） labels were
        # the big source until _strip_reverse_furigana learned to keep them.)
        # Rendered, such a remnant is a blank first row, a cue reduced to
        # whitespace becomes a span list the client renders as a BLANK cue
        # instead of falling back to rawText on [], and a trailing one stops a
        # whole-cue SFX marker from covering the cue.  So the spans tile `clean`
        # minus its MeCab-unsurfaced edge whitespace (MeCab-SURFACED whitespace,
        # e.g. an ideographic space 空白 token, is a morpheme like any other and
        # stays).  The tail after a NUL is real text, not a remnant, and is kept.
        layout = set()
        starts = _surface_offsets(clean, [s for s, _ in result])
        if starts is not None:
            spans_out, meta_out, mask_out, ha_out, author_out = [], [], [], set(), set()
            morphs_out = []
            cur = 0
            for k, pos in enumerate(starts):
                if pos > cur and k:  # interior gap (a leading one is dropped)
                    layout.add(len(spans_out))
                    spans_out.append((clean[cur:pos], None))
                    meta_out.append((None, ''))
                    morphs_out.append(None)
                    mask_out.append(merge_mask[k - 1])
                if k in particle_ha:
                    ha_out.add(len(spans_out))
                if k in author_read:
                    author_out.add(len(spans_out))
                spans_out.append(result[k])
                meta_out.append(token_meta[k])
                morphs_out.append(token_morphs[k])
                mask_out.append(merge_mask[k])
                cur = pos + len(result[k][0])
            tail = clean[cur:]
            if tail and not tail.isspace():
                # Everything after a NUL, where MeCab stops reading (trailing
                # whitespace-only remnants are dropped, see above).
                layout.add(len(spans_out))
                spans_out.append((tail, None))
                meta_out.append((None, ''))
                morphs_out.append(None)
                mask_out.append(False)
            result, token_meta, merge_mask, particle_ha = spans_out, meta_out, mask_out, ha_out
            author_read = author_out
            token_morphs = morphs_out

        # Phase 5: over a speaker label, only the AUTHOR's reading.  A kept
        # kanji label — （新田）, （伏黒）, （藤沼弟） — got MeCab's tier-3 furigana,
        # and a label is mostly a NAME, MeCab's weakest case: 新田 read しんでん
        # (Nitta), 伏黒 split into 伏[ふく]黒[くろ] (Fushiguro), 真人 しんじん
        # (Mahito) — shown over a main character's name on every line he speaks.
        # A wrong reading is worse than none, and a label is metadata (not a
        # clickable word), so its generated readings are dropped; an author
        # inline reading (（金田(かなだ)）) is ground truth and stays.  Exactly the
        # spans whose word tokens build_word_tokens drops as markup — a cue that
        # is NOTHING but markup is content (_ja_speaker_markup_span_indices),
        # so a whole-cue （足音） keeps its ruby.  DISPLAY only: the dropped kana
        # is kept aside for spans_to_romaji, so any romaji line that pronounces
        # the label (the desktop generator romanizes whole cues; a route line
        # can open on a bracket once the leading label is stripped) says what it
        # always said instead of spelling raw kanji.
        markup_kana = {}
        for i in _ja_speaker_markup_span_indices(result):
            surface, reading = result[i]
            if reading and i not in author_read:
                markup_kana[i] = reading
                result[i] = (surface, None)

        _romaji_meta['merge_mask'] = merge_mask
        _romaji_meta['particle_ha'] = particle_ha
        _romaji_meta['token_meta'] = token_meta
        _romaji_meta['layout'] = frozenset(layout)
        _romaji_meta['morphs'] = token_morphs
        _romaji_meta['markup_kana'] = markup_kana
        return result

    def spans_to_romaji(spans: list, long_vowel_mode: str = "macrons") -> str:
        """Convert resolved spans to romaji via the kana→romaji lookup table.

        Uses merge metadata from the paired resolve_spans call to:
        - Convert particle は to わ (→ "wa" instead of "ha")
        - Merge verb/auxiliary chains into single kana strings before
          romanization, so sokuon gemination works across morpheme boundaries
          (e.g. 決まっ+て → きまって → kimatte, not kima'+te)

        Token boundaries still produce spaces between independent words,
        preventing false long-vowel merges (e.g. に+行く → "ni iku" not "nīku").
        """
        if not spans:
            return ''
        merge_mask = _romaji_meta.get('merge_mask', [])
        particle_ha = _romaji_meta.get('particle_ha', set())
        layout = _romaji_meta.get('layout', frozenset())
        # Readings resolve_spans hid from a label's display (Phase 5) — still
        # the label's pronunciation.
        markup_kana = _romaji_meta.get('markup_kana', {})

        # Build kana tokens, applying particle は → わ.  Layout spans (source
        # whitespace resolve_spans interleaved) contribute NOTHING: an empty
        # entry vanishes inside a merged chain (言っ|\n|た → "itta") and is
        # dropped by the join below when it stands alone — so the romaji line
        # is exactly the morpheme-only line, with the usual one-space word gap.
        kana_tokens = []
        for i, (orig, reading) in enumerate(spans):
            if i in layout:
                kana_tokens.append('')
            elif i in particle_ha:
                kana_tokens.append('わ')
            else:
                kana_tokens.append(reading or markup_kana.get(i) or orig)

        # Merge tokens according to merge mask (verb/auxiliary chains)
        merged = []
        i = 0
        while i < len(kana_tokens):
            group = [kana_tokens[i]]
            while i < len(merge_mask) and merge_mask[i]:
                i += 1
                if i < len(kana_tokens):
                    group.append(kana_tokens[i])
            merged.append(''.join(group))
            i += 1

        # Convert merged kana groups to romaji
        romaji_parts = [_kana_to_romaji(k, long_vowel_mode) for k in merged]
        raw = ' '.join(p for p in romaji_parts if p.strip())
        return _polish_romaji(_clean_speaker_labels(raw), capitalize=True)

    # Expose the per-span token metadata from the LAST resolve_spans call as a
    # function attribute — non-breaking for the (resolve_spans, spans_to_romaji)
    # callers, read by build_word_tokens() right after it calls resolve_spans.
    resolve_spans._loom_ja_meta = lambda: {
        'token_meta': _romaji_meta.get('token_meta', []),     # per-span (lemma, pos1)
        'merge_mask': _romaji_meta.get('merge_mask', []),     # merge span i with i+1?
        'particle_ha': _romaji_meta.get('particle_ha', set()),  # spans where は is pronounced わ
        'layout': _romaji_meta.get('layout', frozenset()),    # source-whitespace spans
        'morphs': _romaji_meta.get('morphs', []),             # per-span Morph, None at layout
    }

    return resolve_spans, spans_to_romaji


def get_hiragana(lang_code: str, text: str) -> str:
    """Return space-joined hiragana readings for *text* if *lang_code* is Japanese.

    This is a debug/probe helper that exposes the furigana data path
    (MeCab katakana readings converted to hiragana) without touching the
    Romanized layer.

    NOTE: This function creates its own fugashi Tagger on every call.
    That is acceptable for the debug probe (called once per UI rerun on a
    single line of text), but it must NOT be used in the hot path
    (e.g. inside generate_ass_file()).  If furigana generation ever moves into
    the hot path, share the single Tagger instance from _make_japanese_pipeline().

    Returns an empty string for non-Japanese lang_codes or empty text.
    """
    primary = (lang_code or "").lower().split("-")[0].split("_")[0]
    if primary != "ja" or not text:
        return ''
    import fugashi  # lazy import
    tagger = fugashi.Tagger()
    clean = _strip_inline_furigana(_strip_ass(text))
    words = tagger(clean)
    parts = []
    for word in words:
        kana = None
        try:
            kana = word.feature.kana
            if kana is None or kana == '*':
                kana = None
        except (AttributeError, IndexError):
            pass
        if kana:
            parts.append(''.join(_normalize_kata_char(c) for c in kana))
        else:
            parts.append(word.surface)
    return ' '.join(p for p in parts if p)


def detect_preexisting_furigana(source) -> tuple:
    """Heuristic: detect whether *source* already contains inline furigana.

    Parameters
    ----------
    source : str | pysubs2.SSAFile
        Either an absolute path to a subtitle file (.ass/.srt/…) or an already-
        loaded pysubs2 SSAFile object.

    Returns
    -------
    (found: bool, detail: str)
        found  — True if inline furigana annotations were detected.
        detail — Human-readable description of what was found, or "none" if not.

    Detection heuristic
    -------------------
    Scans up to the first 50 dialogue events.  For each event that contains a
    \\pos() tag, we check whether the stripped text is kana-only.  If two or
    more such events share a timestamp with a non-kana event at the same start
    time, the track almost certainly uses pre-positioned furigana in the ASS
    fansub style.

    This heuristic has false-positive rate near zero on real subtitle tracks
    because: (a) \\pos() is rare outside fansub effect layers, and (b) kana-only
    \\pos()-tagged events co-occurring with kanji events at the same timestamp is
    a very specific signature.  False negatives are possible for unusually
    formatted tracks.
    """
    import pysubs2

    if isinstance(source, str):
        try:
            subs = pysubs2.load(source)
        except Exception:
            return (False, "could not load file")
    else:
        subs = source

    events = [e for e in subs if e.type == 'Dialogue'][:50]

    # Build a map: start_time -> list of stripped texts
    from collections import defaultdict
    by_start: dict = defaultdict(list)
    pos_kana_starts = set()

    for event in events:
        stripped = _strip_ass(event.text).strip()
        by_start[event.start].append(stripped)
        if _POS_TAG_RE.search(event.text) and _KANA_ONLY_RE.match(stripped):
            pos_kana_starts.add(event.start)

    # Check if any \pos()+kana-only event shares a timestamp with a non-kana event
    for start in pos_kana_starts:
        siblings = by_start[start]
        has_non_kana = any(not _KANA_ONLY_RE.match(s) for s in siblings if s)
        if has_non_kana:
            return (True, f"\\pos()+kana furigana pattern detected at {len(pos_kana_starts)} timestamp(s)")

    return (False, "none")


def _is_cjk(char: str) -> bool:
    """Return True if *char* is a CJK unified ideograph (kanji / hanzi).

    Covers BMP CJK Unified Ideographs (U+4E00–U+9FFF) and CJK Extension A
    (U+3400–U+4DBF).  Extension B–F (supplementary planes) are excluded —
    they are rarely used in modern Japanese subtitles.
    """
    cp = ord(char)
    return 0x4e00 <= cp <= 0x9fff or 0x3400 <= cp <= 0x4dbf


def _make_chinese_annotation_func(variant: str = None):
    """Return a Chinese per-character Pinyin annotation span producer.

    Each CJK character is paired with its tone-marked pinyin reading IN WORD
    CONTEXT — 银行 → (银, yín) (行, háng), 睡觉 → (睡, shuì) (觉, jiào) —
    the same syllable the Pinyin line gives that character (both come from
    _mandarin_readings).  Looking each character up alone, as this used to,
    gave every polyphone pypinyin's default reading whatever word it was in
    (银行 yín xíng, 重庆 zhòng, 音乐 lè, 便宜 biàn yí).  Non-CJK characters
    (punctuation, numerals, Latin, whitespace) pass through with
    reading=None — they need no annotation.

    ``variant="zh-Hant"`` reads Traditional text through the Simplified bridge
    (see _mandarin_readings); anything else reads the text as-is.  The span
    structure is one span per character of the ASS-stripped text, exactly as
    before — the client groups words by span index.

    pypinyin/jieba are imported lazily so users who never select a Chinese
    track are not affected by a missing installation.

    The returned callable has the signature::

        get_spans(text: str) -> list[(str, str | None)]
    """
    return _make_mandarin_annotation_func(variant, 'TONE')


def _make_zhuyin_annotation_func(variant: str = None):
    """Return a Chinese per-character Zhuyin (Bopomofo) annotation span producer.

    Identical structure to _make_chinese_annotation_func() but uses
    pypinyin's Style.BOPOMOFO output (e.g. ㄋㄧˇ instead of nǐ) — the same
    context-aware syllable the Zhuyin line gives each character.
    Opt-in via phonetic_system="zhuyin" for any Mandarin variant;
    Traditional Chinese defaults to Pinyin.
    """
    return _make_mandarin_annotation_func(variant, 'BOPOMOFO')


def _make_mandarin_annotation_func(variant, style_name: str):
    """Shared body of the Pinyin and Zhuyin annotators: one (char, reading)
    span per character of the ASS-stripped text, the reading taken verbatim
    from _mandarin_readings (None for anything but a CJK ideograph)."""
    from pypinyin import Style  # lazy import
    import jieba  # noqa: F401 — lazy import; fail at construction, like the romanizer

    style = getattr(Style, style_name)
    traditional = variant == 'zh-Hant'
    if traditional:
        _get_t2s()  # build the bridge now: a missing opencc fails here

    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _strip_ass(text)
        _words, readings = _mandarin_readings(clean, traditional=traditional, style=style)
        return list(zip(clean, readings))

    return get_spans


# Regex to split word-level Jyutping into per-syllable components.
# Jyutping format: lowercase letters followed by a tone number 1-6.
# e.g. "hoeng1gong2jan4" → ["hoeng1", "gong2", "jan4"]
_JP_SYLLABLE_RE = re.compile(r'[a-z]+[1-6]')


def _is_han(char: str) -> bool:
    """True for a CJK unified/compatibility ideograph, INCLUDING the
    supplementary-plane extensions (unlike _is_cjk): written Cantonese uses
    Ext-B characters (𠵱, 𨋢, 𡃁…) that pycantonese does read."""
    cp = ord(char)
    return (0x4e00 <= cp <= 0x9fff or 0x3400 <= cp <= 0x4dbf
            or 0xf900 <= cp <= 0xfaff or 0x20000 <= cp <= 0x323af)


def _jyutping_pairs(clean: str) -> tuple:
    """pycantonese's (word, jyutping) pairs for *clean*, made version-proof and
    re-aligned onto the source text.  Returns ``(pairs, owner, rank)``.

    Prod pins pycantonese 5.0.0 while 3.4 is what a dev env resolves, and the
    two segment + format differently in ways that silently changed the live
    Jyutping line.  Everything is fixed HERE so the annotator and the
    romanizer can't drift apart:

    1. Intra-word spaces.  5.0 SPACE-SEPARATES the syllables inside a word —
       ('香港人', 'hoeng1 gong2 jan4') — where 3.4 glued them
       ('hoeng1gong2jan4').  The romanization line joins parts with ' ', so
       under 5.0 it lost its word grouping ("hoeng1 gong2 jan4" instead of the
       intended Pinyin-like "hoeng1gong2jan4").  Each pair's Jyutping is
       normalized to the glued form; the per-character syllable split
       (_JP_SYLLABLE_RE) reads both shapes identically.

    2. Whitespace.  pycantonese NEVER sees any: it is called once per maximal
       non-whitespace run.  Given whitespace, 3.4 drops spaces and newlines,
       and 5.0 drops ASCII spaces but GLUES a U+3000 / tab / NBSP / "\r" onto
       the neighbouring hanzi as one unreadable word — ('好　', None),
       ('大文　你', None) — so the characters beside it lost their readings and
       raw hanzi leaked into the romanization line.  Both versions also joined
       words ACROSS a dropped space ("一 二 三" → '一二三').  Per-run calls make
       source whitespace a hard word boundary under both (the Pinyin line's
       contract).  A whitespace-free line is ONE run, i.e. the exact call it
       always was.

    3. Glued symbols.  5.0's segmenter does the same gluing with symbols it has
       no reading for — ♪ (every lyric line), the name interpunct in 哈利·波特,
       ⋯⋯, 』, ／, 〜, @: ('♪我愛', None), ('哈利·波特', None) — and its
       lookup then fails for the whole word (one unknown character voids it).
       3.4 splits those symbols off.  An unreadable word that mixes hanzi with
       non-hanzi is split back into hanzi / non-hanzi runs and the hanzi runs
       are converted on their own.  3.4 never produces such a word, so it is
       untouched; nor is an all-hanzi unknown word or a Latin/digit token.

    The pairs are then aligned onto `clean` with a cursor that may skip only
    whitespace, because the spans must TILE the line: the extension renders the
    Top line from them, and _chinese_tokens — which needs one span per
    character — bailed on a mismatch, so ANY Jyutping line containing a space
    or newline had ZERO clickable words.

    ``owner[i]`` is the index into ``pairs`` of the word covering source char
    i, or -1 for whitespace; ``rank[i]`` is char i's position inside its word.
    ``owner`` is None when the pairs are not the line's own characters in order
    (nothing observed does this — a defensive fallback so the callers keep the
    raw pairs rather than guess at positions)."""
    import pycantonese  # lazy import

    to_jyutping = pycantonese.characters_to_jyutping

    def unglue(word: str) -> list:
        han = [_is_han(ch) for ch in word]
        if all(han) or not any(han):
            return [(word, None)]
        out = []
        k = 0
        while k < len(word):
            j = k
            while j < len(word) and han[j] == han[k]:
                j += 1
            piece = word[k:j]
            out.extend(to_jyutping(piece) if han[k] else [(piece, None)])
            k = j
        return out

    raw = []
    for m in re.finditer(r'\S+', clean):
        for word, jp in to_jyutping(m.group()):
            if not word:
                continue
            if jp is None and len(word) > 1:
                raw.extend(unglue(word))
            else:
                raw.append((word, jp))
    pairs = [(word, "".join(jp.split()) if jp else jp) for word, jp in raw if word]
    n = len(clean)
    owner = [-1] * n
    rank = [0] * n
    cur = 0
    for w, (word, _jp) in enumerate(pairs):
        for r, ch in enumerate(word):
            while cur < n and clean[cur] != ch and clean[cur].isspace():
                cur += 1
            if cur >= n or clean[cur] != ch:
                return pairs, None, None
            owner[cur] = w
            rank[cur] = r
            cur += 1
    if clean[cur:].strip():
        return pairs, None, None
    return pairs, owner, rank


def _make_jyutping_annotation_func():
    """Return a Cantonese per-character Jyutping annotation span producer.

    Uses pycantonese's characters_to_jyutping() which returns word-level
    pairs like [('香港人', 'hoeng1gong2jan4')].  The syllable regex splits
    word-level Jyutping into per-character syllables when the syllable count
    matches the character count (1:1).  Falls back to keeping the whole
    word as one unit when the split doesn't match.

    Non-CJK characters pass through with reading=None, and so does source
    whitespace — the spans tile the line (see _jyutping_pairs), one span per
    character except the whole-word fallback.
    """
    import pycantonese  # noqa: F401 — lazy import; a missing dep fails here, as before

    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _strip_ass(text)
        pairs, owner, rank = _jyutping_pairs(clean)
        spans = []
        if owner is None:
            # Unalignable output (defensive) — the raw pairs, as before.
            for word, jyutping in pairs:
                syllables = _JP_SYLLABLE_RE.findall(jyutping) if jyutping else []
                if jyutping is None:
                    spans.extend((char, None) for char in word)
                elif len(syllables) == len(word):
                    spans.extend(zip(word, syllables))
                else:
                    spans.append((word, jyutping))
            return spans
        i, n = 0, len(clean)
        while i < n:
            w = owner[i]
            if w < 0:
                spans.append((clean[i], None))  # source whitespace, verbatim
                i += 1
                continue
            word, jyutping = pairs[w]
            syllables = _JP_SYLLABLE_RE.findall(jyutping) if jyutping else []
            if jyutping is None:
                # Non-CJK or unrecognized — pass through character by character
                spans.append((clean[i], None))
                i += 1
            elif len(syllables) == len(word):
                # Word-level Jyutping split into per-character syllables
                spans.append((clean[i], syllables[rank[i]]))
                i += 1
            else:
                # Fallback: keep as one unit (rare — mismatch between char count
                # and syllable count indicates a compound or segmentation edge
                # case).  A word never straddles whitespace (pycantonese only
                # ever sees whitespace-free runs), so it is contiguous here.
                spans.append((word, jyutping))
                i += len(word)
        return spans

    return get_spans


def _make_jyutping_romanizer():
    """Return a Cantonese Jyutping block romanizer for the Romanized layer.

    Similar to _make_pinyin_romanizer() but uses pycantonese.  Produces
    space-separated Jyutping output suitable for display as a single
    Romanized text line: syllables of one word glued, words separated
    (under both pycantonese 3.4 and 5.0 — see _jyutping_pairs).  Source
    whitespace and newlines are word gaps, exactly as on the Pinyin line.
    """
    import pycantonese  # noqa: F401 — lazy import; a missing dep fails here, as before

    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _strip_ass(text)
        pairs, owner, _rank = _jyutping_pairs(clean)
        parts = []
        if owner is None:
            # Unalignable output (defensive) — the raw pairs, as before.
            for word, jyutping in pairs:
                if jyutping:
                    parts.append(jyutping)
                elif word.strip():
                    parts.append(word)
            return _polish_romaji(' '.join(parts), capitalize=True)
        i, n = 0, len(clean)
        while i < n:
            w = owner[i]
            if w < 0:
                i += 1  # source whitespace = a word gap
                continue
            word, jyutping = pairs[w]
            j = i + len(word)  # contiguous: a word never straddles whitespace
            if jyutping:
                parts.append(jyutping)
            elif word.strip():
                parts.append(word)
            i = j
        return _polish_romaji(' '.join(parts), capitalize=True)

    return romanize


# BCP-47 primary subtags for Cyrillic-script languages supported by cyrtranslit.
# Maps BCP-47 primary subtag → cyrtranslit language code.
_CYRILLIC_LANG_CODES = {
    "ru": "ru",   # Russian
    "uk": "ua",   # Ukrainian (cyrtranslit uses 'ua')
    "be": "by",   # Belarusian (cyrtranslit uses 'by')
    "sr": "sr",   # Serbian
    "bg": "bg",   # Bulgarian
    "mk": "mk",   # Macedonian
    "mn": "mn",   # Mongolian
}


def _make_korean_romanizer():
    """Return a Korean Revised Romanization block romanizer.

    Uses app.korean_rr (standalone MIT implementation).
    """
    from .korean_rr import romanize as _kr_romanize

    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _strip_ass(text)
        return _polish_romaji(_kr_romanize(clean), capitalize=True)

    return romanize


def _make_korean_annotation_func():
    """Return a Korean per-syllable annotation span producer.

    Each Hangul syllable block (가–힣) gets its own ruby annotation with
    its individual Revised Romanization reading, matching how Mandarin
    gives each 汉字 its own pinyin ruby.

    Non-Hangul characters (punctuation, Latin, numbers, spaces) pass
    through with ``reading=None``.

    Per-syllable romanization uses ``romanize_syllable()`` from
    app.korean_rr on each syllable independently.  This loses some
    inter-syllable phonological rules (liaison 연음, tensification
    경음화, nasalization 비음화), but shows the base reading of each
    character — which is more useful for character-level lookup.  The
    romanization *line* (block text from ``_make_korean_romanizer``)
    uses full-word romanization and captures those rules correctly.
    """
    from .korean_rr import romanize_syllable

    def _is_hangul_syllable(c: str) -> bool:
        return '\uAC00' <= c <= '\uD7AF'

    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _strip_ass(text)
        spans = []
        for char in clean:
            if _is_hangul_syllable(char):
                rom = romanize_syllable(char)
                spans.append((char, rom if rom else None))
            else:
                spans.append((char, None))
        return spans

    return get_spans


def _make_cyrillic_romanizer(primary: str):
    """Return a Cyrillic→Latin transliteration function for *primary* subtag.

    Uses cyrtranslit with the correct lang code mapping (BCP-47 → cyrtranslit).
    """
    import cyrtranslit

    cyr_code = _CYRILLIC_LANG_CODES[primary]

    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _strip_ass(text)
        # capitalize=False: cyrtranslit preserves source case.  Respecting
        # the source distinguishes sentence-initial lines from continuation
        # lines — our sentence-start heuristic cannot.
        return _polish_romaji(cyrtranslit.to_latin(clean, cyr_code),
                              capitalize=False)

    return romanize


def _make_cyrillic_annotation_func(primary: str):
    """Return a Cyrillic per-word annotation span producer.

    Words are space-delimited.  Each word containing Cyrillic characters is
    transliterated to Latin via cyrtranslit.  Non-Cyrillic words (Latin,
    numerals, punctuation) pass through with reading=None.
    """
    import cyrtranslit

    cyr_code = _CYRILLIC_LANG_CODES[primary]

    def _has_cyrillic(word: str) -> bool:
        return any('\u0400' <= c <= '\u04FF' for c in word)

    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _strip_ass(text)
        spans = []
        parts = clean.split(' ')
        for i, word in enumerate(parts):
            if word:
                if _has_cyrillic(word):
                    lat = cyrtranslit.to_latin(word, cyr_code)
                    spans.append((word, lat))
                else:
                    spans.append((word, None))
            if i < len(parts) - 1:
                spans.append((' ', None))
        return spans

    return get_spans


# ---------------------------------------------------------------------------
# R5-2: Indic scripts (Devanagari, Bengali, Tamil, Telugu, Gujarati, Gurmukhi)
# ---------------------------------------------------------------------------
#
# Block-level romanization via aksharamukha.  Aksharamukha is preferred over
# indic-transliteration/sanscript because sanscript gives phonologically
# distorted output for Tamil ("vaṇakkam" → "vaṇaghghaṃ") — it treats the
# Tamil script as a subset of Sanskrit phonology and maps conflated
# consonant sounds to their voiced-aspirate Sanskrit equivalents. Aksharamukha
# produces the conventional transliteration that learners recognize.
#
# IAST is the default target: diacritic-rich (ā, ī, ṇ, ś, ṃ) but
# immediately readable.  ISO 15919 is a supported alternative scholarly
# scheme; we could expose it as a phonetic_system override later.
#
# The Devanagari danda (।) and double danda (॥) — sentence and verse
# terminators — are converted automatically by aksharamukha to "." and "..".

# BCP-47 primary subtag → aksharamukha source-script name.
# Each Indic script maps 1:1 to one BCP-47 language in R5-2's scope;
# multi-language scripts (Devanagari for Sanskrit/Marathi/Nepali) are
# deferred — when added, they'll share this romanizer factory.
_INDIC_SCRIPTS = {
    "hi": "Devanagari",   # Hindi
    "bn": "Bengali",      # Bengali / Bangla
    "ta": "Tamil",
    "te": "Telugu",
    "gu": "Gujarati",
    "pa": "Gurmukhi",     # Punjabi
}


def _make_indic_romanizer(primary: str):
    """Return an Indic-script → IAST block romanizer.

    Uses aksharamukha.transliterate.process() under the hood.  The
    script-name argument is looked up in _INDIC_SCRIPTS.  The tail runs
    through _polish_romaji(capitalize=True) so sentence-initial letters
    are uppercased and fullwidth punctuation (rare in these scripts) is
    normalized.
    """
    from aksharamukha import transliterate as _akt  # lazy import
    source_script = _INDIC_SCRIPTS[primary]

    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _strip_ass(text)
        out = _akt.process(source_script, "IAST", clean)
        return _polish_romaji(out or '', capitalize=True)

    return romanize


# ---------------------------------------------------------------------------
# R5-3: Brahmic per-akshara annotation (Hindi, Bengali, Tamil, Telugu,
# Gujarati, Punjabi)
# ---------------------------------------------------------------------------
#
# An akshara is the reading unit in Brahmic scripts — a consonant cluster
# (one or more consonants joined by virama) plus an optional attached
# vowel sign (matra) and modifiers (anusvara, visarga, candrabindu, nukta).
# Examples:
#   नमस्ते   (hi)  →  [न, म, स्ते]     (na, ma, ste)
#   क्या     (hi)  →  [क्या]           (kyā — single conjunct akshara)
#   নমস্কার  (bn)  →  [ন, ম, স্কা, র]  (na, ma, skā, ra)
#   வணக்கம்  (ta)  →  [வ, ண, க்க, ம்]  (va, ṇa, kka, m)
#
# Each akshara becomes one ruby span; its IAST reading is produced by
# aksharamukha on that single akshara (not the whole text) so ruby
# placement and reading boundaries line up.
#
# All six Brahmic scripts share the same block layout by offset from
# their block base codepoint:
#     offset 0x01–0x03  signs (anusvara, visarga, candrabindu)  [extender]
#     offset 0x05–0x14  independent vowels                      [starter]
#     offset 0x15–0x39  consonants                              [starter]
#     offset 0x3C       nukta                                   [extender]
#     offset 0x3E–0x4C  vowel signs (matras)                    [extender]
#     offset 0x4D       virama / halant                         [halant]
#     offset 0x51–0x57  accents                                 [extender]
#     offset 0x58–0x5F  additional consonants                   [starter]
#     offset 0x60–0x61  vocalic RR, LL (independent)            [starter]
#     offset 0x62–0x63  vocalic L, LL matras                    [extender]
#
# Script-specific extras (Devanagari OM at 0x0950, extended ranges
# 0x0972–0x097F, Bengali Khanda Ta at 0x09CE etc.) are handled
# conservatively — they either fall into an approximate class via the
# table above (close enough for reading purposes) or flow through as
# 'other' passthrough with no ruby annotation.  Breakdown is
# "degraded, not broken" for edge chars.

from dataclasses import dataclass as _brahmic_dataclass


@_brahmic_dataclass(frozen=True)
class _BrahmicBlock:
    """Metadata for a single Brahmic script block.

    The block base codepoint + a shared offset pattern gives us a
    unified akshara splitter across all six scripts in R5 scope.
    ``name`` is aksharamukha's source-script parameter name.
    """

    name: str
    base: int

    @property
    def virama(self) -> int:
        return self.base + 0x4D


_BRAHMIC_BLOCKS: dict[str, _BrahmicBlock] = {
    "hi": _BrahmicBlock("Devanagari", 0x0900),
    "bn": _BrahmicBlock("Bengali",    0x0980),
    "pa": _BrahmicBlock("Gurmukhi",   0x0A00),
    "gu": _BrahmicBlock("Gujarati",   0x0A80),
    "ta": _BrahmicBlock("Tamil",      0x0B80),
    "te": _BrahmicBlock("Telugu",     0x0C00),
}


def _classify_brahmic(cp: int, block: _BrahmicBlock) -> str:
    """Classify *cp* relative to *block* as 'starter', 'extender',
    'halant', or 'other'.  Uses block-relative offsets so the same
    logic works for all six Brahmic scripts."""
    if cp == block.virama:
        return "halant"
    off = cp - block.base
    if off < 0 or off > 0x7F:
        return "other"
    # Signs: anusvara, visarga, candrabindu
    if 0x01 <= off <= 0x03:
        return "extender"
    # Independent vowels (sparse in some scripts — gaps fall into 'other')
    if 0x05 <= off <= 0x14:
        return "starter"
    # Consonants
    if 0x15 <= off <= 0x39:
        return "starter"
    # Nukta
    if off == 0x3C:
        return "extender"
    # Matras (vowel signs)
    if 0x3E <= off <= 0x4C:
        return "extender"
    # Extended matras — includes Devanagari prishthamatra / awadhi matra.
    # Bengali's 0x09CE (Khanda Ta, offset 0x4E) is a standalone letter
    # form; classifying as extender means it sticks to its neighbor
    # akshara rather than standing alone — acceptable for reading, but
    # a Bengali linguistics-grade tool would want to special-case it.
    if 0x4E <= off <= 0x4F:
        return "extender"
    # OM sign — appears at different offsets per script (Devanagari 0x50,
    # Telugu 0x50, Gujarati 0x50, Tamil 0x50).  Treat as starter so it
    # gets its own annotation span when present.
    if off == 0x50:
        return "starter"
    # Accents: udatta, anudatta, stress, other
    if 0x51 <= off <= 0x57:
        return "extender"
    # Additional consonants (nukta-combined forms)
    if 0x58 <= off <= 0x5F:
        return "starter"
    # Vocalic RR, LL independent vowels
    if 0x60 <= off <= 0x61:
        return "starter"
    # Vocalic matras
    if 0x62 <= off <= 0x63:
        return "extender"
    # 0x64–0x7F: punctuation (danda at 0x64), digits (0x66–0x6F), and
    # script-specific letters (Devanagari extended range 0x72–0x7F).
    # Flow as 'other' — annotation unavailable but block romanization
    # still covers these via aksharamukha's block-level transliteration.
    return "other"


def _split_brahmic_aksharas(text: str, block: _BrahmicBlock) -> list:
    """Split *text* into (segment, is_akshara) spans for the given Brahmic
    *block*.  Aksharas become (akshara_str, True).  Non-Brahmic characters
    (Latin, digit, punctuation, whitespace) and out-of-block Brahmic chars
    become single (char, False) spans for downstream passthrough.
    """
    result: list = []
    current = ""
    prev_was_halant = False

    for ch in text:
        cls = _classify_brahmic(ord(ch), block)
        if cls == "starter":
            if current and prev_was_halant:
                # Conjunct: this starter attaches to the previous akshara
                # via the trailing virama.
                current += ch
                prev_was_halant = False
            else:
                if current:
                    result.append((current, True))
                current = ch
                prev_was_halant = False
        elif cls == "extender":
            if current:
                current += ch
            else:
                # Orphaned combining mark — degenerate text, pass through.
                result.append((ch, False))
            prev_was_halant = False
        elif cls == "halant":
            if current:
                current += ch
                prev_was_halant = True
            else:
                # Orphaned virama — degenerate text, pass through.
                result.append((ch, False))
                prev_was_halant = False
        else:  # 'other'
            if current:
                result.append((current, True))
                current = ""
            result.append((ch, False))
            prev_was_halant = False

    if current:
        result.append((current, True))
    return result


def _make_brahmic_annotation_func(primary: str):
    """Return a per-akshara annotation span producer for the given
    Brahmic-script language (``hi``/``bn``/``ta``/``te``/``gu``/``pa``).

    Each akshara gets its IAST reading produced by aksharamukha on that
    akshara alone.  Non-script characters (Latin loanwords, spaces,
    punctuation, digits) pass through with reading=None.
    """
    from aksharamukha import transliterate as _akt  # lazy import
    block = _BRAHMIC_BLOCKS[primary]

    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _strip_ass(text)
        segments = _split_brahmic_aksharas(clean, block)
        spans = []
        for segment, is_akshara in segments:
            if is_akshara:
                reading = _akt.process(block.name, "IAST", segment)
                spans.append((segment, reading if reading else None))
            else:
                spans.append((segment, None))
        return spans

    return get_spans


# Backward-compatible alias: existing tests and any external callers import
# _split_devanagari_aksharas by name.  New code should call
# _split_brahmic_aksharas(text, _BRAHMIC_BLOCKS['hi']) directly.
def _split_devanagari_aksharas(text: str) -> list:
    return _split_brahmic_aksharas(text, _BRAHMIC_BLOCKS["hi"])


def _make_devanagari_annotation_func():
    return _make_brahmic_annotation_func("hi")


# ---------------------------------------------------------------------------
# R5-4 phase (a): Modern Hebrew block romanization
# ---------------------------------------------------------------------------
#
# RTL rendering is deferred to phase (b) — this commit ships the
# romanization layer only.  Hebrew is the R5-4 pilot (over Arabic)
# because its rendering story is much simpler: no contextual shaping,
# no cursive joining, well-tested bidi cooperation.
#
# Modern Hebrew subtitle text typically omits nikud (vowel diacritics).
# Without nikud, correct vowels are inferable only from context, which
# this module does not have — so the output is a *reading aid*, not a
# phonetic reference.  Documented tradeoffs:
#
#   * Begadkefat letters (ב כ פ) default to their soft/spirantized form
#     (v / kh / f) because Modern Hebrew subtitle text has no dagesh
#     mark to distinguish hard from soft.  A nikud-aware mode could do
#     better; punted.
#   * Vowel letters ו (vav) and י (yod) are treated as consonants when
#     they appear word-initially or after another vowel-letter, and as
#     vowels (o / i respectively) after a consonant.  This is the
#     simplest mater-lectionis rule that gets common words right
#     (שלום → shalom, עולם → olam, תודה → todah).
#   * A default "a" is inserted between consecutive consonants, since
#     "a" is the most common Modern Hebrew vowel in unpointed text.
#     This is wrong in many cases — "חברים" (chaverim) comes out as
#     "chavarim" — but produces recognizable output for common words.
#   * Silent letters (א ʔ, ע ʿ) map to empty string; a linguist would
#     use ʾ/ʿ but those don't read naturally to anglophone learners.
#   * Cantillation (te'amim) and nikud (U+0591-U+05C7) are stripped
#     before transliteration.  Everything outside the Hebrew block
#     passes through unchanged.

# Hebrew consonantal transliteration table.  Soft/spirantized defaults
# for begadkefat (ב=v, כ=kh, פ=f); silent letters א and ע map to "".
# Final-form letters (ם ן ף ץ ך) share the transliteration of their
# base form (Hebrew's final forms are graphical, not phonemic).
_HEBREW_CONSONANTS = {
    "א": "",    "ב": "v",   "ג": "g",   "ד": "d",   "ה": "h",
    "ז": "z",   "ח": "ch",  "ט": "t",   "כ": "kh",  "ך": "kh",
    "ל": "l",   "מ": "m",   "ם": "m",   "נ": "n",   "ן": "n",
    "ס": "s",   "ע": "",    "פ": "f",   "ף": "f",   "צ": "tz",
    "ץ": "tz",  "ק": "k",   "ר": "r",   "ש": "sh",  "ת": "t",
}

# Nikud (vowel points U+05B0-U+05BC, U+05C1-U+05C2, U+05C7) + cantillation
# marks (te'amim U+0591-U+05AF, U+05BD, U+05BF, U+05C0, U+05C3-U+05C6).
# The range U+0591-U+05C7 covers everything combining in the Hebrew block.
# Modern subtitles rarely carry these; strip before transliteration.
_HEBREW_COMBINING_RE = re.compile(r"[\u0591-\u05C7]")


def _hebrew_classify_letter(ch: str, prev_kind: str) -> tuple[str, str]:
    """Return ``(kind, output)`` for a Hebrew letter.

    ``kind`` is ``'cons'`` for consonants (including silent א / ע),
    ``'vowel'`` for ו / י acting as mater lectionis, or ``'other'`` for
    a character outside the Hebrew consonant set.

    Mater lectionis rule: ו / י are **consonantal** at word-start and
    after another vowel-letter (prev_kind != 'cons'), and **vocalic**
    (o / i) after a consonant.
    """
    if ch == "ו":
        return ("vowel", "o") if prev_kind == "cons" else ("cons", "v")
    if ch == "י":
        return ("vowel", "i") if prev_kind == "cons" else ("cons", "y")
    if ch in _HEBREW_CONSONANTS:
        return ("cons", _HEBREW_CONSONANTS[ch])
    return ("other", ch)


def _hebrew_romanize_word(letters: str) -> str:
    """Romanize a contiguous run of Hebrew letters.

    Applies mater lectionis classification, then a second pass that
    inserts a default 'a' between consecutive consonants (simulating
    Hebrew's most common unpointed vowel).  Operates on pre-stripped
    input — callers must remove nikud and split on non-Hebrew chars.
    """
    if not letters:
        return ""
    tokens: list[tuple[str, str]] = []
    prev_kind = "start"
    for ch in letters:
        kind, val = _hebrew_classify_letter(ch, prev_kind)
        tokens.append((kind, val))
        prev_kind = kind

    out: list[str] = []
    for i, (kind, val) in enumerate(tokens):
        out.append(val)
        if kind == "cons":
            next_kind = tokens[i + 1][0] if i + 1 < len(tokens) else None
            if next_kind == "cons":
                out.append("a")
    return "".join(out)


def _make_hebrew_romanizer():
    """Return a Modern Hebrew block romanizer.

    Segments input into Hebrew-letter runs and non-Hebrew passthrough
    runs; romanizes each Hebrew run with ``_hebrew_romanize_word``.
    Output flows through ``_polish_romaji(capitalize=True)`` for
    sentence-initial caps + punctuation normalization.
    """
    def _is_hebrew_letter(ch: str) -> bool:
        return ch in _HEBREW_CONSONANTS or ch in "וי"

    def romanize(text: str) -> str:
        if not text:
            return ""
        clean = _strip_ass(text)
        clean = _HEBREW_COMBINING_RE.sub("", clean)

        out: list[str] = []
        buf = ""
        for ch in clean:
            if _is_hebrew_letter(ch):
                buf += ch
            else:
                if buf:
                    out.append(_hebrew_romanize_word(buf))
                    buf = ""
                out.append(ch)
        if buf:
            out.append(_hebrew_romanize_word(buf))

        return _polish_romaji("".join(out), capitalize=True)

    return romanize


# ---------------------------------------------------------------------------
# R5-4 remaining: Arabic block romanization (Modern Standard Arabic)
# ---------------------------------------------------------------------------
#
# Design: "learner-academic hybrid" default (phonetic_system="learner"),
# with "din" (full DIN 31635) and "loose" (ASCII-only, no emphatic marks)
# as overrides.  The hybrid keeps the distinctions that matter for
# levelling up from Duolingo (emphatics ṣ ḍ ṭ ẓ ḥ, long vowels ā ī ū,
# ayn/hamza ʿ/ʾ) but uses digraphs for sounds with natural ASCII
# equivalents (sh, gh, th, dh, kh).  DIN uses š ġ ṯ ḏ ḫ for the same.
#
# Like Hebrew, Arabic subtitle text rarely carries tashkil (short vowel
# diacritics), so short vowel values must be guessed.  This module:
#   * Strips tashkil (fatḥa, kasra, ḍamma, shadda, sukūn, tanwīn,
#     superscript alif) before transliteration.
#   * Treats alif (ا) as long ā when medial/final and as "a"-carrier
#     when initial without hamza.
#   * Treats wāw (و) and yāʾ (ي) with a mater-lectionis rule: vocalic
#     (ū / ī) after a consonant, consonantal (w / y) at word-start or
#     after a vowel-letter — same rule that worked for Hebrew's ו / י.
#   * Inserts a default "a" between consecutive consonants.
#   * Handles the definite article ال with sun-letter assimilation:
#     14 sun letters (ت ث د ذ ر ز س ش ص ض ط ظ ل ن) cause lām to
#     assimilate and the following letter to double (الشمس → ash-shams).
#     14 moon letters keep al- unchanged (القمر → al-qamar).
#   * Silent hamza-carrier alif forms (أ إ) contribute their hamza + the
#     implied short vowel; wāw-hamza (ؤ) and yāʾ-hamza (ئ) emit bare ʾ.
#   * Final ة (tāʾ marbūṭa) emits pause-form "a" (not "at") — the
#     connective-form value is context-dependent and rarely needed for
#     subtitle reading aids.
#   * Alif maksūra (ى) emits long ā (same as regular alif in this role).
#
# Known failure modes (locked in tests so a future tashkil-aware or
# dictionary pass shows up as a clean regression signal):
#   * Unvocalized short vowels guessed as 'a' — e.g. "yadhhab" (he goes)
#     comes out as "yadhhab" only by luck; "yaktub" (he writes) comes
#     out as "yaktab" because the default-a heuristic doesn't know the
#     imperfect-prefix ya- pattern.
#   * No sun-letter assimilation for non-definite-article constructions
#     (it's only applied to the prefix ال).
#   * Loose mode drops ayn completely; a stricter reading would use
#     an apostrophe, but apostrophes interact badly with English-side
#     punctuation in mixed text.
#
# Output quality is "recognizable for common words" — same quality bar
# we accepted for Hebrew.  Real-content troubleshooting deferred to the
# browser extension phase (step 5) per the language-stacking feedback.

# Three transliteration tables keyed by phonetic_system.  Each maps an
# Arabic letter to its Roman output.  Missing keys (hamza carriers,
# matres) are handled by the classifier.
_ARABIC_CONSONANTS_LEARNER = {
    "ب": "b",   "ت": "t",   "ث": "th",  "ج": "j",   "ح": "ḥ",
    "خ": "kh",  "د": "d",   "ذ": "dh",  "ر": "r",   "ز": "z",
    "س": "s",   "ش": "sh",  "ص": "ṣ",   "ض": "ḍ",   "ط": "ṭ",
    "ظ": "ẓ",   "ع": "ʿ",   "غ": "gh",  "ف": "f",   "ق": "q",
    "ك": "k",   "ل": "l",   "م": "m",   "ن": "n",   "ه": "h",
    # Hamza-only carriers (no consonant body) emit ʾ.
    "ء": "ʾ",
    # Hamza-over-wāw and hamza-over-yāʾ act as pure hamza seats.
    "ؤ": "ʾ",   "ئ": "ʾ",
    # Final forms and letter variants Arabic shares with Persian/Urdu
    # passthrough context; keep values identical to their base forms.
    "ة": "a",          # tāʾ marbūṭa — pause form (most common in subtitles)
}

_ARABIC_CONSONANTS_DIN = {
    **_ARABIC_CONSONANTS_LEARNER,
    "ث": "ṯ",   "خ": "ḫ",   "ذ": "ḏ",   "ش": "š",   "غ": "ġ",
}

_ARABIC_CONSONANTS_LOOSE = {
    **_ARABIC_CONSONANTS_LEARNER,
    "ح": "h",   "ص": "s",   "ض": "d",   "ط": "t",   "ظ": "z",
    "ع": "",    "ء": "",    "ؤ": "",    "ئ": "",
}

_ARABIC_TABLES = {
    "learner": _ARABIC_CONSONANTS_LEARNER,
    "din":     _ARABIC_CONSONANTS_DIN,
    "loose":   _ARABIC_CONSONANTS_LOOSE,
}

# Long-vowel markers for each phonetic system.  DIN/learner use macrons;
# loose uses bare vowels (matching the "no diacritics" principle).
_ARABIC_LONG_VOWELS = {
    "learner": {"a": "ā", "i": "ī", "u": "ū"},
    "din":     {"a": "ā", "i": "ī", "u": "ū"},
    "loose":   {"a": "a", "i": "i", "u": "u"},
}

# Hamza output by phonetic system.
_ARABIC_HAMZA = {"learner": "ʾ", "din": "ʾ", "loose": ""}

# Sun letters: cause lām of the definite article to assimilate (lām is
# replaced by a copy of the following letter).  These are the 14 letters
# whose points of articulation are close enough to lām that Classical
# Arabic phonotactics collapse them.
_ARABIC_SUN_LETTERS = frozenset("تثدذرزسشصضطظلن")

# Tashkil (short-vowel marks + shadda + sukun + tanwin) + superscript
# alif (U+0670) + alif waṣla (U+0671 carrier treated like alif).
# Covers the main diacritic range; we strip before transliteration.
_ARABIC_COMBINING_RE = re.compile(r"[\u064B-\u065F\u0670]")

# Alif variants that carry a vowel + hamza: hamza-above-alif (أ) is an
# a- or u- initial vowel (defaults to a), hamza-below-alif (إ) is i-.
_ARABIC_HAMZA_ALIF_ABOVE = "أ"   # ʾa- by default
_ARABIC_HAMZA_ALIF_BELOW = "إ"   # ʾi-
_ARABIC_ALIF_MADDA = "آ"         # ʾā (alif with long-vowel carrier)
_ARABIC_ALIF = "ا"
_ARABIC_ALIF_MAKSURA = "ى"       # terminal alif variant — emits long ā
_ARABIC_WAW = "و"
_ARABIC_YA = "ي"
_ARABIC_TA_MARBUTA = "ة"
_ARABIC_LAM = "ل"

# Letters that combine with wāw/yāʾ into a short diphthong rather than a
# long vowel.  We render aw/ay in learner+din, aw/ay in loose too (since
# diphthongs are phonetically distinct from long ū/ī).


def _arabic_is_letter(ch: str, table: dict) -> bool:
    return (ch in table
            or ch in (_ARABIC_ALIF, _ARABIC_ALIF_MAKSURA, _ARABIC_WAW,
                      _ARABIC_YA, _ARABIC_HAMZA_ALIF_ABOVE,
                      _ARABIC_HAMZA_ALIF_BELOW, _ARABIC_ALIF_MADDA))


def _arabic_script_romanize_word(letters: str, *, table: dict,
                                 long_vowels: dict, hamza: str,
                                 default_short: str = "a",
                                 waw_cons: str = "w",
                                 ya_cons: str = "y",
                                 enable_sun_letter: bool = True) -> str:
    """Romanize a contiguous run of Arabic-script letters.

    Shared walker used by both Arabic (`_make_arabic_romanizer`) and
    Persian (`_make_persian_romanizer`).  Parameters let Persian override
    language-specific quirks:

      * ``default_short``: unwritten short vowel (Arabic 'a', Persian 'e').
      * ``waw_cons`` / ``ya_cons``: consonantal values for و / ی (Arabic
        'w'/'y', Persian 'v'/'y').
      * ``enable_sun_letter``: Persian uses the Arabic definite article
        only in Arabic loanwords, but the assimilation is still useful
        for those loans, so both languages default to True.

    Applies the definite-article ال / sun-letter assimilation at
    word-start, then walks letter-by-letter with the mater-lectionis
    rule for wāw/yāʾ and a default short vowel between consecutive
    consonants.
    """
    if not letters:
        return ""

    # --- Definite article ال handling -----------------------------------
    # Unified with the token walker so the default-short-vowel heuristic
    # applies across the article boundary (e.g. الشمس emits tokens 'a'
    # + cons 'sh-sh' + cons 'm' + cons 's', and the post-pass inserts
    # 'a' between each consecutive pair → "ash-shamas").
    tokens: list[tuple[str, str]] = []
    prev_kind: str = "start"
    body_start = 0

    if (enable_sun_letter
            and len(letters) >= 3
            and letters[0] == _ARABIC_ALIF
            and letters[1] == _ARABIC_LAM):
        next_letter = letters[2]
        if next_letter in _ARABIC_SUN_LETTERS:
            # Sun-letter assimilation: drop the lām, double the sun
            # letter (الشمس → ash-shams).
            sun_out = table.get(next_letter, next_letter)
            tokens.append(("vowel", "a"))
            tokens.append(("cons", sun_out + "-" + sun_out))
            prev_kind = "cons"
            body_start = 3
        else:
            # Moon letter: al- stays.  Emit as a single vowel token so
            # the next consonant does NOT get an short vowel inserted
            # before it (the lām of the article carries sukun).
            tokens.append(("vowel", "al-"))
            prev_kind = "vowel"
            body_start = 2

    # --- Main walker ----------------------------------------------------
    for i, ch in enumerate(letters[body_start:]):
        if ch in (_ARABIC_HAMZA_ALIF_ABOVE, _ARABIC_HAMZA_ALIF_BELOW):
            default_v = "i" if ch == _ARABIC_HAMZA_ALIF_BELOW else "a"
            tokens.append(("vowel", hamza + default_v))
            prev_kind = "vowel"
            continue
        if ch == _ARABIC_ALIF_MADDA:
            tokens.append(("long", hamza + long_vowels["a"]))
            prev_kind = "long"
            continue
        if ch == _ARABIC_ALIF:
            if prev_kind == "start":
                tokens.append(("vowel", "a"))
                prev_kind = "vowel"
            else:
                tokens.append(("long", long_vowels["a"]))
                prev_kind = "long"
            continue
        if ch == _ARABIC_ALIF_MAKSURA:
            tokens.append(("long", long_vowels["a"]))
            prev_kind = "long"
            continue
        if ch == _ARABIC_WAW:
            if prev_kind == "start":
                tokens.append(("cons", waw_cons))
                prev_kind = "cons"
            elif prev_kind == "cons":
                tokens.append(("long", long_vowels["u"]))
                prev_kind = "long"
            else:
                tokens.append(("cons", waw_cons))
                prev_kind = "cons"
            continue
        if ch == _ARABIC_YA:
            if prev_kind == "start":
                tokens.append(("cons", ya_cons))
                prev_kind = "cons"
            elif prev_kind == "cons":
                tokens.append(("long", long_vowels["i"]))
                prev_kind = "long"
            else:
                tokens.append(("cons", ya_cons))
                prev_kind = "cons"
            continue
        if ch == _ARABIC_TA_MARBUTA:
            tokens.append(("vowel", "a"))
            prev_kind = "vowel"
            continue
        if ch == "ھ":
            # Urdu heh doachashmee (U+06BE) is an aspiration marker: it
            # combines with the preceding consonant (بھ→bh, ڈھ→ḍh,
            # ٹھ→ṭh).  Safe no-op for Arabic/Persian — the codepoint
            # doesn't appear in those languages' text.
            if tokens and tokens[-1][0] == "cons":
                _, prev_val = tokens[-1]
                tokens[-1] = ("cons", prev_val + "h")
            else:
                tokens.append(("cons", "h"))
                prev_kind = "cons"
            continue
        if ch == "ے":
            # Urdu yeh barree (U+06D2) is a tall-yeh variant used for
            # final /eː/.  Emit as long vowel using the table's 'e' key
            # if present, else fall back to plain 'e'.
            tokens.append(("long", long_vowels.get("e", "e")))
            prev_kind = "long"
            continue
        if ch in table:
            tokens.append(("cons", table[ch]))
            prev_kind = "cons"
            continue
        tokens.append(("other", ch))
        prev_kind = "other"

    # --- Second pass: insert default short vowel between consecutive cons
    out: list[str] = []
    for i, (kind, val) in enumerate(tokens):
        out.append(val)
        if kind == "cons":
            next_kind = tokens[i + 1][0] if i + 1 < len(tokens) else None
            if next_kind == "cons":
                out.append(default_short)

    return "".join(out)


def _make_arabic_romanizer(phonetic_system: str = "learner"):
    """Return an Arabic block romanizer for the given phonetic system.

    Segments input into Arabic-letter runs and non-Arabic passthrough
    runs; romanizes each Arabic run via the shared walker.  Output
    flows through ``_polish_romaji(capitalize=True)``.
    """
    if phonetic_system not in _ARABIC_TABLES:
        phonetic_system = "learner"
    table = _ARABIC_TABLES[phonetic_system]
    long_vowels = _ARABIC_LONG_VOWELS[phonetic_system]
    hamza = _ARABIC_HAMZA[phonetic_system]

    def _is_arabic_letter(ch: str) -> bool:
        return _arabic_is_letter(ch, table)

    def romanize(text: str) -> str:
        if not text:
            return ""
        clean = _strip_ass(text)
        clean = _ARABIC_COMBINING_RE.sub("", clean)

        out: list[str] = []
        buf = ""
        for ch in clean:
            if _is_arabic_letter(ch):
                buf += ch
            else:
                if buf:
                    out.append(_arabic_script_romanize_word(
                        buf, table=table, long_vowels=long_vowels,
                        hamza=hamza, default_short="a",
                        waw_cons="w", ya_cons="y"))
                    buf = ""
                out.append(ch)
        if buf:
            out.append(_arabic_script_romanize_word(
                buf, table=table, long_vowels=long_vowels,
                hamza=hamza, default_short="a",
                waw_cons="w", ya_cons="y"))

        return _polish_romaji("".join(out), capitalize=True)

    return romanize


# ---------------------------------------------------------------------------
# R5-4 remaining: Persian (fa) block romanization
# ---------------------------------------------------------------------------
#
# Persian uses the Arabic script extended with 4 letters (پ چ ژ گ) and
# two codepoint variants (Persian yeh ی U+06CC, Persian keheh ک U+06A9)
# that the Arabic tables don't carry.  Beyond the letter set, the key
# differences from Arabic are:
#
#   * Phonology collapses the Arabic emphatic series.  Persian speakers
#     pronounce ص and س identically (both /s/); ح and ه are both /h/;
#     ث is /s/ not /θ/; ذ is /z/; ط is /t/; ظ is /z/; ض is /z/.
#     In "learner" mode we reflect actual Persian pronunciation and
#     drop the emphatic marks.  In "dmg" (Deutsche Morgenländische
#     Gesellschaft — the scholarly standard) we preserve the marks so
#     Arabic etymology remains visible.
#   * و is typically /v/ or /u/ or /o/ — consonantal /v/ at word-start
#     or after a vowel, /u/~/o/ when serving as mater.  We emit 'v' at
#     start and "ū" after a consonant (long-ū mater).
#   * Persian has no grammatical definite article (ال is present only
#     in Arabic loanwords), but sun-letter assimilation is still applied
#     for those loans to keep output legible.
#   * The default unwritten short vowel in Persian is /e/ more often
#     than /a/, but a statistical preference doesn't outweigh the
#     consistency win of keeping 'a' the default across both Arabic and
#     Persian.  Known-wrong cases are locked in tests; a future
#     dictionary pass can flip them.
#
# Persian's unvocalized-text problem is the same as Arabic's and Hebrew's
# — short vowels, ezāfe (-e / -ye genitive construct), and diphthongs
# must be guessed without tashkil.  Output quality is "recognizable for
# common words"; real-content troubleshooting deferred to step 5.

# Persian-specific extra letters beyond the Arabic set.
_PERSIAN_EXTRA_LEARNER = {
    "پ": "p",
    "چ": "ch",
    "ژ": "zh",
    "گ": "g",
}

_PERSIAN_EXTRA_DMG = {
    "پ": "p",
    "چ": "č",
    "ژ": "ž",
    "گ": "g",
}

# Persian collapses the Arabic emphatic series in actual pronunciation.
# learner mode reflects this; dmg preserves the scholarly marks.
_PERSIAN_COLLAPSE_LEARNER = {
    "ث": "s",   "ح": "h",   "ذ": "z",   "ص": "s",   "ض": "z",
    "ط": "t",   "ظ": "z",   "ع": "",    "ق": "q",   "غ": "gh",
    # ء stays as ʾ for syllable-break hinting (same as Arabic learner);
    # seated hamza-over-wāw / hamza-over-yāʾ emit bare ʾ too.
    "ء": "ʾ",   "ؤ": "ʾ",   "ئ": "ʾ",
}

# Persian "learner" consonant table: Arabic learner base with Persian
# collapses + 4 Persian-extra letters.  Also add Persian codepoint
# variants for yeh/kaf/heh so both Unicode sequences work.
_PERSIAN_CONSONANTS_LEARNER = {
    **_ARABIC_CONSONANTS_LEARNER,
    **_PERSIAN_COLLAPSE_LEARNER,
    **_PERSIAN_EXTRA_LEARNER,
    # Persian keheh ک (U+06A9) — same sound as Arabic kāf ك.
    "ک": "k",
    # Persian he variants U+06C0, U+06C1 — same as ه.
    "ہ": "h",   "ۀ": "h",
}

# Persian "dmg" consonant table: Arabic DIN base with Persian-extra letters.
_PERSIAN_CONSONANTS_DMG = {
    **_ARABIC_CONSONANTS_DIN,
    **_PERSIAN_EXTRA_DMG,
    "ک": "k",
    "ہ": "h",   "ۀ": "h",
}

_PERSIAN_TABLES = {
    "learner": _PERSIAN_CONSONANTS_LEARNER,
    "dmg":     _PERSIAN_CONSONANTS_DMG,
}

_PERSIAN_LONG_VOWELS = {
    "learner": {"a": "ā", "i": "ī", "u": "ū"},
    "dmg":     {"a": "ā", "i": "ī", "u": "ū"},
}

_PERSIAN_HAMZA = {"learner": "ʾ", "dmg": "ʾ"}

# Persian-specific codepoints that must be recognized as letters (so the
# romanizer doesn't split words on them).  Arabic yeh ي and Persian yeh ی
# are visually similar but have different Unicode points; subtitle files
# in the wild mix them freely.
_PERSIAN_LETTER_EXTRAS = frozenset("پچژگکیہۀ")


def _persian_is_letter(ch: str, table: dict) -> bool:
    if _arabic_is_letter(ch, table):
        return True
    return ch in _PERSIAN_LETTER_EXTRAS


# Map Persian yeh (U+06CC) → Arabic yeh (U+064A) before the walker so the
# `ch == _ARABIC_YA` branch handles both forms uniformly.  Same for
# Persian alif maksura variant.
_PERSIAN_NORMALIZE = str.maketrans({
    "ی": _ARABIC_YA,       # Persian yeh → Arabic yeh (for mater rule)
    "ک": "ک",              # leave Persian keheh in place (table has it)
})


def _make_persian_romanizer(phonetic_system: str = "learner"):
    """Return a Persian block romanizer for the given phonetic system.

    Reuses the Arabic shared walker (`_arabic_script_romanize_word`)
    with Persian-specific tables, consonantal /v/ for و, and the same
    default short-vowel 'a' as Arabic.  Persian yeh (U+06CC) is
    normalized to Arabic yeh (U+064A) before the walker so the mater
    rule handles both forms uniformly.
    """
    if phonetic_system not in _PERSIAN_TABLES:
        phonetic_system = "learner"
    table = _PERSIAN_TABLES[phonetic_system]
    long_vowels = _PERSIAN_LONG_VOWELS[phonetic_system]
    hamza = _PERSIAN_HAMZA[phonetic_system]

    def _is_letter(ch: str) -> bool:
        return _persian_is_letter(ch, table)

    def romanize(text: str) -> str:
        if not text:
            return ""
        clean = _strip_ass(text)
        clean = _ARABIC_COMBINING_RE.sub("", clean)
        clean = clean.translate(_PERSIAN_NORMALIZE)

        out: list[str] = []
        buf = ""
        for ch in clean:
            if _is_letter(ch):
                buf += ch
            else:
                if buf:
                    out.append(_arabic_script_romanize_word(
                        buf, table=table, long_vowels=long_vowels,
                        hamza=hamza, default_short="a",
                        waw_cons="v", ya_cons="y"))
                    buf = ""
                out.append(ch)
        if buf:
            out.append(_arabic_script_romanize_word(
                buf, table=table, long_vowels=long_vowels,
                hamza=hamza, default_short="a",
                waw_cons="v", ya_cons="y"))

        return _polish_romaji("".join(out), capitalize=True)

    return romanize


# ---------------------------------------------------------------------------
# R5-4 remaining: Urdu (ur) block romanization
# ---------------------------------------------------------------------------
#
# Urdu uses the Arabic script extended with Persian's 4 letters
# (پ چ ژ گ), the codepoint variants Persian contributes (ی ک),
# and 5 Urdu-specific additions:
#
#   * ٹ (U+0679) Tteh      — retroflex t (ṭ)
#   * ڈ (U+0688) Ddal      — retroflex d (ḍ)
#   * ڑ (U+0691) Rreh      — retroflex r (ṛ)
#   * ں (U+06BA) Noon ghunna — nasalization of preceding vowel
#   * ے (U+06D2) Yeh barree — final long /eː/
#
# Plus the aspiration marker ھ (U+06BE heh doachashmee), which is NOT
# a standalone consonant — it combines with the preceding consonant
# to form aspirated pairs (بھ → bh, ٹھ → ṭh, ڑھ → ṛh, etc.).  The
# shared walker handles ھ by mutating the most recent consonant token;
# handling is wired unconditionally so Arabic/Persian text with a
# stray ھ produces reasonable output too.
#
# Two phonetic systems per the "Duolingo-to-academic hybrid" sign-off:
#
#   * learner (default): Hunterian-lite.  Retroflexes marked with
#     underdots (ṭ ḍ ṛ); aspirates emit as digraphs (bh dh gh kh ph th
#     ṭh ḍh ṛh); Arabic emphatic marks collapse to Persian phonology
#     (ص→s, ح→h, ع→silent); nun ghunnah ں emits as plain "n"; yeh
#     barree ے emits as "e".
#   * ala-lc (ALA-LC, library scholarly): preserves Arabic emphatic
#     marks (ṣ ḍ ṭ ẓ ḥ); nun ghunnah uses combining candrabindu (n̐);
#     yeh barree uses long ē with macron.  Persian's č / ž / š / ġ
#     scholarly digraphs also carry over.
#
# Known limitations (locked in tests) inherit from the Arabic/Persian
# no-tashkil situation: short vowels, ezāfe, and ya/waw mater vs.
# diphthong disambiguation must be guessed.  Aspirate handling is a
# new failure surface: a ھ that appears after a vowel letter (rare
# but legal in Urdu) currently emits as a standalone 'h' rather than
# merging, because there's no preceding consonant token to combine.

# Urdu retroflex set — shared between learner and ala-lc since the
# transliteration convention (underdot) is stable across both.
_URDU_RETROFLEXES = {
    "ٹ": "ṭ",   # U+0679 Tteh
    "ڈ": "ḍ",   # U+0688 Ddal
    "ڑ": "ṛ",   # U+0691 Rreh
}

# Urdu learner table: Persian learner (collapsed emphatics) + retroflexes
# + nun ghunnah as plain 'n'.
_URDU_CONSONANTS_LEARNER = {
    **_PERSIAN_CONSONANTS_LEARNER,
    **_URDU_RETROFLEXES,
    "ں": "n",   # U+06BA noon ghunnah → plain n (learner)
}

# Urdu ala-lc table: Persian dmg base + retroflexes + nun-with-candrabindu.
# The combining candrabindu (U+0310) attaches to the prior vowel; we
# emit "n̐" as a two-codepoint sequence so it renders as nasalized n.
_URDU_CONSONANTS_ALA_LC = {
    **_PERSIAN_CONSONANTS_DMG,
    **_URDU_RETROFLEXES,
    "ں": "n\u0310",
}

_URDU_TABLES = {
    "learner": _URDU_CONSONANTS_LEARNER,
    "ala-lc":  _URDU_CONSONANTS_ALA_LC,
}

# Long vowel table extended with 'e' for yeh barree.  Learner uses
# bare 'e'; ala-lc uses 'ē' with macron to mark length.
_URDU_LONG_VOWELS = {
    "learner": {"a": "ā", "i": "ī", "u": "ū", "e": "e"},
    "ala-lc":  {"a": "ā", "i": "ī", "u": "ū", "e": "ē"},
}

_URDU_HAMZA = {"learner": "ʾ", "ala-lc": "ʾ"}

# Urdu-specific letter set that the classifier must recognize.
# Includes ھ (heh doachashmee) — the walker special-cases it as an
# aspiration marker, but the letter classifier must first admit it
# into the word-buffer so it reaches the walker.
_URDU_LETTER_EXTRAS = frozenset("ٹڈڑںےھ")


def _urdu_is_letter(ch: str, table: dict) -> bool:
    if _persian_is_letter(ch, table):
        return True
    return ch in _URDU_LETTER_EXTRAS


def _make_urdu_romanizer(phonetic_system: str = "learner"):
    """Return an Urdu block romanizer for the given phonetic system.

    Reuses the Arabic/Persian shared walker with Urdu-specific tables.
    Aspiration marker ھ is handled unconditionally by the walker.
    """
    if phonetic_system not in _URDU_TABLES:
        phonetic_system = "learner"
    table = _URDU_TABLES[phonetic_system]
    long_vowels = _URDU_LONG_VOWELS[phonetic_system]
    hamza = _URDU_HAMZA[phonetic_system]

    def _is_letter(ch: str) -> bool:
        return _urdu_is_letter(ch, table)

    def romanize(text: str) -> str:
        if not text:
            return ""
        clean = _strip_ass(text)
        clean = _ARABIC_COMBINING_RE.sub("", clean)
        # Persian-yeh → Arabic-yeh normalization applies to Urdu too.
        clean = clean.translate(_PERSIAN_NORMALIZE)

        out: list[str] = []
        buf = ""
        for ch in clean:
            if _is_letter(ch):
                buf += ch
            else:
                if buf:
                    out.append(_arabic_script_romanize_word(
                        buf, table=table, long_vowels=long_vowels,
                        hamza=hamza, default_short="a",
                        waw_cons="v", ya_cons="y"))
                    buf = ""
                out.append(ch)
        if buf:
            out.append(_arabic_script_romanize_word(
                buf, table=table, long_vowels=long_vowels,
                hamza=hamza, default_short="a",
                waw_cons="v", ya_cons="y"))

        return _polish_romaji("".join(out), capitalize=True)

    return romanize


def _thai_tokenize(text: str) -> list:
    """Hybrid Thai tokenizer: word boundaries + syllable split for compounds.

    Two-pass approach:
      1. ``word_tokenize(engine='newmm')`` for correct word boundaries.
      2. Any token with >6 Thai characters (likely a compound/idiom) is
         further split via ``syllable_tokenize()`` to produce annotation-
         friendly granularity.

    Both ``_make_thai_romanizer()`` and ``_make_thai_annotation_func()`` use
    this function so that block romanization and ruby annotation produce
    consistent word boundaries.
    """
    from pythainlp.tokenize import word_tokenize, syllable_tokenize

    _THAI_CHAR_THRESHOLD = 6
    word_tokens = word_tokenize(text, engine='newmm')
    result = []
    for t in word_tokens:
        thai_chars = sum(1 for c in t if '\u0E01' <= c <= '\u0E5B')
        if thai_chars > _THAI_CHAR_THRESHOLD:
            result.extend(syllable_tokenize(t))
        else:
            result.append(t)
    return result


def _has_thai(token: str) -> bool:
    """Return True if *token* contains any Thai script character."""
    return any('\u0E01' <= c <= '\u0E5B' for c in token)


def _normalize_thai(text: str) -> str:
    """Normalize decomposed Thai forms before tokenization.

    Some subtitle sources use the decomposed sara am sequence
    (nikhahit U+0E4D + sara aa U+0E32) instead of the composed
    sara am (U+0E33).  pythainlp can't handle the decomposed form.
    """
    return text.replace('\u0e4d\u0e32', '\u0e33')


# ---------------------------------------------------------------------------
# Thai Paiboon+ tone diacritics
# ---------------------------------------------------------------------------

# Tone letter → combining diacritic.  Mid tone is unmarked (standard
# linguistic convention — reduces visual clutter on the most common tone).
_THAI_TONE_DIACRITICS = {
    'm': '',          # mid  — unmarked
    'l': '\u0300',    # low  → combining grave accent    (à)
    'f': '\u0302',    # falling → combining circumflex   (â)
    'h': '\u0301',    # high → combining acute accent    (á)
    'r': '\u030C',    # rising → combining caron          (ǎ)
}

# Special-case lookup for tokens that no pythainlp engine handles correctly.
# Keys are Thai tokens; values are pre-computed Paiboon+ romanizations
# (vowel remapping + tone diacritic already applied).
_THAI_SPECIAL_CASES: dict[str, str] = {
    '\u0e01\u0e47': 'k\u0254\u0302',   # ก็ → kɔ̂  (common particle)
}

# RTGS vowel digraphs → Paiboon-style IPA vowels.
# Note: RTGS does not distinguish /o/ from /ɔ/ — both are written "o".
# Only unambiguous mappings are included.
_PAIBOON_VOWEL_SUBS = [
    ('ae', 'ɛ'),     # /ɛ/ — open-mid front unrounded
    ('ue', 'ɯ'),     # /ɯ/ — close back unrounded
]


def _add_tone_diacritic(romanized: str, tone: str) -> str:
    """Place a combining tone diacritic on the first vowel of a romanized syllable.

    Mid tone is left unmarked (standard convention, reduces visual clutter on
    the most frequent Thai tone).
    """
    if not tone or tone not in _THAI_TONE_DIACRITICS:
        return romanized
    diacritic = _THAI_TONE_DIACRITICS[tone]
    if not diacritic:
        return romanized
    for i, c in enumerate(romanized):
        if c.lower() in 'aeiouɛɔɯ':
            return romanized[:i + 1] + diacritic + romanized[i + 1:]
    return romanized


def _paiboon_remap_vowels(rom: str) -> str:
    """Map RTGS vowel digraphs to Paiboon-style IPA vowels."""
    for old, new in _PAIBOON_VOWEL_SUBS:
        rom = rom.replace(old, new)
    return rom


def _compact_thaig2p(raw: str) -> str:
    """Compact pythainlp's ``thaig2p`` transliterate output.

    ``thaig2p`` emits phonemes space-separated and syllables dot-separated
    with IPA tone contour marks, e.g.::

        's a ˧ . w a t̚ ˨˩ . d iː ˧'

    We want a compact, readable form::

        'sa˧.wat̚˨˩.diː˧'

    Loanwords may produce empty tone slots (``'t͡ɕ ɔː  . d ɔː ˧'``) — those
    just drop out cleanly since we strip whitespace per syllable and
    filter empty segments.
    """
    if not raw:
        return raw
    syllables = [''.join(s.split()) for s in raw.split('.')]
    return '.'.join(s for s in syllables if s)


# ---------------------------------------------------------------------------
# Memoized pythainlp model calls
# ---------------------------------------------------------------------------
# ``thai2rom`` (romanize) and ``thaig2p`` (transliterate) are torch seq2seq
# models, ~5-10 ms per call, and the Thai romanizers call them once per
# SYLLABLE (Paiboon+) or TOKEN (RTGS / IPA) with nothing in between: one
# uncached 600-line episode took 78.8 s in review (19 s Paiboon+ / 36 s IPA on
# an idle box) — against the extension's 60 s request timeout, past which the
# whole Thai phonetic line silently fails.  Both models are deterministic in
# their input (greedy decode, no sampling), so a per-(text, engine) memo
# returns byte-identical output.  How much it saves depends on how repetitive
# the vocabulary is: ~30x on an episode-like line set (a small syllable set
# endlessly repeated — 19 s -> 0.7 s Paiboon+, 36 s -> 0.8 s IPA for 610
# lines), but only ~1.6-2x from a cold memo on maximally diverse text (400
# lines of random dictionary words: 28 -> 13 s Paiboon+, 26 -> 15 s RTGS,
# 58 -> 36 s IPA), since every distinct syllable still costs one model call.
# lru_cache is thread-safe (a concurrent miss may compute twice, harmlessly).
# Exceptions are never cached — a failed call raises again next time.
#
# Bounded in BOTH entry count and key length, or it is a memory-amplification
# path.  _thai_tokenize leaves a run of Thai digits, ฯ/๏ signs or stacked
# combining marks as ONE token — up to a whole 5000-char line — and every path
# hands that token straight to the model; memoized, a client streaming unique
# ones retained ~10 KB per entry (~680 MB per memo at 65536 entries).  Keys
# longer than _THAI_MODEL_MEMO_MAX_KEY_LEN are therefore answered uncached.
# Real keys are syllables / short words: over random-dictionary-word lines the
# longest was 7 codepoints.  Worst case with the cap, measured (32-char keys,
# 100-char outputs): ~7 MB thai2rom + ~9 MB thaig2p at 16384 entries.  The 400
# maximally-diverse lines above need only ~3.6k thai2rom / ~3.1k thaig2p keys,
# so the LRU still holds several episodes' working set.
_THAI_MODEL_MEMO_SIZE = 16384
_THAI_MODEL_MEMO_MAX_KEY_LEN = 32


@functools.lru_cache(maxsize=_THAI_MODEL_MEMO_SIZE)
def _thai_romanize_memo(text: str, engine: str) -> str:
    from pythainlp.transliterate import romanize as _thai_romanize
    return _thai_romanize(text, engine=engine)


@functools.lru_cache(maxsize=_THAI_MODEL_MEMO_SIZE)
def _thai_transliterate_memo(text: str, engine: str) -> str:
    from pythainlp.transliterate import transliterate as _translit
    return _translit(text, engine=engine)


def _thai_romanize_cached(text: str, engine: str) -> str:
    """``pythainlp.transliterate.romanize(text, engine=engine)``, memoized
    unless *text* is longer than _THAI_MODEL_MEMO_MAX_KEY_LEN."""
    if len(text) > _THAI_MODEL_MEMO_MAX_KEY_LEN:
        return _thai_romanize_memo.__wrapped__(text, engine)
    return _thai_romanize_memo(text, engine)


def _thai_transliterate_cached(text: str, engine: str) -> str:
    """``pythainlp.transliterate.transliterate(text, engine=engine)``, memoized
    unless *text* is longer than _THAI_MODEL_MEMO_MAX_KEY_LEN."""
    if len(text) > _THAI_MODEL_MEMO_MAX_KEY_LEN:
        return _thai_transliterate_memo.__wrapped__(text, engine)
    return _thai_transliterate_memo(text, engine)


# ---------------------------------------------------------------------------
# Degraded output: returned to the caller, never cached
# ---------------------------------------------------------------------------
# An engine answering from a FALLBACK (today only Thai IPA: thaig2p down →
# tone-less thai2rom, see _detect_thai_ipa_engine) still returns that output —
# a legible transliteration beats an empty phonetic line — but it must never
# be stored under the key of the system it stands in for.  The result cache is
# insert-first-wins with no TTL, so one "IPA" row computed while thaig2p is
# down serves tone-less RTGS to every later IPA reader of that line, forever.
#
# So the COMPUTATION reports it: the fallback path calls note_degraded_output(),
# and a caller brackets ONE item's computation with degraded_output_mark() /
# degraded_since(mark).  The counter is THREAD-LOCAL on purpose:
#   * not a global "is the engine degraded right now?" flag — the probe's
#     backoff can expire (or another request's probe succeed) between computing
#     an item and reading the flag, so a global read caches a degraded line
#     (read after recovery) or skips a healthy one;
#   * not a process-wide counter — another request degrading on another thread
#     while this item computes would make a HEALTHY item look degraded.
# A route handler runs start-to-finish on one threadpool thread and the engines
# are synchronous, so the thread-local delta is exactly "this item's own
# computation touched a fallback" — per item, per request, whatever the others
# are doing.
_degraded_output = threading.local()


def note_degraded_output() -> None:
    """Mark the output being computed on this thread as served from a
    fallback engine: fine to return, never to cache."""
    _degraded_output.count = getattr(_degraded_output, "count", 0) + 1


def degraded_output_mark() -> int:
    """Opaque mark taken before a computation; see ``degraded_since``."""
    return getattr(_degraded_output, "count", 0)


def degraded_since(mark: int) -> bool:
    """True if a computation on THIS thread used a fallback engine since
    *mark* was taken — its output must not be written to a cache."""
    return getattr(_degraded_output, "count", 0) != mark


# Probed lazily on first use; both IPA functions below read it.  ``thaig2p``
# is pythainlp's real Thai→IPA engine (neural g2p with tone contours). It
# needs a one-time ~12MB corpus download on first use; if that fails or the
# engine is otherwise unavailable we fall back to ``thai2rom`` (RTGS-ish, no
# tones — still a legible transliteration).
#
# Only SUCCESS is memoized.  This used to be ``@lru_cache(maxsize=1)``, which
# cached the fallback too: ONE transient failure — typically that first-use
# corpus download failing inside a user's request — switched the worker to
# tone-less output for its whole life, all of it written under the "IPA"
# cache key.  A failure now answers the fallback for the calls that hit it
# and is re-probed after _THAI_IPA_PROBE_RETRY_SECONDS, so a persistent
# failure costs one probe per window, not one (network-touching) probe per
# token.  What the fallback computes meanwhile is returned but never written
# to the result cache (_thai_ipa_call reports it via note_degraded_output).
_THAI_IPA_ENGINE = ('transliterate', 'thaig2p')
_THAI_IPA_FALLBACK = ('romanize', 'thai2rom')
_THAI_IPA_PROBE_RETRY_SECONDS = 60.0
_thai_ipa_probe_lock = threading.Lock()
_thai_ipa_engine_ok: "tuple[str, str] | None" = None     # memoized success
_thai_ipa_probe_failed_at: "float | None" = None         # monotonic time


def _detect_thai_ipa_engine() -> tuple[str, str]:
    """Return ``(function_name, engine_name)``: either
    ``('transliterate', 'thaig2p')`` for real IPA, or
    ``('romanize', 'thai2rom')`` as a degraded-but-legible fallback.

    The previous implementation probed ``romanize(engine='ipa')`` which
    accepts the name but silently falls back to the broken ``royin``
    engine — it mangles consonant clusters (ครับ → ``'khnap'`` instead of
    ``'kʰrap̚˦˥'``). This is why Thai IPA output was worthless before.
    """
    global _thai_ipa_engine_ok, _thai_ipa_probe_failed_at
    if _thai_ipa_engine_ok is not None:
        return _thai_ipa_engine_ok
    # Serialize probes: the first one may download the corpus, and N threads
    # racing N downloads helps nobody.
    with _thai_ipa_probe_lock:
        if _thai_ipa_engine_ok is not None:
            return _thai_ipa_engine_ok
        failed_at = _thai_ipa_probe_failed_at
        if failed_at is not None and time.monotonic() - failed_at < _THAI_IPA_PROBE_RETRY_SECONDS:
            return _THAI_IPA_FALLBACK
        try:
            from pythainlp.transliterate import transliterate as _translit
            # Triggers the one-time corpus download on fresh installs.
            out = _translit('\u0e01', engine='thaig2p')
            if out and out.strip():
                _thai_ipa_engine_ok = _THAI_IPA_ENGINE
                _thai_ipa_probe_failed_at = None
                return _thai_ipa_engine_ok
        except Exception as e:
            import logging
            logging.getLogger("loom.romanize").warning(
                "thaig2p unavailable (%s: %s); Thai IPA serves the thai2rom "
                "fallback, re-probing in %ss", type(e).__name__, e,
                _THAI_IPA_PROBE_RETRY_SECONDS)
        _thai_ipa_probe_failed_at = time.monotonic()
        return _THAI_IPA_FALLBACK


def _reset_thai_ipa_engine_probe() -> None:
    """Forget the probe's memoized success and failure backoff (tests)."""
    global _thai_ipa_engine_ok, _thai_ipa_probe_failed_at
    with _thai_ipa_probe_lock:
        _thai_ipa_engine_ok = None
        _thai_ipa_probe_failed_at = None


# Keeps the functools-style reset working for the review repro / ad-hoc tooling
# written against the old @lru_cache version.
_detect_thai_ipa_engine.cache_clear = _reset_thai_ipa_engine_probe


def _make_thai_romanizer():
    """Return a Thai Royal Institute romanization function.

    Uses pythainlp with engine="thai2rom" — produces RTGS-compatible output
    with correct consonant clusters (the native ``royin`` engine mangles
    clusters like กล→kn, ปร→pn).  Tokenizes first via ``_thai_tokenize()``,
    romanizes each token, then joins with spaces.
    """
    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _normalize_thai(_strip_ass(text))
        tokens = _thai_tokenize(clean)
        parts = []
        for token in tokens:
            if _has_thai(token):
                parts.append(_thai_romanize_cached(token, 'thai2rom'))
            elif token.strip():
                parts.append(token)
        return _polish_romaji(' '.join(p for p in parts if p.strip()),
                              capitalize=False)

    return romanize


def _make_thai_annotation_func():
    """Return a Thai per-token annotation span producer.

    Uses ``_thai_tokenize()`` (shared with the block romanizer) to segment
    Thai text, then romanizes each token via ``thai2rom`` engine (RTGS-compatible
    output with correct consonant clusters).
    Non-Thai tokens (Latin, numerals, spaces) pass through with reading=None.
    """
    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _normalize_thai(_strip_ass(text))
        tokens = _thai_tokenize(clean)
        spans = []
        for token in tokens:
            if not token.strip():
                spans.append((token, None))
            elif _has_thai(token):
                rom = _thai_romanize_cached(token, 'thai2rom')
                spans.append((token, rom if rom else None))
            else:
                spans.append((token, None))
        return spans

    return get_spans


def _make_thai_paiboon_romanizer():
    """Return a Paiboon+-style Thai romanizer with tone diacritics.

    Uses ``thai2rom`` engine as the base (the native ``royin`` engine mangles
    consonant clusters like กล→kn), then layers per-syllable tone information
    on top as combining diacritics on the vowel nucleus.  Mid tone is unmarked.

    Vowel digraphs are remapped to Paiboon equivalents: ae→ɛ, ue→ɯ.
    Syllables within multi-syllabic words are joined with hyphens.
    """
    from pythainlp.tokenize import syllable_tokenize
    from pythainlp.util import tone_detector

    def _romanize_syllable(syl):
        if syl in _THAI_SPECIAL_CASES:
            return _THAI_SPECIAL_CASES[syl]
        rom = _thai_romanize_cached(syl, 'thai2rom')
        rom = _paiboon_remap_vowels(rom)
        try:
            tone = tone_detector(syl)
        except (IndexError, Exception):
            import logging
            logging.debug("tone_detector fallback to mid tone for fragment: %r", syl)
            tone = 'm'
        return _add_tone_diacritic(rom, tone)

    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _normalize_thai(_strip_ass(text))
        tokens = _thai_tokenize(clean)
        parts = []
        for token in tokens:
            if _has_thai(token):
                # Check whole-token special case before syllable splitting
                if token in _THAI_SPECIAL_CASES:
                    parts.append(_THAI_SPECIAL_CASES[token])
                    continue
                syllables = syllable_tokenize(token)
                syl_parts = [_romanize_syllable(s) for s in syllables if s.strip()]
                if syl_parts:
                    parts.append('-'.join(syl_parts))
            elif token.strip():
                parts.append(token)
        return _polish_romaji(' '.join(p for p in parts if p.strip()),
                              capitalize=False)

    return romanize


def _make_thai_paiboon_annotation_func():
    """Return a Paiboon+ per-token annotation span producer with tone diacritics.

    Uses ``_thai_tokenize()`` (shared with the block romanizer) to segment
    Thai text, then romanizes each token with per-syllable Paiboon+ diacritics.
    """
    from pythainlp.tokenize import syllable_tokenize
    from pythainlp.util import tone_detector

    def _romanize_token(token):
        if token in _THAI_SPECIAL_CASES:
            return _THAI_SPECIAL_CASES[token]
        syllables = syllable_tokenize(token)
        syl_parts = []
        for s in syllables:
            if not s.strip():
                continue
            if s in _THAI_SPECIAL_CASES:
                syl_parts.append(_THAI_SPECIAL_CASES[s])
                continue
            rom = _thai_romanize_cached(s, 'thai2rom')
            rom = _paiboon_remap_vowels(rom)
            try:
                tone = tone_detector(s)
            except (IndexError, Exception):
                import logging
                logging.debug("tone_detector fallback to mid tone for fragment: %r", s)
                tone = 'm'
            syl_parts.append(_add_tone_diacritic(rom, tone))
        return '-'.join(syl_parts) if syl_parts else ''

    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _normalize_thai(_strip_ass(text))
        tokens = _thai_tokenize(clean)
        spans = []
        for token in tokens:
            if not token.strip():
                spans.append((token, None))
            elif _has_thai(token):
                rom = _romanize_token(token)
                spans.append((token, rom if rom else None))
            else:
                spans.append((token, None))
        return spans

    return get_spans


def _thai_ipa_call(token: str, ipa_engine: "tuple[str, str] | None" = None) -> str:
    """Transliterate a single Thai token to compact IPA, using *ipa_engine*
    (a ``_detect_thai_ipa_engine()`` result) or, if None, the detected
    best-available engine. Empty/whitespace tokens return ''.
    """
    func_name, engine = ipa_engine or _detect_thai_ipa_engine()
    if func_name == 'transliterate':
        raw = _thai_transliterate_cached(token, engine)
        return _compact_thaig2p(raw) if raw else ''
    # Fallback: thai2rom via romanize — loses tones but consonants right.
    # Reported, so the route returns this line but never caches it as "IPA".
    note_degraded_output()
    return _thai_romanize_cached(token, engine) or ''


def _make_thai_ipa_romanizer():
    """Return a Thai IPA romanizer.

    Uses pythainlp's ``thaig2p`` (neural grapheme-to-phoneme) engine via
    ``transliterate()`` — emits real IPA with tone contour marks
    (˥˦˧˨˩). Falls back to ``thai2rom`` (RTGS-ish, no tones) when
    ``thaig2p`` is unavailable.
    """
    def romanize(text: str) -> str:
        if not text:
            return ''
        clean = _normalize_thai(_strip_ass(text))
        tokens = _thai_tokenize(clean)
        parts = []
        # Resolved ONCE per line, at its first Thai token: the probe's failure
        # backoff can expire mid-line, and resolving per token would then mix
        # thai2rom and thaig2p output inside one (cached) line.
        ipa_engine = None
        for token in tokens:
            if _has_thai(token):
                ipa_engine = ipa_engine or _detect_thai_ipa_engine()
                ipa = _thai_ipa_call(token, ipa_engine)
                if ipa:
                    parts.append(ipa)
            elif token.strip():
                parts.append(token)
        return _polish_romaji(' '.join(p for p in parts if p.strip()),
                              capitalize=False)

    return romanize


def _make_thai_ipa_annotation_func():
    """Return a Thai IPA per-token annotation span producer."""
    def get_spans(text: str) -> list:
        if not text:
            return []
        clean = _normalize_thai(_strip_ass(text))
        tokens = _thai_tokenize(clean)
        spans = []
        ipa_engine = None      # once per line — see _make_thai_ipa_romanizer
        for token in tokens:
            if not token.strip():
                spans.append((token, None))
            elif _has_thai(token):
                ipa_engine = ipa_engine or _detect_thai_ipa_engine()
                ipa = _thai_ipa_call(token, ipa_engine)
                spans.append((token, ipa if ipa else None))
            else:
                spans.append((token, None))
        return spans

    return get_spans


def _apply_thai_word_boundaries(text: str) -> str:
    """Insert thin spaces (U+2009) at word boundaries in Thai text.

    Gives learners word segmentation cues without breaking Thai script
    rendering (Thai script shaping is not contextual — spaces don't alter
    glyph forms).  Only inserts thin spaces between consecutive non-whitespace
    tokens; existing whitespace is preserved.
    """
    if not text or not _has_thai(text):
        return text
    clean = _normalize_thai(_strip_ass(text))
    tokens = _thai_tokenize(clean)
    parts = []
    for i, token in enumerate(tokens):
        if i > 0 and token.strip() and parts and parts[-1].strip():
            parts.append('\u2009')
        parts.append(token)
    return ''.join(parts)


def get_annotation_func(lang_code: str, system: str = None):
    """Return a character/token-aligned annotation span producer, or None.

    The returned callable has the signature::

        get_spans(text: str) -> list[(str, str | None)]

    Each tuple is (original_text, reading_or_None).  A non-None reading is
    returned only when the token needs annotation:
      - Japanese: kanji tokens get hiragana readings (token-aligned)
      - Chinese (Mandarin): each hanzi gets pinyin or Zhuyin (character-aligned,
        read in its jieba word's context — the romanization line's syllable)
      - Chinese (Cantonese): each hanzi gets Jyutping (character-aligned)

    Hiragana, katakana, Latin, punctuation, and non-CJK characters always
    carry None — they need no annotation.

    Parameters
    ----------
    lang_code : str
        BCP 47 language tag.
    system : str | None
        Override the auto-detected phonetic system.  One of "pinyin",
        "zhuyin", "jyutping", or None (auto-detect from lang_code).

    For Japanese, internally creates a shared pipeline via
    _make_japanese_pipeline().  When called alongside get_romanizer() for
    the same lang_code (as in get_lang_config()), prefer
    get_japanese_pipeline() to share one MeCab tagger instance.

    Returns None for languages without character-aligned annotations.
    """
    # Only a system this language's engine actually offers survives (see
    # effective_phonetic_system) — so "pinyin" on a Japanese / Korean / Thai
    # code no longer hands back the CHINESE annotator.
    system = effective_phonetic_system(lang_code, system)
    primary = (lang_code or "").lower().split("-")[0].split("_")[0]

    # Explicit system override — works for any Chinese variant.  The Mandarin
    # annotators read Traditional text through the same t2s bridge as the
    # line (same _mandarin_script decision as get_romanizer), so the ruby and
    # the line give every character the same context-aware syllable.
    if system == "pinyin":
        return _make_chinese_annotation_func(variant=_mandarin_script(lang_code))
    if system == "zhuyin":
        return _make_zhuyin_annotation_func(variant=_mandarin_script(lang_code))
    if system == "jyutping":
        return _make_jyutping_annotation_func()

    if primary == "ja":
        resolve_spans, _ = _make_japanese_pipeline()
        return resolve_spans

    if primary == "yue":
        return _make_jyutping_annotation_func()

    if primary == "zh":
        # Auto-detect from variant (classify_chinese_variant) — same routing
        # as get_romanizer:
        #   zh-HK → Jyutping (HK = Cantonese in practice)
        #   everything else → Pinyin, Traditional included (Taiwan uses
        #   Pinyin now; Zhuyin is opt-in via phonetic_system).  The same
        #   function an explicit "pinyin" request gets, so default and
        #   explicit share one cache key with identical output.
        variant = classify_chinese_variant(lang_code)
        if variant == "yue":
            return _make_jyutping_annotation_func()
        return _make_chinese_annotation_func(variant=_mandarin_script(lang_code))

    # R4 — per-word/per-token annotation for alphabetic scripts
    if primary == "ko":
        return _make_korean_annotation_func()

    if primary in _CYRILLIC_LANG_CODES:
        return _make_cyrillic_annotation_func(primary)

    if primary == "th":
        if system == "paiboon":
            return _make_thai_paiboon_annotation_func()
        if system == "ipa":
            return _make_thai_ipa_annotation_func()
        return _make_thai_annotation_func()  # RTGS default

    # R5-3 — Brahmic per-akshara annotation (shared splitter across
    # the six Indic scripts shipped in R5-2).
    if primary in _BRAHMIC_BLOCKS:
        return _make_brahmic_annotation_func(primary)

    return None


# ---------------------------------------------------------------------------
# Word-level tokens for per-word vocab lookup (VOCAB_LOOKUP.md Phase 0)
# ---------------------------------------------------------------------------
# get_annotation_func() produces per-token (Japanese) / per-character (Chinese)
# annotation SPANS.  build_word_tokens() groups those spans into WORDS — the
# clickable unit for the /define dictionary lookup — carrying the dictionary
# lemma + POS the JA pipeline already computes, the jieba word boundaries the ZH
# romanizer already knows, and (Phase 3) the kiwipiepy morphology the Korean
# analyzer provides.  Japanese, Chinese (all variants) and Korean produce
# tokens; every other language returns [].
#
# A token is a 6-tuple: (word, lemma_or_None, pos_list, reading_or_None,
# span_start, span_length) where spans[span_start : span_start + span_length]
# compose the word.

_t2s_converter = None


def _get_t2s():
    """Lazily-built, cached OpenCC Traditional→Simplified converter (jieba's
    dict is Simplified-oriented).  Cached so per-line token building across a
    batch doesn't reconstruct it each call."""
    global _t2s_converter
    if _t2s_converter is None:
        import opencc  # lazy
        _t2s_converter = opencc.OpenCC('t2s')
    return _t2s_converter


def _zh_segment(clean: str, *, traditional: bool) -> tuple:
    """``(words, lookup)`` for a Mandarin line — THE segmentation shared by the
    ruby, the romanization line and the word tokens.

    ``words`` are jieba words as surface slices of `clean` (concatenation ==
    `clean`).  ``lookup`` is the text readings are looked up on, aligned 1:1
    with `clean`: `clean` itself for Simplified; for Traditional, its OpenCC
    t2s form — jieba's dictionary AND pypinyin's phrase data are both
    Simplified-oriented (pypinyin reads 銀行 yín xíng but 银行 yín háng).

    Mapping the Simplified words back onto the original characters by length
    is only sound while t2s preserves length.  Every entry in the bundled
    OpenCC t2s tables does (checked 2026-09: 4113 characters + 277 phrases,
    all same-length), but that is a property of a data file, not a
    guarantee: if the converted line ever differs in length, the bridge is
    unprovable and the Traditional text is segmented and read AS-IS
    (``lookup`` None) — never mapped with shifted boundaries, which would
    hand a word, and its readings, to the wrong characters.

    Memoized for subtitle-sized lines: /annotate computes the ruby AND the
    word tokens from this for every line, and the extension then asks
    /romanize for the same lines — one t2s + jieba pass serves all three.
    Pure function of its arguments (nothing mutates the jieba / OpenCC
    dictionaries at runtime); ``words`` is a tuple so a cached value can't be
    mutated by a caller."""
    if len(clean) <= _ZH_SEGMENT_MEMO_MAX_CHARS:
        return _zh_segment_memo(clean, traditional)
    return _zh_segment_compute(clean, traditional)


# Memo bounds for the Mandarin reading path (_zh_segment, _hanzi_run_readings,
# _bridged_reading_ok, _hanzi_readings_tone3).  Measured growth, both
# scripts, Pinyin + Zhuyin: realistic input (the 2474-line regression corpus
# plus 12k random-hanzi lines) ~7.6 MB traced (tracemalloc); adversarial
# input that fills EVERY memo to maxsize (1024 unique 256-character lines of
# one-hanzi words + 10k unique 16-hanzi runs) ~10 MB traced, ~+18 MB RSS
# (HEAD, with no memos, +1 MB on the same input).  Bounded either way — the
# lru_cache maxsizes are the bound, not the input.  An episode is
# ~500-1000 unique lines, so the segmentation memo holds one (the /annotate →
# /romanize pair the extension sends lands on the same worker); lines longer than
# _ZH_SEGMENT_MEMO_MAX_CHARS skip it (a subtitle line is ~10-40 characters,
# the per-item API cap is 5000), and runs longer than
# _HANZI_RUN_MEMO_MAX_CHARS skip theirs (a run lives inside one jieba word).
_ZH_SEGMENT_MEMO_MAX_CHARS = 256
_HANZI_RUN_MEMO_MAX_CHARS = 16


@functools.lru_cache(maxsize=1024)
def _zh_segment_memo(clean: str, traditional: bool) -> tuple:
    return _zh_segment_compute(clean, traditional)


def _zh_segment_compute(clean: str, traditional: bool) -> tuple:
    if not clean:
        return (), clean
    if not traditional:
        return tuple(_zh_cut(clean)), clean
    simplified = _get_t2s().convert(clean)
    if len(simplified) != len(clean):
        return tuple(_zh_cut(clean)), None
    # 看著 → 看着, 妳 → 你: aspect 著 and the Traditional-only pronouns, which
    # OpenCC leaves alone and neither jieba nor pypinyin knows (著 read zhù).
    simplified = zh_words.bridge_traditional(simplified)
    words = []
    pos = 0
    for sw in _zh_cut(simplified):
        words.append(clean[pos:pos + len(sw)])
        pos += len(sw)
    return tuple(words), simplified


@functools.lru_cache(maxsize=4096)
def _simplified_word(word: str) -> str:
    return _get_t2s().convert(word)


def _zh_cut(simplified: str) -> list:
    """jieba's words for a Simplified line, with its boundary mistakes repaired
    (loom_core/zh_words.py).  Concatenation of the result == the input."""
    import jieba  # lazy
    import logging as _logging
    _logging.getLogger('jieba').setLevel(_logging.WARNING)
    words = list(jieba.cut(simplified))          # loads the dictionary
    return zh_words.refine_words(words, jieba.dt.FREQ.get, _simplified_word)


def _jieba_words(clean: str, *, traditional: bool = False) -> list:
    """Word boundaries for `clean` as surface slices of the ORIGINAL text —
    the word tokens' segmentation, which is by construction the one the ruby
    and the romanization line use (_zh_segment, incl. the Traditional→
    Simplified bridge).  Concatenation of the returned words == `clean`."""
    return list(_zh_segment(clean, traditional=traditional)[0])


@functools.lru_cache(maxsize=4096)
def _hanzi_readings_tone3(char: str) -> frozenset:
    """Every reading pypinyin knows for *char*, as TONE3 with the neutral tone
    written 5 (行 → {xing2, hang2, heng2, xing4, hang4}).  Empty when pypinyin
    has no data for the character.  Cached: the set of hanzi is bounded."""
    from pypinyin import pinyin, Style  # lazy
    try:
        got = pinyin(char, style=Style.TONE3, heteronym=True,
                     neutral_tone_with_five=True, errors='ignore')
    except Exception:  # noqa: BLE001 — unknown → no proof, caller falls back
        return frozenset()
    return frozenset(got[0]) if got else frozenset()


def _bridged_reading_ok(orig: str, simp: str, reading: str) -> bool:
    """May *reading* — the context reading of *simp*, the t2s image of *orig*
    — be shown over the ORIGINAL character?

    Only if it is a reading the original character actually has.  t2s merges
    characters that are read differently: 隻 (zhī only) → 只, whose own default
    is zhǐ; 鬥 (dòu) → 斗 (dǒu/dòu).  The Simplified context is what fixes
    銀行/重慶/音樂, but a reading that belongs only to the MERGED character
    must never be put over the Traditional one.  A neutral tone is accepted
    when the original has that syllable in any tone — phrase data
    neutralizes (便宜 pián yi, 頭髮 tóu fa) where per-character lists rarely
    carry the neutral form.  No data for the original → no proof → False.

    Known trade-off (accepted): "a reading the original has" includes rare
    ones, so where no phrase drives the Simplified run, a Traditional
    character takes the Simplified character's DEFAULT whenever it is merely
    listed for the original — 捱 ái → āi (挨's default), 紮 zā → zhā in
    紮馬尾, literary 興 "mood" xìng → xīng, a lone 僕 pú → pū.  Across the ~100
    characters where the two defaults differ and the bridged one is accepted,
    the switch is mostly an improvement (麽 me, 蔔 bo, 閡 hé, 柵 zhà, 匱 kuì,
    綏 suí, 興奮 xīng), and 頗 → pǒ is the Taiwan-standard reading (ㄆㄛˇ; pō
    is the mainland one).  Telling "phrase-driven" from "default" would need
    pypinyin's own phrase segmentation; a per-character exception list would
    be curation, not a rule.

    Memoized: the (original, image, reading) triples of a real episode are a
    small, heavily repeated set, and the TONE3 conversion is most of the cost."""
    if orig == simp:
        return True
    return _bridged_reading_ok_memo(orig, simp, reading)


@functools.lru_cache(maxsize=4096)
def _bridged_reading_ok_memo(orig: str, simp: str, reading: str) -> bool:
    own = _hanzi_readings_tone3(orig)
    if not own:
        return False
    try:
        from pypinyin.contrib.tone_convert import to_tone3  # lazy
        t3 = to_tone3(reading, neutral_tone_with_five=True)
    except Exception:  # noqa: BLE001 — not a pinyin syllable → no proof
        return False
    if t3 in own:
        return True
    return t3.endswith('5') and t3[:-1] in {r[:-1] for r in own}


def _hanzi_run_readings(run: str, style) -> list:
    """One reading per character of an all-hanzi *run*, read as ONE unit so
    pypinyin's phrase data applies (银行 → yín háng).  If pypinyin does not
    return exactly one item per character (nothing observed does; it is the
    alignment the callers index by), the run is read character by character
    instead — the pre-context behaviour, never a shifted reading.

    Memoized per (run, style): runs are words (我们, 什么, 这个 …) and repeat
    constantly, and pypinyin — Zhuyin especially — is the bulk of the cost."""
    if len(run) <= _HANZI_RUN_MEMO_MAX_CHARS:
        return _hanzi_run_readings_memo(run, style)
    return _hanzi_run_readings_compute(run, style)


@functools.lru_cache(maxsize=8192)
def _hanzi_run_readings_memo(run: str, style) -> tuple:
    return _hanzi_run_readings_compute(run, style)


def _hanzi_run_readings_compute(run: str, style) -> tuple:
    from pypinyin import pinyin  # lazy
    items = pinyin(run, style=style, errors='default')
    if len(items) == len(run):
        got = [item[0] for item in items]
    else:
        got = [pinyin(ch, style=style, errors='default')[0][0] for ch in run]
    return tuple(_ordinal_yi_citation(run, got, style))


# 一 as a number being counted or an ordinal is never tone-sandhied (第一个
# dì yī gè, 十一点 shí yī diǎn, 一月份 yī yuè fèn "January") — but pypinyin
# sandhis it in exactly those places: it reads a run with its OWN phrase
# matching, so inside the jieba word 第一个 it matches the phrase 一个 (yígè,
# "one of") and puts cardinal sandhi on an ordinal, and a few of its phrase
# entries carry the error themselves (第一名 yì, 十一点 yì, 第一次世界大战 yí,
# 一月(份) yí, 一年级 yì, 一等奖 yì).  The per-character ruby this replaced read
# every 一 alone and so always showed yī there; these two rules restore the
# citation tone for those positions only, in the shared readings (ruby AND
# line):
#   - 一 directly after 第 or a numeral character IN THE SAME RUN (one jieba
#     word) — 第一个, 十一个, 二十一个, 第一代, 第十一个, 第一百零一个.  The
#     same-run condition is load-bearing: 千万|一定 ("be sure to") and
#     他们三|一起 end a jieba word on 万/三, and their 一 is a cardinal whose
#     sandhi (yídìng, yìqǐ) is right.  A coefficient 一 after a numeral
#     (一千一百, where pypinyin's data mixes yī and yì for the two 一) gets
#     its citation tone too — the dictionary form, never a wrong reading.
#   - a run that STARTS with one of the unambiguously ordinal words below
#     (January as 一月份/一月底, first grade, first prize, and the counting
#     idiom 一五一十 yī wǔ yī shí — its second 一 the first rule covers).
#     Run-initial only: 月复一月 ("month after month") is one month each
#     time, yí yuè.
#     Bare 一月 is deliberately NOT listed: it is January in 明年一月 but
#     "one month" in 不出一月 / 一月之内 / 看看的一月 (costume dramas and
#     literary text), and jieba gives both the same word; it keeps
#     pypinyin's yí, as the Simplified line always printed.
# Everything else — 一个 yí, 一定 yí, 一起 yì, 一样 yī — keeps pypinyin's
# phrase tones, which the Simplified line has always printed.  Simplified and
# Traditional forms are both listed: a Traditional run is normally read on
# its t2s form, but falls back to its own characters when the bridge can't be
# proven (_mandarin_readings).
_ORDINAL_YI_AFTER = frozenset('第零二三四五六七八九十百千万萬亿億')
_ORDINAL_YI_WORDS = ('一月份', '一月底', '一年级', '一年級', '一等奖', '一等獎', '一五一十')


def _ordinal_yi_citation(run: str, readings: list, style) -> list:
    """*readings* (one per character of *run*) with every ordinal / counted
    一 set to its citation reading (yī / ㄧ) — see _ORDINAL_YI_AFTER."""
    if '一' not in run:
        return readings
    citation = None
    for k, ch in enumerate(run):
        if ch != '一':
            continue
        if (k > 0 and run[k - 1] in _ORDINAL_YI_AFTER) or (
                k == 0 and run.startswith(_ORDINAL_YI_WORDS)):
            if citation is None:
                from pypinyin import pinyin  # lazy
                citation = pinyin('一', style=style, errors='default')[0][0]
            readings[k] = citation
    return readings


def _hanzi_word_readings(word: str, following: str, style) -> list:
    """_hanzi_run_readings of a Simplified *word*, read inside a phrase where its
    neighbour or its shape decides the reading (zh_words.reading_context)."""
    context = zh_words.reading_context(word, following)
    if context is None:
        return _hanzi_run_readings(word, style)
    phrase, positions = context
    readings = _hanzi_run_readings(phrase, style)
    return [readings[k] for k in positions]


def _mandarin_readings(clean: str, *, traditional: bool, style) -> tuple:
    """``(words, readings)`` for Mandarin Pinyin / Zhuyin — ONE reading per
    character of `clean`, chosen from WORD context.

    THE single source of Mandarin syllables: the per-character ruby
    (_make_mandarin_annotation_func) shows ``readings`` as-is and the
    romanization line (_make_mandarin_romanizer) formats the very same list
    word by word, so the two can never disagree about a character.

    ``words`` is the jieba segmentation (_zh_segment); ``readings[i]`` is the
    reading of ``clean[i]`` for a CJK ideograph (_is_cjk) and None for
    everything else — punctuation, Latin, digits, whitespace — exactly the
    characters the per-character ruby always annotated.

    Each maximal run of ideographs inside a jieba word is read as a unit by
    pypinyin (phrase data: 行 is háng in 银行, xíng in 行走).  Tones are what
    pypinyin's data gives for that word — citation tones, except where its
    PHRASE entries themselves encode 一/不 sandhi (一定 yí, 不要 bú, but
    一样 yī): no sandhi rule is applied on top.  That is what the Simplified
    line always printed, and the ruby now agrees with it — with ONE
    correction to pypinyin's data, applied to the shared readings so the
    line gets it too: an ordinal / counted 一 (第一个, 十一点, 一月份) keeps
    its citation tone (_ordinal_yi_citation).

    Traditional (``traditional=True``) is read on its t2s Simplified form,
    run by run, and a run's bridged readings are used only when EVERY
    character that t2s changed may take its reading
    (_bridged_reading_ok); otherwise the run is read on its original
    characters — which is also what an unprovable bridge (_zh_segment:
    ``lookup`` None) gets for the whole line.  Either way a reading is only
    ever computed for, and placed on, its own character."""
    from pypinyin import Style  # lazy
    words, lookup = _zh_segment(clean, traditional=traditional)
    readings = [None] * len(clean)
    end = 0
    for w, word in enumerate(words):
        i, end = end, end + len(word)
        while i < end:
            if not _is_cjk(clean[i]):
                i += 1
                continue
            j = i
            while j < end and _is_cjk(clean[j]):
                j += 1
            run = clean[i:j]
            src = lookup[i:j] if lookup is not None else run
            following = ''
            if j == end and w + 1 < len(words):
                following = (lookup or clean)[end:end + len(words[w + 1])]
            if src == run:
                got = _hanzi_word_readings(run, following, style)
            else:
                tone = _hanzi_word_readings(src, following, Style.TONE)
                if all(_bridged_reading_ok(o, s, r) for o, s, r in zip(run, src, tone)):
                    got = tone if style == Style.TONE else _hanzi_word_readings(src, following, style)
                else:
                    got = _hanzi_word_readings(run, following, style)
            readings[i:j] = got
            i = j
    return words, readings


def _mandarin_word_syllables(word: str, word_readings: list, style) -> list:
    """The line's syllables for one jieba *word* containing ideographs: the
    context readings for its ideographs (the ruby's, verbatim), and for any
    non-ideograph run inside the word (A股, 〇) what pypinyin renders it as —
    what the line printed when it handed pypinyin the whole word."""
    from pypinyin import pinyin  # lazy
    out = []
    n = len(word)
    i = 0
    while i < n:
        j = i
        if _is_cjk(word[i]):
            while j < n and _is_cjk(word[j]):
                j += 1
            out.extend(word_readings[i:j])
        else:
            while j < n and not _is_cjk(word[j]):
                j += 1
            out.extend(item[0] for item in pinyin(word[i:j], style=style, errors='default'))
        i = j
    return out


def _is_lookupable_word(s: str) -> bool:
    """True for a word worth a dictionary affordance — excludes pure
    punctuation / whitespace runs (which get no clickable token)."""
    return any(c.isalnum() or _is_cjk(c) for c in s)


# Content-bearing 助動詞 that carry their own dictionary meaning and must NOT be
# absorbed into a preceding NOUN by the word-token grouping (they'd lose the
# lookup + have no grammar-pill fallback on a noun head).  らしい = evidential
# "seems/apparently".  みたい/よう/そう are 形状詞 (not 助動詞), so not a concern here.
_JA_CONTENT_AUX_LEMMAS = frozenset({"らしい"})


def _japanese_tokens(spans: list, annotation_func) -> list:
    """Group MeCab morpheme spans into WORD tokens (VOCAB_LOOKUP.md Phase 2 §1).

    UniDic over-segments: 食べさせられた → 食べ／させ／られ／た.  Reusing the romaji
    verb-chain merge mask (`_should_merge_for_romaji`) collapses a content word +
    its trailing auxiliaries/inflections into one clickable token whose lemma is
    the HEAD morpheme's dictionary form (→ 食べる, so /define hits).  Particles
    and nouns stay their own tokens (the mask keeps those boundaries).

    Also carries the CONTEXTUAL reading (§2): the concatenated kana of the
    group's morphemes with the topic particle は rendered わ (matching the romaji
    line), so the card shows how the surface is actually pronounced."""
    meta_fn = getattr(annotation_func, "_loom_ja_meta", None)
    meta = meta_fn() if callable(meta_fn) else {}
    token_meta = meta.get('token_meta', [])
    merge_mask = meta.get('merge_mask', [])
    particle_ha = meta.get('particle_ha', set())
    # Source-whitespace spans resolve_spans interleaved (see its Phase 4).  They
    # are transparent to the grouping — the merge mask already carries a chain
    # through them, and the auxiliary absorption below looks past them — so a
    # predicate MeCab read straight through a line break (言っ\nた) stays ONE
    # word.  They never start or end a word (the punctuation trim drops them),
    # and they are kept out of its surface + reading: the span range still
    # covers the layout, the lookup word does not ("言った", never "言っ\nた").
    layout = meta.get('layout', frozenset())
    morphs = meta.get('morphs', [])
    if len(morphs) != len(spans):
        return []  # not this func's own spans (unexpected) — omit, don't mis-map

    # 1. The inflection chains: the romaji merge mask + absorbed auxiliaries.
    chains = []
    n = len(spans)
    i = 0
    while i < n:
        # Extend the group while the merge mask says span j joins span j+1.
        j = i
        while j < n - 1 and j < len(merge_mask) and merge_mask[j]:
            j += 1
        # WORD-TOKEN grouping additionally absorbs trailing auxiliaries (助動詞)
        # that the ROMAJI merge mask deliberately splits for readability — namely
        # ます/です (_should_merge_for_romaji keeps 'kikoete masu' un-joined).  A
        # copula/politeness/tense 助動詞 attaches backward to its predicate, so the
        # whole predicate is ONE lookup word: 聞こえてます → 聞こえる (+ a 'polite'
        # grammar feature), never a clickable ます dead-ending into 枡 (masu,
        # "measuring box", a noun).  This does NOT touch merge_mask, so romaji
        # still splits.  EXCEPTION: a CONTENT-bearing 助動詞 (らしい — the evidential
        # "seems/apparently") is NOT absorbed: after a NOUN the mask leaves it
        # standalone and it has its own JMdict entry, so 風邪らしい must stay
        # 風邪 + らしい, not collapse to 風邪 ("a cold") and silently drop the
        # evidential (nouns get no grammar pill).  After a predicate the mask
        # already merges らしい, so this exclusion only affects the noun case.
        # The next MORPHEME is looked for past any layout whitespace, so
        # "聞こえて ます" absorbs its ます exactly like 聞こえてます.
        while True:
            k = j + 1
            while k < n and k in layout:
                k += 1
            if (
                k < n
                and k < len(token_meta)
                and token_meta[k][1] == '助動詞'
                and token_meta[k][0] not in _JA_CONTENT_AUX_LEMMAS
            ):
                j = k
            else:
                break
        chains.append((i, j))
        i = j + 1

    # 2. Words: compounds, counters, frozen phrases (loom_core/ja_words.py).
    tokens = []
    for lo, hi, lemma in ja_words.group_words(morphs, chains):
        # Trim leading/trailing punctuation-only spans so the clickable word is
        # the word itself, not the word plus its trailing ellipsis/quote (は… →
        # は, そうか… → か).  A span is "content" if it holds any alnum/CJK char;
        # a merged 補助記号 like … is not, so it drops out of the surface.
        # Layout spans are trimmed the same way (they are never a word's edge).
        while lo <= hi and (lo in layout or not _is_lookupable_word(spans[lo][0])):
            lo += 1
        while hi >= lo and (hi in layout or not _is_lookupable_word(spans[hi][0])):
            hi -= 1
        if lo > hi:
            continue
        inside = [k for k in range(lo, hi + 1) if k not in layout]
        word = "".join(spans[k][0] for k in inside)
        # Contextual reading: kanji spans carry a kana reading; kana spans
        # read as themselves; particle は → わ.
        reading = "".join("わ" if k in particle_ha else (spans[k][1] or spans[k][0]) for k in inside)
        # The part of speech of a word with a prefix (お|金) is its head's.
        head = next((morphs[k] for k in inside if morphs[k].pos1 != '接頭辞'), morphs[lo])
        if not lemma:
            lemma = ja_words.word_lemma([morphs[k] for k in inside]) or word
        tokens.append((word, lemma, [head.pos1] if head.pos1 else [], reading or None, lo, hi - lo + 1))
    return tokens


def _chinese_tokens(text: str, spans: list, lang_code: str) -> list:
    """Group per-character Chinese spans into jieba words.  Spans are atomic
    characters over _strip_ass(text), so a jieba word of N chars maps to N
    consecutive spans — exact alignment, no sub-span boundary risk."""
    clean = _strip_ass(text)
    if len(spans) != len(clean):
        return []  # alignment broken (unexpected) — omit tokens, don't mis-map
    # Traditional-script text (zh-Hant, and Cantonese, written in Traditional
    # characters) goes through the t2s bridge before jieba's Simplified dict.
    # Decided by the SAME classifier as cache_lang — the routes pass cache_lang
    # here, and an exact-string set used to send zh-Hant-TW / zh-MO / zh_TW
    # through jieba unbridged (臺|灣的|颱|風季節).
    traditional = classify_chinese_variant(lang_code) in ("zh-Hant", "yue")
    tokens = []
    offset = 0
    for w in _jieba_words(clean, traditional=traditional):
        n = len(w)
        if n and _is_lookupable_word(w):
            # lemma == word (no inflection), except a Traditional spelling the
            # dictionary lacks (甚麼 → 什麼); reading None → card uses /define's
            # pinyin.  Token tuple shape matches Japanese (…, reading, start, len).
            lemma = zh_words.traditional_lemma(w) if traditional else w
            tokens.append((w, lemma, [], None, offset, n))
        offset += n
    return tokens


# Korean word tokenization (VOCAB_LOOKUP.md Phase 3).  Korean annotation spans
# are per-SYLLABLE (like Chinese), so — as with jieba for Chinese — we need a
# real morphological analyzer to group syllables into WORDS and, crucially, to
# recover each word's DICTIONARY FORM (먹었어요 → 먹다) so /define hits the KRDict
# headword.  kiwipiepy is the analyzer: pip-installable (manylinux wheels, no
# system deps → clean on Railway), actively maintained, good quality.
_kiwi = None
_kiwi_failed = False


def _get_kiwi():
    """Lazily-built, cached kiwipiepy Kiwi analyzer.  Returns None (once) if the
    package isn't installed / fails to load — Korean tokens then degrade to []
    exactly like an unsupported language, never raising into the request."""
    global _kiwi, _kiwi_failed
    if _kiwi is not None:
        return _kiwi
    if _kiwi_failed:
        return None
    try:
        from kiwipiepy import Kiwi  # lazy — heavy model load, build once
        _kiwi = Kiwi()
    except Exception:  # noqa: BLE001 — any import/model failure → graceful None
        _kiwi_failed = True
        return None
    return _kiwi


# kiwipiepy (Sejong) tags that ATTACH to the preceding content word rather than
# starting their own: particles (J*), verb/adjective endings (E*), derivational
# suffixes (XS*), and the copula 이다 (VCP — enclitic on its noun).  Everything
# not here and not punctuation is a content HEAD that starts a new word.
_KO_ATTACH_TAGS = frozenset({
    "JKS", "JKC", "JKG", "JKO", "JKB", "JKV", "JKQ", "JX", "JC",  # particles
    "EP", "EF", "EC", "ETN", "ETM",                               # endings
    "XSN", "XSV", "XSA", "XSM",                                   # deriv suffixes
    "VCP",                                                        # copula 이다
})
# Punctuation / symbol tags — break the current word and get no clickable token.
_KO_PUNCT_TAGS = frozenset({"SF", "SP", "SS", "SE", "SO", "SW"})
# Predicate heads whose dictionary form is stem + 다 (kiwipiepy normalizes the
# stem, incl. irregular conjugations: 도왔어요 → 돕 → 돕다; 예뻐요 → 예쁘 → 예쁘다).
_KO_PREDICATE_TAGS = frozenset({"VV", "VA", "VX", "VCN"})
# Derivational suffixes that turn a noun/root into a predicate: 하다/되다 verbs
# (XSV) and 하다 adjectives (XSA).  KRDict lists the DERIVED form (교역 + 하 →
# 교역하다; 깨끗 + 하 → 깨끗하다), so the lemma must reconstruct it, not stop at the
# bare noun/root (깨끗/XR isn't even a standalone headword).
_KO_DERIV_PRED_TAGS = frozenset({"XSV", "XSA"})


def _ko_has_space(sub: str) -> bool:
    """True if a between-morphemes slice contains whitespace (a real word break,
    vs the zero-gap / overlapping spans within one inflected word)."""
    return any(c.isspace() for c in sub)


def _korean_lemma(head_form: str, head_tag: str, deriv_form: str) -> "str | None":
    """Dictionary form (KRDict headword) for a Korean word group.

    - noun/root + 하/되 derivational suffix → head + suffix + 다 (교역 → 교역하다);
    - a bare predicate head → head + 다 (먹다);
    - anything else → the head form as-is (nouns, adverbs, …)."""
    if not head_form:
        return None
    if deriv_form:
        return head_form + deriv_form + "다"
    if head_tag in _KO_PREDICATE_TAGS:
        return head_form + "다"
    return head_form


def _korean_tokens(text: str, spans: list) -> list:
    """Group per-syllable Korean spans into WORD tokens via kiwipiepy.

    Spans are atomic characters over _strip_ass(text) (one per char, exactly
    like Chinese), so a kiwipiepy morpheme's char offset maps straight to a span
    index.  A content-head morpheme (noun / verb / adjective / adverb / …) opens
    a word; trailing particles + endings + suffixes attach to it; a char gap
    (space) or the next content head closes it.  The word's clickable surface is
    the original slice (먹었어요) and its lemma is the head's dictionary form
    (먹다) so /define resolves against the KRDict headword — the Korean analogue
    of the Japanese morpheme→word merge."""
    clean = _strip_ass(text)
    if len(spans) != len(clean):
        return []  # alignment broken (unexpected) — omit tokens, don't mis-map
    kiwi = _get_kiwi()
    if kiwi is None:
        return []

    tokens: list = []
    # cur = [start, end, head_form, head_tag, deriv_form] for the word in
    # progress (deriv_form = the 하/되 suffix that derived a predicate, or "").
    cur: list | None = None

    def flush() -> None:
        nonlocal cur
        if cur is None:
            return
        s, e, head_form, head_tag, deriv_form = cur
        word = clean[s:e]
        if _is_lookupable_word(word):
            lemma = _korean_lemma(head_form, head_tag, deriv_form) or word
            pos = [head_tag] if head_tag else []
            tokens.append((word, lemma, pos, None, s, e - s))
        cur = None

    for m in kiwi.tokenize(clean):
        # kiwipiepy marks irregular vs regular conjugation with a "-I"/"-R"
        # suffix (VA-I, VV-R, …); the base tag is what our tag sets key on.
        base = m.tag.split("-", 1)[0]
        start, end = m.start, m.start + m.len
        if base in _KO_PUNCT_TAGS:
            flush()
            continue
        # An attach morpheme joins the current word UNLESS a space separates
        # them.  The looser "no whitespace between" test (vs exact adjacency) is
        # load-bearing: irregular conjugations contract stem + ending into a
        # shared syllable, so kiwipiepy reports OVERLAPPING char spans for them
        # (즐거워요 → 즐겁 [0,3) + 어요 [2,4)).  Overlap ⇒ same word.
        joins = (
            base in _KO_ATTACH_TAGS
            and cur is not None
            and (start < cur[1] or not _ko_has_space(clean[cur[1]:start]))
        )
        if joins:
            if end > cur[1]:
                cur[1] = end  # extend (max — overlapping spans mustn't shrink it)
            if base in _KO_DERIV_PRED_TAGS and not cur[4]:
                cur[4] = m.form  # 하/되 derived a predicate → reconstruct 다-form
        else:
            flush()
            cur = [start, end, m.form, base, ""]
    flush()
    return tokens


# ---- Generic tokenizer (space-delimited languages via simplemma) ---------- #
#
# The FALLBACK path under the custom morphological analyzers above.  Romance /
# Germanic / Scandinavian / Slavic languages are space-delimited, so tokenizing
# is trivial (word runs by regex); the only real work is LEMMATIZATION so the
# clickable word resolves to its dictionary headword (comieron → comer).  That's
# delegated to simplemma (one lightweight dep, ~50 languages).  This never
# overrides a custom tokenizer — build_word_tokens checks the custom langs FIRST
# and only reaches here for languages with no bespoke path.  Fail-soft: if
# simplemma is absent or errors, the lemma degrades to the surface form.

# A "word": a run of letters + combining marks (Unicode-aware, no digits/
# underscore), allowing an internal apostrophe or hyphen (e.g. French l'homme).
# Combining marks MUST be part of a word — Brahmic dependent vowel signs (matras)
# and Arabic/Hebrew diacritics are separate codepoints that stdlib `\w` excludes
# (Python's isalnum() is False for a mark), which would truncate करना → करन and
# strand every Devanagari/Tamil/Telugu/Arabic word.  The `regex` module's
# \p{L}\p{M} handles every script at once; if it's unavailable we fall back to
# the stdlib class (correct for Latin/Cyrillic — the only langs we enable without
# it — but matra-lossy, so a mark-bearing script is never opted in until `regex`
# is confirmed present).
try:
    import regex as _regex  # C-ext, manylinux wheels — added to requirements.txt

    _GENERIC_WORD_RE = _regex.compile(r"[\p{L}\p{M}]+(?:['’\-][\p{L}\p{M}]+)*")
except Exception:  # pragma: no cover - dependency-absent fallback
    _GENERIC_WORD_RE = re.compile(r"[^\W\d_]+(?:['’\-][^\W\d_]+)*", re.UNICODE)

# Romance languages elide a proclitic before a vowel and join it with an
# apostrophe (fr l'école, d'un, j'ai; it l'ho, l'inglese).  Orthographically the
# apostrophe is a WORD BOUNDARY, so "l'école" is really "l' + école" — but our
# word regex keeps it as one token and the whole thing never hits the dictionary
# (it was the entire top-misses list for fr/it in the quality harness).  We peel
# a LEADING clitic only when it's ≤2 letters: that captures every elided clitic
# (l d j n m t s c qu) while leaving genuine apostrophe-lexemes whole
# (aujourd'hui, quelqu'un, presqu'île — their stems are longer than 2).
_ELISION_PRIMARIES = frozenset({"fr", "it", "ca", "oc"})


def _split_elision(word: str, offset: int, primary: str) -> list:
    """Split leading elided proclitics off *word*; return [(subword, start, elided), …].

    Only peels a clitic of ≤2 letters immediately before an apostrophe, so
    Romance elisions separate but genuine apostrophe-words stay intact.  For
    non-elision languages (or words with no apostrophe) returns
    [(word, offset, False)].

    The third element marks a PEELED CLITIC.  It is what keeps
    `_elision_lemma` from firing on ordinary words: the `un` of "un chat" must
    keep its own lemma, while the `un` of "un'amica" resolves to `una`.
    """
    if primary not in _ELISION_PRIMARIES or ("'" not in word and "’" not in word):
        return [(word, offset, False)]
    parts: list = []
    i, n = 0, len(word)
    while i < n:
        ap = next((j for j in range(i, n) if word[j] in "'’"), -1)
        if ap != -1 and 1 <= ap - i <= 2:
            parts.append((word[i:ap], offset + i, True))
            i = ap + 1
        else:
            break
    parts.append((word[i:], offset + i, False))
    return [(w, o, e) for (w, o, e) in parts if w]


# An elided proclitic, mapped to the full word it stands for — for LOOKUP ONLY.
# The peeled clitic is a real headword in its own right, so without this the
# card answers the wrong question with total confidence: `l'` in l'école
# returned "The twelfth letter of the French alphabet" and `qu'` in qu'il
# returned "alternative spelling of ku" (a JAPANESE romanization entry).  On
# real corpus text 7.4% of French tokens (163/2191) were bare clitics — every
# one a wrong answer that scores as a HIT, since a gloss did come back.
#
# Genuinely ambiguous cases resolve to the commonest reading rather than
# nothing: French l' is le OR la, and Italian l' is il/lo/la — but any article
# beats a letter-of-the-alphabet entry.  ca/oc are deliberately absent: the
# splitter serves them, but nothing has been measured there to justify a guess.
#
# Italian's object/adverbial clitics elide exactly like French's (m'ha = mi ha,
# t'amo = ti amo, s'è = si è, n'è = ne è, v'è = vi è) and were left on the
# bare-letter path — `t'` answered "The name of the Latin script letter T".
# n' is `ne` (the partitive "of it/of them" — n'ho, n'è valsa la pena), not
# `non`, whose elision is archaic/poetic; v' is `vi` ("there" in v'è, "you" in
# v'ho detto), both senses on the one Wiktionary headword.  The articulated
# prepositions (dell', all', nell', quest'…) are NOT peeled at all — their
# stems exceed the ≤2-letter rule — so they miss the dictionary rather than
# answer wrongly; peeling them would mean a second splitter rule, out of scope.
_ELISION_LEMMA = {
    "fr": {"qu": "que", "l": "le", "d": "de", "j": "je", "c": "ce",
           "n": "ne", "m": "me", "t": "te", "s": "se"},
    "it": {"d": "di", "c": "ci", "l": "il", "un": "una",
           "m": "mi", "t": "ti", "s": "si", "n": "ne", "v": "vi"},
}


def _elision_lemma(clitic: str, primary: str, parts: list, idx: int) -> str:
    """Lookup key for a peeled clitic (falls back to the normal lemma path)."""
    table = _ELISION_LEMMA.get(primary) or {}
    key = clitic.lower()
    full = table.get(key)
    if full is None:
        return _generic_lemma(clitic, primary) or clitic
    # French s' is `se` (reflexive) nearly always, but `si` before il/ils —
    # and "s'il vous plaît" is common enough to be worth the special case.
    # EXACT match on the pronoun, not a prefix: s'illumine / s'illustre are
    # reflexive `se` + a verb that merely begins with "il".  Compared on the
    # first hyphen-separated component, because the word regex keeps internal
    # hyphens and the informal "s'il-vous-plaît" arrives as one piece.
    if primary == "fr" and key == "s":
        nxt = parts[idx + 1][0].lower() if idx + 1 < len(parts) else ""
        if nxt.split("-")[0] in ("il", "ils"):
            return "si"
    return full


_simplemma_loaded = None


def _generic_lemma(word: str, lang: str) -> str:
    """simplemma lemma for *word* in *lang*; the surface form if simplemma is
    unavailable / doesn't know the language (fail-soft, never raises)."""
    global _simplemma_loaded
    if _simplemma_loaded is None:
        try:
            import simplemma  # noqa: F401 — probe once
            _simplemma_loaded = True
        except Exception:
            _simplemma_loaded = False
    if not _simplemma_loaded:
        return word
    try:
        import simplemma
        return simplemma.lemmatize(word, lang=lang) or word
    except Exception:
        return word


def _generic_tokens(text: str, lang_code: str) -> list:
    """Word tokens for a space-delimited language: each letter-run is a clickable
    word, its lemma from simplemma so /define hits the dictionary headword.  No
    ruby (Latin/Cyrillic scripts), so reading=None and pos=[] — the card uses the
    dictionary's own reading + POS.  Offsets are char positions over the stripped
    text, consistent with the CJK/Korean token contract."""
    clean = _strip_ass(text)
    primary = (lang_code or "").lower().split("-")[0].split("_")[0]
    tokens: list = []
    for m in _GENERIC_WORD_RE.finditer(clean):
        parts = _split_elision(m.group(), m.start(), primary)
        for idx, (word, start, elided) in enumerate(parts):
            if not _is_lookupable_word(word):
                continue
            # A peeled clitic looks up the word it stands for; everything else
            # takes the normal lemma path.  Display is untouched either way.
            lemma = (_elision_lemma(word, primary, parts, idx) if elided
                     else (_generic_lemma(word, primary) or word))
            tokens.append((word, lemma, [], None, start, len(word)))
    return tokens


def _remap_char_offsets_to_spans(tokens: list, spans: list) -> list:
    """Convert generic word tokens from CODEPOINT offsets to SPAN indices.

    The generic tokenizer (_generic_tokens) reports each word's `start`/`length`
    as codepoint positions over the stripped text — the right contract when the
    language has no annotation `spans` (Latin: the client renders one plain
    segment per codepoint).  But some generic-path languages ALSO have an
    annotation func, so /annotate emits BOTH spans + codepoint-offset tokens:
      - Brahmic (hi/bn/ta/te/gu/pa): per-akshara ruby spans (नमस्ते = 3 aksharas
        but the word token spans 6 codepoints).
      - Cyrillic (ru/uk/…): per-word + interleaved-space spans.
    The client groups words by SPAN INDEX (one rendered segment per span), so
    raw codepoint offsets mis-align and the word never becomes clickable.

    The annotation spans concatenate to the same stripped text codepoint-for-
    codepoint (every char is preserved as an akshara / word / space / passthrough
    segment), so each span owns a known codepoint range.  Re-express every token
    as the run of spans its codepoint range OVERLAPS.  Overlap (not exact-
    boundary) is deliberate: it survives boundary skew between the two
    tokenizers — e.g. the word regex yields "привет" (letters only) while the
    Cyrillic span is "привет," (comma attached) — mapping the token onto the
    whole span rather than dropping it.  A token overlapping no span is dropped
    (defensive; keeps it non-interactive rather than mis-wrapping)."""
    # Codepoint [start, end) each span occupies over the stripped text.
    bounds: list = []
    acc = 0
    for base, _reading in spans:
        n = len(base)
        bounds.append((acc, acc + n))
        acc += n
    out: list = []
    for tok in tokens:
        word, lemma, pos, reading, start_cp, len_cp = tok
        t_start, t_end = start_cp, start_cp + len_cp
        first = last = None
        for i, (s_start, s_end) in enumerate(bounds):
            if s_start < t_end and s_end > t_start:  # ranges overlap
                if first is None:
                    first = i
                last = i
        if first is None:
            continue
        out.append((word, lemma, pos, reading, first, last - first + 1))
    return out


# Custom, per-language tokenizers (morphological analyzers) — ALWAYS preferred;
# build_word_tokens dispatches to them first.  ko needs kiwipiepy at runtime; if
# it's absent, tokens degrade to [] and capabilities still won't expose ko
# because no ko dictionary would be present either.
SUPPORTED_TOKEN_PRIMARIES = frozenset({"ja", "zh", "yue", "ko"})

# Generic simplemma path — enabled PER LANGUAGE, and only after a corpus quality
# check (scripts/dict_quality_check.py) clears the bar.  simplemma supports ~50
# languages; we opt them in deliberately rather than flip them all on at once.
# Whether a language is actually *definable* is still gated on a dictionary
# existing (capabilities intersects this with SELECT DISTINCT lang), so listing a
# language here before its dictionary is ingested is harmless.
GENERIC_TOKEN_PRIMARIES = frozenset(
    {
        # Tier-1 (2026-07-10): Romance / Germanic / Scandinavian
        "es", "fr", "de", "it", "pt", "sv", "nl",
        # Tier-2 (2026-07-10): Slavic / Indic / Turkic / Austronesian / Nordic +
        # Romance — each cleared dict_quality_check.py on Tatoeba text.  hi/ru/uk
        # are non-Latin (Devanagari/Cyrillic) — depend on the regex \p{L}\p{M}
        # word pattern above (matras/diacritics kept in-word).  (Norwegian
        # deferred: kaikki ships it as the macrolanguage `no`, which simplemma
        # doesn't lemmatize — needs a no→nb lemmatizer mapping + a harness pass.)
        "ru", "pl", "ro", "da", "cs", "uk", "hi", "tr", "id",
        # English as a SOURCE language (2026-07-10) — the largest learner audience;
        # monolingual en→en glosses (kaikki English Wiktextract).  simplemma "en".
        "en",
    }
)


def is_token_supported(lang_code: str) -> bool:
    """True if build_word_tokens can produce word tokens for *lang_code* — via a
    custom analyzer OR the generic simplemma path.

    Canonicalized through `cache_lang`, like engine_version: splitting the RAW
    code meant an ffprobe 3-letter tag (`spa`, `fre`, `ger` — what Matroska
    emits and what the desktop/web paths read) resolved to an unknown primary,
    so the route produced NO tokens and not one word on the track was
    clickable, even though the language is fully supported under its 2-letter
    code.
    """
    from .styles import cache_lang  # lazy: styles imports this module

    primary = cache_lang(lang_code or "").split("-")[0].lower()
    return primary in SUPPORTED_TOKEN_PRIMARIES or primary in GENERIC_TOKEN_PRIMARIES


# Speaker markup in a subtitle cue.  CJK streaming subs prefix a large share of
# cues with the speaker's name in brackets — （フリーレン）, 【名】, [孫悟空] — or an SFX
# description （戦闘音）; multi-speaker cues additionally split utterances with a
# leading dash, usually across a newline: "-[孫悟空]我拷！\n-[唐三藏]你…" (corpus:
# JA 35.5% carry a leading label, ZH 4.4% are multi-speaker).  All of it is
# hard-of-hearing metadata, not dialogue.  Loom keeps it in DISPLAY (annotation
# `spans` still reconstruct the full cue, honoring "Loom enhances information, not
# destroys it") but excludes it from ANALYSIS: no dead-end clickable word-token
# over a name/dash, and no proper-noun/dash noise on the romaji line.
#
# A speaker-turn marker sits at the START of the cue or right after a newline: an
# optional turn dash then an optional bracket label, OR a bare bracket label.
# Body capped at 16 chars so it can't swallow a sentence that merely opens with a
# paren.  The inline single-line "-你好 -再见" form only has its LEADING dash caught
# (its interior dash is left) — deliberately, to avoid stripping space-padded
# content dashes (3 - 5); the real corpus multi-speaker form is newline-separated.
_SPEAKER_TURN_MARKER = re.compile(
    r"(?:^|(?<=\n))[ \t　]*"
    r"(?:"
    r"[\-‐‑‒–—―−－][ \t　]*(?:[（(【\[][^）)】\]\n]{1,16}[）)】\]][ \t　]*)?"
    r"|[（(【\[][^）)】\]\n]{1,16}[）)】\]][ \t　]*"
    r")"
)

# Backwards-compatible narrower matcher: a SINGLE leading label (finding ①).
_LEADING_SPEAKER_LABEL = re.compile(
    r"^[ \t　]*[\-‐‑‒–—―−－]?[ \t　]*"
    r"[（(【\[][^）)】\]\n]{1,16}[）)】\]][ \t　\n]*"
)


def _sub_speaker_markers(pattern: "re.Pattern", text: str, repl: str, count: int = 0) -> str:
    """``pattern.sub(repl, text, count=count)``, matched against the label AS
    DISPLAYED — i.e. with author inline-furigana READINGS removed.

    Japanese subtitles gloss a name inside its own speaker label: "（金田(かなだ)）
    おい". A label body is "anything up to the first closing bracket", so the
    reading's ")" closed the label early — the match was "（金田(かなだ)" and the
    romaji line kept the stray "）" (") Oi, mate") — and the 16-char body cap
    counted the reading, so a long name with a long gloss stopped being a label
    at all.  Matching over the view that drops each INLINE_FURIGANA_RE reading
    (the same shape resolve_spans strips before display) sees "（金田）"; each
    match is then mapped back and removed from the ORIGINAL text, so inline
    furigana OUTSIDE the markup survives for the romanizer's tier-1 readings.

    A line with no inline furigana — author furigana needs KANA glued to a
    kanji, so this is every zh/ko line — takes ``pattern.sub`` itself, byte for
    byte: those languages aren't engine-bumped with this fix, and their romaji
    cache is keyed on this function's output.
    """
    if not INLINE_FURIGANA_RE.search(text):
        return pattern.sub(repl, text, count=count)
    # view = text minus each "(reading)"; index[k] = text position of view[k].
    # Only the characters right after a kanji are ever dropped, so "^" and the
    # "(?<=\n)" lookbehind see the same line starts in the view as in the text.
    view_parts: list[str] = []
    index: list[int] = []
    cur = 0
    for m in INLINE_FURIGANA_RE.finditer(text):
        view_parts.append(text[cur:m.end(1)])   # through the kanji…
        index.extend(range(cur, m.end(1)))
        cur = m.end()                           # …the "(reading)" is skipped
    view_parts.append(text[cur:])
    index.extend(range(cur, len(text)))
    view = "".join(view_parts)
    out: list[str] = []
    cur = 0
    for k, m in enumerate(pattern.finditer(view)):
        if count and k >= count:
            break
        # Both marker patterns consume at least a bracket or dash (never empty),
        # and end on a bracket, dash or whitespace — never on a kanji — so a
        # reading glued to the label's last kanji lies INSIDE [start, end).
        start, end = index[m.start()], index[m.end() - 1] + 1
        out.append(text[cur:start])
        out.append(repl)
        cur = end
    out.append(text[cur:])
    return "".join(out)


def strip_leading_speaker_label(text: str) -> str:
    """Return *text* with a single leading （名）/【名】/[名] speaker/SFX label removed.
    A cue that is ENTIRELY a label is returned unchanged (no dialogue body to
    prefer).  See strip_speaker_markup for the multi-speaker generalization."""
    stripped = _sub_speaker_markers(_LEADING_SPEAKER_LABEL, text or "", "", count=1)
    return stripped if stripped.strip() else (text or "")


def strip_speaker_markup(text: str) -> str:
    """Remove ALL speaker-turn markers (leading label + each newline-leading
    dash/label) from *text* for the romanization line (a separate display line,
    so no per-char misalignment).  A cue that is ENTIRELY markup is returned
    unchanged.  Newlines are preserved; runs of spaces collapse to one.  A label
    carrying author inline furigana — （金田(かなだ)） — is removed whole
    (_sub_speaker_markers)."""
    if not text:
        return text
    out = _sub_speaker_markers(_SPEAKER_TURN_MARKER, text, " ")
    out = re.sub(r"[ \t　]{2,}", " ", out).strip()
    return out if out.strip() else text


def _split_off_speaker_markup(text: str) -> list:
    """*text* cut at both edges of every speaker-turn marker, so each marker and
    each stretch of dialogue between markers can be morphologically analyzed on
    its own (see resolve_spans Phase 1); ``"".join()`` of the result is *text*.
    ``[text]`` when there is no markup — or a NUL, where MeCab stops reading and
    resolve_spans keeps the unread tail as one span, which a cut would break."""
    if not text or "\x00" in text:
        return [text]
    cuts = {0, len(text)}
    for m in _SPEAKER_TURN_MARKER.finditer(text):
        cuts.update(m.span())
    cuts = sorted(cuts)
    return [text[a:b] for a, b in zip(cuts, cuts[1:])]


def _speaker_markup_span_indices(spans: list) -> frozenset:
    """Span indices covered by any speaker-turn marker, so their word-tokens can
    be dropped.  Works in the SPAN-INDEX space the client uses to group clickable
    words (build_word_tokens).  A marker that IS the entire cue is NOT dropped
    (nothing else to show)."""
    if not spans:
        return frozenset()
    ranges: list = []
    acc = 0
    for s in spans:
        n = len(s[0] or "")
        ranges.append((acc, acc + n))
        acc += n
    if acc == 0:
        return frozenset()
    full = "".join((s[0] or "") for s in spans)
    drop: set = set()
    for m in _SPEAKER_TURN_MARKER.finditer(full):
        c0, c1 = m.start(), m.end()
        if c1 <= c0 or (c0 == 0 and c1 >= acc):  # empty, or the whole cue is markup
            continue
        for i, (a, b) in enumerate(ranges):
            if a < c1 and b > c0:  # span overlaps the marker
                drop.add(i)
    return frozenset(drop)


def _ja_speaker_markup_span_indices(spans: list) -> frozenset:
    """Japanese: _speaker_markup_span_indices, except that a cue made of NOTHING
    but markup is content — none of its markers is dropped.

    The shared rule only spares a single marker that is the whole cue.  Several
    markers that together are the whole cue — an SFX line plus a label line,
    "（ため息）\\n（金田）", "（ドアが開く）\\n（アルミン）" — have no dialogue to
    prefer either, and the romaji route already treats them as content:
    strip_speaker_markup returns an all-markup cue unchanged and the line reads
    "(Tameiki)(Kaneda)".  Dropping every token left that cue with a romaji line
    and not one clickable word.  This is the same test (the text left once
    every marker is removed is blank).  Japanese-only: the zh/ko token paths
    keep the shared rule, byte for byte (their cache is not engine-bumped for
    it).  resolve_spans hides generated readings on exactly these spans too.
    """
    drop = _speaker_markup_span_indices(spans)
    if drop:
        full = "".join((s[0] or "") for s in spans)
        if not _SPEAKER_TURN_MARKER.sub("", full).strip():
            return frozenset()
    return drop


def _drop_speaker_markup_tokens(tokens: list, spans: list, indices=None) -> list:
    """Drop word-tokens whose starting span falls within a speaker-turn marker.
    `tokens` are (word, lemma, pos, reading, start, length); `start` is a span
    index.  No-op when there is no markup.  `indices` picks the marker-span rule
    (default _speaker_markup_span_indices)."""
    drop = (indices or _speaker_markup_span_indices)(spans)
    if not drop:
        return tokens
    return [t for t in tokens if t[4] not in drop]


def _drop_speaker_markup_tokens_cp(tokens: list, text: str) -> list:
    """Codepoint-offset variant for the generic (Latin) path, where tokens carry
    CHAR offsets over _strip_ass(text) and there are no annotation spans.  Drops a
    token whose start codepoint falls within a speaker-turn marker — so a Spanish
    (HOMBRE) label or a French/English "- A\\n- B" turn name isn't a clickable
    dead-end.  Markers spanning the WHOLE cue are kept (a bare SFX line, e.g.
    "(Risas)", has no dialogue body to prefer)."""
    if not tokens or not text:
        return tokens
    clean = _strip_ass(text)
    n = len(clean)
    ranges = [
        (m.start(), m.end())
        for m in _SPEAKER_TURN_MARKER.finditer(clean)
        if m.end() > m.start() and not (m.start() == 0 and m.end() >= n)
    ]
    if not ranges:
        return tokens
    return [t for t in tokens if not any(a <= t[4] < b for a, b in ranges)]


def build_word_tokens(text: str, lang_code: str, spans: list, annotation_func) -> list:
    """Word-level tokens over the annotation `spans` (VOCAB_LOOKUP.md Phase 0).

    `spans` and `annotation_func` are the ones the caller already computed via
    get_annotation_func()/get_lang_config — reused here so token and span
    boundaries can't diverge (for the CJK/Korean paths).  Custom analyzers are
    tried FIRST; a space-delimited language with no bespoke path falls through to
    the generic simplemma tokenizer.  Returns [] for unsupported languages.

    Speaker markup (（名） labels + multi-speaker dashes) contributes no clickable
    tokens (metadata, not vocab) — it still renders (spans keep it), it just isn't
    a lookup dead-end."""
    primary = (lang_code or "").lower().split("-")[0].split("_")[0]
    if primary == "ja":
        return _drop_speaker_markup_tokens(_japanese_tokens(spans, annotation_func), spans,
                                           indices=_ja_speaker_markup_span_indices)
    if primary in ("zh", "yue"):
        return _drop_speaker_markup_tokens(_chinese_tokens(text, spans, lang_code), spans)
    if primary == "ko":
        return _drop_speaker_markup_tokens(_korean_tokens(text, spans), spans)
    if primary in GENERIC_TOKEN_PRIMARIES:
        tokens = _generic_tokens(text, lang_code)
        # _generic_tokens reports CODEPOINT offsets.  When this language ALSO
        # has annotation spans (Brahmic aksharas, Cyrillic words), the client
        # groups words by span index, so remap onto span indices.  With no
        # spans (Latin: annotation_func is None → spans == []) codepoint offsets
        # are already the right contract (client renders one segment/codepoint).
        if spans:
            return _drop_speaker_markup_tokens(
                _remap_char_offsets_to_spans(tokens, spans), spans)
        return _drop_speaker_markup_tokens_cp(tokens, text)
    return []


def get_japanese_pipeline():
    """Return the shared Japanese pipeline for optimized call sites.

    Returns ``(resolve_spans, spans_to_romaji)`` — see _make_japanese_pipeline()
    for full documentation.  This is the public entry point used by
    get_lang_config() to create one MeCab tagger shared between the
    furigana and romaji consumers.

    Returns ``(None, None)`` for non-Japanese contexts (caller should check).
    """
    return _make_japanese_pipeline()


def build_annotation_html(spans: list, mode: str = 'ruby') -> str:
    """Convert a span list from get_annotation_func() into annotation HTML.

    Parameters
    ----------
    spans : list[(str, str|None)]
        Output of get_annotation_func(text).  Each tuple is (original, reading).
    mode : str
        Rendering strategy:

        - ``"ruby"`` (default): ``<ruby>base<rt>reading</rt></ruby>`` — browser-
          native ruby layout.  Best for CJK (furigana, pinyin) and the default
          for all languages.
        - ``"interlinear"``: inline-block two-row containers with the reading on
          top and base text below.  Better for long alphabetic annotations that
          overflow ruby positioning.
        - ``"inline"``: ``base(reading)`` parenthetical — lightweight, no special
          CSS needed.  Useful as a compact fallback.

    Returns an empty string for an empty span list.
    """
    if not spans:
        return ''

    if mode == 'interlinear':
        parts = []
        for orig, reading in spans:
            if reading:
                parts.append(
                    f'<span class="ilb">'
                    f'<span class="ilb-r">{reading}</span>'
                    f'<span class="ilb-b">{orig}</span>'
                    f'</span>'
                )
            else:
                parts.append(orig)
        return ''.join(parts)

    if mode == 'inline':
        parts = []
        for orig, reading in spans:
            if reading:
                parts.append(f'{orig}({reading})')
            else:
                parts.append(orig)
        return ''.join(parts)

    # Default: ruby mode
    parts = []
    for orig, reading in spans:
        if reading:
            parts.append(f'<ruby>{orig}<rt>{reading}</rt></ruby>')
        else:
            parts.append(orig)
    return ''.join(parts)


def get_romanizer(lang_code: str, phonetic_system: str = None):
    """Return a romanization callable for *lang_code*, or None.

    The returned callable has the signature::

        romanize(text: str) -> str

    It accepts a raw subtitle line (may contain ASS override tags) and returns
    a plain-text phonetic string suitable for display as the Romanized layer.

    Returns None for:
    - Roman-script languages that need no phonetic annotation (en, de, fr, …)
    - Languages whose romanization library has not yet been wired in
    - Unknown or empty language codes

    Args:
        lang_code: BCP 47 language tag, e.g. ``"ja"``, ``"zh-cn"``, ``"ko"``.
                   Unknown codes are handled gracefully — no exception is raised.
        phonetic_system: Override for languages with multiple romanization
                         systems.  Thai: ``"rtgs"``, ``"paiboon"``, ``"ipa"``.
    """
    # Only a system this language's engine actually offers survives; anything
    # else (another family's system, junk) means the language default — the
    # same resolution get_lang_config NAMES the cache key with.
    phonetic_system = effective_phonetic_system(lang_code, phonetic_system)
    # Normalise: lower-case, extract primary subtag
    primary = (lang_code or "").lower().split("-")[0].split("_")[0]

    # Chunk R2 — Chinese (Pinyin / Zhuyin / Jyutping, jieba-segmented) ✅
    # Variant defaults (classify_chinese_variant):
    #   zh-Hant / zh-TW / zh-MO    → Pinyin (Taiwan uses Pinyin now; Zhuyin is
    #                                opt-in via phonetic_system)
    #   zh-HK                      → Jyutping (HK's spoken language is Cantonese;
    #                                practically every zh-HK-tagged subtitle track
    #                                carries Cantonese — see also language.py's
    #                                Cantonese discriminator that already flags
    #                                zh-HK as suspect-Cantonese)
    #   zh / zh-Hans / zh-CN / etc → Pinyin
    # Explicit phonetic_system ("pinyin" | "zhuyin" | "jyutping") always wins.
    if primary == "zh":
        variant = classify_chinese_variant(lang_code)
        # Script of the TEXT, for the Mandarin romanizers' t2s bridge: zh-HK
        # tracks are written in Traditional characters too.  Shared with
        # get_annotation_func, so the ruby takes the same bridge decision.
        script = _mandarin_script(lang_code)
        if phonetic_system == "jyutping":
            return _make_jyutping_romanizer()
        if phonetic_system == "zhuyin":
            return _make_zhuyin_romanizer(variant=script)
        if phonetic_system == "pinyin":
            return _make_pinyin_romanizer(variant=script)
        # Auto-resolve.
        if variant == "yue":
            return _make_jyutping_romanizer()
        # Same romanizer as an explicit "pinyin" request (script = the text's
        # script, so Traditional keeps the t2s bridge in front of jieba).
        return _make_pinyin_romanizer(variant=script)

    # Chunk R2c — Cantonese Jyutping (pycantonese) ────────────────── ✅
    if primary == "yue":
        return _make_jyutping_romanizer()

    # Chunk R3/R3c — Japanese resolved-kana romaji (pipeline) ─────── ✅
    if primary == "ja":
        resolve_spans, spans_to_romaji = _make_japanese_pipeline()
        def _ja_romanize(text: str) -> str:
            if not text:
                return ''
            return spans_to_romaji(resolve_spans(text))
        return _ja_romanize

    # Chunk R4 — Korean (korean-romanizer, Revised Romanization) ──── ✅
    if primary == "ko":
        return _make_korean_romanizer()

    # Chunk R4 — Cyrillic (cyrtranslit) ───────────────────────────── ✅
    if primary in _CYRILLIC_LANG_CODES:
        return _make_cyrillic_romanizer(primary)

    # Chunk R4 — Thai (pythainlp) ──────────────────────────────────── ✅
    if primary == "th":
        if phonetic_system == "paiboon":
            return _make_thai_paiboon_romanizer()
        if phonetic_system == "ipa":
            return _make_thai_ipa_romanizer()
        return _make_thai_romanizer()  # RTGS default

    # Chunk R5-2 — Indic scripts (aksharamukha → IAST) ────────────── ✅
    if primary in _INDIC_SCRIPTS:
        return _make_indic_romanizer(primary)

    # Chunk R5-4 phase (a) — Modern Hebrew block romanization ──────── ✅
    if primary == "he":
        return _make_hebrew_romanizer()

    # Chunk R5-4 remaining — Arabic (ar) block romanization ────────── ✅
    # Hybrid "learner" default (macrons + emphatic marks, sh/gh/th/dh/kh
    # digraphs); "din" for full DIN 31635; "loose" for ASCII-only.
    if primary == "ar":
        return _make_arabic_romanizer(phonetic_system=phonetic_system or "learner")

    # Chunk R5-4 remaining — Persian (fa) block romanization ───────── ✅
    # "learner" default collapses Arabic emphatics to Persian phonology;
    # "dmg" preserves scholarly marks + uses č / ž for چ ژ.
    if primary == "fa":
        return _make_persian_romanizer(phonetic_system=phonetic_system or "learner")

    # Chunk R5-4 remaining — Urdu (ur) block romanization ──────────── ✅
    # "learner" default: Hunterian-lite — retroflex underdots ṭ ḍ ṛ,
    # digraph aspirates (bh dh gh kh ph th ṭh ḍh ṛh), collapsed
    # emphatics, plain 'n' for nun-ghunnah.
    # "ala-lc": scholarly — preserves emphatics + uses candrabindu for
    # nun-ghunnah (n̐) + macron for yeh-barree (ē).
    if primary == "ur":
        return _make_urdu_romanizer(phonetic_system=phonetic_system or "learner")

    return None
