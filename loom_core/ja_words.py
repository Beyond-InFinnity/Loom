"""Japanese words on top of MeCab's morphemes: readings, boundaries, lemmas.

UniDic cuts a line into SHORT units and gives each its reading out of context,
filed under a merged lemma.  That is right for a corpus and wrong for a learner
who clicks a word.  Three pure steps, used by romanize's Japanese pipeline:

* ``fix_readings``     — readings a neighbour decides (四|時 よじ, 三|本 さんぼん,
                         お|母|さん おかあさん, 日本|人 にほんじん, 何|を なに).
                         Changes the ruby and the romaji line as well.
* ``group_words``      — morphemes one word is made of (月曜|日, お|金, 三|時,
                         何|か, 食べ|始め|た).  Clickable word tokens only.
* ``word_lemma``       — the dictionary form of a grouped word.  UniDic files 帰る
                         under 返る, 撮る under 取る and 速い under 早い, so its
                         lemma opened the card of a different word.

Nothing here touches MeCab: ``read_morph`` copies one node's fields into plain
strings and must be called while the tagger is borrowed.
"""
from __future__ import annotations

from typing import NamedTuple, Optional


class Morph(NamedTuple):
    surface: str
    kana: Optional[str]
    pos1: str
    pos2: str
    pos3: str
    lemma: str
    orth_base: str      # dictionary form as SPELLED on the line (撮れる)
    lform: str          # kana of `lemma` (トル)
    kana_base: str      # kana of `orth_base` (トレル)
    cform: str
    ctype: str
    goshu: str          # 和 native / 漢 Sino-Japanese / 外 loan / 固 name


_FIELDS = ('pos1', 'pos2', 'pos3', 'lemma', 'orthBase', 'lForm', 'kanaBase',
           'cForm', 'cType', 'goshu')


def read_morph(word) -> Morph:
    """Copy one fugashi node.  Unknown words have fewer fields → ''."""
    feature = word.feature
    kana = getattr(feature, 'kana', None)
    return Morph(word.surface, kana if kana and kana != '*' else None,
                 *[getattr(feature, name, None) or '' for name in _FIELDS])


def is_kanji(c: str) -> bool:
    return '\u4e00' <= c <= '\u9fff' or '\u3400' <= c <= '\u4dbf' or c in '々〆ヶ'


def _has_kanji(s: str) -> bool:
    return any(map(is_kanji, s))


def _hira(s: str) -> str:
    return ''.join(chr(ord(c) - 0x60) if 'ァ' <= c <= 'ヶ' else c for c in s)


def _is_numeral(m: Morph) -> bool:
    return m.pos2 == '数詞'


def _is_counter(m: Morph) -> bool:
    return m.pos3 in ('助数詞', '助数詞可能') or (m.surface in ('人', 'つ') and m.pos1 == '接尾辞')


# ---------------------------------------------------------------------------
# Readings
# ---------------------------------------------------------------------------

# Counter → (its own reading, how it meets the numeral).  UniDic picks one
# reading per counter for every number (本 always ポン, 分 always フン).
#   k / s / t : 一 六 八 十 百 geminate before it (一回 いっかい); s and t not 六.
#   h         : …and it hardens to p (一本 いっぽん), voices after 三 / 何 (三本).
#   p         : the same, but p after 三 / 何 too (三分 さんぷん).
#   -         : no change.
_COUNTERS: dict = {}
for _kind, _entries in {
    'k': '回カイ 階カイ 個コ 箇コ 軒ケン 件ケン 曲キョク 級キュウ 巻カン 局キョク 機キ 国コク ヶ月カゲツ か月カゲツ '
         'カ月カゲツ ヵ月カゲツ 箇月カゲツ ヶ国カコク か国カコク カ国カコク 箇所カショ か所カショ ヶ所カショ カ所カショ',
    's': '歳サイ 才サイ 冊サツ 週間シュウカン 世紀セイキ 足ソク 周シュウ 隻セキ 種類シュルイ 章ショウ',
    't': '頭トウ 点テン 通ツウ 着チャク 丁目チョウメ 等トウ 体タイ',
    'h': '本ホン 匹ヒキ 杯ハイ 票ヒョウ 遍ヘン',
    'p': '分フン 泊ハク 発ハツ 歩ホ 拍ハク 敗ハイ',
    '-': '時ジ 時間ジカン 人ニン 羽ワ 枚マイ 台ダイ 度ド 番バン 円エン 年ネン 秒ビョウ',
}.items():
    for _entry in _entries.split():
        _cut = next(i for i in range(1, len(_entry))
                    if all('ァ' <= c <= 'ヺ' for c in _entry[i:]) and _entry[i] != 'ヶ')
        _COUNTERS[_entry[:_cut]] = (_entry[_cut:], _kind)

