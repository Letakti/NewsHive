import unittest
from unittest.mock import AsyncMock, patch

import clustering
import parser as parser_module


def _item(index: int, title: str, source: str = "Lenta.ru") -> dict:
    return {
        "title": title,
        "link": f"https://example.com/news/{index}",
        "source": source,
        "summary": f"Описание {index}",
        "published": None,
    }


class TitleLanguageTests(unittest.TestCase):
    def test_detects_ru_en_and_mixed_brand_titles(self) -> None:
        self.assertEqual(clustering.detect_title_language("Курс доллара вырос"), "ru")
        self.assertEqual(clustering.detect_title_language("Central bank raises rate"), "en")
        self.assertEqual(
            clustering.detect_title_language("Apple представила новый iPhone"), "ru"
        )
        self.assertEqual(clustering.detect_title_language("OpenAI запустила GPT-5"), "ru")
        self.assertEqual(clustering.detect_title_language("123 456"), "unknown")
        self.assertEqual(clustering.detect_title_language(""), "unknown")


class TitleSimilarityTests(unittest.TestCase):
    def test_identical_titles_are_duplicates(self) -> None:
        self.assertTrue(clustering.titles_are_duplicates("Курс доллара вырос", "курс  ДОЛЛАРА вырос"))
        self.assertTrue(clustering.titles_are_duplicates("Breaking news", "Breaking news"))
        self.assertTrue(clustering.titles_are_duplicates("123", "123"))

    def test_reordered_headline_is_duplicate(self) -> None:
        first = "Путин встретился с Лукашенко в Москве"
        second = "В Москве Лукашенко встретился с Путиным"
        score = clustering.title_similarity(first, second)
        self.assertGreaterEqual(score, clustering.TITLE_SIMILARITY_THRESHOLD)
        self.assertTrue(clustering.titles_are_duplicates(first, second))

    def test_headline_with_extra_tail_is_duplicate(self) -> None:
        first = "Курс доллара вырос до 95 рублей"
        second = "Курс доллара вырос до 95 рублей на торгах"
        score = clustering.title_similarity(first, second)
        self.assertGreaterEqual(score, clustering.TITLE_SIMILARITY_THRESHOLD)
        self.assertTrue(clustering.titles_are_duplicates(first, second))

    def test_english_duplicate(self) -> None:
        first = "Central bank raises key rate to 16 percent"
        second = "Central bank raises key rate to 16%"
        score = clustering.title_similarity(first, second)
        self.assertGreaterEqual(score, clustering.TITLE_SIMILARITY_THRESHOLD)
        self.assertTrue(clustering.titles_are_duplicates(first, second))

    def test_same_meaning_in_different_languages_is_not_duplicate(self) -> None:
        first = "Центробанк повысил ключевую ставку"
        second = "Central bank raises key rate"
        self.assertEqual(clustering.title_similarity(first, second), 0.0)
        self.assertFalse(clustering.titles_are_duplicates(first, second))

    def test_similar_form_with_different_entity_is_not_duplicate(self) -> None:
        pairs = [
            ("Курс доллара вырос до 95 рублей", "Курс евро вырос до 95 рублей"),
            (
                "Сборная России победила на чемпионате мира",
                "Сборная России проиграла на чемпионате мира",
            ),
            ("Погода в Москве 30 декабря", "Погода в Москве 31 декабря"),
            ("Apple представила новый iPhone", "Apple представила новый iPad"),
        ]
        for first, second in pairs:
            with self.subTest(first=first):
                score = clustering.title_similarity(first, second)
                self.assertLess(score, clustering.TITLE_SIMILARITY_THRESHOLD)
                self.assertFalse(clustering.titles_are_duplicates(first, second))

    def test_short_titles_are_not_merged_when_in_doubt(self) -> None:
        self.assertFalse(clustering.titles_are_duplicates("Выборы", "Выборы в Москве"))
        self.assertFalse(
            clustering.titles_are_duplicates(
                "Землетрясение в Турции", "Землетрясение в Турции сегодня"
            )
        )
        self.assertFalse(clustering.titles_are_duplicates("", ""))
        self.assertFalse(clustering.titles_are_duplicates("Выборы", ""))

    def test_threshold_separates_positives_from_negatives(self) -> None:
        positive = clustering.title_similarity(
            "Курс доллара вырос до 95 рублей",
            "Курс доллара вырос до 95 рублей на торгах",
        )
        negative = clustering.title_similarity(
            "Погода в Москве 30 декабря", "Погода в Москве 31 декабря"
        )
        self.assertGreater(positive, negative)
        self.assertGreaterEqual(positive, clustering.TITLE_SIMILARITY_THRESHOLD)
        self.assertLess(negative, clustering.TITLE_SIMILARITY_THRESHOLD)


