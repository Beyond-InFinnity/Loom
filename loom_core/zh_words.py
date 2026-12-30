"""Repairs to jieba's Mandarin word boundaries, on Simplified text.

Used by romanize._zh_segment, the one segmentation shared by the ruby, the
romanization line and the clickable word tokens.  Everything here is a pure
function over a list of words whose concatenation is the line, and keeps that
property: a repair moves boundaries, never characters.

What jieba gets wrong on subtitle text, and what is done about it:

1. INVENTED WORDS.  For a run of characters outside its dictionary jieba asks a
   statistical (HMM) model, which glues function words to their neighbours:
   我要, 这是, 很难, 语是.  Measured against CC-CEDICT on 25k Tatoeba lines, 3423
   of the 3716 invented words were not words.  The good ones are names and
   recent nouns (王强, 微信, 抖音), and those have no function word at the edge —
   so the function word is peeled off and whatever is left stays whole.
2. DICTIONARY PHRASES.  jieba's own list holds 这次, 这件, 我家, 很多.  They are a
   pronoun / demonstrative / 很 plus a word, split unless the pair is a real
   entry (我们, 这个, 那么, 你好).
3. PATTERNS it cuts in the wrong place: 下个星期|三, 要|不要, 孩子|们, 找|不到,
   五|本书, 二|〇|二|四.
"""
from __future__ import annotations

import math
from typing import Callable, Optional

# A function character that an invented word STARTS with is never part of it.
_PEEL_FIRST = frozenset(
    '我你您他她它咱这那哪每很太更最真不没别是有要会能想还就才又再也都只刚'
    '在从向和与把被给让对比为来去到快个地得了着过所而但'
)
# …and one it ENDS with.
_PEEL_LAST = frozenset('我你您他她它咱是有要会能来去到了着过得地个些点里的吗吧呢啊')

# X里 is a transliterated name (齐里, 哈里) after these, not "in the X" (牢里).
_NAME_LI = frozenset('齐哈特杰亨莫米卡加拉泰比萨贝利科佩费西凯麦罗')

# Second halves of Traditional words (我們, 哪裡, 什麼), never peeled apart.
_TRAD_BOUND = frozenset('們裡裏麼麽兒樣個些邊')

# Everyday CC-CEDICT words jieba's dictionary lacks whose edge character LOOKS
# like one of the function characters above; never peeled.
_KEEP_INVENTED = frozenset(
    '不佳 不愿 不谢 不起 他日 来袭 来钱 倒是 冒着 别看 到家 到账 合着 和好 和气 和牛 和解 和风 '
    '哪像 在下 在即 在先 在行 地推 梦到 大有 将会 少来 对半 对味 对战 对打 对等 对路 '
    '怎能 忙着 快充 快进 快退 急着 想家 想通 才怪 把控 把妹 更胜 会话 爹地 有型 有电 '
    '有病 有福 有节 有请 有谱 有道 正着 没品 没跑 为人 为例 给力 老是 老去 着调 跳过 过多 过少 '
    '过高 过低 过当 过审 过得 长得 试着 总有 习得 让球 赋能 上个 下个 真香 真题 这下'.split()
)