_GEMINATE = {'一': ('イチ', 'イッ'), '六': ('ロク', 'ロッ'), '八': ('ハチ', 'ハッ'),
             '十': ('ジュウ', 'ジュッ'), '百': ('ャク', 'ャッ')}
_GEMINATE_ON = {'k': '一六八十百', 's': '一八十', 't': '一八十', 'h': '一六八十百', 'p': '一六八十百'}
_VOICED = {'階': 'ガイ', '軒': 'ゲン', '足': 'ゾク'}
_H_TO_P = str.maketrans('ハヒフヘホ', 'パピプペポ')
_H_TO_B = str.maketrans('ハヒフヘホ', 'バビブベボ')
# UniDic's readings of a lone digit are sometimes the native ones (三|羽 ミワ).
_DIGIT = {'一': 'イチ', '二': 'ニ', '三': 'サン', '四': 'ヨン', '五': 'ゴ', '六': 'ロク',
          '七': 'ナナ', '八': 'ハチ', '九': 'キュウ', '十': 'ジュウ'}
# (last digit, counter) pairs with a reading of their own.
_IRREGULAR = {
    ('四', '人'): 'ヨ', ('四', '時'): 'ヨ', ('四', '時間'): 'ヨ', ('四', '年'): 'ヨ',
    ('七', '時'): 'シチ', ('九', '時'): 'ク', ('七', '人'): 'シチ',
    ('四', '月'): 'シ', ('七', '月'): 'シチ', ('九', '月'): 'ク',
}
_NATIVE = {'一': 'ヒト', '二': 'フタ', '三': 'ミッ', '四': 'ヨッ', '五': 'イツ', '六': 'ムッ',
           '七': 'ナナ', '八': 'ヤッ', '九': 'ココノ'}
_DAY = {'二': 'フツ', '三': 'ミッ', '四': 'ヨッ', '五': 'イツ', '六': 'ムイ', '七': 'ナノ', '八': 'ヨウ',
        '九': 'ココノ', '十': 'トオ', '二十': 'ハツ', '十四': 'ジュウヨッ', '二十四': 'ニジュウヨッ'}
_ARABIC = {**{chr(0x30 + i): d for i, d in enumerate('〇一二三四五六七八九')},
           **{chr(0xFF10 + i): d for i, d in enumerate('〇一二三四五六七八九')}}
_NUMBER_MARK = frozenset(',.，．')
_ARABIC_DAY = {'2', '3', '4', '5', '6', '7', '8', '9', '10', '14', '20', '24'}
# Counted nouns UniDic does not mark as counters.
_COUNTED_NOUNS = frozenset('晩 箱 列 位 錠 瓶 びん 粒 言 語 日 日中 部屋 皿 輪 文 m ｍ cm km kg'.split())
# A free noun UniDic reads as a suffix after a time word (昨日|君 きのう|くん).
_FREE_NOUN = {'君': 'キミ', '酒': 'サケ', '雨': 'アメ', '家': 'イエ', '金': 'カネ', '罪': 'ツミ',
              '目': 'メ', '山': 'ヤマ', '湖': 'ミズウミ'}
_NATIVE_COUNTED = frozenset('晩 箱 部屋 皿 粒 言 瓶'.split())


def _last_digit(numeral: str) -> str:
    """The digit whose sound meets the counter: 20 → 十, 300 → 百, 15 → 五."""
    if numeral[-1] not in _ARABIC:
        return numeral[-1]
    if _ARABIC[numeral[-1]] != '〇':
        return _ARABIC[numeral[-1]]
    zeros = len(numeral) - len(numeral.rstrip('0０'))
    return {1: '十', 2: '百', 3: '千'}.get(zeros, '万') if zeros < len(numeral) else '〇'


