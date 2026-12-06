"""
Classical Chinese Bilingual Search Index & Query Parser
=======================================================
Enables natural Chinese classical music queries such as:
  - "贝多芬第九", "贝九", "合唱交响曲"
  - "柴可夫斯基第一钢琴协奏曲", "柴一", "天鹅湖"
  - "肖邦夜曲", "马勒第五", "自新大陆", "巴赫大提琴", "莫扎特40", "四季", "月光"
Combines:
  1. An optional bilingual Concert Hall catalogue
  2. Live Roon albums_cache + Companion NAS tracks_index (covers albums outside catalogue.json,
     such as Furtwangler 1951 Bayreuth Beethoven Symphony No. 9)
"""
from __future__ import annotations

import json
import os
import re
import threading
import unicodedata
from collections import defaultdict

from .lyrics_db import norm_key

CATALOGUE_PATH = ""

# Chinese / English classical composer dictionary: canonical_key -> (zh_aliases, en_aliases)
COMPOSER_ALIASES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "beethoven": (("贝多芬",), ("beethoven",)),
    "mozart": (("莫扎特",), ("mozart",)),
    "bach": (("巴赫",), ("bach",)),
    "chopin": (("肖邦",), ("chopin",)),
    "tchaikovsky": (("柴可夫斯基", "柴科夫斯基", "老柴"), ("tchaikovsky", "tchaikowsky", "tschaikowsky")),
    "mahler": (("马勒",), ("mahler",)),
    "brahms": (("勃拉姆斯", "布拉姆斯"), ("brahms",)),
    "dvorak": (("德沃夏克",), ("dvorak", "dvořák")),
    "rachmaninoff": (("拉赫玛尼诺夫", "拉赫马尼诺夫", "拉赫"), ("rachmaninoff", "rachmaninov")),
    "schubert": (("舒伯特",), ("schubert",)),
    "schumann": (("舒曼",), ("schumann",)),
    "haydn": (("海顿",), ("haydn",)),
    "vivaldi": (("维瓦尔第",), ("vivaldi",)),
    "liszt": (("李斯特",), ("liszt",)),
    "debussy": (("德彪西",), ("debussy",)),
    "ravel": (("拉威尔",), ("ravel",)),
    "mendelssohn": (("门德尔松",), ("mendelssohn",)),
    "wagner": (("瓦格纳",), ("wagner",)),
    "bruckner": (("布鲁克纳",), ("bruckner",)),
    "sibelius": (("西贝柳斯",), ("sibelius",)),
    "shostakovich": (("肖斯塔科维奇", "老肖"), ("shostakovich", "schostakowitsch")),
    "prokofiev": (("普罗科菲耶夫",), ("prokofiev", "prokofieff")),
    "stravinsky": (("斯特拉文斯基",), ("stravinsky", "strawinsky")),
    "strauss": (("理查施特劳斯", "施特劳斯", "斯特劳斯"), ("strauss",)),
    "handel": (("亨德尔",), ("handel", "händel")),
    "grieg": (("格里格",), ("grieg",)),
    "elgar": (("埃尔加",), ("elgar",)),
    "paganini": (("帕格尼尼",), ("paganini",)),
    "saint-saens": (("圣桑",), ("saint-saens", "saint-saëns", "saint saens")),
    "puccini": (("普契尼",), ("puccini",)),
    "verdi": (("威尔第",), ("verdi",)),
    "rossini": (("罗西尼",), ("rossini",)),
    "bizet": (("比才",), ("bizet",)),
    "berlioz": (("柏辽兹",), ("berlioz",)),
    "mussorgsky": (("穆索尔斯基",), ("mussorgsky", "moussorgsky")),
    "rimsky-korsakov": (("里姆斯基",), ("rimsky-korsakov", "rimsky korsakov")),
    "holst": (("霍尔斯特",), ("holst",)),
    "bartok": (("巴托克",), ("bartok", "bartók")),
    "scarlatti": (("斯卡拉蒂",), ("scarlatti",)),
    "pachelbel": (("帕赫贝尔",), ("pachelbel",)),
    "albinoni": (("阿尔比诺尼",), ("albinoni",)),
    "smetana": (("斯美塔那",), ("smetana",)),
    "vaughan-williams": (("沃恩威廉斯",), ("vaughan williams",)),
    "karajan": (("卡拉扬",), ("karajan",)),
    "furtwangler": (("富特文格勒", "富特温格勒"), ("furtwangler", "furtwängler")),
    "kleiber": (("克莱伯",), ("kleiber",)),
    "bernstein": (("伯恩斯坦",), ("bernstein",)),
    "abbado": (("阿巴多",), ("abbado",)),
    "argerich": (("阿格里奇",), ("argerich",)),
    "gould": (("古尔德",), ("gould",)),
    "horowitz": (("霍洛维茨",), ("horowitz",)),
    "heifetz": (("海菲兹",), ("heifetz",)),
    "mutter": (("穆特",), ("mutter",)),
    "pollini": (("波利尼",), ("pollini",)),
    "zimerman": (("齐默尔曼",), ("zimerman",)),
    "richter": (("里赫特",), ("richter",)),
    "rubinstein": (("鲁宾斯坦",), ("rubinstein",)),
    "oistrakh": (("奥伊斯特拉赫",), ("oistrakh",)),
    "rostropovich": (("罗斯特罗波维奇",), ("rostropovich",)),
    "yo-yo ma": (("马友友",), ("yo-yo ma",)),
    "hisaishi": (("久石让",), ("hisaishi",)),
    "sakamoto": (("坂本龙一",), ("sakamoto",)),
}

