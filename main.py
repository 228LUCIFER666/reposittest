

import re
import io
import json
import logging
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
import pdfplumber
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ============================================================
# НАСТРОЙКИ
# ============================================================

BASE_URL = "https://phtt.ru"
SCHEDULE_PAGE = f"{BASE_URL}/raspisanie_zanyatiy/"

# Основная группа
GROUP_CODE = "ИС-23-4"
GROUP_NAME = "ИС-23-4 / ИС-23-4К"

# Для тестирования другой группы достаточно изменить две строки:
# GROUP_CODE = "ИС-23-2"
# GROUP_NAME = "ИС-23-2"

OUTPUT_FILE = "schedule.json"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Version/17.0 Mobile/15E148 Safari/604.1"
    )
}

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S"
)

log = logging.getLogger(__name__)


# ============================================================
# HTTP-СЕССИЯ
# ============================================================

def create_session():
    session = requests.Session()

    retry = Retry(
        total=3,
        connect=3,
        read=3,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"]
    )

    adapter = HTTPAdapter(max_retries=retry)

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update(HEADERS)

    return session


session = create_session()


# ============================================================
# ОБРАБОТКА ТЕКСТА
# ============================================================

def clean(text):
    """Удаляет лишние пробелы и переносы строк."""

    if text is None:
        return ""

    text = str(text)

    text = text.replace("\xa0", " ")
    text = text.replace("\u200b", "")

    return re.sub(r"\s+", " ", text).strip()


def normalize(text):
    """Оставляет только русские буквы и цифры."""

    return re.sub(
        r"[^А-ЯЁ0-9]",
        "",
        clean(text).upper()
    )


# ============================================================
# ИСПРАВЛЕНИЕ ФАМИЛИЙ
# ============================================================

def fix_teacher_name(text):
    """
    Исправляет разрывы внутри фамилий преподавателей.

    Примеры:

    Рамаза нова РА  -> Рамазанова РА
    Афанас ьева АВ  -> Афанасьева АВ
    Юшков а ЕВ      -> Юшкова ЕВ

    Изменяется только окончание ячейки,
    где после фамилии указаны инициалы.
    """

    text = clean(text)

    pattern = (
        r"(?<!\S)"
        r"([А-ЯЁа-яё-]{4,})\s+"
        r"([а-яё]{1,6})\s+"
        r"((?:[А-ЯЁ]\.?\s*){2,3})$"
    )

    def replace(match):
        surname = (
            match.group(1) +
            match.group(2)
        )

        initials = re.sub(
            r"\s+",
            "",
            match.group(3)
        )

        return surname + " " + initials

    return re.sub(
        pattern,
        replace,
        text
    )


# ============================================================
# ПОЛУЧЕНИЕ РАСПИСАНИЯ С САЙТА
# ============================================================

def get_first_corpus_links(soup):
    """Находит PDF первого корпуса."""

    heading = None

    for tag in soup.find_all([
        "h1", "h2", "h3", "h4"
    ]):

        if normalize(tag.get_text()) == "1КОРПУС":
            heading = tag
            break

    if heading is None:
        raise RuntimeError(
            "Не найден раздел первого корпуса"
        )

    links = []

    for tag in heading.find_all_next([
        "a", "h1", "h2", "h3", "h4"
    ]):

        if tag.name in ["h1", "h2", "h3", "h4"]:

            if normalize(tag.get_text()) in [
                "2КОРПУС",
                "3КОРПУС"
            ]:
                break

        if tag.name != "a":
            continue

        href = tag.get("href", "")
        filename = href.split("/")[-1]

        if not filename.lower().endswith(".pdf"):
            continue

        match = re.search(
            r"(\d{2})\.(\d{2})",
            filename
        )

        if not match:
            continue

        day, month = map(
            int,
            match.groups()
        )

        try:
            date = datetime(
                datetime.now().year,
                month,
                day
            )

        except ValueError:
            continue

        links.append({
            "date": date,
            "url": urljoin(BASE_URL, href)
        })

    if not links:
        raise RuntimeError(
            "PDF первого корпуса не найдены"
        )

    # Убираем повторяющиеся ссылки.
    unique = {}

    for item in links:
        unique[item["url"]] = item

    return list(unique.values())


def get_latest_pdf():
    """Находит последнее опубликованное расписание."""

    log.info("Открываем страницу расписания...")

    response = session.get(
        SCHEDULE_PAGE,
        timeout=30
    )

    response.raise_for_status()

    soup = BeautifulSoup(
        response.text,
        "html.parser"
    )

    links = get_first_corpus_links(soup)

    links.sort(
        key=lambda item: item["date"],
        reverse=True
    )

    latest = links[0]

    log.info(
        f"Найдено PDF: {latest['date']:%d.%m.%Y}"
    )

    log.info(
        f"Ссылка: {latest['url']}"
    )

    return latest["date"], latest["url"]


# ============================================================
# СКАЧИВАНИЕ PDF
# ============================================================

def download_pdf(url):
    """Скачивает PDF и проверяет его содержимое."""

    log.info("Скачиваем PDF...")

    response = session.get(
        url,
        timeout=60
    )

    response.raise_for_status()

    content = response.content

    if not content:
        raise RuntimeError(
            "Скачанный PDF пустой"
        )

    if not content.startswith(b"%PDF"):
        raise RuntimeError(
            "Сервер вернул файл, который не является PDF"
        )

    log.info(
        f"PDF скачан: {len(content) // 1024} КБ"
    )

    return io.BytesIO(content)


# ============================================================
# ПОИСК НУЖНОЙ ГРУППЫ
# ============================================================