def _counted(num: Morph, prev_is_numeral: bool, counter: Morph, after: str) -> tuple:
    """Readings (numeral, counter) of a numeral + counter pair."""
    n, c = num.surface, counter.surface
    last = _last_digit(n)
    arabic = n[-1] in _ARABIC
    nk, ck = num.kana, counter.kana
    if c == '日':
        plain = n.translate({0xFF10 + i: 0x30 + i for i in range(10)})
        if arabic and plain in _ARABIC_DAY and not prev_is_numeral:
            return nk, 'カ'
        if n == '四':                            # 十四日 じゅうよっか, 二十四日 にじゅうよっか
            return _DAY[n], 'カ'
        if not prev_is_numeral and n in _DAY:
            return _DAY[n], 'カ'
        return nk, 'ニチ'
    if c == 'つ':
        return (_NATIVE.get(n, nk) if not prev_is_numeral else nk), ck
    if c == '日中':
        return nk, 'ニチジュウ'                    # 一|日中 いちにちじゅう
    if c in _NATIVE_COUNTED:                     # 一晩 ひとばん, 二部屋 ふたへや
        return (_NATIVE[n] if n in ('一', '二') and not prev_is_numeral else nk), ck
    if c == '月' and (last, c) not in _IRREGULAR:
        return nk, 'ガツ'
    if c not in _COUNTERS and c != '月':
        return nk, ck
    base, kind = _COUNTERS.get(c, ('ガツ', '-'))
    if c == '人' and n in ('一', '二') and not prev_is_numeral:
        return (nk, ck)
    if c == '分' and after == 'の' and last != '十':
        kind = '-'                               # 三分の一 さんぶんのいち
        base = 'ブン'
    if arabic:
        nk = None
    elif len(n) == 1 and n in _DIGIT:
        nk = _DIGIT[n]
    if (last, c) in _IRREGULAR and nk:
        plain, fixed = _DIGIT[last], _IRREGULAR[last, c]
        for form in (plain, 'シチ' if last == '七' else plain):
            if nk.endswith(form):
                nk = nk[:-len(form)] + fixed
                break
        return nk, base
    if last in _GEMINATE_ON.get(kind, ''):
        full, short = _GEMINATE[last]
        if nk and nk.endswith(full):
            nk = nk[:-len(full)] + short
        if kind in 'hp':
            base = base.translate(_H_TO_P)
    elif last in ('三', '何', '千', '万') and kind in 'hp':
        base = base.translate(_H_TO_B if kind == 'h' else _H_TO_P)
        if kind == 'p' and last in ('千', '万'):
            base = base.translate(_H_TO_P)
    elif last == '三' or (last == '何' and c == '階'):
        base = _VOICED.get(c, base)
    elif last == '四' and c == '分':
        base = 'プン'
    return nk, base


# 母 is はは alone but かあ in お母さん; likewise the others.
_KIN = {'母': 'カア', '父': 'トウ', '兄': 'ニイ', '姉': 'ネエ', '祖母': 'バア', '祖父': 'ジイ'}
_KIN_SUFFIX = frozenset({'さん', 'ちゃん', 'さま', '様', 'ちゃま'})
# 人 is にん after a noun that is also a する verb (調理人, 交渉人: who does it) and
# after these; after any other Sino-Japanese noun or place name
# it is じん (日本人, 外国人, 社会人).
_NIN = frozenset(
    '料理 管理 商売 案内 代理 世話 仕事 支配 保証 苦労 弁護 通行 使用 怪我 相続 仲介 発起 '
    '見物 下宿 同居 貧乏 参考 被告 請負 用心 後見 選挙 遺産 奉公 公証 証 病 罪 何 門 犯罪 '
    '保護 介護 紹介 監視 看護 執行 依頼 受託 差出 受取 付添 渡世'.split()
)
# する nouns that take じん all the same.
_SURU_JIN = frozenset('渡来 教養'.split())
# "All through / all over …": 中 is じゅう after these (世界中), ちゅう elsewhere
# (仕事中, 午前中).  The noun before it is then read as a free word (村中 むらじゅう).
_FREE_READING = {'今日': 'キョウ', '国': 'クニ', '家': 'イエ', '村': 'ムラ',
                 '町': 'マチ', '街': 'マチ', '島': 'シマ', '体': 'カラダ'}
_THROUGHOUT = frozenset('一日 一晩 一年 今日 世界 日本 国 家 村 町 街 島 体 身体 部屋 学校'.split())
_WEEKDAY = frozenset('月曜 火曜 水曜 木曜 金曜 土曜 日曜'.split())


