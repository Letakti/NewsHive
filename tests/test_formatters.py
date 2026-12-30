import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import formatters


def _item(index: int, source: str = "Lenta.ru", **overrides) -> dict:
    item = {
        "title": f"Заголовок {index}",
        "link": f"https://example.com/news/{index}?a=1&b=2",
        "source": source,
        "summary": f"Описание новости {index}",
        "published": datetime(2026, 12, 30, 11, 35, tzinfo=timezone.utc),
    }
    item.update(overrides)
    return item


class TimezoneTests(unittest.TestCase):
    def test_msk_offset_is_utc_plus_3(self) -> None:
        self.assertEqual(formatters.MSK_TZ.utcoffset(datetime(2026, 12, 30)), timedelta(hours=3))

    def test_format_msk_time_converts_utc(self) -> None:
        published = datetime(2026, 12, 30, 21, 30, tzinfo=timezone.utc)
        self.assertEqual(formatters.format_msk_time(published), "00:30")

    def test_format_msk_time_accepts_iso_string_and_none(self) -> None:
        self.assertEqual(formatters.format_msk_time("2026-12-30T11:35:00+00:00"), "14:35")
        self.assertEqual(formatters.format_msk_time(None), "")
        self.assertEqual(formatters.format_msk_time("not a date"), "")

    def test_now_msk_has_moscow_timezone(self) -> None:
        self.assertEqual(formatters.now_msk().utcoffset(), timedelta(hours=3))


class StreamFormatTests(unittest.TestCase):
    def test_stream_news_basic_format(self) -> None:
        item = _item(
            1,
            title="Заголовок <b>",
            summary="Описание & подробности <script>alert(1)</script>",
        )
        text = formatters.format_stream_news(item)

        blocks = text.split("\n\n")
        self.assertEqual(len(blocks), 3)
        self.assertEqual(
            blocks[0],
            '<b><a href="https://example.com/news/1?a=1&amp;b=2">Заголовок &lt;b&gt;</a></b>',
        )
        self.assertIn("Описание &amp; подробности", blocks[1])
        self.assertNotIn("<script>", text)
        self.assertTrue(blocks[2].endswith(" · 14:35"))
        self.assertTrue(blocks[2].startswith("Lenta.ru"))

    def test_stream_news_truncates_summary_to_200_chars(self) -> None:
        item = _item(1, summary="а" * 250)
        text = formatters.format_stream_news(item)
        summary_block = text.split("\n\n")[1]

        self.assertEqual(len(summary_block), 200)
        self.assertTrue(summary_block.endswith("…"))
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_stream_news_omits_missing_summary_and_date(self) -> None:
        item = _item(1, summary="", published=None)
        text = formatters.format_stream_news(item)

        self.assertEqual(
            text,
            '<b><a href="https://example.com/news/1?a=1&amp;b=2">Заголовок 1</a></b>\n\nLenta.ru',
        )
        self.assertNotIn(" · ", text)

    def test_stream_news_omits_missing_source(self) -> None:
        item = _item(1, source="", summary="", published=None)
        text = formatters.format_stream_news(item)
        self.assertEqual(
            text,
            '<b><a href="https://example.com/news/1?a=1&amp;b=2">Заголовок 1</a></b>',
        )

    def test_stream_news_escapes_link_and_falls_back_for_unsafe_scheme(self) -> None:
        quoted = formatters.format_stream_news(
            _item(1, link='https://example.com/?q="x"&y=1', source="", summary="", published=None)
        )
        self.assertIn('href="https://example.com/?q=&quot;x&quot;&amp;y=1"', quoted)

        unsafe = formatters.format_stream_news(
            _item(1, link="javascript:alert(1)", source="", summary="", published=None)
        )
        self.assertEqual(unsafe, "<b>Заголовок 1</b>")

    def test_stream_news_stays_within_message_limit(self) -> None:
        item = _item(1, title="Т" * 5000, summary="О" * 5000, source="S" * 5000)
        text = formatters.format_stream_news(item)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

        long_link = _item(1, link="https://example.com/" + "a" * 5000)
        text = formatters.format_stream_news(long_link)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertNotIn("<a href=", text)