class ClusterNewsTests(unittest.TestCase):
    def test_clusters_similar_headlines_and_keeps_order(self) -> None:
        items = [
            _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            _item(2, "Погода в Москве 30 декабря", "RIA"),
            _item(3, "Курс доллара вырос до 95 рублей на торгах", "BBC"),
            _item(4, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            {**_item(5, "Курс доллара вырос до 95 рублей", "RIA"), "link": "https://example.com/news/1"},
        ]
        clusters = clustering.cluster_news(items)

        self.assertEqual(len(clusters), 2)
        self.assertEqual(
            [item["link"] for item in clusters[0]],
            [items[0]["link"], items[2]["link"], items[3]["link"]],
        )
        self.assertEqual([item["link"] for item in clusters[1]], [items[1]["link"]])

    def test_different_languages_stay_separate(self) -> None:
        items = [
            _item(1, "Центробанк повысил ключевую ставку", "Lenta.ru"),
            _item(2, "Central bank raises key rate", "BBC"),
            _item(3, "Central bank raises key rate to 16 percent", "CNN"),
        ]
        clusters = clustering.cluster_news(items)

        self.assertEqual(len(clusters), 2)
        self.assertEqual(len(clusters[0]), 1)
        self.assertEqual([item["link"] for item in clusters[1]], [items[1]["link"], items[2]["link"]])

    def test_collapse_adds_related_and_removes_it_for_single(self) -> None:
        items = [
            _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            _item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC"),
            _item(3, "Погода в Москве 30 декабря", "RIA"),
        ]
        collapsed = clustering.collapse_news_clusters(items)

        self.assertEqual(len(collapsed), 2)
        self.assertEqual(collapsed[0]["link"], items[0]["link"])
        self.assertEqual([item["link"] for item in collapsed[0]["related"]], [items[1]["link"]])
        self.assertNotIn("related", collapsed[1])

    def test_skips_invalid_items_and_duplicate_links(self) -> None:
        items = [
            None,
            {"title": "Без ссылки"},
            _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            {**_item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC"), "link": items_link(1)},
        ]
        clusters = clustering.cluster_news(items)
        self.assertEqual(len(clusters), 1)
        self.assertEqual(len(clusters[0]), 1)


def items_link(index: int) -> str:
    return f"https://example.com/news/{index}"


class ParserClusteringIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_random_news_returns_collapsed_stories(self) -> None:
        first = _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru")
        duplicate = _item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC")
        other = _item(3, "Погода в Москве 30 декабря", "RIA")

        async def fake_fetch(url, source):
            return {"u1": [first, duplicate], "u2": [other]}.get(url, [])

        with patch.object(
            parser_module,
            "get_user_sources",
            AsyncMock(return_value={"Lenta": "u1", "BBC": "u2"}),
        ), patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_random_news("42")

        self.assertEqual(len(result), 2)
        primary = next(item for item in result if item["link"] == first["link"])
        self.assertEqual([item["link"] for item in primary["related"]], [duplicate["link"]])
        self.assertTrue(any(item["link"] == other["link"] and "related" not in item for item in result))

    async def test_top_news_returns_collapsed_stories(self) -> None:
        first = _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru (Главное)")
        duplicate = _item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC (Главное)")
        other = _item(3, "Погода в Москве 30 декабря", "BBC (Главное)")

        async def fake_fetch(url, source):
            if source == "Lenta.ru (Главное)":
                return [first]
            if "BBC" in source:
                return [duplicate, other]
            return []

        with patch.object(parser_module, "fetch_feed", side_effect=fake_fetch):
            result = await parser_module.get_top_news("42", limit=5)

        self.assertEqual([item["link"] for item in result], [first["link"], other["link"]])
        self.assertEqual([item["link"] for item in result[0]["related"]], [duplicate["link"]])

    async def test_select_fresh_story_clusters_drops_seen_story_and_muted(self) -> None:
        items = [
            _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            _item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC"),
            _item(3, "Погода в Москве 30 декабря", "RIA"),
            _item(4, "Реклама: скидки на всё", "Ads"),
        ]
        sent = {items[1]["link"]}
        fresh = parser_module.select_fresh_story_clusters(items, sent, ["реклама"])

        self.assertEqual(len(fresh), 1)
        self.assertEqual([item["link"] for item in fresh[0]], [items[2]["link"]])

    async def test_select_fresh_story_clusters_uses_unmuted_item_as_primary(self) -> None:
        items = [
            _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            _item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC"),
        ]
        # Стоп-слово в первой карточке не должно прятать весь сюжет.
        items[0]["summary"] = "реклама"
        fresh = parser_module.select_fresh_story_clusters(items, set(), ["реклама"])
        self.assertEqual(len(fresh), 1)
        self.assertEqual([item["link"] for item in fresh[0]], [items[1]["link"]])

    async def test_follow_delivery_merges_duplicate_story_into_one_message(self) -> None:
        items = [
            _item(1, "Курс доллара вырос до 95 рублей", "Lenta.ru"),
            _item(2, "Курс доллара вырос до 95 рублей на торгах", "BBC"),
            _item(3, "Погода в Москве 30 декабря", "RIA"),
        ]
        bot = AsyncMock()
        with patch.object(
            parser_module, "db_load_all_follows", AsyncMock(return_value={"42": ["доллара"]})
        ), patch.object(
            parser_module, "get_mutes", AsyncMock(return_value=[])
        ), patch.object(
            parser_module, "get_auto_news", AsyncMock(return_value=items)
        ), patch.object(
            parser_module, "get_sent_links", AsyncMock(return_value=set())
        ), patch.object(
            parser_module, "remember_news_item", AsyncMock(return_value="tok123")
        ), patch.object(
            parser_module, "mark_links_sent", AsyncMock()
        ) as mark_mock:
            total = await parser_module.deliver_follow_matches(bot)

        self.assertEqual(total, 1)
        self.assertEqual(bot.send_message.await_count, 1)
        text = bot.send_message.await_args.kwargs["text"]
        self.assertIn("Совпадение по слову «доллара»", text)
        self.assertIn(items[0]["link"], text)
        self.assertIn(items[1]["link"], text)
        self.assertIn("Ещё по теме", text)
        mark_mock.assert_awaited_once_with("42", [items[0]["link"], items[1]["link"]])


if __name__ == "__main__":
    unittest.main()