def _nani(nxt: Optional[Morph]) -> bool:
    """何 before *nxt* is なに (何を, 何が, 何する) — not なん (何で, 何の, 何時)."""
    if nxt is None:
        return True
    if nxt.pos1 == '助動詞':                                   # 何だ 何です 何だろう
        return False
    if nxt.pos1 == '助詞':
        # なん before a d / t / n sound, but 何に is なに.
        return nxt.surface == 'に' or nxt.surface[0] not in 'でどだとてなのっ'
    if nxt.surface in ('語', '色', '系', '県', '党'):
        return True
    if _is_counter(nxt) or _is_numeral(nxt) or nxt.pos1 == '接尾辞':
        return False
    return nxt.pos2 != '副詞可能'                              # 何曜日, 何年


def _free_after(prev: Morph, noun: str) -> bool:
    """Whether *noun* after a time word is a word of its own (昨日|君)."""
    if _is_numeral(prev):
        return False
    if noun == '目' and (_is_counter(prev) or prev.surface[0] in _ARABIC or prev.surface[0] in _DIGIT):
        return False                                # 一日目, 三回目
    return prev.pos3 == '副詞可能' or _is_counter(prev) or prev.surface in ('日中', '全て', 'みんな')


def fix_readings(morphs: list) -> list:
    """*morphs* (one parse) with the context-decided readings corrected."""
    out = list(morphs)

    def put(i: int, kana: Optional[str]) -> None:
        if kana and kana != out[i].kana:
            out[i] = out[i]._replace(kana=kana)

    n = len(out)
    for i in range(n):
        m = out[i]
        s = m.surface
        nxt = out[i + 1] if i + 1 < n else None
        prev = out[i - 1] if i else None
        if s == '私':
            # ワタクシ in UniDic — ワタシ is what virtually all dialogue says.
            if m.kana == 'ワタクシ':
                put(i, 'ワタシ')
        elif s == '日本':
            if m.kana == 'ニッポン':
                put(i, 'ニホン')
        elif s == '明日':
            if m.kana == 'アス':
                put(i, 'アシタ')
        elif s in _KIN:
            if nxt is not None and nxt.surface in _KIN_SUFFIX:
                put(i, _KIN[s])
        elif s == '何':
            if m.kana == 'ナン' and _nani(nxt):
                put(i, 'ナニ')
        if prev is None:
            continue
        if m.pos1 == '接尾辞' and s in _FREE_NOUN and _free_after(prev, s):
            out[i] = m._replace(kana=_FREE_NOUN[s], pos1='名詞', pos2='普通名詞', pos3='一般', goshu='和')
            continue
        if m.pos1 == '接尾辞' and s == 'さ' and prev.pos1 == '代名詞':
            out[i] = m._replace(pos1='助詞', pos2='終助詞', pos3='')   # 俺さ、…
            continue
        if s == '中' and m.pos1 == '接尾辞':
            if prev.surface in _THROUGHOUT or (i >= 2 and out[i - 2].surface + prev.surface in _THROUGHOUT):
                put(i, 'ジュウ')
                put(i - 1, _FREE_READING.get(prev.surface))
            continue
        if s == '日' and prev.surface in _WEEKDAY:
            put(i, 'ビ')
        elif s == '人' and m.kana == 'ニン' and prev.pos1 in ('名詞', '形状詞') and not _is_numeral(prev):
            does_it = prev.pos3 == 'サ変可能' and prev.surface not in _SURU_JIN
            if not does_it and prev.surface not in _NIN and (
                    prev.goshu in ('漢', '固', '外') or prev.pos2 == '固有名詞'):
                put(i, 'ジン')
        elif (_is_numeral(prev) or prev.surface == '何') and (
                _is_counter(m) or s in _COUNTERS or s in _COUNTED_NOUNS) and m.pos1 in ('名詞', '接尾辞'):
            before = i >= 2 and _is_numeral(out[i - 2])
            nk, ck = _counted(prev, before, m, nxt.surface if nxt else '')
            if prev.surface != '何':
                put(i - 1, nk)
            put(i, ck)
    return out


# ---------------------------------------------------------------------------
# Word boundaries
# ---------------------------------------------------------------------------