# Musical form aliases (longest first when matching)
FORM_ALIASES: list[tuple[str, tuple[str, ...]]] = [
    ("钢琴协奏曲", ("piano concerto", "klavierkonzert", "钢琴协奏曲")),
    ("小提琴协奏曲", ("violin concerto", "violinkonzert", "小提琴协奏曲")),
    ("大提琴协奏曲", ("cello concerto", "violoncello", "大提琴协奏曲")),
    ("钢琴奏鸣曲", ("piano sonata", "klaviersonate", "钢琴奏鸣曲")),
    ("小提琴奏鸣曲", ("violin sonata", "violinsonate", "小提琴奏鸣曲")),
    ("大提琴奏鸣曲", ("cello sonata", "大提琴奏鸣曲")),
    ("弦乐四重奏", ("string quartet", "streichquartett", "弦乐四重奏")),
    ("钢琴三重奏", ("piano trio", "钢琴三重奏")),
    ("交响曲", ("symphony", "symphonie", "sinfonie", "symphonien", "交响曲")),
    ("协奏曲", ("concerto", "konzert", "协奏曲")),
    ("奏鸣曲", ("sonata", "sonate", "奏鸣曲")),
    ("夜曲", ("nocturne", "夜曲")),
    ("前奏曲", ("prelude", "prélude", "前奏曲")),
    ("练习曲", ("etude", "étude", "练习曲")),
    ("圆舞曲", ("waltz", "valse", "walzer", "圆舞曲")),
    ("玛祖卡", ("mazurka", "玛祖卡")),
    ("叙事曲", ("ballade", "叙事曲")),
    ("谐谑曲", ("scherzo", "谐谑曲")),
    ("即兴曲", ("impromptu", "即兴曲")),
    ("波兰舞曲", ("polonaise", "波兰舞曲")),
    ("四重奏", ("quartet", "quartett", "四重奏")),
    ("五重奏", ("quintet", "quintett", "五重奏")),
    ("三重奏", ("trio", "三重奏")),
    ("安魂曲", ("requiem", "安魂曲")),
    ("弥撒", ("mass", "messe", "missa", "弥撒")),
    ("组曲", ("suite", "组曲")),
    ("序曲", ("overture", "ouvertüre", "ouverture", "序曲")),
    ("狂想曲", ("rhapsody", "rhapsodie", "狂想曲")),
    ("交响诗", ("symphonic poem", "tone poem", "交响诗")),
    ("小夜曲", ("serenade", "小夜曲")),
    ("大提琴", ("cello", "violoncello", "大提琴")),
    ("小提琴", ("violin", "violine", "小提琴")),
    ("钢琴", ("piano", "klavier", "钢琴")),
]

