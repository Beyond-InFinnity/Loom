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
    ("難しいのである", "ので", "のだ"), ("難しいのでやめる", "ので", "ので"), ("寒いのでありがたい", "ので", "ので"),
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


# --- found by a corpus comparison: each fix, and what it must not undo ---------

@pytest.mark.parametrize("text, reading", [
    ("１０人", "にん"), ("１９人", "にん"), ("４０人", "にん"), ("５０人", "にん"), ("３人", "にん"),
    ("１０分", "ぷん"), ("１０本", "ぽん"), ("１０日", "か"), ("１００円", "えん"), ("第１０話", "わ"),
    ("10人", "にん"), ("10分", "ぷん"),
])
def test_full_width_numbers_count_like_any_other(text, reading):
    assert [s[1] for s in _ANNOTATE(text) if s[1]][-1] == reading
    assert _words(text) == [text]


@pytest.mark.parametrize("text, word", [
    ("１０．５倍だ", "１０．５倍だ"), ("１０.５％", "１０.５"), ("１，０００円", "１，０００円"),
    ("第１０回の", "第１０回"),
])
def test_full_width_number_is_one_word(text, word):
    assert word in _words(text)


@pytest.mark.parametrize("text, word, reading", [
    ("数日前に", "数日", "すうじつ"),
    ("二百十日", "二百十日", "にひゃくとおか"), ("一時金を", "一時金", "いちじきん"), ("２０日に", "２０日", "２０か"),
    ("数日雨が降り続いた", "数日", "すうじつ"),
    ("張本人だ", "張本人だ", "ちょうほんにんだ"),
    ("調理人が", "調理人", "ちょうりにん"),
    ("日本人が", "日本人", "にほんじん"),
    # 何 counting something
    ("何曲歌う", "何曲", "なんきょく"), ("何種類ある", "何種類", "なんしゅるい"),
    ("何回も", "何回", "なんかい"), ("何人いる", "何人", "なんにん"),
    ("何か食べたい", "何か", "なにか"), ("何もない", "何も", "なにも"),
    ("何を見る", "何", "なに"), ("何が好き", "何", "なに"), ("何に使う", "何", "なに"),
    ("何で来た", "何で", "なんで"), ("何の話", "何", "なん"),
])
def test_reading_found_on_the_corpus(text, word, reading):
    assert _token(text, word)[3] == reading


@pytest.mark.parametrize("text, nani", [
    ("何曲", "なん"), ("何種類", "なん"), ("何部屋", "なん"), ("何文字", "なん"), ("何チーム", "なん"),
    ("何試合", "なん"), ("何じゃこりゃ", "なん"), ("何だ", "なん"), ("何度も", "なん"),
    ("何か", "なに"), ("何も", "なに"), ("何を", "なに"), ("何が", "なに"), ("何色", "なに"),
    ("何語", "なに"), ("何勉強してるの", "なに"), ("何食べる", "なに"), ("何一つない", "なに"),
])
def test_nan_or_nani(text, nani):
    assert "".join(s[1] or s[0] for s in _ANNOTATE(text)).startswith(nani)


@pytest.mark.parametrize("text, words", [
    ("どうしていいか分からない", ["どう", "して", "いい", "か"]),
    ("どうしてほしい", ["どう", "して"]),
    ("どうしてあげたら", ["どう", "して"]),
    ("どうしておけば", ["どう", "して"]),
    ("どうしてもらう", ["どう", "して"]),
    ("どうして泣いてるの", ["どうして"]),
    ("どうしていないの", ["どうして"]),
    ("どうしていい人が死ぬの", ["どうして", "いい"]),
    ("どうしても行きたい", ["どうしても"]),
    ("それでいい", ["それ", "で"]),
    ("それで十分だ", ["それ", "で"]),
    ("それで、どうなったの", ["それで"]),
    ("それで彼は帰った", ["それで"]),
    ("それでも行く", ["それでも"]),
])
def test_phrase_is_whole_only_when_it_is_the_phrase(text, words):
    assert _words(text)[:len(words)] == words


@pytest.mark.parametrize("text, whole", [
    ("彼がいるのに気づいた", False), ("早起きするのに慣れる", False), ("泳ぐのに成功した", False),
    ("説得するのに失敗した", False), ("読むのに時間がかかる", False), ("泣いているのに気がついた", False),
    ("成功したのに失敗した", True), ("約束したのに来なかった", True), ("雨なのに出かけた", True),
    ("知ってるのに", True),
])
def test_noni_although_or_to_the_fact_that(text, whole):
    words = _words(text)
    assert ("のに" in words) is whole
    assert whole or "に" in words


@pytest.mark.parametrize("text, apart", [
    ("プレゼント気に入った", ("プレゼント", "気")), ("時間気にするな", ("時間", "気")),
    ("先生変だ", ("先生", "変だ")), ("先生席に戻って", ("先生", "席")),
    ("映画本当に", ("映画",)), ("先生方法がない", ("先生", "方法")), ("彼女服を買った", ("彼女", "服")),
    ("学校駅から遠い", ("学校", "駅")),
])
def test_a_noun_that_opens_its_own_phrase_is_not_glued(text, apart):
    words = _words(text)
    assert tuple(words[:len(apart)]) == apart


@pytest.mark.parametrize("word", [
    "日本語", "飛行機", "郵便局", "図書館", "自転車", "運転席", "交差点", "観光客", "消費税", "学生服",
    "住民票", "予告編", "披露宴", "城下町", "アキレス腱",
    "環境面", "同性婚", "太鼓判", "ガス欠", "情報通", "豊田市",
    "文庫本", "東京駅", "誕生日", "記念日", "給料日", "日曜日", "映画館", "問題点", "教育費", "行進曲",
])
def test_everyday_compounds_stay_whole(word):
    assert word in _words(word + "が")


def test_day_of_an_event_is_bi():
    assert _token("誕生日が", "誕生日")[3] == "たんじょうび"
    assert _token("発売日が", "発売日")[3] == "はつばいび"