_PREDICATE = frozenset({'動詞', '形容詞', '助動詞'})
_NOUNISH = frozenset({'名詞', '代名詞', '形状詞'})
_INTERROGATIVE = frozenset('何 なん なに 誰 だれ いつ どこ 何処 どれ どちら どっち'.split())
# Conjunctions UniDic cuts into copula + particle when they open a clause.
_CONJUNCTIONS = tuple(sorted(
    'でも だって だから だけど だけども だが では なのに なので ですから ですけど ですが だったら '
    'それでも それで それなら それじゃ それじゃあ'.split(), key=len, reverse=True))
# Prefixes that make one word with what follows.  Not 約 / 各 / 本 / 当 / 超 …,
# which stay a word of their own (約|百人, 各|チーム).
_PREFIX_POLITE = frozenset({'お', '御', 'ご'})
_PREFIX_BOUND = frozenset(
    '不 無 非 未 再 相 大 小 長 短 高 低 新 副 最 反 猛 真 真っ 真ん 初 悪 名 諸 全 半 生 急 多 被 '
    'まっ ど ひと 一'.split()
)
# Second verbs of a compound that are not grammar the learner reads apart.
_COMPOUND_VERB = frozenset(
    '出す 始める 続ける 終わる 終える 過ぎる 合う 掛ける 切る 込む 直す 上げる 上がる 下げる 下がる '
    '付ける 付く 回る 回す 返す 取る 落とす 落ちる 出る 立てる 立つ 去る 抜く 尽くす 忘れる 損ねる '
    '慣れる 易い 難い 辛い 入れる 入る 寄る 寄せる 殺す 捨てる 替える 換える 変える 越える 越す 逃す '
    '違う 残す 残る 得る 兼ねる 巡る 渡す 渡る'.split()
)
_PERSON_SUFFIX = frozenset('さん 様 さま ちゃん 君 くん 殿 氏 ちゃま'.split())
# Nouns whose さん form is the everyday word.
_SAN_WORDS = frozenset('母 父 兄 姉 皆 みんな みな 婆 爺 祖母 祖父 ばあ じい かあ とう にい ねえ '
                       '叔父 叔母 伯父 伯母 おじ おば 赤 奥 娘 息子 嫁 客 医者 神 王 姫 嬢 坊'.split())


def _single(group) -> bool:
    return group[0] == group[1]


def _phrase_end(morphs: list, i: int, phrase: str) -> int:
    """Index of the last morpheme when the surfaces from *i* spell *phrase*
    exactly, else -1."""
    pos = 0
    j = i
    while pos < len(phrase) and j < len(morphs) and morphs[j] is not None:
        s = morphs[j].surface
        if not phrase.startswith(s, pos):
            return -1
        pos += len(s)
        j += 1
    return j - 1 if pos == len(phrase) else -1


def _is_break(m: Optional[Morph]) -> bool:
    return m is None or m.pos1 in ('補助記号', '空白', '記号')


def _fixed_groups(morphs: list) -> dict:
    """Start index → (end index, lemma) of the frozen multi-morpheme words."""
    found: dict = {}
    n = len(morphs)
    i = 0
    while i < n:
        m = morphs[i]
        hit = None
        if m is not None:
            hit = _fixed_at(morphs, i, n)
        if hit is None:
            i += 1
            continue
        found[i] = hit
        i = hit[0] + 1
    return found


