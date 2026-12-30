from aiogram import BaseMiddleware, Router
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InputTextMessageContent,
    LinkPreviewOptions,
    Message,
    ReplyKeyboardRemove,
)
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from parser import (
    AUTO_SCHEDULES,
    KEYWORD_MAX_LEN,
    add_follow,
    add_mute,
    add_user_source,
    get_follows,
    get_morning_settings,
    get_mutes,
    get_preferences,
    get_saved_news,
    get_user_sources,
    get_latest_news,
    get_random_news,
    get_top_news,
    normalize_keyword,
    remove_follow,
    remove_mute,
    remove_saved_news,
    remove_user_source,
    resolve_city,
    save_news_from_token,
    search_news_for_user,
    update_morning_settings,
    update_preferences,
)
from keyboards import (
    categories_menu,
    feed_settings_menu,
    inline_news_keyboard,
    main_menu,
    manage_sources_menu,
    morning_settings_menu,
    saved_news_keyboard,
    sources_menu,
    user_sources_menu,
)
from config import ADMIN_IDS, NEWS_CATEGORIES
from logger import logger  # Импортируем логер
from storage.db import (
    add_bot_group,
    get_user_sources_for_user,
    news_token,
    remember_user,
    remove_bot_group,
)
from feed_discovery import FeedDiscoveryError, discover_and_validate_feed
from safe_http import UnsafeUrlError
from formatters import (
    format_digest_messages,
    format_inline_news,
    format_morning_city_saved_text,
    format_morning_settings_text,
    format_news_batch,
    format_saved_news_messages,
)
from debug_panel import (
    check_auto_deliveries,
    check_rss_sources,
    collect_db_snapshot,
    collect_status,
    format_auto_text,
    format_db_text,
    format_logs_chunks,
    format_rss_text,
    format_status_text,
    read_log_tail,
    split_message,
)
from uuid import uuid4

from aiogram.filters import ChatMemberUpdatedFilter, IS_NOT_MEMBER, IS_MEMBER
from aiogram.types import ChatMemberUpdated
from urllib.parse import urlparse

router = Router()


class UserTrackingMiddleware(BaseMiddleware):
    """Сохраняет пользователей, которые общаются с ботом в личке (для рассылок)."""

    async def __call__(self, handler, event, data):
        user = data.get("event_from_user") or getattr(event, "from_user", None)
        chat = getattr(event, "chat", None)
        if chat is None:
            message = getattr(event, "message", None)
            chat = getattr(message, "chat", None)
        if (
            user is not None
            and not getattr(user, "is_bot", False)
            and getattr(chat, "type", None) == "private"
        ):
            try:
                await remember_user(
                    str(user.id),
                    getattr(user, "username", "") or "",
                    getattr(user, "full_name", "") or "",
                )
            except Exception as exc:
                logger.error(f"Не удалось сохранить пользователя {getattr(user, 'id', '?')}: {exc}")
        return await handler(event, data)


router.message.middleware(UserTrackingMiddleware())
router.callback_query.middleware(UserTrackingMiddleware())

NEWS_BATCH_SIZE = 4
news_sessions: dict[str, dict] = {}


def _build_news_keyboard(session_id: str, page: int, total_items: int) -> InlineKeyboardMarkup:
    next_exists = (page + 1) * NEWS_BATCH_SIZE < total_items
    buttons = []

    if next_exists:
        buttons.append(InlineKeyboardButton(text="Ещё", callback_data=f"news:more:{session_id}:{page + 1}"))

    buttons.append(InlineKeyboardButton(text="Сменить источник", callback_data=f"news:switch:{session_id}:{page}"))
    buttons.append(InlineKeyboardButton(text="Скрыть", callback_data=f"news:hide:{session_id}:{page}"))

    return InlineKeyboardMarkup(inline_keyboard=[buttons])


async def _send_news_batch(message: Message, user_id: str, news_list: list[dict], title: str, origin: str):
    valid_news = [
        news for news in news_list if isinstance(news, dict) and (news.get("title") or news.get("link"))
    ]
    if not valid_news:
        await message.answer("😢 Не удалось загрузить новости.")
        return

    session_id = uuid4().hex[:8]
    news_sessions[session_id] = {
        "user_id": user_id,
        "items": valid_news,
        "title": title,
        "origin": origin,
    }

    first_batch = valid_news[:NEWS_BATCH_SIZE]
    text = format_news_batch(first_batch, title=title)
    keyboard = _build_news_keyboard(session_id, page=0, total_items=len(valid_news))
    await message.answer(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard)


