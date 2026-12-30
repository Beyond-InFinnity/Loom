"""Mandarin word boundaries (loom_core/zh_words.py) as a learner clicks them:
jieba's invented words, dictionary phrases and miscut patterns, repaired in the
one segmentation the ruby, the romanization line and the tokens share.
"""
import pytest

from loom_core.romanize import build_word_tokens, get_annotation_func, get_romanizer


def _words(text, lang="zh-Hans"):
    func = get_annotation_func(lang)
    spans = func(text)
    toks = build_word_tokens(text, lang, spans, func)
    for word, _lemma, _pos, _reading, start, length in toks:
        assert "".join(s[0] for s in spans[start:start + length]) == word
    return [t[0] for t in toks]


@pytest.mark.parametrize("text, words", [
    # jieba's HMM glued a function word to its neighbour
    ("我要去北京", ["我", "要", "去", "北京"]),
    ("这是怎么回事", ["这", "是", "怎么回事"]),
    ("我洗个澡", ["我", "洗", "个", "澡"]),
    ("太难了", ["太", "难", "了"]),
    ("他在等着呢", ["他", "在", "等", "着", "呢"]),
    # its dictionary lists pronoun / demonstrative / 很 phrases as words
    ("我爱你", ["我", "爱", "你"]),
    ("这件衣服很漂亮", ["这", "件", "衣服", "很", "漂亮"]),
    ("我会这次", ["我", "会", "这", "次"]),
    ("那时候很多人", ["那", "时候", "很", "多", "人"]),
])
def test_function_words_are_their_own_token(text, words):
    assert _words(text) == words


@pytest.mark.parametrize("text, word", [
    ("我们走吧", "我们"), ("你好", "你好"), ("这个好", "这个"), ("那么大", "那么"),
    ("我想家了", "想家"), ("这下好了", "这下"),
    # unknown names and new nouns have no function word at the edge
    ("王强来了", "王强"), ("加我微信", "微信"),
])
def test_real_words_stay_whole(text, word):
    assert word in _words(text)


@pytest.mark.parametrize("text, words", [
    ("下个星期三见", ["下个", "星期三", "见"]),
    ("这个礼拜天", ["这个", "礼拜天"]),
    ("一个星期一次", ["一个", "星期", "一次"]),
    ("你要不要来", ["你", "要不要", "来"]),
    ("能不能快点", ["能不能", "快点"]),
    ("孩子们在哪", ["孩子们", "在", "哪"]),
    ("我找不到他", ["我", "找不到", "他"]),
    ("我有五本书", ["我", "有", "五", "本", "书"]),
    ("二〇二四年", ["二〇二四", "年"]),
    ("二零二四年", ["二零二四", "年"]),
    ("我们去看电影吧", ["我们", "去", "看", "电影", "吧"]),
    ("去酒吧吧", ["去", "酒吧", "吧"]),
    ("他睁着眼睡觉", ["他", "睁", "着", "眼", "睡觉"]),
])
def test_miscut_patterns(text, words):
    assert _words(text) == words


def test_traditional_gets_the_same_boundaries():
    assert _words("這是我的書", "zh-Hant") == ["這", "是", "我", "的", "書"]
    assert _words("他睡著了", "zh-Hant") == ["他", "睡著", "了"]
    assert _words("妳們要不要來", "zh-Hant") == ["妳們", "要不要", "來"]
    # Traditional text on a track labelled Simplified is not pulled apart.
    assert "我們" in _words("我們走吧")
    assert "哪裡" in _words("你在哪裡")


@pytest.mark.parametrize("word", [
    "沒有", "覺得", "也許", "還是", "地圖", "地鐵", "有時", "比較", "比賽", "最後", "最終", "真實",
    "進去", "當地", "記得", "變得", "不斷", "不論", "所謂", "有關", "能夠", "總是", "不錯",
])
def test_traditional_words_stay_whole_on_a_track_labelled_simplified(word):
    assert word in _words(word)


def test_traditional_phrases_still_split_on_a_track_labelled_simplified():
    assert _words("我愛你") == ["我", "愛", "你"]
    assert _words("這是") == ["這", "是"]
    assert _words("最後一個") == ["最後", "一個"]


def test_traditional_lemma_is_a_dictionary_spelling():
    def lemmas(text):
        func = get_annotation_func("zh-Hant")
        return {t[0]: t[1] for t in build_word_tokens(text, "zh-Hant", func(text), func)}
    assert lemmas("甚麼")["甚麼"] == "什麼"
    assert lemmas("妳們好")["妳們"] == "你們"
    assert lemmas("妳是誰")["妳"] == "妳"


@pytest.mark.parametrize("text, zhe", [
    ("他看著我", "zhe"), ("門開著呢", "zhe"), ("她是著名作家", "zhù"),
    ("這是名著", "zhù"), ("看著名單", "zhe"), ("別著急", "zháo"),
])
def test_traditional_zhe_is_read_as_the_particle(text, zhe):
    func = get_annotation_func("zh-Hant")
    assert dict(func(text))["著"] == zhe
    assert zhe in get_romanizer("zh-Hant")(text).lower()


# --- found by a corpus comparison: each fix, and what it must not undo ---------

def _pinyin(text, lang="zh-Hans"):
    return " ".join(s[1] for s in get_annotation_func(lang)(text) if s[1])


@pytest.mark.parametrize("text, pinyin", [
    ("要不要", "yào bú yào"), ("对不对", "duì bú duì"), ("好不好", "hǎo bù hǎo"), ("能不能", "néng bù néng"),
    ("还书", "huán shū"), ("还钱", "huán qián"), ("还不错", "hái bù cuò"), ("还有", "hái yǒu"),
    ("还是", "hái shì"), ("很脏", "hěn zāng"), ("心脏", "xīn zàng"), ("不要", "bú yào"),
])
def test_split_words_keep_their_reading(text, pinyin):
    assert _pinyin(text) == pinyin


@pytest.mark.parametrize("text, pinyin", [
    ("還書", "huán shū"), ("還在", "hái zài"), ("很髒", "hěn zāng"), ("心臟", "xīn zàng"), ("要不要", "yào bú yào"),
])
def test_traditional_split_words_keep_their_reading(text, pinyin):
    assert _pinyin(text, "zh-Hant") == pinyin


def test_the_line_reads_what_the_ruby_reads():
    assert "huán" in get_romanizer("zh-Hans")("我去还书").lower()
    assert "zāng" in get_romanizer("zh-Hans")("很脏").lower()


@pytest.mark.parametrize("word", [
    "齐里", "不起", "年会", "比心", "那英", "真嗣", "真希", "再会", "向外", "要事", "真牛", "对家", "从医", "饭点", "笑点",
])
def test_words_with_a_function_character_at_the_edge_stay_whole(word):
    assert _words(word) == [word]


@pytest.mark.parametrize("text, words", [
    ("不带", ["不", "带"]), ("有水", ["有", "水"]), ("还书", ["还", "书"]), ("我要", ["我", "要"]),
    ("这是", ["这", "是"]), ("很难", ["很", "难"]),
    ("牢里", ["牢", "里"]), ("最后一个", ["最后", "一个"]),
])
def test_function_words_still_come_off(text, words):
    assert _words(text) == words