def find_group_column(table):
    """
    Определяет колонку нужной группы.

    Поддерживает заголовки, в которых несколько
    обозначений группы находятся в одной ячейке.
    """

    target = normalize(GROUP_CODE)

    if not target:
        return None

    pattern = re.compile(
        re.escape(target) + r"(?!\d)"
    )

    for row_index, row in enumerate(table):

        for column_index, cell in enumerate(row):

            value = normalize(cell)

            if pattern.search(value):
                return row_index, column_index

    return None


# ============================================================
# ОБРАБОТКА НОМЕРА ПАРЫ
# ============================================================

def clean_period(period):
    """
    Сохраняет номер пары и время в исходном формате PDF.

    Например:
    IV 1430
    V 1615
    """

    return clean(period)


# ============================================================
# ИЗВЛЕЧЕНИЕ ЗАНЯТИЙ
# ============================================================

def extract_table_lessons(table, page_number):
    """Извлекает занятия из найденной таблицы."""

    result = find_group_column(table)

    if result is None:
        return []

    header_row, group_column = result

    log.info(
        f"Группа найдена: страница {page_number}, "
        f"колонка {group_column + 1}"
    )

    entries = []
    last_period = ""

    for row_index in range(
        header_row + 1,
        len(table)
    ):

        row = table[row_index]

        if group_column >= len(row):
            continue

        # Получаем номер пары.
        raw_period = ""

        if row and row[0]:
            raw_period = clean_period(row[0])

        if raw_period:
            last_period = raw_period

        period = raw_period or last_period

        # Получаем предмет и преподавателя.
        raw_lesson = row[group_column]

        lesson = clean(raw_lesson)

        if not lesson:
            continue

        # Исправляем разрывы фамилий.
        lesson = fix_teacher_name(lesson)

        entries.append({
            "page": page_number,
            "row": row_index,
            "period": period,
            "lesson": lesson
        })

    return entries


# ============================================================
# УДАЛЕНИЕ ДУБЛИКАТОВ
# ============================================================

def remove_duplicates(entries):
    """Удаляет полностью одинаковые записи."""

    result = []
    seen = set()

    for entry in entries:

        key = (
            entry["page"],
            entry["period"],
            normalize(entry["lesson"])
        )

        if key in seen:
            continue

        seen.add(key)
        result.append(entry)

    return result


# ============================================================
# ПРОВЕРКА РЕЗУЛЬТАТА
# ============================================================

def validate_schedule(entries):
    """Проверяет, что извлечённые данные не пустые."""

    if not entries:
        raise RuntimeError(
            "Расписание пустое. "
            "Проверь PDF и структуру таблицы."
        )

    for entry in entries:

        if not entry["lesson"]:
            raise RuntimeError(
                "Обнаружена пустая запись"
            )

    log.info(
        f"Проверка пройдена: {len(entries)} записей"
    )


# ============================================================
# СОХРАНЕНИЕ JSON
# ============================================================

def save_schedule(date, url, entries):
    """Сохраняет расписание в schedule.json."""

    result = {
        "group": GROUP_NAME,
        "date": date.strftime("%Y-%m-%d"),
        "source": url,
        "updated_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "lessons": entries
    }

    with open(
        OUTPUT_FILE,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            result,
            file,
            ensure_ascii=False,
            indent=2
        )

    log.info(
        f"Файл {OUTPUT_FILE} успешно сохранён"
    )


# ============================================================
# ОСНОВНАЯ ОБРАБОТКА
# ============================================================

def extract_schedule(date, url):
    """Полный цикл обработки PDF."""

    pdf_data = download_pdf(url)

    entries = []
    found_group = False

    log.info("Начинаем обработку PDF...")

    with pdfplumber.open(pdf_data) as pdf:

        log.info(
            f"Количество страниц: {len(pdf.pages)}"
        )

        for page_number, page in enumerate(
            pdf.pages,
            start=1
        ):

            log.info(
                f"Обрабатываем страницу {page_number}..."
            )

            tables = page.extract_tables()

            if not tables:
                continue

            for table in tables:

                result = find_group_column(table)

                if result is None:
                    continue

                found_group = True

                extracted = extract_table_lessons(
                    table,
                    page_number
                )

                entries.extend(extracted)

    if not found_group:
        raise RuntimeError(
            f"Группа {GROUP_CODE} не найдена в PDF. "
            "Проверь название группы и структуру таблицы."
        )

    log.info(
        f"Всего извлечено строк до проверки: {len(entries)}"
    )

    entries = remove_duplicates(entries)

    validate_schedule(entries)

    # Выводим результат в лог GitHub Actions.
    log.info("=" * 45)
    log.info(f"РАСПИСАНИЕ: {GROUP_NAME}")
    log.info(f"ДАТА: {date:%d.%m.%Y}")
    log.info("=" * 45)

    for entry in entries:

        log.info(
            f"Страница {entry['page']} | "
            f"Пара: {entry['period']} | "
            f"{entry['lesson']}"
        )

    log.info("=" * 45)

    save_schedule(
        date,
        url,
        entries
    )


# ============================================================
# ЗАПУСК
# ============================================================

def main():

    log.info("=" * 45)
    log.info("АВТОМАТИЧЕСКОЕ РАСПИСАНИЕ ПХТТ")
    log.info(f"Целевая группа: {GROUP_NAME}")
    log.info("=" * 45)

    try:

        date, url = get_latest_pdf()

        extract_schedule(
            date,
            url
        )

        log.info("=" * 45)
        log.info("ОБРАБОТКА ЗАВЕРШЕНА УСПЕШНО")
        log.info("=" * 45)

    except Exception:

        log.exception(
            "ОШИБКА ПРИ ОБРАБОТКЕ РАСПИСАНИЯ"
        )

        raise

    finally:
        session.close()


if __name__ == "__main__":
    main()