def is_http_url(message: Message) -> bool:
    text = (message.text or "").strip()
    if not text:
        return False
    parsed = urlparse(text)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


class SourceForm(StatesGroup):
    waiting_for_source_name = State()
    waiting_for_source_url = State()
    waiting_source_to_remove = State()


class MorningForm(StatesGroup):
    waiting_for_city = State()

@router.message(Command("start"))
async def start(message: Message):
    logger.info(f"Пользователь {message.from_user.id} начал работу с ботом.")
    await message.answer("Привет! Выбери действие:", reply_markup=main_menu())

@router.message(Command("help"))
async def help(message: Message):
    text = """
    📜 Доступные команды:
    /start - Запустить бота
    /help - Помощь
    /sources - Управление источниками
    /news - Случайные новости
    /top - Основные новости
    """
    await message.answer(text)

def _chat_id(message: Message) -> str:
    chat = getattr(message, "chat", None)
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        chat_id = message.from_user.id
    return str(chat_id)


def _command_argument(message: Message) -> str:
    parts = (message.text or "").strip().split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _keyword_usage() -> str:
    return (
        "Использование:\n"
        "/follow слово — следить за словом в новостях\n"
        "/unfollow слово — убрать подписку\n"
        "/mute слово — скрыть новости со словом из рассылки\n"
        "/unmute слово — вернуть такие новости\n"
        "Можно указать фразу из нескольких слов."
    )


def _format_keyword_list(words: list[str], limit: int = 50) -> str:
    if not words:
        return "  пока пусто"
    lines = [f"• {word}" for word in words[:limit]]
    if len(words) > limit:
        lines.append(f"… и ещё {len(words) - limit}")
    return "\n".join(lines)


async def _send_keyword_lists(message: Message) -> None:
    chat_id = _chat_id(message)
    follows = await get_follows(chat_id)
    mutes = await get_mutes(chat_id)
    text = (
        "🔔 Подписки на слова:\n"
        f"{_format_keyword_list(follows)}\n\n"
        "🔇 Стоп-слова (не попадают в рассылку):\n"
        f"{_format_keyword_list(mutes)}"
    )
    await message.answer(text)


async def _keyword_command(message: Message, *, action: str, kind: str) -> None:
    raw = _command_argument(message)
    if not raw:
        await _send_keyword_lists(message)
        await message.answer(_keyword_usage())
        return

    word = normalize_keyword(raw)
    if not word or len(word) > KEYWORD_MAX_LEN or not any(ch.isalnum() for ch in word):
        await message.answer(
            f"❌ Слово должно быть непустым, содержать буквы или цифры "
            f"и быть не длиннее {KEYWORD_MAX_LEN} символов."
        )
        return

    chat_id = _chat_id(message)
    if kind == "follow":
        if action == "add":
            changed = await add_follow(chat_id, word)
            if changed:
                await message.answer(
                    f"✅ Подписка на слово «{word}» добавлена. "
                    "Совпадения придут при ближайшей проверке новостей."
                )
            else:
                await message.answer(f"ℹ️ Вы уже следите за словом «{word}».")
        else:
            changed = await remove_follow(chat_id, word)
            if changed:
                await message.answer(f"✅ Подписка на слово «{word}» удалена.")
            else:
                await message.answer(f"❌ Подписки на слово «{word}» нет.")
        return

    if action == "add":
        changed = await add_mute(chat_id, word)
        if changed:
            await message.answer(
                f"🔇 Слово «{word}» добавлено в стоп-лист: новости с ним не попадут в рассылку."
            )
        else:
            await message.answer(f"ℹ️ Слово «{word}» уже в стоп-листе.")
    else:
        changed = await remove_mute(chat_id, word)
        if changed:
            await message.answer(f"🔔 Слово «{word}» убрано из стоп-листа.")
        else:
            await message.answer(f"❌ Слова «{word}» нет в стоп-листе.")


@router.message(Command("follow"))
async def follow_command(message: Message):
    await _keyword_command(message, action="add", kind="follow")


@router.message(Command("unfollow"))
async def unfollow_command(message: Message):
    await _keyword_command(message, action="remove", kind="follow")