def _fixed_at(morphs: list, i: int, n: int):
    m = morphs[i]
    s = m.surface
    prev = morphs[i - 1] if i else None
    nxt = morphs[i + 1] if i + 1 < n else None
    after = morphs[i + 2] if i + 2 < n else None
    if nxt is None:
        return None
    if s in ('で', 'だ', 'だっ', 'な', 'です', 'それ'):
        if _is_break(prev):
            for phrase in _CONJUNCTIONS:
                if phrase.startswith(s):
                    j = _phrase_end(morphs, i, phrase)
                    if j > i:
                        # でもない, ではない: the copula of what was said before.
                        if phrase in ('でも', 'では') and j + 1 < n and morphs[j + 1] is not None \
                                and morphs[j + 1].lemma in ('無い', '有る', 'ない'):
                            continue
                        return j, phrase
    if s in _INTERROGATIVE and m.pos1 == '代名詞' and nxt.pos1 in ('助詞', '助動詞'):
        t = nxt.surface
        if t == 'でも':
            return i + 1, s + 'でも'
        if t == 'で' and s in ('何', 'なん'):
            if after is not None and after.surface == 'も':
                return i + 2, s + 'でも'
            return i + 1, s + 'で'
        if t == 'で' and after is not None and after.surface == 'も':
            return i + 2, s + 'でも'
        if t == 'も':
            return i + 1, s + 'も'
        # 何か / 誰か; at the end of a clause or before と は も it is the
        # question particle (これは何か, 誰かと聞く).
        if t == 'か' and not _is_break(after) and after.surface not in (
                'は', 'と', 'も', 'って', 'な', 'ね', 'よ', '分かり', '分から', 'わから', 'わかり', '分かん', '知り', '知ら'):
            return i + 1, s + 'か'
        if t == 'と' and after is not None and after.surface in ('か', 'なく') and s in ('何', 'なん'):
            return i + 2, s + 'と' + after.surface
        return None
    if s == 'か' and nxt.surface == 'も' and m.pos1 == '助詞':
        j = i + 1
        if j + 1 < n and morphs[j + 1] is not None and morphs[j + 1].lemma == '知れる':
            return j + 1, 'かもしれない'
        return j, 'かも'
    if s == 'の' and m.pos2 == '準体助詞' and prev is not None and prev.pos1 in _PREDICATE:
        if nxt.surface == 'に' and (after is None or after.lemma not in ('為る', '決める')):
            return i + 1, 'のに'
        if nxt.surface == 'で' and (after is None or after.surface not in ('は', 'も')):
            return i + 1, 'ので'
    if s == 'もし':
        for phrase in ('もしかして', 'もしかしたら', 'もしかすると'):
            j = _phrase_end(morphs, i, phrase)
            if j > i:
                return j, phrase
    if s == 'どう':
        j = _phrase_end(morphs, i, 'どうしても')
        if j > i:
            return j, 'どうしても'
        j = _phrase_end(morphs, i, 'どうして')
        if j > i and not (j + 1 < n and morphs[j + 1] is not None and morphs[j + 1].lemma in (
                '居る', 'る', 'た', 'てる', 'おる', '呉れる', '遣る', 'も', '下さる')):
            return j, 'どうして'
        if nxt.surface == 'も' and nxt.pos1 == '助詞':
            return i + 1, 'どうも'
    if s in ('すみ', 'すい', '済み') and nxt.surface == 'ませ':
        return i + 1, {'すい': 'すいません'}.get(s, 'すみません')
    if s in ('ごめん', '御免') and nxt.surface == 'なさい':
        return i + 1, 'ごめんなさい'
    if s == 'いけ' and nxt.surface in ('ない', 'ませ', 'ん', 'ねえ', 'ねぇ') and prev is not None and (
            prev.surface in ('は', 'ちゃ', 'じゃ', 'なきゃ', 'と', 'ば', 'きゃ')):
        return i + 1, 'いけない'
    return None


def _joins(morphs: list, a: list, b: list) -> bool:
    """Whether word group *b* continues the word *a* right before it."""
    first, last = morphs[a[0]], morphs[a[1]]
    nxt = morphs[b[0]]
    if first is None or last is None or nxt is None or a[2] or b[2]:
        return False
    s = nxt.surface
    # Numbers: 二百|三十, 三|時, 何|回, and weekdays 月曜|日.
    if _is_numeral(nxt):
        return _is_numeral(last) or last.surface == '第'
    if last.surface in ('何', '数', '幾', '第') and last.pos1 != '助動詞' and _is_counter(nxt) \
            and (last.surface != '第'):
        return True
    if _is_numeral(last):
        return _is_counter(nxt) or (s in _COUNTERS or s in _COUNTED_NOUNS) and nxt.pos1 in ('名詞', '接尾辞')
    if s == '日' and last.surface in _WEEKDAY:
        return True
    # Prefixes.
    if last.pos1 == '接頭辞' and _single(a):
        if last.surface in _PREFIX_POLITE:
            return nxt.pos1 in ('名詞', '代名詞', '形状詞', '形容詞', '副詞', '感動詞', '接尾辞') or (
                nxt.pos1 == '動詞' and nxt.cform.startswith('連用形'))
        return last.surface in _PREFIX_BOUND and nxt.pos1 in ('名詞', '形状詞', '形容詞', '動詞')
    # 行け|ば, 行っ|ちゃ, 読ん|じゃ, 読ん|どい|て.
    if last.pos1 in _PREDICATE or last.pos2 == '接続助詞':
        if nxt.pos2 == '接続助詞' and s in ('ば', 'ちゃ', 'じゃ', 'ど', 'きゃ'):
            return True
    # 行きたく|ない, 面白く|ない.
    if nxt.pos1 == '形容詞' and nxt.lemma == '無い' and nxt.pos2 == '非自立可能':
        return last.pos1 in ('形容詞', '助動詞') and last.cform.startswith('連用形') and last.surface.endswith('く')
    # 食べ|始める, 高|すぎる.
    if nxt.pos1 in ('動詞', '形容詞') and last.pos1 in ('動詞', '形容詞', '形状詞'):
        if nxt.lemma == '過ぎる':
            return last.cform.startswith(('連用形', '語幹')) or last.pos1 == '形状詞'
        if last.pos1 != '動詞' or not last.cform.startswith('連用形-一般'):
            return False
        return nxt.lemma in _COMPOUND_VERB or (nxt.surface == 'なさい' and nxt.lemma == '為さる')
    # 日本|語, 誕生|日, 飛行|機: a one-kanji Sino-Japanese noun is bound.
    if (nxt.pos1 == '名詞' and nxt.pos2 == '普通名詞' and len(s) == 1 and is_kanji(s) and nxt.goshu == '漢'
            and last.pos1 == '名詞' and last.pos3 != '副詞可能' and last.goshu in ('漢', '固', '外')
            and len(last.surface) >= 2):
        return True
    return False