# Famous Chinese classical shorthands & nicknames
# trigger -> {composer, num, forms, keywords}
SHORTHAND_MAP: list[tuple[str, dict]] = [
    ("贝九", {"composer": "beethoven", "num": 9, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("choral", "合唱", "125")}),
    ("合唱交响曲", {"composer": "beethoven", "num": 9, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("choral", "合唱", "125")}),
    ("贝五", {"composer": "beethoven", "num": 5, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("67",)}),
    ("命运交响曲", {"composer": "beethoven", "num": 5, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("命运", "67")}),
    ("命运", {"composer": "beethoven", "num": 5, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("命运",)}),
    ("贝三", {"composer": "beethoven", "num": 3, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("eroica", "英雄", "55")}),
    ("英雄交响曲", {"composer": "beethoven", "num": 3, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("eroica", "英雄", "55")}),
    ("贝六", {"composer": "beethoven", "num": 6, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("pastoral", "田园", "68")}),
    ("田园交响曲", {"composer": "beethoven", "num": 6, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("pastoral", "田园", "68")}),
    ("贝七", {"composer": "beethoven", "num": 7, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("92",)}),
    ("贝四", {"composer": "beethoven", "num": 4, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("60",)}),
    ("贝八", {"composer": "beethoven", "num": 8, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("93",)}),
    ("贝一", {"composer": "beethoven", "num": 1, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("贝二", {"composer": "beethoven", "num": 2, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("皇帝协奏曲", {"composer": "beethoven", "num": 5, "forms": ("piano concerto", "klavierkonzert", "协奏曲"), "keywords": ("emperor", "皇帝", "73")}),
    ("月光奏鸣曲", {"composer": "beethoven", "num": 14, "forms": ("sonata", "奏鸣曲"), "keywords": ("moonlight", "月光", "mondschein", "27")}),
    ("热情奏鸣曲", {"composer": "beethoven", "num": 23, "forms": ("sonata", "奏鸣曲"), "keywords": ("appassionata", "热情", "57")}),
    ("华德斯坦", {"composer": "beethoven", "num": 21, "forms": ("sonata", "奏鸣曲"), "keywords": ("waldstein", "黎明", "53")}),
    ("致爱丽丝", {"composer": "beethoven", "num": None, "forms": (), "keywords": ("fur elise", "für elise", "elise", "爱丽丝")}),
    ("自新大陆", {"composer": "dvorak", "num": 9, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("new world", "新世界", "自新大陆", "95")}),
    ("新世界交响曲", {"composer": "dvorak", "num": 9, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("new world", "新世界", "自新大陆", "95")}),
    ("柴一", {"composer": "tchaikovsky", "num": 1, "forms": ("piano concerto", "klavierkonzert", "协奏曲"), "keywords": ("23",)}),
    ("柴四", {"composer": "tchaikovsky", "num": 4, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("36",)}),
    ("柴五", {"composer": "tchaikovsky", "num": 5, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("64",)}),
    ("柴六", {"composer": "tchaikovsky", "num": 6, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("pathetique", "pathétique", "悲怆", "74")}),
    ("柴小协", {"composer": "tchaikovsky", "num": None, "forms": ("violin concerto", "小提琴协奏曲"), "keywords": ("35",)}),
    ("天鹅湖", {"composer": "tchaikovsky", "num": None, "forms": (), "keywords": ("swan lake", "schwanensee", "天鹅湖")}),
    ("胡桃夹子", {"composer": "tchaikovsky", "num": None, "forms": (), "keywords": ("nutcracker", "nussknacker", "胡桃夹子")}),
    ("睡美人", {"composer": "tchaikovsky", "num": None, "forms": (), "keywords": ("sleeping beauty", "dornröschen", "睡美人")}),
    ("拉二", {"composer": "rachmaninoff", "num": 2, "forms": ("piano concerto", "klavierkonzert", "协奏曲"), "keywords": ("18",)}),
    ("拉三", {"composer": "rachmaninoff", "num": 3, "forms": ("piano concerto", "klavierkonzert", "协奏曲"), "keywords": ("30",)}),
    ("马一", {"composer": "mahler", "num": 1, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("titan", "巨人")}),
    ("马二", {"composer": "mahler", "num": 2, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("resurrection", "复活")}),
    ("马四", {"composer": "mahler", "num": 4, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("马五", {"composer": "mahler", "num": 5, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("马六", {"composer": "mahler", "num": 6, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("tragic", "悲剧")}),
    ("马九", {"composer": "mahler", "num": 9, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("勃一", {"composer": "brahms", "num": 1, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("勃二", {"composer": "brahms", "num": 2, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("勃三", {"composer": "brahms", "num": 3, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("勃四", {"composer": "brahms", "num": 4, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("肖一", {"composer": "chopin", "num": 1, "forms": ("piano concerto", "协奏曲"), "keywords": ()}),
    ("肖二", {"composer": "chopin", "num": 2, "forms": ("piano concerto", "协奏曲"), "keywords": ()}),
    ("布七", {"composer": "bruckner", "num": 7, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("布八", {"composer": "bruckner", "num": 8, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("布九", {"composer": "bruckner", "num": 9, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ()}),
    ("四季", {"composer": "vivaldi", "num": None, "forms": (), "keywords": ("four seasons", "quattro stagioni", "vier jahreszeiten", "四季")}),
    ("哥德堡", {"composer": "bach", "num": None, "forms": (), "keywords": ("goldberg", "哥德堡", "988")}),
    ("无伴奏大提琴", {"composer": "bach", "num": None, "forms": (), "keywords": ("cello suite", "violoncello", "无伴奏大提琴", "1007")}),
    ("大无", {"composer": "bach", "num": None, "forms": (), "keywords": ("cello suite", "violoncello", "无伴奏大提琴", "1007")}),
    ("平均律", {"composer": "bach", "num": None, "forms": (), "keywords": ("well-tempered", "wohltemperierte", "平均律")}),
    ("勃兰登堡", {"composer": "bach", "num": None, "forms": (), "keywords": ("brandenburg", "勃兰登堡")}),
    ("马太受难曲", {"composer": "bach", "num": None, "forms": (), "keywords": ("matthew", "matthäus", "马太受难")}),
    ("卡门", {"composer": "bizet", "num": None, "forms": (), "keywords": ("carmen", "卡门")}),
    ("波莱罗", {"composer": "ravel", "num": None, "forms": (), "keywords": ("bolero", "boléro", "波莱罗")}),
    ("天方夜谭", {"composer": "rimsky-korsakov", "num": None, "forms": (), "keywords": ("scheherazade", "天方夜谭")}),
    ("图画展览会", {"composer": "mussorgsky", "num": None, "forms": (), "keywords": ("pictures at an exhibition", "bilder einer ausstellung", "图画展览会")}),
    ("行星组曲", {"composer": "holst", "num": None, "forms": (), "keywords": ("planets", "行星")}),
    ("未完成", {"composer": "schubert", "num": 8, "forms": ("symphony", "symphonie", "交响曲"), "keywords": ("unfinished", "unvollendete", "未完成", "759")}),
    ("鳟鱼", {"composer": "schubert", "num": None, "forms": (), "keywords": ("trout", "forelle", "鳟鱼")}),
    ("死神与少女", {"composer": "schubert", "num": None, "forms": (), "keywords": ("death and the maiden", "tod und das mädchen", "死神与少女")}),
    ("冬之旅", {"composer": "schubert", "num": None, "forms": (), "keywords": ("winterreise", "冬之旅")}),
    ("春之祭", {"composer": "stravinsky", "num": None, "forms": (), "keywords": ("rite of spring", "sacre du printemps", "春之祭")}),
    ("火鸟", {"composer": "stravinsky", "num": None, "forms": (), "keywords": ("firebird", "oiseau de feu", "火鸟")}),
    ("蓝色多瑙河", {"composer": "strauss", "num": None, "forms": (), "keywords": ("blue danube", "schönen blauen donau", "蓝色多瑙河")}),
    ("查拉图斯特拉", {"composer": "strauss", "num": None, "forms": (), "keywords": ("zarathustra", "查拉图斯特拉")}),
    ("阿尔卑斯", {"composer": "strauss", "num": None, "forms": (), "keywords": ("alpensinfonie", "alpine", "阿尔卑斯")}),
    ("芬兰颂", {"composer": "sibelius", "num": None, "forms": (), "keywords": ("finlandia", "芬兰颂")}),
    ("培尔金特", {"composer": "grieg", "num": None, "forms": (), "keywords": ("peer gynt", "培尔金特")}),
    ("动物狂欢节", {"composer": "saint-saens", "num": None, "forms": (), "keywords": ("carnival", "carnaval", "动物狂欢节")}),
    ("仲夏夜之梦", {"composer": "mendelssohn", "num": None, "forms": (), "keywords": ("midsummer", "sommernachtstraum", "仲夏夜")}),
    ("悲怆", {"composer": None, "num": None, "forms": (), "keywords": ("pathetique", "pathétique", "悲怆")}),
    ("月光", {"composer": None, "num": None, "forms": (), "keywords": ("moonlight", "clair de lune", "mondschein", "月光")}),
    ("弥赛亚", {"composer": "handel", "num": None, "forms": (), "keywords": ("messiah", "弥赛亚")}),
    ("水上音乐", {"composer": "handel", "num": None, "forms": (), "keywords": ("water music", "水上音乐")}),
]

_ZH_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def _int_to_zh(n: int) -> str | None:
    if not (1 <= n <= 104):
        return None
    d = ["", "一", "二", "三", "四", "五", "六", "七", "八", "九"]
    if n < 10:
        return d[n]
    if n < 20:
        return "十" + d[n - 10]
    if n < 100:
        tens, ones = divmod(n, 10)
        return d[tens] + "十" + d[ones]
    if n == 100:
        return "一百"
    return "一百零" + d[n - 100]


def _parse_zh_or_int(s: str) -> int | None:
    if not s:
        return None
    s = s.strip()
    if s.isdigit():
        n = int(s)
        return n if 1 <= n <= 104 else None
    if s == "十":
        return 10
    total = 0
    rem = s
    if "百" in rem:
        left, rem = rem.split("百", 1)
        hundreds = _ZH_DIGITS.get(left, 1 if not left else -1)
        if hundreds < 0:
            return None
        total += hundreds * 100
        if rem.startswith(("零", "〇")):
            rem = rem[1:]
    if "十" in rem:
        left, rem = rem.split("十", 1)
        tens = _ZH_DIGITS.get(left, 1 if not left else -1)
        if tens < 0:
            return None
        total += tens * 10
    if rem:
        if len(rem) == 1 and rem in _ZH_DIGITS:
            total += _ZH_DIGITS[rem]
        else:
            return None
    return total if 1 <= total <= 104 else None


_MOVEMENTS = (
    ("间奏曲", "間奏曲", "intermezzo", "entr'acte", "entracte"),
    ("序曲", "overture", "ouverture"),
    ("前奏曲", "prelude", "prélude", "vorspiel"),
)
_ACTS = dict(zip(("一", "二", "三", "四", "1", "2", "3", "4"), ("i", "ii", "iii", "iv") * 2))
_ACT = re.compile(r"第\s*([一二三四1-4])\s*幕|\b(?:acte?\s+)?(iv|iii|ii|i|[1-4])\b")


def _search_text(text):
    text = unicodedata.normalize("NFKD", text.casefold().replace("’", "'"))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _movement_request(query):
    query = _search_text(query)
    for variants in _MOVEMENTS:
        form = next((variant for variant in variants if variant in query), None)
        if not form:
            continue
        for trigger, spec in SHORTHAND_MAP:
            if not spec.get("keywords") or spec.get("num") is not None:
                continue
            names = tuple(_search_text(x) for x in (trigger, *spec["keywords"]) if len(x) >= 2)
            work = next((name for name in names if name in query), None)
            if not work:
                continue
            rest = query.replace(work, " ", 1).replace(form, " ", 1)
            match = _ACT.search(rest)
            act = ""
            if match:
                raw = match.group(1) or match.group(2)
                act = _ACTS.get(raw, raw)
                rest = rest[:match.start()] + " " + rest[match.end():]
            return names, variants, act, re.findall(r"[^\W_]+", rest)
    return None


def _movement_score(target, title, context):
    works, variants, act, extra = target
    label = _search_text(title)
    blob = label + " " + _search_text(context)
    forms = re.sub(r"\([^()]*\)", " ", label) if "overture" in variants else label
    if not any(name in blob for name in works) or not any(form in forms for form in variants):
        return 0
    if act:
        match = _ACT.search(label)
        if not match:
            return 0
        value = match.group(1) or match.group(2)
        if _ACTS.get(value, value) != act:
            return 0
    return 110 if all(term in blob for term in extra) else 0


_CATNO = re.compile(
    r"(?<![a-z])(?P<p>BWV|HWV|RV|KV|K|Op|D)\.?\s*"
    r"(?P<n>\d+[a-z]?)(?![a-z\d])",
    re.I,
)
_ORD_MOVEMENT = re.compile(r"第\s*([一二三四五六七八九十百零〇两\d]+)\s*乐章", re.I)
_MOVEMENT_WORD = re.compile(
    r"\b(?P<ordinal>first|second|third|fourth|fifth|sixth|seventh|eighth|ninth|tenth)"
    r"\s+(?:movement|mvt|satz)\b",
    re.I,
)
_MOVEMENT_NUMBER = re.compile(
    r"\b(?P<number>\d{1,2})(?:st|nd|rd|th)?\s+(?:movement|mvt|satz)\b",
    re.I,
)
_MOVEMENT_ROMAN = re.compile(
    r"(?<![a-z])(?P<roman>iv|iii|ii|i|viii|vii|vi|v|ix|xii|xi|x)"
    r"\s*(?=(?:[.)]|(?:movement|mvt|satz)\b|$))",
    re.I,
)
_MOVEMENT_COLON_NUMBER = re.compile(r"[:：]\s*(?P<number>\d{1,2})\s*(?=[.)]|$)")
_ROMAN_MOVEMENT = {
    value: number
    for number, value in enumerate(
        ("", "I", "II", "III", "IV", "V", "VI", "VII", "VIII", "IX", "X", "XI", "XII")
    )
    if value
}
_MOVEMENT_WORD_NUMBERS = {
    "first": 1,
    "second": 2,
    "third": 3,
    "fourth": 4,
    "fifth": 5,
    "sixth": 6,
    "seventh": 7,
    "eighth": 8,
    "ninth": 9,
    "tenth": 10,
}
_QUERY_TOKEN = re.compile(r"[^\W_]+(?:['’‐‑-][^\W_]+)*", re.UNICODE)


def _catalog_pair(match: re.Match) -> tuple[str, str]:
    prefix = match.group("p").lower()
    # Mozart's K. and KV. are two spellings of the same catalogue.
    if prefix == "kv":
        prefix = "k"
    return prefix, match.group("n").lower()


def _movement_numbers(text: str) -> set[int]:
    """Return movement ordinals carried by a track title.

    The catalogue mixes Chinese ``第2乐章``, Arabic ``2.`` and Roman ``II.``
    labels.  Work numbers are deliberately excluded: only a movement marker
    (or the conventional title separator before one) can contribute here.
    """
    normalized = _search_text(text).replace("樂章", "乐章")
    numbers = {
        parsed
        for value in _ORD_MOVEMENT.findall(normalized)
        if (parsed := _parse_zh_or_int(value)) is not None
    }
    for match in re.finditer(
        r"(?:^|[:：\-]\s*)(?P<number>[ivxlcdm]+|\d{1,2})\s*[.)。：]",
        normalized,
        re.I,
    ):
        value = match.group("number")
        if value.isdigit():
            number = int(value)
        else:
            number = _ROMAN_MOVEMENT.get(value.upper())
        if number:
            numbers.add(number)
    # Some Japanese/English exports omit the conventional full stop, e.g.
    # ``作品125: 2 Molto vivace``.
    for match in re.finditer(
        r"[:：]\s*(?P<number>[ivxlcdm]+|\d{1,2})(?=\s|$)", normalized, re.I
    ):
        value = match.group("number")
        number = int(value) if value.isdigit() else _ROMAN_MOVEMENT.get(value.upper())
        if number:
            numbers.add(number)
    for match in re.finditer(
        r"\b(?P<number>\d{1,2})(?:st|nd|rd|th)\s+movement\b", normalized, re.I
    ):
        numbers.add(int(match.group("number")))
    return numbers


def _movement_qualifier(text: str) -> tuple[re.Match | None, int | None]:
    """Find an explicit movement qualifier in a user query."""
    normalized = _search_text(text).replace("樂章", "乐章")
    chinese = _ORD_MOVEMENT.search(normalized)
    if chinese:
        return chinese, _parse_zh_or_int(chinese.group(1))
    word = _MOVEMENT_WORD.search(normalized)
    if word:
        return word, _MOVEMENT_WORD_NUMBERS[word.group("ordinal").lower()]
    number = _MOVEMENT_NUMBER.search(normalized)
    if number:
        return number, int(number.group("number"))
    roman = _MOVEMENT_ROMAN.search(normalized)
    if roman:
        return roman, _ROMAN_MOVEMENT.get(roman.group("roman").upper())
    colon_number = _MOVEMENT_COLON_NUMBER.search(normalized)
    if colon_number:
        return colon_number, int(colon_number.group("number"))
    return None, None


def _qualified_intent(query):
    text = _search_text(query).replace("樂章", "乐章")
    catalog = {_catalog_pair(match) for match in _CATNO.finditer(text)}
    match, movement = _movement_qualifier(text)
    if not (catalog or movement) or _movement_request(query):
        return None
    if match:
        text = text[:match.start()] + " " + text[match.end():]
    base = _CATNO.sub(" ", text)
    intent = parse_classical_query(base) or {}
    remaining = base
    fragments = list(intent.get("forms", [])) + list(intent.get("keywords", []))
    if intent.get("composer"):
        fragments.extend(sum(COMPOSER_ALIASES[intent["composer"]], ()))
    for trigger, _ in SHORTHAND_MAP:
        if _search_text(trigger) in base:
            fragments.append(trigger)
    for fragment in sorted(fragments, key=len, reverse=True):
        remaining = remaining.replace(_search_text(fragment), " ")
    if (number := intent.get("num")) is not None:
        zh = _int_to_zh(number)
        remaining = re.sub(r"(?<!\d)" + str(number) + r"(?!\d)", " ", remaining)
        if zh:
            remaining = remaining.replace("第" + zh, " ")
    terms = [word for word in _QUERY_TOKEN.findall(remaining)
             if word not in {"no", "nr", "n", "第", "号", "in", "minor", "major"}]
    return {**intent, "specific": True, "qualified": True, "catalog": catalog,
            "movement_number": movement, "terms": terms}


def _meets_qualifiers(intent, title, work="", credits=""):
    label = _search_text(title + " " + work)
    numbers = {_catalog_pair(match) for match in _CATNO.finditer(label)}
    return (intent["catalog"] <= numbers
            and (not intent["movement_number"] or intent["movement_number"] in _movement_numbers(title))
            and all(term in (label + " " + _search_text(credits)) for term in intent["terms"]))


def parse_classical_query(q: str) -> dict | None:
    """Parse Chinese/English classical query into structured intent (composer, work number, form, keywords).
    Returns None if query has no classical signal."""
    raw = (q or "").strip()
    if not raw:
        return None
    low = raw.lower()
    movement = _movement_request(raw)
    if movement:
        return {"raw": raw, "composer": None, "num": None, "forms": [],
                "keywords": list(movement[0]), "movement": movement, "specific": True}

    composer = None
    num = None
    forms: list[str] = []
    keywords: list[str] = []

    # 1. Check shorthands / nicknames first
    for trig, spec in SHORTHAND_MAP:
        if trig in raw or trig in low:
            if spec.get("composer") and not composer:
                composer = spec["composer"]
            if spec.get("num") is not None and num is None:
                num = spec["num"]
            for fm in spec.get("forms") or ():
                if fm not in forms:
                    forms.append(fm)
            for kw in spec.get("keywords") or ():
                if kw not in keywords:
                    keywords.append(kw)

    # 2. Match explicit composer name
    if not composer:
        for ckey, (zhs, ens) in COMPOSER_ALIASES.items():
            if any(z in raw for z in zhs) or any(e in low for e in ens):
                composer = ckey
                break

    # 3. Match musical forms
    for zh_f, aliases in FORM_ALIASES:
        if zh_f in raw or any(a in low for a in aliases if len(a) >= 4):
            for a in aliases:
                if a not in forms:
                    forms.append(a)
            break

    # 4. Extract work number (full Chinese integers 1..104 "第二十"/"第三十"/"第九" or Arabic "No. 9" / "40")
    if num is None:
        m = re.search(r"第\s*([一二三四五六七八九十百零〇两]{1,5}|\d{1,3})", raw)
        if m:
            num = _parse_zh_or_int(m.group(1))
    if num is None and (composer or forms):
        # e.g. "贝多芬9", "莫扎特40", "Beethoven 9", "Mahler 5"
        m2 = re.search(r"(?:no\.?|nr\.?|#)?\s*(\d{1,3})\b", low)
        if m2:
            # Avoid Op. 125 / BWV 988 / K. 550 unless explicitly searched
            start = m2.start()
            prefix = low[max(0, start - 5):start]
            if not re.search(r"(?:op\.?|bwv|kv?|rv|d\.?|cd)\s*$", prefix):
                n_val = int(m2.group(1))
                if 1 <= n_val <= 104:
                    num = n_val
    if num is None and composer:
        # e.g. "贝多芬九", "莫扎特二十" without "第"
        for zhs, _ in [COMPOSER_ALIASES[composer]]:
            for z in zhs:
                m3 = re.search(re.escape(z) + r"\s*([一二三四五六七八九十百零〇两]{1,5})(?:\s|$|交响|协奏|奏鸣|钢琴|小提琴)", raw)
                if m3:
                    num = _parse_zh_or_int(m3.group(1))
                    if num is not None:
                        break

    if not composer and not forms and not keywords:
        return None
    # Require either a compound/specific signal (composer+num, composer+form, composer+kw, shorthand kw, or form+num)
    # so plain "贝多芬" still also runs normal alias search smoothly while getting classical enrichment!
    return {
        "raw": raw,
        "composer": composer,
        "num": num,
        "forms": forms,
        "keywords": keywords,
        "specific": bool(
            (composer and (num is not None or forms or keywords))
            or (num is not None and forms)
            or keywords
        ),
    }


def _text_has_work_number(text_low: str, text_raw: str, n: int) -> int:
    """Return strong score if text refers to work ordinal n (e.g. No. 9 / Nr. 9 / 第九),
    WITHOUT false-matching Op. 93 / Op. 92 / No. 19 / No. 90."""
    zh = _int_to_zh(n)
    if zh and re.search(r"第\s*" + re.escape(zh) + r"(?![一二三四五六七八九十百零〇])", text_raw):
        return 42
    if re.search(r"第\s*0*" + str(n) + r"(?!\d)", text_raw):
        return 42
    # English / German / French standard numbering: "no. 9", "no.9", "nr. 9", "nos. 9, 10", "symphony 9"
    if re.search(r"\b(?:no\.?|nr\.?|n°)\s*0*" + str(n) + r"\b", text_low):
        return 40
    if re.search(r"\bnos\.?\s*(?:\d+\s*[,&]\s*)*0*" + str(n) + r"\b", text_low):
        return 36
    if re.search(r"\b(?:symphon(?:y|ie|ies)|concerto|konzert|sonat[ae]|quartet|quintet)[\s:\-]{1,4}0*" + str(n) + r"\b", text_low):
        return 38
    # Standalone "9 symphonien" (complete cycle of 9 symphonies — contains No. 9, lower than dedicated No. 9!)
    if re.search(r"(?:^|\b)0*" + str(n) + r"\s+symphon", text_low):
        return 22
    return 0


class ClassicalSearchIndex:
    """In-memory bilingual classical work & album index."""

    def __init__(self, catalogue_path=CATALOGUE_PATH):
        self.catalogue_path = catalogue_path or ""
        self._lock = threading.Lock()
        self._loaded = False
        self._works: list[dict] = []       # Curated works from catalogue.json
        self._cat_albums: list[dict] = []  # Curated albums from catalogue.json

    def _ensure_loaded(self):
        if self._loaded:
            return
        with self._lock:
            if self._loaded:
                return
            if self._build_from_catalogue():
                self._loaded = True

    def reload(self) -> bool:
        """Rebuild bilingual classical index atomically; preserves prior valid index on failure."""
        with self._lock:
            ok = self._build_from_catalogue()
            if ok:
                self._loaded = True
            return ok

    def _build_from_catalogue(self) -> bool:
        if not os.path.isfile(self.catalogue_path):
            return False
        try:
            with open(self.catalogue_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            print(f"[ClassicalIndex] load failed: {e}", flush=True)
            return False

        albs_by_id = {a["album_id"]: a for a in (data.get("albums") or []) if a.get("album_id")}
        album_blobs: dict[str, dict] = {}
        works_out: list[dict] = []

        for dc in (data.get("discs") or []):
            aid = dc.get("album_id") or ""
            alb = albs_by_id.get(aid) or {}
            title_zh = (alb.get("title_zh") or dc.get("summary_zh") or "").strip()
            title_orig = (alb.get("title_original") or "").strip()
            artists = [str(x).strip() for x in (alb.get("artists") or []) if x]
            col_id = alb.get("collection_id") or dc.get("collection_id") or ""
            lib_id = alb.get("library_id") or dc.get("library_id") or "classical"
            disc_no = dc.get("number")

            ab = album_blobs.setdefault(aid, {
                "album_id": aid,
                "title_zh": title_zh,
                "title_original": title_orig,
                "artists": artists,
                "collection_id": col_id,
                "library_id": lib_id,
                "disc_no": disc_no,
                "composers_zh": set(),
                "composers_orig": set(),
                "works_zh": set(),
                "works_orig": set(),
                "rel_dirs": set(),
                "sample_tracks": [],
            })

            # Group tracks by work on this disc
            work_groups = defaultdict(list)
            for tr in (dc.get("tracks") or []):
                rel = tr.get("local_relative_path") or ""
                if rel:
                    ab["rel_dirs"].add(os.path.dirname(rel))
                for c in (tr.get("composers_zh") or []):
                    if c:
                        ab["composers_zh"].add(str(c))
                for c in (tr.get("composers_original") or []):
                    if c:
                        ab["composers_orig"].add(str(c))
                wz = (tr.get("work_zh") or "").strip()
                wo = (tr.get("work_original") or "").strip()
                tz = (tr.get("title_zh") or "").strip()
                to = (tr.get("title_original") or tr.get("recording_title") or "").strip()
                if wz:
                    ab["works_zh"].add(wz)
                if wo:
                    ab["works_orig"].add(wo)
                ab["sample_tracks"].append((to, tz, wz))

                wkey = wz or wo or (to.split(":")[0].strip() if ":" in to else title_orig)
                work_groups[wkey].append(tr)

            for wkey, wtracks in work_groups.items():
                if not wtracks:
                    continue
                t0 = wtracks[0]
                wz = (t0.get("work_zh") or "").strip()
                wo = (t0.get("work_original") or "").strip()
                cz = sorted({str(c) for tr in wtracks for c in (tr.get("composers_zh") or []) if c})
                co = sorted({str(c) for tr in wtracks for c in (tr.get("composers_original") or []) if c})
                perfs = sorted({str(p) for tr in wtracks for p in (tr.get("performers_original") or []) if p})[:3]
                rels = {os.path.dirname(tr.get("local_relative_path") or "") for tr in wtracks if tr.get("local_relative_path")}
                tr_origs = [
                    (tr.get("title_original") or tr.get("recording_title") or "").strip()
                    for tr in wtracks if (tr.get("title_original") or tr.get("recording_title"))
                ]
                tr_zhs = [(tr.get("title_zh") or "").strip() for tr in wtracks]
                # Keep work-level identity strictly isolated from sibling works on the same disc (no parent CD title_zh bleed!)
                work_core_parts = [wz, wo, " ".join(cz), " ".join(co), " ".join(tr_zhs), " ".join(tr_origs)]
                work_raw = " ".join(p for p in work_core_parts if p).strip()
                if not wz and not wo:
                    work_raw = " ".join(p for p in [work_raw, title_zh, title_orig] if p).strip()
                ctx_raw = " ".join([title_zh, title_orig, " ".join(artists), " ".join(perfs), " ".join(rels)])
                works_out.append({
                    "album_id": aid,
                    "title_zh": title_zh,
                    "title_original": title_orig,
                    "collection_id": col_id,
                    "disc_no": disc_no,
                    "work_zh": wz,
                    "work_original": wo or wkey,
                    "composers_zh": cz,
                    "composers_orig": co,
                    "artists": artists or perfs,
                    "rel_dirs": list(rels),
                    "track_titles_orig": tr_origs,
                    "track_titles_zh": tr_zhs,
                    "work_raw": work_raw,
                    "work_low": work_raw.lower(),
                    "ctx_raw": ctx_raw,
                    "ctx_low": ctx_raw.lower(),
                })

        cat_albs = []
        for ab in album_blobs.values():
            raw_blob = " ".join([
                ab["title_zh"], ab["title_original"],
                " ".join(ab["artists"]),
                " ".join(ab["composers_zh"]),
                " ".join(ab["composers_orig"]),
                " ".join(ab["works_zh"]),
                " ".join(ab["works_orig"]),
                " ".join(ab["rel_dirs"]),
            ])
            ab["raw_blob"] = raw_blob
            ab["low_blob"] = raw_blob.lower()
            cat_albs.append(ab)

        if not works_out and not cat_albs:
            return False
        self._works = works_out
        self._cat_albums = cat_albs
        return True

    def _score_blob(self, raw_blob: str, low_blob: str, intent: dict, ctx_raw: str = "", ctx_low: str = "") -> int:
        if intent.get("movement"):
            return _movement_score(intent["movement"], raw_blob, ctx_raw)
        score = 0
        comp = intent.get("composer")
        num = intent.get("num")
        forms = intent.get("forms") or []
        kws = intent.get("keywords") or []

        if comp:
            zhs, ens = COMPOSER_ALIASES.get(comp, ((), (comp,)))
            # Match composer/performer on work record or its album artists/performers context
            comp_raw = f"{raw_blob} {ctx_raw}" if ctx_raw else raw_blob
            comp_low = f"{low_blob} {ctx_low}" if ctx_low else low_blob
            if any(z in comp_raw for z in zhs) or any(e in comp_low for e in ens):
                score += 45
            else:
                return 0  # Composer explicitly requested -> must match!

        if num is not None:
            ns = _text_has_work_number(low_blob, raw_blob, num)
            if ns <= 0:
                return 0  # Specific number requested (e.g. "第九" / "第二十") -> must match on THIS work!
            score += ns

        if forms:
            matched_form = any(f in low_blob or f in raw_blob for f in forms)
            if matched_form:
                score += 24
            else:
                return 0  # Form explicitly requested (e.g. "交响曲" / "钢琴协奏曲") -> must match on THIS work!

        if kws:
            kw_hit = any(k in low_blob or k in raw_blob for k in kws)
            if kw_hit:
                score += 28
            elif not (comp and num is not None):
                return 0

        # Boost if dedicated symphony when user searched composer + number without explicit form (e.g. "贝多芬第九" -> Symphony No. 9 before Sonata No. 9!)
        if comp in ("beethoven", "mahler", "brahms", "tchaikovsky", "dvorak", "bruckner", "shostakovich", "sibelius") and num is not None and not forms:
            if any(w in low_blob or w in raw_blob for w in ("symphony", "symphonie", "symphonien", "交响曲", "choral", "合唱")):
                score += 18

        return max(int(bool(intent.get("qualified"))), score)

    def _resolve_roon_album(self, title_orig: str, collection_id: str, rel_dirs: list[str], exact_alb: dict, norm_alb: dict, dir_to_alb: dict):
        if collection_id == "karajan_240":
            return exact_alb.get("complete recordings on deutsche grammophon") or norm_alb.get(norm_key("Complete Recordings on Deutsche Grammophon"))
        if title_orig:
            m = exact_alb.get(title_orig.lower()) or norm_alb.get(norm_key(title_orig))
            if m:
                return m
        for rd in rel_dirs:
            leaf = os.path.basename(rd.rstrip("/"))
            if not leaf:
                continue
            m = dir_to_alb.get(leaf.lower()) or dir_to_alb.get(norm_key(leaf))
            if m:
                return m
            # Strip trailing [YYYY]
            clean_leaf = re.sub(r"\s*\[\d{4}\]\s*$", "", leaf).strip()
            m = exact_alb.get(clean_leaf.lower()) or norm_alb.get(norm_key(clean_leaf))
            if m:
                return m
        return None

    def search(
        self,
        query: str,
        albums_cache: list[dict],
        exact_alb: dict,
        norm_alb: dict,
        dir_to_alb: dict,
        db=None,
        limit: int = 24,
    ) -> dict:
        intent = _qualified_intent(query) or parse_classical_query(query)
        if not intent:
            return {"matched": False, "intent": None, "albums": [], "tracks": [], "composers": []}

        self._ensure_loaded()
        album_scores: dict[str, dict] = {}
        tracks_scored: list[tuple[int, dict]] = []

        # 1. Search curated bilingual catalogue works (including Karajan 240 discs!)
        for w in self._works:
            sc = self._score_blob(w["work_raw"], w["work_low"], intent, w["ctx_raw"], w["ctx_low"])
            if intent.get("movement"):
                sc = max((_movement_score(intent["movement"], title, w["work_raw"] + " " + w["ctx_raw"])
                          for title in w["track_titles_orig"]), default=0)
            if intent.get("qualified"):
                sc = max((self._score_blob(w["work_raw"], w["work_low"], intent, w["ctx_raw"], w["ctx_low"])
                          for title in (*w["track_titles_orig"], *w["track_titles_zh"])
                          if _meets_qualifiers(intent, title, w["work_raw"], w["ctx_raw"])), default=0)
            if sc <= 0:
                continue
            roon_alb = self._resolve_roon_album(
                w["title_original"], w["collection_id"], w["rel_dirs"], exact_alb, norm_alb, dir_to_alb
            )
            roon_title = roon_alb["title"] if roon_alb else (w["title_original"] or w["title_zh"])
            img_key = roon_alb.get("image_key", "") if roon_alb else ""
            zh_work = w["work_zh"] or w["title_zh"] or w["work_original"]
            if w["collection_id"] == "karajan_240" and w.get("disc_no"):
                sub_hint = f"卡拉扬 CD{w['disc_no']} · {zh_work}"
            else:
                base_sub = roon_alb.get("subtitle", "") if roon_alb else " / ".join(w["artists"][:2])
                sub_hint = f"{zh_work} · {base_sub}" if (zh_work and zh_work not in roon_title) else base_sub

            # Register album hit (deduped by Roon album title, keeping best score & note)
            ak = norm_key(roon_title)
            if ak and roon_alb:
                prev = album_scores.get(ak)
                if not prev or sc > prev["score"]:
                    album_scores[ak] = {
                        "score": sc + 20,
                        "album": {
                            "title": roon_title,
                            "subtitle": sub_hint[:110],
                            "image_key": img_key,
                            "year": None,
                            "composer": ", ".join(w["composers_zh"][:2]),
                        },
                    }

            # Register all playable movements/tracks of this work (no fixed 4-movement cap)
            for idx_t, t_orig in enumerate(w["track_titles_orig"]):
                t_zh = w["track_titles_zh"][idx_t] if idx_t < len(w["track_titles_zh"]) else ""
                if intent.get("movement") and not max(
                    _movement_score(intent["movement"], title, w["work_raw"] + " " + w["ctx_raw"])
                    for title in (t_orig, t_zh)
                ):
                    continue
                if intent.get("qualified") and not _meets_qualifiers(
                    intent, f"{t_orig} {t_zh}", w["work_raw"], w["ctx_raw"],
                ):
                    continue
                disp_title = t_orig
                disp_artist = (
                    (f"卡拉扬 CD{w['disc_no']} · {t_zh or zh_work}")
                    if (w["collection_id"] == "karajan_240" and w.get("disc_no"))
                    else (t_zh or zh_work or ", ".join(w["composers_zh"][:2]))
                )
                tracks_scored.append((
                    sc + (4 if idx_t == 0 else 0),
                    {
                        "title": disp_title,
                        "artist": disp_artist[:90],
                        "album": roon_title,
                        "image_key": img_key,
                        "zone": "古典",
                    },
                ))

        # 2. Search ALL Roon albums_cache directly (catches classical albums outside catalogue.json, e.g. Furtwangler Bayreuth!)
        for a in albums_cache:
            t = a.get("title") or ""
            sub = a.get("subtitle") or ""
            if intent.get("qualified") and not _meets_qualifiers(intent, t, credits=sub):
                continue
            raw_b = f"{t} {sub}"
            sc = self._score_blob(raw_b, raw_b.lower(), intent)
            if sc <= 0:
                continue
            ak = norm_key(t)
            # Dedicated single-work Roon album gets a strong specificity bonus
            ded_bonus = 32 if intent.get("specific") else 10
            prev = album_scores.get(ak)
            if not prev or (sc + ded_bonus) > prev["score"]:
                album_scores[ak] = {
                    "score": sc + ded_bonus,
                    "album": {
                        "title": t,
                        "subtitle": sub,
                        "image_key": a.get("image_key") or "",
                        "year": None,
                        "composer": "",
                    },
                }

        # 3. Search NAS tracks_index for classical tracks matching composer + work number/keywords
        if db and intent.get("specific"):
            comp = intent.get("composer")
            sql_terms = []
            if comp:
                zhs, ens = COMPOSER_ALIASES.get(comp, ((), (comp,)))
                sql_terms.extend(list(ens[:2]) + list(zhs[:1]))
            elif intent.get("keywords"):
                sql_terms.extend(intent["keywords"][:3])
            if not sql_terms and intent.get("qualified"):
                sql_terms.extend(number for _, number in intent["catalog"])
            if sql_terms:
                try:
                    con = db._conn()
                    conds = " OR ".join(["lower(title) LIKE ? OR lower(artist) LIKE ? OR lower(album) LIKE ? OR lower(path) LIKE ?"] * len(sql_terms))
                    params = []
                    for st in sql_terms:
                        pat = f"%{st.lower()}%"
                        params.extend([pat, pat, pat, pat])
                    rows = con.execute(
                        f"SELECT title, artist, album, path, duration_sec FROM tracks_index WHERE ({conds}) LIMIT 400",
                        params,
                    ).fetchall()
                    con.close()
                    for r in rows:
                        # Isolate work/track title from parent album name when track itself carries a work number,
                        # preventing a sibling work on a multi-work disc (e.g. Dvorak No. 8 on a "New World" CD) from matching!
                        tr_title = r["title"] or ""
                        tr_art = r["artist"] or ""
                        tr_alb = r["album"] or ""
                        has_own_num = bool(re.search(r"\b(?:no\.?|nr\.?|n°)\s*\d+\b|第\s*[一二三四五六七八九十\d]+", _ORD_MOVEMENT.sub(" ", tr_title), re.I))
                        if intent.get("qualified"):
                            own_work = bool(has_own_num or _CATNO.search(tr_title)
                                            or re.search(r"\b(?:concerto|sonata|symphony)\b|协奏曲|交响曲|奏鸣曲", tr_title, re.I))
                            work = tr_title if own_work else tr_alb
                            credits = " ".join((tr_art, tr_alb))
                            sc = (self._score_blob(work, work.lower(), intent, credits, credits.lower())
                                  if _meets_qualifiers(intent, tr_title, work, credits) else 0)
                        elif intent.get("movement"):
                            sc = _movement_score(intent["movement"], tr_title, f"{tr_art} {tr_alb}")
                        elif has_own_num:
                            sc = self._score_blob(tr_title, tr_title.lower(), intent, f"{tr_art} {tr_alb}", f"{tr_art} {tr_alb}".lower())
                        else:
                            raw_b = f"{tr_title} {tr_art} {tr_alb} {os.path.basename(os.path.dirname(r['path'] or ''))}"
                            sc = self._score_blob(raw_b, raw_b.lower(), intent)
                        if sc <= 0:
                            continue
                        nas_alb = r["album"] or ""
                        alb_obj = (
                            dir_to_alb.get(nas_alb.lower())
                            or dir_to_alb.get(norm_key(nas_alb))
                            or exact_alb.get(nas_alb.lower())
                            or norm_alb.get(norm_key(nas_alb))
                        )
                        if not alb_obj and r["path"]:
                            leaf = os.path.basename(os.path.dirname(r["path"]))
                            alb_obj = dir_to_alb.get(leaf.lower()) or dir_to_alb.get(norm_key(leaf))
                        r_title = alb_obj["title"] if alb_obj else nas_alb
                        img_k = alb_obj.get("image_key", "") if alb_obj else ""
                        tracks_scored.append((
                            sc + 6,
                            {
                                "title": r["title"] or "",
                                "duration_sec": r["duration_sec"],
                                "album_artist": alb_obj.get("subtitle", "") if alb_obj else "",
                                "release_key": alb_obj.get("release_key", "") if alb_obj else "",
                                "artist": r["artist"] or (alb_obj.get("subtitle") if alb_obj else ""),
                                "album": r_title,
                                "image_key": img_k,
                                "zone": "古典",
                            },
                        ))
                        if alb_obj:
                            ak = norm_key(r_title)
                            prev = album_scores.get(ak)
                            if not prev or sc > prev["score"]:
                                album_scores[ak] = {
                                    "score": sc + 12,
                                    "album": {
                                        "title": r_title,
                                        "subtitle": alb_obj.get("subtitle") or "",
                                        "image_key": img_k,
                                        "year": None,
                                        "composer": "",
                                    },
                                }
                except Exception as e:
                    print(f"[ClassicalIndex] db track search err: {e}", flush=True)

        # Deduplicate & sort
        albs_sorted = sorted(album_scores.values(), key=lambda x: (-x["score"], len(x["album"]["title"])))
        albums_out = [x["album"] for x in albs_sorted[:limit]]

        seen_tr = set()
        tracks_scored.sort(key=lambda x: (-x[0], x[1]["album"], x[1]["title"]))
        tracks_out = []
        for _, tr in tracks_scored:
            tk = (norm_key(tr["album"]), norm_key(tr["title"]))
            if tk in seen_tr or not tr["title"]:
                continue
            seen_tr.add(tk)
            tracks_out.append(tr)
            if len(tracks_out) >= limit:
                break

        # Return composer search term so omni_search can also surface the Composer card
        comp_aliases = []
        if intent.get("composer"):
            zhs, ens = COMPOSER_ALIASES.get(intent["composer"], ((), ()))
            comp_aliases = list(ens) + list(zhs)

        return {
            "matched": bool(albums_out or tracks_out),
            "intent": intent,
            "albums": albums_out,
            "tracks": tracks_out,
            "composer_terms": comp_aliases,
        }


classical_index = ClassicalSearchIndex()