@router.message(Command("mute"))
async def mute_command(message: Message):
    await _keyword_command(message, action="add", kind="mute")


@router.message(Command("unmute"))
async def unmute_command(message: Message):
    await _keyword_command(message, action="remove", kind="mute")


@router.message(Command("follows", "subscriptions"))
async def follows_command(message: Message):
    await _send_keyword_lists(message)


async def _send_saved_news(message: Message, user_id: str) -> None:
    items = await get_saved_news(user_id)
    if not items:
        await message.answer(
            "💾 Сохранённых новостей пока нет.\n"
            "Нажмите «Сохранить» под новостью в ленте, чтобы добавить её сюда."
        )
        return
    for text, chunk in format_saved_news_messages(items):
        await message.answer(
            text,
            parse_mode="HTML",
            disable_web_page_preview=True,
            reply_markup=saved_news_keyboard(chunk),
        )


@router.message(Command("saved"))
async def saved_command(message: Message):
    await _send_saved_news(message, str(message.from_user.id))


def _is_private_chat(chat, user_id=None) -> bool:
    chat_type = getattr(chat, "type", None)
    if chat_type:
        return chat_type == "private"
    chat_id = getattr(chat, "id", None)
    if chat_id is None:
        return True
    try:
        return int(chat_id) > 0
    except (TypeError, ValueError):
        return True


async def _send_morning_settings(message: Message) -> None:
    user_id = str(message.from_user.id)
    settings = await get_morning_settings(user_id)
    await message.answer(
        format_morning_settings_text(settings),
        parse_mode="HTML",
        reply_markup=morning_settings_menu(settings),
    )


@router.message(Command("morning"))
async def morning_command(message: Message):
    if not _is_private_chat(getattr(message, "chat", None), message.from_user.id):
        await message.answer("☀️ Утренняя сводка настраивается в личном чате с ботом.")
        return
    await _send_morning_settings(message)


@router.message(lambda message: message.text == "☀️ Утренняя сводка")
async def handle_morning_button(message: Message):
    await morning_command(message)


@router.message(StateFilter(MorningForm.waiting_for_city))
async def handle_morning_city_input(message: Message, state: FSMContext):
    user_id = str(message.from_user.id)
    text = (message.text or "").strip()
    if text == "🔙 Назад":
        await state.clear()
        await message.answer("Возвращаемся в главное меню:", reply_markup=main_menu())
        return
    if not text or text.startswith("/"):
        await state.clear()
        await message.answer("Выбор города отменён.", reply_markup=main_menu())
        return

    location = await resolve_city(text)
    if not location:
        await message.answer(
            "❌ Не удалось найти город. Попробуйте другое название, например: Москва.\n"
            "Чтобы отменить, отправьте «🔙 Назад»."
        )
        return

    updated = await update_morning_settings(user_id, city=location["label"])
    await state.clear()
    await message.answer(
        format_morning_city_saved_text(updated),
        parse_mode="HTML",
        reply_markup=morning_settings_menu(updated),
    )


@router.inline_query()
async def inline_news_query(inline_query: InlineQuery):
    """Инлайн-поиск: @бот запрос — результаты можно отправить в любой чат."""
    query_text = (inline_query.query or "").strip()
    user_id = str(inline_query.from_user.id)
    try:
        items = await search_news_for_user(user_id, query_text, limit=10)
    except Exception as exc:
        logger.error(f"Ошибка инлайн-поиска для {user_id}: {exc}")
        items = []

    results: list[InlineQueryResultArticle] = []
    seen_ids: set[str] = set()
    for item in items:
        link = str(item.get("link") or "").strip()
        if not link:
            continue
        formatted = format_inline_news(item)
        base_id = news_token(link) or f"news-{len(results)}"
        result_id = base_id
        suffix = 1
        while result_id in seen_ids:
            result_id = f"{base_id[:12]}-{suffix}"[:64]
            suffix += 1
        seen_ids.add(result_id)
        results.append(
            InlineQueryResultArticle(
                id=result_id,
                title=formatted["title"],
                description=formatted["description"],
                input_message_content=InputTextMessageContent(
                    message_text=formatted["message_text"],
                    parse_mode="HTML",
                    link_preview_options=LinkPreviewOptions(is_disabled=False),
                ),
                reply_markup=inline_news_keyboard(link),
            )
        )

    await inline_query.answer(results, cache_time=300, is_personal=True)


