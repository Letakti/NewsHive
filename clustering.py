"""Склейка новостей об одном событии по схожести заголовков.

Правила намеренно консервативные: при сомнении заголовки не склеиваются,
а заголовки на разных языках никогда не считаются дублями.
"""

from __future__ import annotations

import re

# Порог подобран на тестах: реальные дубли (перестановка слов, хвост в конце)
# дают >= 0.71, а похожие по форме, но разные новости ("доллар" vs "евро",
# "победила" vs "проиграла", разные даты) — <= 0.67.
TITLE_SIMILARITY_THRESHOLD = 0.70

_WORD_RE = re.compile(r"[a-zа-я0-9]+")
_CYRILLIC_RE = re.compile(r"[а-я]")
_LATIN_RE = re.compile(r"[a-z]")
_WS_RE = re.compile(r"\s+")

_RU_STOP_WORDS = frozenset(
    """
    а без более больше будет будут будто бы был была были было быть в вам вас ведь
    весь во вот все всего всех вы где да даже для до его ее ей ему если есть еще ещё
    же за здесь и из или им их к как какая какой когда конечно кто куда ли лишь между
    меня мне может можно мой мы на над надо нас не него нее ней нет ни никогда ним них
    но ну о об оба обо однако он она они оно от очень по под пока после потом потому
    почти при про раз разве с сам сама сами свое своего своей свою себе себя сейчас со
    совсем стал стала стали такой там тебя тем теперь то тогда того тоже той только том
    тот ту тут ты у уж уже хорошо хоть чего чем через что чтоб чтобы эта эти это этот
    эту я
    """.split()
)
_EN_STOP_WORDS = frozenset(
    """
    a about after an and are as at be been before being but by can could did do does
    for from had has have he her his how in into is it its may might more most new no
    not of on or our out over she should so some than that the their them then there
    these they this those to under up was we were what when where which who will with
    would you your
    """.split()
)

_RU_ENDINGS = tuple(
    sorted(
        {
            "иями", "ями", "ами", "ого", "его", "ому", "ему", "ыми", "ими", "ией",
            "иях", "ах", "ях", "ов", "ев", "ей", "ой", "ий", "ый", "ая", "яя", "ое",
            "ее", "ые", "ие", "ую", "юю", "ым", "им", "ом", "ем", "ам", "ям", "ся",
            "сь", "ть", "ти", "а", "я", "о", "е", "у", "ю", "ы", "и", "ь",
        },
        key=len,
        reverse=True,
    )
)


def normalize_title(value) -> str:
    text = _WS_RE.sub(" ", str(value or "").strip()).casefold().replace("ё", "е")
    return text


def detect_title_language(value) -> str:
    """Определяет язык заголовка по преобладающей письменности: ru / en / unknown."""
    text = normalize_title(value)
    cyrillic = len(_CYRILLIC_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    if cyrillic == 0 and latin == 0:
        return "unknown"
    # Русские заголовки часто содержат латинские бренды (OpenAI, iPhone),
    # поэтому небольшой перевес латиницы не делает заголовок английским.
    if cyrillic > 0 and cyrillic >= latin * 0.35:
        return "ru"
    return "en"


def _stem_ru(word: str) -> str:
    if len(word) <= 4:
        return word
    for ending in _RU_ENDINGS:
        if word.endswith(ending) and len(word) - len(ending) >= 4:
            return word[: -len(ending)]
    return word


def _stem_en(word: str) -> str:
    if len(word) > 4 and word.endswith("'s"):
        return word[:-2]
    if len(word) > 4 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def title_tokens(value) -> frozenset[str]:
    """Значимые слова заголовка без стоп-слов, с лёгким стеммингом."""
    text = normalize_title(value)
    tokens: set[str] = set()
    for word in _WORD_RE.findall(text):
        if word in _RU_STOP_WORDS or word in _EN_STOP_WORDS:
            continue
        if word.isdigit():
            tokens.add(word)
            continue
        if len(word) < 2:
            continue
        if _CYRILLIC_RE.search(word):
            tokens.add(_stem_ru(word))
        else:
            tokens.add(_stem_en(word))
    return frozenset(tokens)


def title_similarity(first, second) -> float:
    norm_first = normalize_title(first)
    norm_second = normalize_title(second)
    if not norm_first or not norm_second:
        return 0.0
    if norm_first == norm_second:
        return 1.0
    language_first = detect_title_language(norm_first)
    language_second = detect_title_language(norm_second)
    if language_first == "unknown" or language_first != language_second:
        return 0.0

    tokens_first = title_tokens(norm_first)
    tokens_second = title_tokens(norm_second)
    # Слишком короткие заголовки легко дают ложное совпадение — не склеиваем.
    if len(tokens_first) < 2 or len(tokens_second) < 2:
        return 0.0
    common = len(tokens_first & tokens_second)
    if common < 2:
        return 0.0
    return common / len(tokens_first | tokens_second)


def titles_are_duplicates(
    first, second, threshold: float = TITLE_SIMILARITY_THRESHOLD
) -> bool:
    return title_similarity(first, second) >= threshold


def cluster_news(items) -> list[list[dict]]:
    """Группирует новости в сюжеты. Первый элемент группы — основной."""
    clusters: list[list[dict]] = []
    seen_links: set[str] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        link = str(item.get("link") or "").strip()
        if not link or link in seen_links:
            continue
        seen_links.add(link)
        title = item.get("title") or ""
        target = None
        for cluster in clusters:
            if titles_are_duplicates(title, cluster[0].get("title") or ""):
                target = cluster
                break
        if target is None:
            clusters.append([item])
        else:
            target.append(item)
    return clusters


def collapse_news_clusters(items) -> list[dict]:
    """Оставляет по одной новости на сюжет; остальные ссылки кладёт в related."""
    result: list[dict] = []
    for cluster in cluster_news(items):
        primary = dict(cluster[0])
        if len(cluster) > 1:
            primary["related"] = cluster[1:]
        else:
            primary.pop("related", None)
        result.append(primary)
    return result