def _digits(m: Optional[Morph]) -> bool:
    return m is not None and _is_numeral(m) and m.surface[-1] in _ARABIC


def group_words(morphs: list, groups: list) -> list:
    """Refine *groups* — ``(lo, hi)`` morpheme ranges, the inflection chains — into
    words ``[lo, hi, lemma or None]``.  *morphs* holds None at layout spans."""
    fixed = _fixed_groups(morphs)
    cut: list = []
    if fixed:
        owner = {k: start for start, (end, _) in fixed.items() for k in range(start, end + 1)}
        for lo, hi in groups:
            k = lo
            while k <= hi:
                start = owner.get(k)
                if start is not None:
                    end, lemma = fixed[start]
                    if k == start:
                        cut.append([start, end, lemma])
                    k = max(k, end) + 1
                    continue
                j = k
                while j < hi and j + 1 not in owner:
                    j += 1
                m = morphs[k]
                # かもしれ|ない, すみませ|ん: the frozen word's own inflection.
                if (cut and cut[-1][2] and cut[-1][1] == k - 1 and m is not None and m.pos1 == '助動詞'):
                    cut[-1][1] = j
                else:
                    cut.append([k, j, None])
                k = j + 1
    else:
        cut = [[lo, hi, None] for lo, hi in groups]
    # 1,000円, 3.5倍: the mark inside a number.
    marks = {g[0] for g in cut if _single(g) and 0 < g[0] < len(morphs) - 1 and morphs[g[0]] is not None
             and morphs[g[0]].surface in _NUMBER_MARK
             and _digits(morphs[g[0] - 1]) and _digits(morphs[g[0] + 1])}
    out: list = []
    for g in cut:
        if out and (g[0] in marks or out[-1][1] in marks or _joins(morphs, out[-1], g)):
            out[-1][1] = g[1]
        else:
            out.append(g)
    return out


# ---------------------------------------------------------------------------
# Lemmas
# ---------------------------------------------------------------------------

def dictionary_form(m: Morph) -> str:
    """The morpheme's dictionary form in the spelling the line uses."""
    # UniDic disambiguates with a '-' suffix (私-代名詞, シュタルク-stark); no real
    # lemma contains one.
    lemma = m.lemma.split('-', 1)[0]
    base = m.orth_base
    if not base or m.surface == lemma:
        return lemma
    if base.endswith('ずる') and 'じ' in m.surface:
        return (base if _has_kanji(base) else lemma)[:-2] + 'じる'    # 信じて is 信じる, not literary 信ずる
    if _is_numeral(m):
        return m.surface if any(c in _ARABIC for c in m.surface) else lemma
    if not _has_kanji(base):
        # Written in kana: the kanji lemma finds the entry (いる → 居る); a kana
        # lemma is only a variant spelling (じゃあ → で, ベティ → ベティー) — but the
        # standard one of a drawled interjection or adverb (うわぁ → うわ).
        if _has_kanji(lemma) or len(base) == 1 or m.pos1 in ('感動詞', '副詞'):
            return lemma or base                 # …て<って>, ん<の>, は<はあ> "huh?"
        return base
    if m.kana_base == m.lform:
        kept = {c for c in base if is_kanji(c)}
        full = {c for c in lemma if is_kanji(c)}
        return lemma if kept < full else base    # 寝ころがる → 寝転がる; 帰る, 東京
    if m.pos1 == '動詞':
        if base.endswith('じる'):
            return base                          # 信じる <信ずる>
        # Potential: 撮れる is filed under 取る → 撮る.
        stem = base[:-2]
        if (base[-1] == 'る' and _has_kanji(stem) and m.lform
                and m.kana_base[:-2] == m.lform[:-1]):
            return stem + _hira(m.lform[-1])
        return lemma
    return base if m.pos1 != '形容詞' else lemma


