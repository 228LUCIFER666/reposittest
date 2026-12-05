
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

# Группы и названия выходных файлов
GROUPS = [
    {
        "code": "ИС-23-2",
        "name": "ИС-23-2",
        "output": "schedule_23-2.json",
        "output_second": "schedule_23-2_second.json"
    },
    {
        "code": "ИС-23-4",
        "name": "ИС-23-4 / ИС-23-4К",
        "output": "schedule_23-4.json",
        "output_second": "schedule_23-4_second.json"
    }
]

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
    Универсальное исправление разорванных фамилий.

    Не использует словарь фамилий.

    Примеры:
    Рамаза нова РА -> Рамазанова РА
    Афанас ьева АВ -> Афанасьева АВ
    Юшков а ЕВ -> Юшкова ЕВ
    Волков а АС -> Волкова АС
    Чер епанова ТД -> Черепанова ТД

    Поддерживает несколько преподавателей через /.
    """

    text = clean(text)

    # Ищем разорванную фамилию перед инициалами.
    pattern = re.compile(
        r"(?<!\S)"
        r"([А-ЯЁа-яё-]{3,})\s+"
        r"([а-яё]{1,10})\s+"
        r"((?:[А-ЯЁ]\.?\s*){2,3})"
        r"\s*$"
    )

    def fix_part(part):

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

        return pattern.sub(
            replace,
            part
        )

    # Обрабатываем каждого преподавателя отдельно.
    parts = text.split("/")

    parts = [
        fix_part(part)
        for part in parts
    ]

    return "/".join(parts)


# ============================================================
# ПОЛУЧЕНИЕ РАСПИСАНИЙ С САЙТА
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

    # Убираем повторяющиеся ссылки
    unique = {}

    for item in links:
        unique[item["url"]] = item

    return list(unique.values())


def get_latest_pdfs():
    """Находит два последних опубликованных расписания."""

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

    # Сортируем по дате от новой к старой
    links.sort(
        key=lambda item: item["date"],
        reverse=True
    )

    if len(links) < 2:
        raise RuntimeError(
            f"Найдено только {len(links)} расписание. "
            "Для работы нужны два PDF. "
            "Существующие JSON-файлы не будут изменены."
        )

    selected = links[:2]

    log.info("=" * 45)
    log.info("НАЙДЕНЫ ДВА ПОСЛЕДНИХ РАСПИСАНИЯ")
    log.info("=" * 45)

    for index, item in enumerate(selected, start=1):

        log.info(
            f"Расписание №{index}: "
            f"{item['date']:%d.%m.%Y}"
        )

        log.info(
            f"Ссылка: {item['url']}"
        )

    return selected


# ============================================================
# СКАЧИВАНИЕ PDF
# ============================================================

def download_pdf(url):
    """Скачивает и проверяет PDF."""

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

    return content


# ============================================================
# ПОИСК НУЖНОЙ ГРУППЫ
# ============================================================

def find_group_column(table, group_code):
    """
    Определяет колонку указанной группы.

    Поддерживает заголовки, в которых несколько
    обозначений группы находятся в одной ячейке.
    """

    target = normalize(group_code)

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
    """Сохраняет номер пары и время в исходном формате PDF."""

    return clean(period)


# ============================================================
# ИЗВЛЕЧЕНИЕ ЗАНЯТИЙ
# ============================================================

def extract_table_lessons(table, page_number, group_code):
    """Извлекает занятия для конкретной группы."""

    result = find_group_column(
        table,
        group_code
    )

    if result is None:
        return []

    header_row, group_column = result

    log.info(
        f"Группа {group_code} найдена: "
        f"страница {page_number}, "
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

        raw_period = ""

        if row and row[0]:
            raw_period = clean_period(row[0])

        if raw_period:
            last_period = raw_period

        period = raw_period or last_period

        raw_lesson = row[group_column]

        lesson = clean(raw_lesson)

        if not lesson:
            continue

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

def validate_schedule(entries, group_name):
    """Проверяет, что расписание не пустое."""

    if not entries:
        raise RuntimeError(
            f"Расписание группы {group_name} пустое. "
            "Проверь PDF и структуру таблицы."
        )

    for entry in entries:

        if not entry["lesson"]:
            raise RuntimeError(
                f"В расписании {group_name} "
                "обнаружена пустая запись"
            )

    log.info(
        f"Проверка {group_name} пройдена: "
        f"{len(entries)} записей"
    )


# ============================================================
# СОХРАНЕНИЕ JSON
# ============================================================

def save_schedule(date, url, entries, group, output_file):
    """Сохраняет расписание конкретной группы."""

    result = {
        "group": group["name"],
        "date": date.strftime("%Y-%m-%d"),
        "source": url,
        "updated_at": datetime.now(
            timezone.utc
        ).isoformat(),
        "lessons": entries
    }

    with open(
        output_file,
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
        f"Файл {output_file} успешно сохранён"
    )


# ============================================================
# ОБРАБОТКА ОДНОЙ ГРУППЫ
# ============================================================

def extract_schedule(
    pdf_data,
    date,
    url,
    group,
    schedule_number
):
    """Извлекает и сохраняет расписание одной группы."""

    group_code = group["code"]
    group_name = group["name"]

    if schedule_number == 1:
        output_file = group["output"]
    else:
        output_file = group["output_second"]

    log.info("=" * 45)
    log.info(
        f"ОБРАБОТКА ГРУППЫ: {group_name}"
    )
    log.info(
        f"РАСПИСАНИЕ №{schedule_number}"
    )
    log.info("=" * 45)

    entries = []
    found_group = False

    with pdfplumber.open(io.BytesIO(pdf_data)) as pdf:

        log.info(
            f"Количество страниц: {len(pdf.pages)}"
        )

        for page_number, page in enumerate(
            pdf.pages,
            start=1
        ):

            log.info(
                f"Группа {group_code}: "
                f"обрабатываем страницу {page_number}..."
            )

            tables = page.extract_tables()

            if not tables:
                continue

            for table in tables:

                result = find_group_column(
                    table,
                    group_code
                )

                if result is None:
                    continue

                found_group = True

                extracted = extract_table_lessons(
                    table,
                    page_number,
                    group_code
                )

                entries.extend(extracted)

    if not found_group:
        raise RuntimeError(
            f"Группа {group_code} не найдена в PDF. "
            "Проверь название группы и структуру таблицы."
        )

    log.info(
        f"Всего извлечено строк до проверки: "
        f"{len(entries)}"
    )

    entries = remove_duplicates(entries)

    validate_schedule(
        entries,
        group_name
    )

    log.info("=" * 45)
    log.info(f"РАСПИСАНИЕ: {group_name}")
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
        entries,
        group,
        output_file
    )


# ============================================================
# ЗАПУСК
# ============================================================

def main():

    log.info("=" * 45)
    log.info("АВТОМАТИЧЕСКОЕ РАСПИСАНИЕ ПХТТ")
    log.info("Групп для обработки: 2")
    log.info("PDF для обработки: 2")
    log.info("Всего JSON-файлов: 4")
    log.info("=" * 45)

    try:

        # Получаем два последних расписания.
        schedules = get_latest_pdfs()

        downloaded_schedules = []

        # Скачиваем оба PDF.
        for schedule_number, schedule in enumerate(
            schedules,
            start=1
        ):

            date = schedule["date"]
            url = schedule["url"]

            log.info("=" * 45)
            log.info(
                f"СКАЧИВАНИЕ РАСПИСАНИЯ №{schedule_number}"
            )
            log.info("=" * 45)

            pdf_data = download_pdf(url)

            downloaded_schedules.append({
                "number": schedule_number,
                "date": date,
                "url": url,
                "data": pdf_data
            })

        # Сначала обрабатываем все расписания в памяти.
        # Файлы сохраняем только после успешной проверки всех четырёх.
        prepared_schedules = []

        for schedule in downloaded_schedules:

            schedule_number = schedule["number"]
            date = schedule["date"]
            url = schedule["url"]
            pdf_data = schedule["data"]

            log.info("=" * 45)
            log.info(
                f"ОБРАБОТКА РАСПИСАНИЯ №{schedule_number}"
            )
            log.info(f"Дата: {date:%d.%m.%Y}")
            log.info("=" * 45)

            for group in GROUPS:

                group_code = group["code"]
                group_name = group["name"]

                entries = []
                found_group = False

                with pdfplumber.open(
                    io.BytesIO(pdf_data)
                ) as pdf:

                    log.info(
                        f"Количество страниц: {len(pdf.pages)}"
                    )

                    for page_number, page in enumerate(
                        pdf.pages,
                        start=1
                    ):

                        log.info(
                            f"Группа {group_code}: "
                            f"обрабатываем страницу {page_number}..."
                        )

                        tables = page.extract_tables()

                        if not tables:
                            continue

                        for table in tables:

                            result = find_group_column(
                                table,
                                group_code
                            )

                            if result is None:
                                continue

                            found_group = True

                            extracted = extract_table_lessons(
                                table,
                                page_number,
                                group_code
                            )

                            entries.extend(extracted)

                if not found_group:
                    raise RuntimeError(
                        f"Группа {group_code} не найдена "
                        f"в расписании №{schedule_number}."
                    )

                entries = remove_duplicates(entries)

                validate_schedule(
                    entries,
                    group_name
                )

                output_file = (
                    group["output"]
                    if schedule_number == 1
                    else group["output_second"]
                )

                prepared_schedules.append({
                    "date": date,
                    "url": url,
                    "entries": entries,
                    "group": group,
                    "output": output_file
                })

        # Если все четыре расписания успешно обработаны,
        # сохраняем JSON-файлы.
        for item in prepared_schedules:

            save_schedule(
                item["date"],
                item["url"],
                item["entries"],
                item["group"],
                item["output"]
            )

        log.info("=" * 45)
        log.info("ВСЕ 4 JSON-ФАЙЛА УСПЕШНО СОЗДАНЫ")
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