@router.message(Command("sources"))
async def handle_sources_command(message: Message):
    await message.answer("Управление источниками:", reply_markup=manage_sources_menu())

@router.message(Command("news"))
async def random_news(message: Message):
    news_list = await get_random_news(str(message.from_user.id))
    await _send_news_batch(message, str(message.from_user.id), news_list, "🎲 Случайные новости", "random")

@router.message(lambda message: message.text == "⚙️ Управление источниками")
async def handle_sources_button(message: Message):
    await message.answer("Управление источниками:", reply_markup=manage_sources_menu())


@router.message(lambda message: message.text == "⚙️ Настройки ленты")
async def handle_feed_settings_button(message: Message):
    chat_id = str(message.chat.id)
    preferences = await get_preferences(chat_id)
    text = (
        "⚙️ <b>Настройки ленты</b>\n"
        "Выберите параметр для изменения.\n"
        "Эти настройки применяются к текущему чату."
    )
    await message.answer(text, parse_mode="HTML", reply_markup=feed_settings_menu(preferences))

@router.message(lambda message: message.text == "📰 Новости по источнику")
async def handle_choose_news_source(message: Message):
    logger.info(f"Пользователь {message.from_user.id} выбрал новости по источнику.")
    user_id = str(message.from_user.id)
    await message.answer(
        "Выбери источник:",
        reply_markup=await sources_menu(user_id)
    )

@router.message(lambda message: message.text == "📂 Новости по категории")
async def handle_choose_category_button(message: Message):
    logger.info(f"Пользователь {message.from_user.id} выбрал новости по категории.")
    await message.answer("Выбери категорию:", reply_markup=categories_menu())

@router.message(lambda message: message.text == "🎲 Рандомные новости")
async def handle_random_news_button(message: Message):
    user_id = str(message.from_user.id)
    logger.info(f"Пользователь {user_id} запросил случайные новости.")
    news_list = await get_random_news(user_id)
    await _send_news_batch(message, user_id, news_list, "🎲 Случайные новости", "random")

@router.message(lambda message: message.text == "📌 Основные новости")
async def handle_top_news_button(message: Message):
    user_id = str(message.from_user.id)
    news_items = await get_top_news(user_id)

    if not news_items:
        await message.answer("😢 Нет свежих главных новостей.")
        return

    for text in format_digest_messages(news_items, "📌 Главные новости"):
        await message.answer(text, parse_mode="HTML", disable_web_page_preview=True)


@router.message(Command("top"))
async def top_news_command(message: Message):
    await handle_top_news_button(message)


@router.message(lambda message: message.text == "➕ Добавить источник")
async def handle_add_source_button(message: Message, state: FSMContext):
    user_id = str(message.from_user.id)
    logger.info(f"Пользователь {user_id} начал добавление источника.")
    await state.set_state(SourceForm.waiting_for_source_name)
    await message.answer("Введите название нового источника:", reply_markup=ReplyKeyboardRemove())

@router.message(StateFilter(SourceForm.waiting_source_to_remove), lambda message: message.text == "🔙 Назад")
async def handle_back_during_removal(message: Message, state: FSMContext):
    await state.clear()
    await message.answer("Возвращаемся в меню управления:", reply_markup=manage_sources_menu())

@router.message(lambda message: message.text == "🔙 Назад")
async def handle_back_button(message: Message, state: FSMContext):
    logger.info(f"Пользователь {message.from_user.id} нажал кнопку 'Назад'.")
    await state.clear()
    await message.answer("Возвращаемся в главное меню:", reply_markup=main_menu())

@router.message(lambda message: message.text == "➖ Удалить источник")
async def handle_remove_source_button(message: Message, state: FSMContext):
    user_id = str(message.from_user.id)
    user_sources = await get_user_sources_for_user(user_id)
    
    if not user_sources:
        await message.answer("❌ У вас нет пользовательских источников.")
        return

    await state.set_state(SourceForm.waiting_source_to_remove)
    await message.answer("Выберите источник для удаления:", 
                        reply_markup=await user_sources_menu(user_id))  # Используем существующее меню
    
# Обработчик удаления источника (должен быть ПЕРВЫМ)
@router.message(StateFilter(SourceForm.waiting_source_to_remove))
async def handle_source_removal(message: Message, state: FSMContext):
    user_id = str(message.from_user.id)
    source_name = message.text
    result = await remove_user_source(user_id, source_name)

    await state.clear()
    await message.answer(result, reply_markup=manage_sources_menu())


