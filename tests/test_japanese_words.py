"""Japanese words on top of MeCab's morphemes (loom_core/ja_words.py): the word a
learner clicks, the dictionary form it opens, and the reading shown for it.

UniDic cuts 三時 / お金 / 日曜日 into pieces, files 帰る under 返る and reads 四時
as よんじ.  Each test is one class of that."""
import pytest

pytest.importorskip("fugashi")

from loom_core.romanize import build_word_tokens, get_annotation_func, get_romanizer  # noqa: E402

_ANNOTATE = get_annotation_func("ja")


def _tokens(text):
    return build_word_tokens(text, "ja", _ANNOTATE(text), _ANNOTATE)


def _words(text):
    return [t[0] for t in _tokens(text)]


def _token(text, word):
    return next(t for t in _tokens(text) if t[0] == word)


# --- boundaries -------------------------------------------------------------

@pytest.mark.parametrize("text, words", [
    ("三時に起きた", ["三時", "に", "起きた"]),
    ("二百三十円です", ["二百三十円です"]),
    ("1,000円だ", ["1,000円だ"]),
    ("第一に", ["第一", "に"]),
    ("日曜日に会う", ["日曜日", "に", "会う"]),
    ("一晩泊まる", ["一晩", "泊まる"]),
])
def test_numbers_and_weekdays_are_one_word(text, words):
    assert _words(text) == words


@pytest.mark.parametrize("text, word, lemma", [
    ("お金がない", "お金", "お金"),
    ("お母さんは", "お母さん", "お母さん"),
    ("不可能だ", "不可能だ", "不可能"),
    ("お待ちください", "お待ち", "お待ち"),
    ("日本語が好き", "日本語", "日本語"),
    ("自転車に乗る", "自転車", "自転車"),
    ("飛行機が飛ぶ", "飛行機", "飛行機"),
])
def test_prefix_and_bound_noun_join_their_head(text, word, lemma):
    assert _token(text, word)[1] == lemma


@pytest.mark.parametrize("text, word, lemma", [
    ("早く行けばよかった", "行けば", "行く"),
    ("行きたくない", "行きたくない", "行く"),
    ("もう帰らなくちゃ", "帰らなくちゃ", "帰る"),
    ("急に泣き出した", "泣き出した", "泣き出す"),
    ("静かにしなさい", "しなさい", "為る"),
])
def test_inflection_and_compound_verbs_stay_whole(text, word, lemma):
    assert _token(text, word)[1] == lemma


@pytest.mark.parametrize("text, word", [
    ("でも、行きたい", "でも"),
    ("だから言ったのに", "だから"),
    ("だから言ったのに", "のに"),
    ("何か食べる？", "何か"),
    ("誰もいない", "誰も"),
    ("雨かもしれない", "かもしれない"),
    ("どうして泣くの", "どうして"),
    ("どうしても行きたい", "どうしても"),
    ("すみません、遅れました", "すみません"),
])
def test_frozen_phrases_are_one_word_with_their_own_entry(text, word):
    assert _token(text, word)[1] == word


@pytest.mark.parametrize("text, words", [
    ("昨日君が見た", ["昨日", "君", "が", "見た"]),     # not the suffix くん
    ("俺さ、行くよ", ["俺", "さ", "行く", "よ"]),
    ("約百人", ["約", "百人"]),
    ("これは何かと聞く", ["これ", "は", "何", "か", "と", "聞く"]),
    ("どうしている？", ["どう", "している"]),
])
def test_words_that_must_stay_apart(text, words):
    assert _words(text) == words


# --- dictionary forms -------------------------------------------------------

@pytest.mark.parametrize("text, word, lemma", [
    ("家に帰る", "帰る", "帰る"),            # UniDic: 返る
    ("写真を撮った", "撮った", "撮る"),       # 取る
    ("速い車", "速い", "速い"),              # 早い
    ("田中さんが来た", "田中さん", "田中"),    # タナカ
    ("京都に行く", "京都", "京都"),           # キョウト
    ("僕を信じて", "信じて", "信じる"),        # 信ずる
    ("学生たちが", "学生たち", "学生"),
    ("私たちは", "私たち", "私たち"),
    ("そうなんだ", "んだ", "のだ"),
    ("男らしく生きろ", "男らしく", "男らしい"),
    ("食べ方がわからない", "食べ方", "食べ方"),
    ("ここにいる", "いる", "居る"),           # kana keeps the kanji lemma
])
def test_lemma_is_the_word_on_the_line(text, word, lemma):
    assert _token(text, word)[1] == lemma


# --- readings ---------------------------------------------------------------

@pytest.mark.parametrize("text, word, reading", [
    ("四時に", "四時", "よじ"),
    ("九時に", "九時", "くじ"),
    ("七月に", "七月", "しちがつ"),
    ("三本ある", "三本", "さんぼん"),
    ("一杯飲む", "一杯", "いっぱい"),
    ("三分待って", "三分", "さんぷん"),
    ("二十日に", "二十日", "はつか"),
    ("十四日に", "十四日", "じゅうよっか"),
    ("二十四日に", "二十四日", "にじゅうよっか"),
    ("日曜日に", "日曜日", "にちようび"),
    ("一日中寝た", "一日中", "いちにちじゅう"),
    ("世界中で", "世界中で", "せかいじゅうで"),
    ("今日中に", "今日中", "きょうじゅう"),
    ("仕事中に", "仕事中", "しごとちゅう"),
    ("お母さんは", "お母さん", "おかあさん"),
    ("お兄ちゃん、待って", "お兄ちゃん", "おにいちゃん"),
    ("お祖母ちゃんが", "お祖母ちゃん", "おばあちゃん"),
    ("日本人だ", "日本人だ", "にほんじんだ"),
    ("料理人が", "料理人", "りょうりにん"),
    ("調理人が", "調理人", "ちょうりにん"),
    ("交渉人が", "交渉人", "こうしょうにん"),
    ("外国人が", "外国人", "がいこくじん"),
    ("何をする", "何", "なに"),
    ("何時ですか", "何時です", "なんじです"),
    ("明日行く", "明日", "あした"),
])
def test_reading_follows_the_context(text, word, reading):
    assert _token(text, word)[3] == reading


def test_every_token_spells_its_spans():
    text = "昨日は三時に起きて、お金がなくて\\Nかもしれないと言っちゃった。"
    spans = _ANNOTATE(text)
    for word, _, _, _, start, count in build_word_tokens(text, "ja", spans, _ANNOTATE):
        assert "".join(s[0] for s in spans[start:start + count]) == word


def test_romaji_line_reads_the_counter_too():
    # The numeral that ends in ッ is written together with its counter.
    assert get_romanizer("ja")("もう一回").lower().endswith("ikkai")