class GroupedFormatTests(unittest.TestCase):
    def test_extract_title_and_link_removed(self) -> None:
        self.assertFalse(hasattr(formatters, "_extract_title_and_link"))

    def test_digest_groups_by_source_with_bullets_and_no_numbering(self) -> None:
        items = [
            _item(1, source="Lenta.ru"),
            _item(2, source="BBC"),
            _item(3, source="Lenta.ru"),
        ]
        messages = formatters.format_digest_messages(items, "🗞 Дайджест новостей")
        self.assertEqual(len(messages), 1)
        text = messages[0]

        self.assertTrue(text.startswith("<b>🗞 Дайджест новостей</b>"))
        # Новости группируются по источнику: сначала Lenta.ru (1 и 3), затем BBC (2).
        self.assertLess(text.index("Заголовок 1"), text.index("Заголовок 3"))
        self.assertLess(text.index("Заголовок 3"), text.index("Заголовок 2"))
        self.assertLess(text.index("<b>Lenta.ru</b>"), text.index("<b>BBC</b>"))
        self.assertEqual(text.count("▪️ "), 3)
        self.assertNotIn("1. ", text)
        self.assertNotIn("2. ", text)
        self.assertIn(
            '<a href="https://example.com/news/1?a=1&amp;b=2">Заголовок 1</a>', text
        )

    def test_digest_escapes_html_and_links(self) -> None:
        items = [
            _item(
                1,
                source="<b>Src</b>",
                title="<i>Title</i> & co",
                link='https://example.com/?q="x"&y=1',
            )
        ]
        text = formatters.format_digest_messages(items, "Title <x>")[0]

        self.assertNotIn("<i>", text)
        self.assertIn("&lt;i&gt;Title&lt;/i&gt; &amp; co", text)
        self.assertIn("Title &lt;x&gt;", text)
        self.assertIn("&lt;b&gt;Src&lt;/b&gt;", text)
        self.assertIn("&quot;x&quot;&amp;y=1", text)

    def test_digest_unsafe_link_falls_back_to_plain_title(self) -> None:
        text = formatters.format_digest_messages(
            [_item(1, title="Текст", link="javascript:alert(1)")], "Дайджест"
        )[0]
        self.assertIn("▪️ Текст", text)
        self.assertNotIn("<a href=", text)

    def test_digest_splits_long_lists_within_limit(self) -> None:
        items = [
            _item(i, source=f"Source {i % 3}", title="Очень длинный заголовок " * 5)
            for i in range(60)
        ]
        messages = formatters.format_digest_messages(items, "Дайджест")

        self.assertGreater(len(messages), 1)
        for index, text in enumerate(messages):
            self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
            self.assertTrue(text.startswith("<b>Дайджест</b>"))
            if index > 0:
                self.assertIn("(продолжение)", text)
            # Каждое сообщение должно быть валидным HTML-куском без обрывов тегов.
            self.assertEqual(text.count("<a href="), text.count("</a>"))
        total_bullets = sum(text.count("▪️ ") for text in messages)
        self.assertEqual(total_bullets, len(items))

    def test_news_batch_groups_by_source_and_keeps_limit(self) -> None:
        items = [
            _item(1, source="Lenta.ru"),
            _item(2, source="BBC"),
            _item(3, source="Lenta.ru"),
            _item(4, source="BBC"),
        ]
        text = formatters.format_news_batch(items, title="📰 Lenta.ru")

        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertTrue(text.startswith("<b>📰 Lenta.ru</b>"))
        self.assertEqual(text.count("▪️ "), 4)
        self.assertIn("<b>Lenta.ru</b>", text)
        self.assertIn("<b>BBC</b>", text)
        self.assertLess(text.index("<b>Lenta.ru</b>"), text.index("<b>BBC</b>"))
        self.assertLess(text.index("Заголовок 1"), text.index("Заголовок 3"))
        self.assertLess(text.index("Заголовок 3"), text.index("Заголовок 2"))
        self.assertNotIn("1. ", text)

    def test_news_batch_stays_within_limit_for_huge_titles_and_links(self) -> None:
        items = [
            _item(i, title="Т" * 2000, link="https://example.com/" + "a" * 500)
            for i in range(4)
        ]
        text = formatters.format_news_batch(items, title="Заголовок")
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertEqual(text.count("▪️ "), 4)

    def test_news_batch_overlong_link_falls_back_to_plain_title(self) -> None:
        item = _item(1, title="Заголовок", link="https://example.com/" + "z" * 1000)
        text = formatters.format_news_batch([item], title="Новости")

        self.assertIn("▪️ Заголовок", text)
        self.assertNotIn("<a href=", text)

    def test_news_batch_with_many_items_keeps_valid_html_and_limit(self) -> None:
        items = [_item(i, source=f"Source {i % 5}") for i in range(200)]
        text = formatters.format_news_batch(items, title="Новости")

        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertEqual(text.count("<a href="), text.count("</a>"))
        self.assertGreater(text.count("▪️ "), 0)

    def test_stream_href_expansion_does_not_break_limit(self) -> None:
        # Много '&' в ссылке раздувает экранированный href — якорь должен отключиться.
        link = "https://example.com/?" + "&" * 1000
        text = formatters.format_stream_news(_item(1, link=link))

        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertNotIn("<a href=", text)
        self.assertEqual(text.count("<b>"), text.count("</b>"))

    def test_stream_related_links_stay_in_one_message(self) -> None:
        related = [
            _item(2, source="BBC", link="https://bbc.example/news/2"),
            _item(3, source="<RIA>", link="https://ria.example/news/3?a=1&b=2"),
        ]
        text = formatters.format_stream_news(_item(1), related=related)

        self.assertIn("Ещё по теме", text)
        self.assertIn('href="https://bbc.example/news/2">BBC</a>', text)
        self.assertIn("&lt;RIA&gt;", text)
        self.assertIn("a=1&amp;b=2", text)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_stream_related_unsafe_or_long_links_are_skipped(self) -> None:
        related = [
            _item(2, source="Bad", link="javascript:alert(1)"),
            _item(3, source="Long", link="https://example.com/" + "x" * 400),
        ]
        text = formatters.format_stream_news(_item(1), related=related)

        self.assertEqual(text, formatters.format_stream_news(_item(1)))
        self.assertNotIn("Ещё по теме", text)

    def test_stream_related_dropped_when_base_almost_full(self) -> None:
        item = _item(1, title="Т" * 300, summary="О" * 200)
        related = [_item(2, source="BBC", link="https://bbc.example/news/2")]
        with patch.object(formatters, "MAX_MESSAGE_LEN", 620):
            plain = formatters.format_stream_news(item)
            text = formatters.format_stream_news(item, related=related)

        self.assertEqual(text, plain)
        self.assertNotIn("Ещё по теме", text)
        self.assertLessEqual(len(text), 620)

    def test_digest_related_links_are_inside_bullet_and_limit_is_kept(self) -> None:
        primary = _item(1, source="Lenta.ru")
        primary["related"] = [_item(2, source="BBC", link="https://bbc.example/news/2")]
        text = formatters.format_digest_messages([primary], "Дайджест")[0]

        self.assertIn("▪️ ", text)
        self.assertIn("https://bbc.example/news/2", text)
        self.assertIn(">BBC</a>", text)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_news_batch_related_links_are_inside_bullet(self) -> None:
        primary = _item(1, source="Lenta.ru")
        primary["related"] = [_item(2, source="BBC", link="https://bbc.example/news/2")]
        text = formatters.format_news_batch([primary], title="Новости")

        self.assertIn("https://bbc.example/news/2", text)
        self.assertIn(">BBC</a>", text)
        self.assertEqual(text.count("▪️ "), 1)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_digest_with_related_drops_extra_links_for_huge_titles(self) -> None:
        primary = _item(1, title="Т" * 2000, link="https://example.com/" + "a" * 500)
        primary["related"] = [_item(2, source="BBC", link="https://bbc.example/news/2")]
        text = formatters.format_digest_messages([primary], "Дайджест")[0]

        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertEqual(text.count("<a href="), text.count("</a>"))

    def test_saved_news_messages_escape_and_show_meta(self) -> None:
        item = _item(
            1,
            title="<b>Заголовок</b> & ещё",
            link="https://example.com/news/1?a=1&b=2",
            source="<Lenta>",
            saved_at="2026-12-30T11:35:00+00:00",
        )
        chunks = formatters.format_saved_news_messages([item])

        self.assertEqual(len(chunks), 1)
        text, items = chunks[0]
        self.assertEqual(items, [item])
        self.assertTrue(text.startswith("<b>💾 Сохранённые новости</b>"))
        self.assertIn("▪️ ", text)
        self.assertNotIn("<b>Заголовок</b>", text)
        self.assertIn("&lt;b&gt;Заголовок&lt;/b&gt; &amp; ещё", text)
        self.assertIn("a=1&amp;b=2", text)
        self.assertIn("&lt;Lenta&gt;", text)
        self.assertIn("сохранено 30.12 14:35", text)

    def test_saved_news_unsafe_link_kept_as_plain_text(self) -> None:
        item = _item(
            1,
            title="Безопасный заголовок",
            link="javascript:alert(1)",
            saved_at=None,
        )
        text = formatters.format_saved_news_messages([item])[0][0]
        self.assertIn("▪️ Безопасный заголовок", text)
        self.assertNotIn("href=", text)

    def test_saved_news_messages_split_long_list_within_limit(self) -> None:
        items = []
        for index in range(60):
            item = _item(index, title="Длинный заголовок " * 5)
            item["saved_at"] = "2026-12-30T11:35:00+00:00"
            items.append(item)

        chunks = formatters.format_saved_news_messages(items)

        self.assertGreater(len(chunks), 1)
        self.assertEqual(sum(len(chunk_items) for _, chunk_items in chunks), len(items))
        for index, (text, chunk_items) in enumerate(chunks):
            self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
            self.assertTrue(chunk_items)
            if index == 0:
                self.assertTrue(text.startswith("<b>💾 Сохранённые новости</b>"))
            else:
                self.assertIn("(продолжение)", text)
            self.assertEqual(text.count("<a href="), text.count("</a>"))

    def test_saved_news_empty_returns_empty_list(self) -> None:
        self.assertEqual(formatters.format_saved_news_messages([]), [])
        self.assertEqual(formatters.format_saved_news_messages([None, {}]), [])

    def test_follow_match_with_related_links(self) -> None:
        related = [_item(2, source="BBC", link="https://bbc.example/news/2")]
        text = formatters.format_follow_match(_item(1), "доллар", related=related)

        self.assertIn("Совпадение по слову «доллар»", text)
        self.assertIn("Ещё по теме", text)
        self.assertIn("https://bbc.example/news/2", text)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_follow_match_escapes_word_and_keeps_news_format(self) -> None:
        item = _item(1, title="Курс доллара <вырос>", summary="Описание")
        text = formatters.format_follow_match(item, "<b>курс</b> & доллара")

        self.assertTrue(text.startswith("🔔 <b>Совпадение по слову «"))
        self.assertIn("&lt;b&gt;курс&lt;/b&gt; &amp; доллара", text)
        self.assertNotIn("<b>курс</b>", text)
        self.assertIn("Курс доллара &lt;вырос&gt;", text)
        self.assertIn("Описание", text)
        self.assertIn("Lenta.ru · 14:35", text)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_follow_match_handles_empty_word_and_long_item(self) -> None:
        item = _item(1, title="Т" * 1000, summary="О" * 1000)
        text = formatters.format_follow_match(item, "")
        self.assertTrue(text.startswith("🔔 <b>Совпадение по слову «»</b>"))
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)

    def test_digest_empty_items_returns_empty_list(self) -> None:
        self.assertEqual(formatters.format_digest_messages([], "Дайджест"), [])