@router.message(StateFilter(SourceForm.waiting_for_source_name))
async def handle_source_name_input(message: Message, state: FSMContext):
    user_id = str(message.from_user.id)
    logger.info(f"Пользователь {user_id} ввел название источника: {message.text}")
    await state.update_data(source_name=message.text)
    await state.set_state(SourceForm.waiting_for_source_url)
    await message.answer(
        "Теперь отправьте ссылку на сайт (бот сам найдёт RSS) или на RSS-ленту:"
    )


@router.message(StateFilter(SourceForm.waiting_for_source_url), is_http_url)
async def handle_source_url_input(message: Message, state: FSMContext):
    user_id = str(message.from_user.id)
    logger.info(f"Пользователь {user_id} ввел ссылку: {message.text}")
    data = await state.get_data()
    source_name = data.get("source_name")
    url = (message.text or "").strip()
    try:
        found = await discover_and_validate_feed(url)
    except (UnsafeUrlError, FeedDiscoveryError) as exc:
        await message.answer(
            f"❌ Не удалось добавить источник: {exc}\n"
            "Отправьте другую ссылку на сайт или RSS-ленту (или нажмите «🔙 Назад»)."
        )
        return

    feed_url = found["url"]
    result = await add_user_source(user_id, source_name, feed_url)
    await state.clear()
    if result.startswith("✅"):
        feed_title = " ".join(str(found.get("title") or "").split())
        details = f"🔎 Найдена RSS-лента: {feed_url[:300]}"
        if feed_title:
            details += f"\n📰 {feed_title[:100]}"
        await message.answer(
            f"{result}\n{details}", reply_markup=await sources_menu(user_id)
        )
    else:
        await message.answer(result, reply_markup=await sources_menu(user_id))


@router.message(StateFilter(SourceForm.waiting_for_source_url))
async def handle_invalid_source_url(message: Message):
    await message.answer(
        "❌ Некорректная ссылка. Отправьте адрес сайта или RSS-ленты, "
        "начинающийся с http:// или https:// (или нажмите «🔙 Назад»)."
    )


@router.message(lambda message: message.text == "📋 Мои источники")
async def handle_show_user_sources_button(message: Message):
    user_id = str(message.from_user.id)
    user_sources = await get_user_sources_for_user(user_id)
    
    if not user_sources:
        await message.answer("📭 У вас пока нет своих источников.")
        return
    
    text = "📋 Ваши источники:\n" + "\n".join(
        [f"• {name} ({url})" for name, url in user_sources.items()]
    )
    await message.answer(text)

async def _is_user_source_message(message: Message) -> bool:
    sources = await get_user_sources(str(message.from_user.id))
    return message.text in sources


@router.message(_is_user_source_message)
async def handle_send_source_news(message: Message):
    user_id = str(message.from_user.id)
    source = message.text
    logger.info(f"Пользователь {user_id} запросил новости из источника: {source}.")
    
    news_list = await get_latest_news(user_id, source)
    
    await _send_news_batch(message, user_id, news_list, f"📰 {source}", "source")

@router.message(lambda message: message.text in NEWS_CATEGORIES)
async def handle_send_category_news(message: Message):
    user_id = str(message.from_user.id)
    category = message.text
    logger.info(f"Пользователь {user_id} запросил новости из категории: {category}.")
    
    news_list = await get_latest_news(user_id, category, is_category=True)
    
    await _send_news_batch(message, user_id, news_list, f"📂 {category}", "category")


@router.callback_query(lambda c: c.data and c.data.startswith("news:"))
async def handle_news_pagination(callback: CallbackQuery):
    _, action, session_id, page_str = callback.data.split(":")
    session = news_sessions.get(session_id)

    if not session or str(callback.from_user.id) != session["user_id"]:
        await callback.answer("Сессия устарела", show_alert=True)
        return

    page = int(page_str)
    total_items = len(session["items"])

    if action == "hide":
        await callback.message.delete()
        await callback.answer("Скрыто")
        return

    if action == "switch":
        origin = session.get("origin")
        if origin == "source":
            await callback.message.answer("Выбери источник:", reply_markup=await sources_menu(session["user_id"]))
        elif origin == "category":
            await callback.message.answer("Выбери категорию:", reply_markup=categories_menu())
        else:
            await callback.message.answer("Выбери действие:", reply_markup=main_menu())
        await callback.answer()
        return

    start = page * NEWS_BATCH_SIZE
    end = start + NEWS_BATCH_SIZE
    batch = session["items"][start:end]

    if not batch:
        await callback.answer("Больше новостей нет")
        return

    text = format_news_batch(batch, title=session["title"])
    keyboard = _build_news_keyboard(session_id, page=page, total_items=total_items)
    await callback.message.edit_text(text, parse_mode="HTML", disable_web_page_preview=True, reply_markup=keyboard)
    await callback.answer()