# The rest of CC-CEDICT that the edge rule would cut (年会, 比心, 对家), measured by
# looking up each entry alone, plus a few common names.  Left out, so still split:
# a verb and its object or particle, where the two words say it all
# (不带 不比 有水 闭着 还书 没人住).
_KEEP_CEDICT = frozenset(
    '年会 比心 周会 组会 园游会 签唱会 顶会 季会 延会 预会 开小会 奥会 夏奥会 消基会 世维会 贵格会 积代会 '
    '禹会 郡会 马会 修会 傅会 会否 会士 会安 会幕 会攻 会门 '
    '我操 我司 太过 太半 再会 再临 再制 再育 再迁 有次 有够 有局 有息 有朝 有木有 有气音 有穷 有解 有顷 有颌 有夏 '
    '万有 惯有 育有 别有 另有 别庄 别脸 好过 单过 大过 小过 委过 饶过 杨过 硬要 势要 津要 自要 只消 待要 '
    '不差 不日 不亚 不伦 不儿 不分系 不吉 不大离 不大离儿 不怠 不才 不拉几 不拉叽 不月 不死药 不沾锅 不溶 不睦 '
    '不离儿 不给力 不舍 不速 不题 没人味 没六儿 没溜儿 '
    '要事 要债 要功 要径 要政 要末 要枢 要目 要端 要角 要路 真牛 真亮 真声 真如 真姬菇 真核 真版 真道 真际 '
    '和面 和政 与格 向外 向盘 利他 他信 他律 他性 他者 他者化 但书 但尼生 为夫 为师 为父 从何 从俭 从兄 从动 从化 '
    '从化区 从医 从吏 从子 从影 从母 从父 从略 从者 从艺 对亲 对价 对句 对合 对家 对心 对杯 对标 对案 对消 对版 对眼 '
    '对表 对课 对谈 对跖点 对门 对马 比冲 比安 比干 比年 比捕 比杆赛 比烂 比耶 比赞 快取 快手 快测 快消 快转 快鱼 '
    '来事 来台 来安 来文 来朝 来港 来火 来示 来神 来项 元来 尔来 旺来 硬来 仙去 去国 去声 去程 拚去 涤去 '
    '老到 尽到 到付 煞到 得文 得瑟 得直 得证 确是 横是 求是 才媛 刚需 就口 就服 所多玛 着然 护着 依着 循着 '
    '水着 无着 花着 被面 把立 更代 更博 更张 更楼 更递 善能 大能 失能 奇能 帕能 惠能 慧能 猪悟能 欧了 傻大个 '
    '过刊 过劳 过劳肥 过塑 过庭录 过犯 过胶 过身 还口 还报 还本 往死里 日里 旋里 东仓里 加达里 嘉柏隆里 个护 个资 '
    '饭点 笑点 泪点 尿点 卡点 哑点 噪点 埋点 应点 拱点 近拱点 远拱点 原爆点 汇点 波点 绩点 聚点 触控点 返点 银点 '
    '锚点 静点 止点 每常 地书 地函 地史 地堑 地接 地景 地暖 地检署 地皇 地笼 地藏 地调 地返 地速 低地 僻地 县地 填地 '
    '抓地 拔地 收地 敌地 标地 栖地 校地 绕地 裸地 门地 馆地 那世 那坡 那堤 那提 那摩温 那知 那阵 那鸿书 这厮 这嘎达 '
    '这末 宝丽来 敖贝得 '
    '那英 真嗣 真希'.split()
)

# Pronoun / demonstrative first characters whose dictionary phrases are split
# (step 2), and the words starting with them that ARE words.  The list is the
# CC-CEDICT entries with such a first character (the class is closed: these are
# pronouns), plus the greeting 您好.
_SPLIT_FIRST = frozenset('我你您他她它咱这那很')
_KEEP_WORDS = frozenset(
    '我们 我国 我辈 我方 我行我素 我醉欲眠 '
    '你们 你好 你死我活 你争我夺 你追我赶 您们 您好 '
    '他们 他人 他妈的 他用 他杀 他国 他乡 他乡遇故知 她们 它们 咱们 咱俩 咱家 '
    '这个 这样 这些 这种 这里 这么 这时 这位 这儿 这般 这天 这会儿 这边 这样一来 '
    '这就是说 这么着 这下子 这么样 这阵儿 这边儿 这山望着那山高 这一阵子 这年头 这类 '
    '这阵子 '
    '那么 那些 那个 那里 那样 那时 那种 那位 那天 那儿 那边 那末 那会儿 那不勒斯 那曲 '
    '那阵子 那达慕 那话儿 那厮 那还用说 那坡县'.split()
)

# jieba's entries that are a word plus a final 吧 / 吗 (电影吧 from 看电影吧).  Its
# other 吧 entries are bars: 酒吧, 网吧, 咖啡吧.
_FINAL_PARTICLE = frozenset(
    '电影吧 音乐吧 图片吧 小说吧 看吧 玩吧 去死吧 回家吧 快睡吧 聊聊吧 安歇吧 算了吧 好了吧 '
    '好了吗 懂吗 有事吗 有用吗 爱我吗'.split()
)

_WEEKDAY_CHARS = frozenset('一二三四五六日天')
_WEEK_WORDS = ('星期', '礼拜')
_NUMERALS = frozenset('〇零一二两三四五六七八九十百千万亿几半0123456789０１２３４５６７８９')
_DIGIT_CHARS = frozenset('〇零一二三四五六七八九')
# What a classifier follows: a numeral, or 这/那/每/哪/某.
_BEFORE_CLASSIFIER = _NUMERALS | frozenset('这那每哪某')
# Classifier + noun pairs jieba lists as one word (一|封信 for 一封|信).
_CLASSIFIER_NOUN = frozenset(
    '本书 封信 首歌 篇文章 杯酒 杯水 顿饭 朵花 朵玫瑰 碗饭 碗面 辆车 条鱼 部手机'.split()
)
# Verbs that take the potential complement 不到 as one word (找不到 "can't find").
_BUDAO_VERBS = frozenset('找听看做得见想买料遇碰等收办感达')
# Verb + 着 + body part that jieba reads as the verbs 着眼 / 着手.
_ASPECT_NOUN = {'着眼': frozenset('睁闭瞪眯眨斜红'), '着手': frozenset('牵拉握挥招拍搓背举')}