class MorningFormatTests(unittest.TestCase):
    def test_morning_digest_with_news_weather_and_rates(self) -> None:
        now = datetime(2026, 12, 30, 5, 0, tzinfo=timezone.utc)
        items = [
            _item(1, source="Lenta.ru", title="Заголовок <b> & день"),
            _item(2, source="BBC"),
        ]
        weather = {
            "description": "Небольшой снег",
            "temperature": -3.4,
            "apparent": -7.1,
            "wind_speed": 4.6,
            "temp_max": 1.0,
            "temp_min": -6.0,
        }
        rates = {
            "date": "2026-12-30",
            "usd": {"value": 95.1234, "previous": 94.5},
            "eur": {"value": 103.25, "previous": 103.25},
        }
        text = formatters.format_morning_digest(
            items, city="Москва", weather=weather, rates=rates, now=now
        )

        self.assertIn("Доброе утро", text)
        self.assertIn("30.12", text)
        self.assertIn("Главное за ночь", text)
        self.assertEqual(text.count("▪️ "), 2)
        self.assertNotIn("1. ", text)
        self.assertNotIn("Заголовок <b>", text)
        self.assertIn("Заголовок &lt;b&gt; &amp; день", text)
        self.assertIn("<i>Lenta.ru</i>", text)
        self.assertIn("Погода · Москва", text)
        self.assertIn("Небольшой снег, <b>-3°C</b> (ощущается как -7°C)", text)
        self.assertIn("ветер 5 м/с", text)
        self.assertIn("днём 1°C, ночью -6°C", text)
        self.assertIn("Курсы валют ЦБ РФ", text)
        self.assertIn("USD</b>: 95,12 ₽ (+0,62)", text)
        self.assertIn("EUR</b>: 103,25 ₽ (без изменений)", text)
        self.assertIn("/morning", text)
        self.assertLessEqual(len(text), formatters.MAX_MESSAGE_LEN)
        self.assertEqual(text.count("<a href="), text.count("</a>"))

    def test_morning_digest_without_optional_blocks_and_negative_delta(self) -> None:
        rates = {"usd": {"value": 95.12, "previous": 95.5}}
        text = formatters.format_morning_digest(
            [_item(1)], rates=rates, now=datetime(2026, 12, 30, 8, 0)
        )
        self.assertIn("Заголовок 1", text)
        self.assertNotIn("Погода", text)
        self.assertIn("USD</b>: 95,12 ₽ (−0,38)", text)
        self.assertNotIn("EUR", text)

    def test_morning_digest_empty_news_and_weather_city_escaped(self) -> None:
        weather = {"description": "<Ясно>", "temperature": 5}
        text = formatters.format_morning_digest(
            [], city="<Город>", weather=weather, rates={"usd": {"value": "bad"}}
        )
        self.assertIn("Новостей за ночь не нашлось", text)
        self.assertIn("&lt;Ясно&gt;, <b>5°C</b>", text)
        self.assertIn("Погода · &lt;Город&gt;", text)
        self.assertNotIn("Курсы валют", text)

    def test_morning_digest_drops_long_news_to_fit_limit(self) -> None:
        items = [_item(i, title="Очень длинный заголовок " * 20) for i in range(1, 8)]
        weather = {"description": "Ясно" * 20, "temperature": 5, "wind_speed": 3}
        rates = {
            "usd": {"value": 95.0, "previous": 94.0},
            "eur": {"value": 103.0, "previous": 104.0},
        }
        with patch.object(formatters, "MAX_MESSAGE_LEN", 900):
            text = formatters.format_morning_digest(
                items, city="Москва", weather=weather, rates=rates
            )

        self.assertLessEqual(len(text), 900)
        self.assertIn("Погода", text)
        self.assertIn("USD", text)
        self.assertEqual(text.count("<a href="), text.count("</a>"))
        self.assertGreaterEqual(text.count("▪️ "), 1)
        self.assertLess(text.count("▪️ "), len(items))

    def test_morning_settings_text_escapes_city(self) -> None:
        text = formatters.format_morning_settings_text(
            {
                "enabled": True,
                "city": "<Москва> & область",
                "weather_enabled": True,
                "currency_enabled": False,
            }
        )
        self.assertIn("Утренняя сводка", text)
        self.assertIn("Сводка: <b>включена</b>", text)
        self.assertIn("&lt;Москва&gt; &amp; область", text)
        self.assertNotIn("<Москва>", text)
        self.assertIn("Погода: <b>включена</b>", text)
        self.assertIn("Курсы валют: <b>выключена</b>", text)

        saved = formatters.format_morning_city_saved_text(
            {"city": "<Город>", "enabled": False}
        )
        self.assertIn("Город сохранён: <b>&lt;Город&gt;</b>", saved)


if __name__ == "__main__":
    unittest.main()