@router.callback_query(lambda c: c.data == "hide:auto")
async def handle_hide_auto_news(callback: CallbackQuery):
    await callback.message.delete()
    await callback.answer("Скрыто")


@router.callback_query(lambda c: c.data and c.data.startswith("save:"))
async def handle_save_news(callback: CallbackQuery):
    token = callback.data.split(":", 1)[1]
    status = await save_news_from_token(str(callback.from_user.id), token)
    if status == "saved":
        await callback.answer("Сохранено в /saved")
    elif status == "duplicate":
        await callback.answer("Уже сохранено")
    else:
        await callback.answer("Новость устарела, попробуйте открыть её заново")


@router.callback_query(lambda c: c.data and c.data.startswith("saved:del:"))
async def handle_saved_delete(callback: CallbackQuery):
    token = callback.data.split(":", 2)[2]
    user_id = str(callback.from_user.id)
    removed = await remove_saved_news(user_id, token)
    if not removed:
        await callback.answer("Новость уже удалена")
        return

    items = await get_saved_news(user_id)
    try:
        if not items:
            await callback.message.edit_text(
                "💾 Сохранённых новостей пока нет.", reply_markup=None
            )
        else:
            text, chunk = format_saved_news_messages(items)[0]
            await callback.message.edit_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=saved_news_keyboard(chunk),
            )
    except Exception as exc:
        logger.warning(f"Не удалось обновить список сохранённых новостей: {exc}")
    await callback.answer("Удалено")


@router.callback_query(lambda c: c.data and c.data.startswith("morning:"))
async def handle_morning_callback(callback: CallbackQuery, state: FSMContext):
    message = getattr(callback, "message", None)
    chat = getattr(message, "chat", None)
    if not _is_private_chat(chat, callback.from_user.id):
        await callback.answer("Утренняя сводка доступна только в личном чате", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]
    user_id = str(callback.from_user.id)
    current = await get_morning_settings(user_id)

    if action == "toggle":
        updated = await update_morning_settings(user_id, enabled=not current.get("enabled"))
    elif action == "toggle_weather":
        if not current.get("city"):
            await callback.answer("Сначала выберите город", show_alert=True)
            return
        updated = await update_morning_settings(
            user_id, weather_enabled=not current.get("weather_enabled")
        )
    elif action == "toggle_currency":
        updated = await update_morning_settings(
            user_id, currency_enabled=not current.get("currency_enabled")
        )
    elif action == "city":
        await state.set_state(MorningForm.waiting_for_city)
        await message.answer(
            "Введите название города, например: Москва.\n"
            "Чтобы отменить, отправьте «🔙 Назад»."
        )
        await callback.answer()
        return
    else:
        await callback.answer("Неизвестное действие")
        return

    await message.edit_text(
        format_morning_settings_text(updated),
        parse_mode="HTML",
        reply_markup=morning_settings_menu(updated),
    )
    await callback.answer("Сохранено")