# 著 in Traditional text is mostly the aspect particle (看著 = 看着 zhe), which
# OpenCC leaves alone because the character also exists in Simplified, where it
# is only 著名 / 著作 "write, notable" (zhù).  These neighbours mark that word.
_ZHU_BEFORE = frozenset('显原名专论卓巨编译遗拙土昭所')
_ZHU_AFTER = frozenset('名作称述者')
_ZHU_NOT = ('著名字', '著名单', '著作业')
# Traditional-only pronouns OpenCC has no Simplified mapping for.
_TRAD_PRONOUNS = {ord('妳'): '你', ord('牠'): '它'}

# Traditional spellings CC-CEDICT has no entry for → the form it has.
_TRAD_LEMMA = (('甚麼', '什麼'), ('甚麽', '什麼'), ('什麽', '什麼'))


def _is_han(s: str) -> bool:
    return all('\u4e00' <= c <= '\u9fff' or c == '〇' for c in s)


def bridge_traditional(simplified: str) -> str:
    """Finish OpenCC's t2s for the characters it leaves alone but jieba and
    pypinyin only know in their Simplified form.  Length-preserving."""
    out = simplified.translate(_TRAD_PRONOUNS)
    if '著' not in out:
        return out
    chars = list(out)
    for i, c in enumerate(chars):
        if c != '著':
            continue
        if i and out[i - 1] in _ZHU_BEFORE:
            continue
        if out[i + 1:i + 2] in _ZHU_AFTER and out[i + 1:i + 2] and not out.startswith(_ZHU_NOT, i):
            continue
        chars[i] = '着'
    return ''.join(chars)


def traditional_lemma(word: str) -> str:
    """Dictionary spelling of a Traditional *word* (甚麼 → 什麼, 妳們 → 你們)."""
    if len(word) > 1:
        word = word.replace("妳", "你")
    for variant, standard in _TRAD_LEMMA:
        if variant in word:
            word = word.replace(variant, standard)
    return word


def refine_words(words: list, freq: Callable[[str], Optional[int]],
                 simplify: Optional[Callable[[str], str]] = None) -> list:
    """jieba's *words* with the repairs above.  *freq* gives a word's count in
    jieba's dictionary (0 / None: not a word).  *simplify* converts Traditional to
    Simplified: an unknown word may be a Traditional one (沒有, 覺得) on a track
    labelled Simplified, and is judged by its Simplified form."""
    out: list = []
    for w in words:
        if len(w) < 2 or not _is_han(w):
            out.append(w)
            continue
        s = w
        if not freq(w):
            # 們 裡 麼 … : Traditional text on a track labelled Simplified.
            if len(w) == 2 and w[1] in _TRAD_BOUND:
                out.append(w)
                continue
            if simplify:
                s = simplify(w)
                if len(s) != len(w):
                    s = w
        if not freq(s):
            pieces = _peel(s, freq)
            # 最后一个: the edges say 最|后一|个, the dictionary 最后|一个.
            other = _split_phrase(s, freq) if len(pieces) > 1 else pieces
            if 1 < len(other) <= len(pieces):
                pieces = other
        elif s in _FINAL_PARTICLE:
            pieces = [s[:-1], s[-1]]
        elif s[0] in _SPLIT_FIRST and s not in _KEEP_WORDS:
            pieces = _split_phrase(s, freq)
        else:
            out.append(w)
            continue
        end = 0
        for piece in pieces:                     # cut the word as written
            out.append(w[end:end + len(piece)])
            end += len(piece)
    return _repair_patterns(out, freq)


def _peel(w: str, freq) -> list:
    """Step 1: strip function characters off the edges of an invented word,
    until what is left is a word (or one character)."""
    def is_word(s: str) -> bool:
        return (len(s) < 2 or bool(freq(s)) or s in _KEEP_INVENTED or s in _KEEP_CEDICT
                or s in _KEEP_WORDS)

    head, tail = [], []
    while not is_word(w) and (w[0] in _PEEL_FIRST or head and w[0] == '的'):      # 我|的|车
        head.append(w[0])
        w = w[1:]
    while not is_word(w) and w[-1] in _PEEL_LAST and not (len(w) == 2 and w[1] == '里' and w[0] in _NAME_LI):
        tail.append(w[-1])
        w = w[:-1]
    return head + [w] + tail[::-1]


