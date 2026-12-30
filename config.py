import os

TOKEN = os.getenv("TOKEN")


NEWS_SOURCES = {
    "Lenta.ru (Главное)": "https://lenta.ru/rss/news",  # RSS для главных новостей
    "BBC (Главное)": "http://feeds.bbci.co.uk/news/rss.xml",
    # Остальные источники...
    "Lenta.ru": "https://lenta.ru/rss",
    "BBC": "http://feeds.bbci.co.uk/news/rss.xml",
    "Meduza": "https://meduza.io/rss2/all",
    "IXBT": "https://www.ixbt.com/export/news.rss",
}

NEWS_CATEGORIES = {
    "📌 Основные новости": ["Lenta.ru (Главное)", "BBC (Главное)"],
    "Политика": ["Lenta.ru", "Meduza"],
    "Экономика": ["Lenta.ru"],
    "Спорт": ["Lenta.ru", "BBC"],
    "Технологии": ["IXBT"],
}

CHAT_ID = 123456789  # Укажи свой Telegram ID

DATABASE_URL = os.getenv("DATABASE_URL")
SQLITE_PATH = os.getenv("SQLITE_PATH", "newshive.db")

# Параметры подключения к БД
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "5"))
DB_CONNECT_TIMEOUT_SECONDS = float(os.getenv("DB_CONNECT_TIMEOUT_SECONDS", "30"))
DB_BUSY_TIMEOUT_MS = int(os.getenv("DB_BUSY_TIMEOUT_MS", "5000"))

# Интервал автообновления (в секундах)
AUTO_UPDATE_INTERVAL = 6 * 60 * 60  # Каждые 6 часов

# Как часто проверять расписание авторассылки (в секундах)
AUTO_CHECK_INTERVAL = int(os.getenv("AUTO_CHECK_INTERVAL", "300"))

# Час отправки утренней сводки по Москве (0-23)
MORNING_DIGEST_HOUR = int(os.getenv("MORNING_DIGEST_HOUR", "8")) % 24


def _parse_admin_ids(raw: str) -> set[str]:
    return {part.strip() for part in raw.replace(",", " ").split() if part.strip()}


# Telegram ID администраторов (через запятую или пробел), которым доступна /debug
ADMIN_IDS = _parse_admin_ids(os.getenv("ADMIN_IDS", "942801454"))

# Панель отладки (локальный веб-сервер)
DEBUG_PANEL_ENABLED = os.getenv("DEBUG_PANEL_ENABLED", "1").strip().lower() not in {"0", "false", "no", "off"}
DEBUG_PANEL_HOST = os.getenv("DEBUG_PANEL_HOST", "127.0.0.1")
DEBUG_PANEL_PORT = int(os.getenv("DEBUG_PANEL_PORT", "8080"))
DEBUG_PANEL_TOKEN = os.getenv("DEBUG_PANEL_TOKEN", "").strip()