@router.callback_query(lambda c: c.data and c.data.startswith("prefs:"))
async def handle_feed_preferences(callback: CallbackQuery):
    action = callback.data.split(":", 1)[1]
    chat_id = str(callback.message.chat.id)
    current = await get_preferences(chat_id)

    if action == "toggle_auto":
        await update_preferences(
            chat_id, auto_delivery_enabled=not current["auto_delivery_enabled"]
        )
    elif action == "cycle_schedule":
        current_schedule = current.get("auto_schedule", AUTO_SCHEDULES[0])
        try:
            index = AUTO_SCHEDULES.index(current_schedule)
        except ValueError:
            index = 0
        next_schedule = AUTO_SCHEDULES[(index + 1) % len(AUTO_SCHEDULES)]
        await update_preferences(chat_id, auto_schedule=next_schedule)
    elif action == "toggle_delivery":
        new_mode = "digest" if current["delivery_mode"] == "stream" else "stream"
        await update_preferences(chat_id, delivery_mode=new_mode)
    elif action == "cycle_max":
        next_value = current["max_items_per_push"] + 1
        if next_value > 10:
            next_value = 1
        await update_preferences(chat_id, max_items_per_push=next_value)
    elif action == "toggle_top":
        await update_preferences(chat_id, only_top_news=not current["only_top_news"])
    elif action == "quiet_start":
        await update_preferences(chat_id, quiet_hours_start=current["quiet_hours"]["start"] + 1)
    elif action == "quiet_end":
        await update_preferences(chat_id, quiet_hours_end=current["quiet_hours"]["end"] + 1)

    updated = await get_preferences(chat_id)
    await callback.message.edit_reply_markup(reply_markup=feed_settings_menu(updated))
    await callback.answer("Сохранено")


def _is_admin(user_id) -> bool:
    return str(user_id) in ADMIN_IDS


def _debug_menu() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📊 Статус", callback_data="debug:status"),
                InlineKeyboardButton(text="📄 Логи", callback_data="debug:logs"),
            ],
            [
                InlineKeyboardButton(text="📡 Проверить RSS", callback_data="debug:rss"),
                InlineKeyboardButton(text="🗄 База данных", callback_data="debug:db"),
            ],
            [
                InlineKeyboardButton(text="📬 Авторассылка", callback_data="debug:auto"),
            ],
        ]
    )


@router.message(Command("debug"))
async def debug_command(message: Message):
    if not _is_admin(message.from_user.id):
        await message.answer("⛔ Команда доступна только администратору.")
        return
    status = await collect_status()
    await message.answer(format_status_text(status), parse_mode="HTML", reply_markup=_debug_menu())


@router.callback_query(lambda c: c.data and c.data.startswith("debug:"))
async def handle_debug_callback(callback: CallbackQuery):
    if not _is_admin(callback.from_user.id):
        await callback.answer("⛔ Доступ только для администратора", show_alert=True)
        return

    action = callback.data.split(":", 1)[1]

    if action == "status":
        status = await collect_status()
        await callback.message.edit_text(
            format_status_text(status), parse_mode="HTML", reply_markup=_debug_menu()
        )
        await callback.answer("Обновлено")
    elif action == "logs":
        await callback.answer("Загружаю логи…")
        lines = read_log_tail(120)
        if not lines:
            await callback.message.answer("📄 Лог пуст или файл bot.log не найден.")
            return
        for chunk in format_logs_chunks(lines):
            await callback.message.answer(chunk, parse_mode="HTML")
    elif action == "db":
        await callback.answer("Загружаю данные…")
        snapshot = await collect_db_snapshot()
        for chunk in split_message(format_db_text(snapshot)):
            await callback.message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
    elif action == "rss":
        await callback.answer("Проверяю RSS-источники…")
        results = await check_rss_sources()
        for chunk in split_message(format_rss_text(results)):
            await callback.message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
    elif action == "auto":
        await callback.answer("Проверяю авторассылки…")
        report = await check_auto_deliveries()
        for chunk in split_message(format_auto_text(report)):
            await callback.message.answer(chunk, parse_mode="HTML", disable_web_page_preview=True)
    else:
        await callback.answer("Неизвестное действие")


@router.message()
async def handle_custom_source(message: Message):
    user_id = str(message.from_user.id)
    logger.info(f"Пользователь {user_id} отправил сообщение: {message.text}")
    await message.answer("Не понимаю команду 😢")


@router.chat_member(ChatMemberUpdatedFilter(IS_NOT_MEMBER >> IS_MEMBER))
async def on_bot_added_to_group(event: ChatMemberUpdated):
    """Обработчик добавления бота в группу"""
    chat_id = str(event.chat.id)
    await add_bot_group(chat_id)
    logger.info(f"Бот добавлен в группу {chat_id}")

@router.chat_member(ChatMemberUpdatedFilter(IS_MEMBER >> IS_NOT_MEMBER))
async def on_bot_removed_from_group(event: ChatMemberUpdated):
    """Обработчик удаления бота из группы"""
    chat_id = str(event.chat.id)
    await remove_bot_group(chat_id)
    logger.info(f"Бот удален из группы {chat_id}")