def word_lemma(morphs: list) -> Optional[str]:
    """Dictionary form of a word made of *morphs* (no layout, no punctuation at
    the edges).  None → the caller falls back to the surface."""
    n = len(morphs)
    head = 0
    while head < n - 1 and morphs[head].pos1 == '接頭辞':
        head += 1
    h = morphs[head]
    prefix = ''.join(m.surface for m in morphs[:head])
    if h.pos1 in ('動詞', '形容詞'):
        if prefix and h.cform.endswith('ウ音便'):
            return prefix + h.surface               # おめでとう
        if prefix and h.pos1 == '動詞':
            return prefix + h.surface               # お願い, お帰り
        last = head
        while last + 1 < n and h.pos1 == '動詞' and morphs[last + 1].pos1 == '動詞' \
                and morphs[last + 1].lemma in _COMPOUND_VERB:
            last += 1                               # 泣き出す
        if last == head and h.pos1 == '動詞' and head + 1 < n and morphs[head + 1].pos1 == '接尾辞' \
                and morphs[head + 1].surface == '方':
            return h.surface + '方'                  # 食べ方
        return prefix + ''.join(m.surface for m in morphs[head:last]) + dictionary_form(morphs[last])
    if h.pos2 == '準体助詞' and n > 1 and morphs[1].lemma in ('だ', 'です'):
        return 'のだ'                                # んだ, のです, んじゃ
    if h.pos1 not in _NOUNISH:
        return prefix + dictionary_form(h) or None
    word = prefix + h.surface
    parts = 1
    for m in morphs[head + 1:]:
        s = m.surface
        if m.pos1 not in ('名詞', '接尾辞') and s not in _NUMBER_MARK:
            break
        if m.pos1 == '接尾辞':
            if m.pos2 in ('形容詞的', '動詞的'):
                return word + (m.orth_base or dictionary_form(m))    # 男らしく → 男らしい
            # 田中さん, 学生たち, 重要さ: the word is what comes before.
            if s == 'さ' or (s in _PERSON_SUFFIX and not prefix and h.surface not in _SAN_WORDS) or (
                    s in ('たち', '達') and (h.pos1 != '代名詞' or h.surface == '彼女')):
                break
        word += s
        parts += 1
    if parts == 1 and not prefix:
        return dictionary_form(h) or h.surface  # CD|です: an unknown word
    return word


def word_pieces(morphs: list) -> list:
    """What a compound with no dictionary entry of its own is made of, for
    /define: ``(surface, dictionary form)`` per piece, up to its inflection.
    [] when it is not a compound (one inflected word: nothing to break down).
    A piece with nothing to look up (digits, the お of お待ち) has form ''."""
    pieces: list = []
    for m in morphs:
        if m.pos1 in ('助詞', '助動詞', '補助記号', '記号', '空白'):
            if not pieces or m.surface not in _NUMBER_MARK:
                break
            pieces.append((m.surface, ''))
        elif _digits(m) or (m.pos1 == '接頭辞' and m.surface in _PREFIX_POLITE):
            pieces.append((m.surface, ''))
        else:
            form = dictionary_form(m) or m.surface
            # A single kana matches every homophone in the dictionary.
            pieces.append((m.surface, form if len(form) > 1 or _has_kanji(form) else ''))
    if any(m.pos3 == '人名' for m in morphs) or (
            any(len(s) <= 2 for s, _ in pieces) and all('ァ' <= c <= 'ー' for s, _ in pieces for c in s)):
        return []                                # scraps of a name (ゴー|シ), not words
    return pieces if len(pieces) > 1 and any(form for _, form in pieces) else []