def _split_phrase(w: str, freq) -> list:
    """Step 2: the most probable split of a dictionary phrase that does not use
    the phrase itself, or [w] when what is left over is not made of words."""
    if w[0] in '我你他它' and len(w) > 3:
        return [w]                               # set phrases: 你来我往
    n = len(w)
    best: list = [None] * n + [(0.0, n)]         # (log-probability, end of piece)
    for i in range(n - 1, -1, -1):
        for j in range(i + 1, n + 1):
            piece = w[i:j]
            if j - i > 1 and (piece == w or not freq(piece) or (
                    piece[0] in _SPLIT_FIRST and piece not in _KEEP_WORDS)):
                continue
            # 6e7: the total count of jieba's dictionary.
            score = math.log((freq(piece) or 1) / 6e7) + best[j][0]
            if best[i] is None or score > best[i][0]:
                best[i] = (score, j)
    pieces, i = [], 0
    while i < n:
        j = best[i][1]
        pieces.append(w[i:j])
        i = j
    # 那拉提, 那克西: a name, not 那 + words.
    if w[0] in '这那' and any(len(a) == len(b) == 1 for a, b in zip(pieces[1:], pieces[2:])):
        return [w]
    return pieces


def _repair_patterns(words: list, freq) -> list:
    """Step 3, one left-to-right pass; each rule looks at the word already
    emitted and the next one."""
    out: list = []
    words = list(words)
    i = 0
    while i < len(words):
        w = words[i]
        prev = out[-1] if out else ''
        i += 1
        # 孩子|们: 们 is a suffix.
        if w in ('们', '們') and prev and _is_han(prev):
            out[-1] = prev + w
            continue
        # …also when the digit was glued to what follows (星期|三见).
        if len(w) > 1 and w[0] in _WEEKDAY_CHARS and not freq(w) and prev.endswith(_WEEK_WORDS):
            words[i - 1:i] = [w[0], w[1:]]
            w = w[0]
        # 下个星期|三 → 下个|星期三.  Not 三个星期|一… (three weeks), and not when
        # the next word merely begins with a digit (星期|一次).
        if w in _WEEKDAY_CHARS and prev.endswith(_WEEK_WORDS) and _is_han(prev):
            before = prev[:-2] or (out[-2] if len(out) > 1 else '')
            counted = before[-1:] == '个' and (before[:-1] or (out[-2] if len(out) > 1 else ''))[-1:] in _NUMERALS
            if not (before[-1:] in _NUMERALS or (counted and before[:-1] not in ('这', '那', '上', '下'))):
                out[-1:] = ([prev[:-2]] if len(prev) > 2 else []) + [prev[-2:] + w]
                continue
        # 要|不要, 能|不|能: A-not-A is one question word.
        if len(prev) == 1 and _is_han(prev):
            if w == '不' + prev:
                out[-1] = prev + w
                continue
            if w == '不' and i < len(words) and words[i] == prev:
                out[-1] = prev + w + prev
                i += 1
                continue
            # 找|不到, but 做|不到|三天 is "less than three days".
            if w == '不到' and prev in _BUDAO_VERBS and not (i < len(words) and words[i][0] in _NUMERALS):
                out[-1] = prev + w
                continue
        # 睁|着眼 → 睁|着|眼: "with eyes open", not 着眼 "to focus on".
        if w in _ASPECT_NOUN and prev and prev[-1] in _ASPECT_NOUN[w]:
            if len(prev) == 1 and freq(prev + '着'):
                out[-1:] = [prev + '着', w[1:]]
            else:
                out += [w[0], w[1:]]
            continue
        # 五|本书 → 五|本|书.
        if w in _CLASSIFIER_NOUN and prev and prev[-1] in _BEFORE_CLASSIFIER:
            out += [w[0], w[1:]]
            continue
        # 二|〇|二|四: a year read out digit by digit.
        if ('〇' in prev + w or '零' in prev + w) and prev and all(c in _DIGIT_CHARS for c in prev + w):
            out[-1] = prev + w
            continue
        if ('〇' in prev or '零' in prev) and w[1:] == '年' and w[0] in _DIGIT_CHARS and all(
                c in _DIGIT_CHARS for c in prev):
            out[-1:] = [prev + w[0], '年']
            continue
        out.append(w)
    return out


# After 还 "give back" (huán): what is given back, or how the giving goes.
# Anything else leaves it as 还 "still" (hái), its reading alone.
_GIVEN_BACK = frozenset('书 钱 债 款 款项 账 帐 车 本金 贷款 人情 了 给 清 不起 得起 不清 不了'.split())


def reading_context(word: str, following: str) -> Optional[tuple]:
    """``(phrase, positions)``: read *word* as those characters of *phrase*,
    because pypinyin's reading of the word by itself is a different one.
    None for the ordinary word.  Both arguments are Simplified."""
    if len(word) == 1:
        if word == '脏':
            return '很脏', (1,)                   # zāng "dirty", not zàng "organ"
        if word == '还' and following in _GIVEN_BACK:
            return '归还', (1,)
    elif len(word) == 3 and word[1] == '不' and word[0] == word[2]:
        return word[1:], (1, 0, 1)               # 要不要 has the bú of 不要
    return None
