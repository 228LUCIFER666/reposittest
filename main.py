
import re
import io
import json
import logging

from datetime import datetime, timezone
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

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

LOCAL_TIMEZONE = ZoneInfo("Asia/Yekaterinburg")

MAX_SCHEDULES_PER_GROUP = 2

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
        status_forcelist=[
            429,
            500,
            502,
            503,
            504
        ],
        allowed_methods=["GET"]
    )

    adapter = HTTPAdapter(
        max_retries=retry
    )

    session.mount("https://", adapter)
    session.mount("http://", adapter)

    session.headers.update(HEADERS)

    return session


session = create_session()


# ============================================================
# ОБРАБОТКА ТЕКСТА
# ============================================================

def clean(text):

    if text is None:
        return ""

    text = str(text)

    text = text.replace("\xa0", " ")
    text = text.replace("\u200b", "")
    text = text.replace("\ufeff", "")

    return re.sub(
        r"\s+",
        " ",
        text
    ).strip()


def normalize(text):

    return re.sub(
        r"[^А-ЯЁ0-9]",
        "",
        clean(text).upper()
    )


# ============================================================
# ВОССТАНОВЛЕНИЕ РАЗОРВАННЫХ СЛОВ
# ============================================================

def repair_split_words(text):
    """
    Исправляет разрывы внутри слов.

    Консул ьтация -> Консультация
    экзаме ну -> экзамену
    Афанас ьева -> Афанасьева
    Чер епанова -> Черепанова

    Не использует словари.
    """

    text = clean(text)

    stop_words = {
        "а", "и", "но", "да", "не", "ни",
        "в", "во", "на", "за", "по", "с",
        "со", "к", "ко", "у", "о", "об",
        "от", "до", "из", "для", "при",
        "под", "над", "без", "про", "же",
        "ли", "бы"
    }

    def repair_part(part):

        words = part.split()

        if not words:
            return part

        result = []

        for word in words:

            # Разрыв после мягкого или твёрдого знака.

            if (
                result
                and word
                and word[0] in "ьъЬЪ"
                and re.search(
                    r"[А-ЯЁа-яё]$",
                    result[-1]
                )
            ):

                result[-1] += word
                continue

            # Короткий фрагмент в конце слова.

            if (
                result
                and word.islower()
                and len(word) <= 3
                and word not in stop_words
                and len(result[-1]) >= 3
                and re.fullmatch(
                    r"[А-ЯЁа-яё-]+",
                    result[-1]
                )
            ):

                result[-1] += word
                continue

            result.append(word)

        return " ".join(result)

    parts = text.split("/")

    parts = [
        repair_part(part)
        for part in parts
    ]

    return "/".join(parts)


# ============================================================
# ИСПРАВЛЕНИЕ ФАМИЛИЙ ПРЕПОДАВАТЕЛЕЙ
# ============================================================

def fix_teacher_name(text):
    """
    Исправляет разрывы фамилий перед инициалами.

    Волков а АС -> Волкова АС
    Рамаза нова РА -> Рамазанова РА
    Чер епанова ТД -> Черепанова ТД
    """

    text = repair_split_words(text)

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

    parts = text.split("/")

    parts = [
        fix_part(part)
        for part in parts
    ]

    return "/".join(parts)


# ============================================================
# ПОЛУЧЕНИЕ ДАТЫ ИЗ НАЗВАНИЯ PDF
# ============================================================

def parse_schedule_date(filename):
    """
    Получает дату из имени PDF.

    07.12.pdf
    05.12(1).pdf

    Год определяется по ближайшей дате
    относительно местного времени Перми.
    """

    match = re.search(
        r"(\d{2})\.(\d{2})",
        filename
    )

    if not match:
        return None

    day, month = map(
        int,
        match.groups()
    )

    today = datetime.now(
        LOCAL_TIMEZONE
    ).date()

    candidates = []

    for year in [
        today.year - 1,
        today.year,
        today.year + 1
    ]:

        try:

            candidate = datetime(
                year,
                month,
                day
            )

            candidates.append(candidate)

        except ValueError:
            continue

    if not candidates:
        return None

    return min(
        candidates,
        key=lambda item: abs(
            (item.date() - today).days
        )
    )


# ============================================================
# ПОЛУЧЕНИЕ ССЫЛОК НА ПЕРВЫЙ КОРПУС
# ============================================================

def get_first_corpus_links(soup):
    """Находит PDF первого корпуса."""

    heading = None

    for tag in soup.find_all([
        "h1",
        "h2",
        "h3",
        "h4"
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
        "a",
        "h1",
        "h2",
        "h3",
        "h4"
    ]):

        if tag.name in [
            "h1",
            "h2",
            "h3",
            "h4"
        ]:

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

        date = parse_schedule_date(filename)

        if date is None:
            continue

        links.append({
            "date": date,
            "url": urljoin(BASE_URL, href)
        })

    if not links:

        raise RuntimeError(
            "PDF первого корпуса не найдены"
        )

    unique = {}

    for item in links:
        unique[item["url"]] = item

    return list(unique.values())


def get_schedule_links():
    """Получает ссылки и сортирует по дате."""

    log.info(
        "Открываем страницу расписания..."
    )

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

    log.info(
        f"Найдено ссылок на PDF: {len(links)}"
    )

    for item in links:

        log.info(
            f"{item['date']:%d.%m.%Y} — {item['url']}"
        )

    return links


# ============================================================
# СКАЧИВАНИЕ PDF
# ============================================================

def download_pdf(url):
    """Скачивает PDF. При ошибке возвращает None."""

    log.info(
        f"Пробуем скачать: {url}"
    )

    try:

        response = session.get(
            url,
            timeout=60
        )

        if response.status_code == 404:

            log.warning(
                f"PDF пока недоступен (404): {url}"
            )

            return None

        response.raise_for_status()

        content = response.content

        if not content:

            log.warning(
                "Получен пустой файл"
            )

            return None

        if not content.startswith(b"%PDF"):

            log.warning(
                "Сервер вернул файл, который не является PDF"
            )

            return None

        log.info(
            f"PDF скачан: {len(content) // 1024} КБ"
        )

        return content

    except requests.RequestException as error:

        log.warning(
            f"Не удалось скачать PDF: {error}"
        )

        return None


# ============================================================
# ПОИСК КОЛОНКИ ГРУППЫ
# ============================================================

def find_group_column(table, group_code):
    """Определяет строку заголовка и колонку группы."""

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

                return (
                    row_index,
                    column_index
                )

    return None


# ============================================================
# ОБРАБОТКА НОМЕРА ПАРЫ
# ============================================================

def clean_period(period):

    return clean(period)


# ============================================================
# ИЗВЛЕЧЕНИЕ ЗАНЯТИЙ ИЗ ТАБЛИЦЫ
# ============================================================

def extract_table_lessons(
    table,
    page_number,
    group_code,
    header_result=None
):
    """Извлекает занятия только указанной группы."""

    result = (
        header_result
        if header_result is not None
        else find_group_column(
            table,
            group_code
        )
    )

    if result is None:
        return []

    header_row, group_column = result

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

            raw_period = clean_period(
                row[0]
            )

        if raw_period:
            last_period = raw_period

        period = raw_period or last_period

        lesson = clean(
            row[group_column]
        )

        if not lesson:
            continue

        lesson = fix_teacher_name(
            lesson
        )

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
# ПРОВЕРКА РАСПИСАНИЯ
# ============================================================

def validate_schedule(entries, group_name):
    """
    Пустое расписание считается допустимым.

    Если группа найдена, но занятий нет,
    в JSON будет записан пустой список.
    """

    if not entries:

        log.info(
            f"Группа {group_name}: занятий нет."
        )

        return True

    for entry in entries:

        if not entry["lesson"]:

            raise RuntimeError(
                f"В расписании {group_name} "
                "обнаружена некорректная запись"
            )

    log.info(
        f"Проверка {group_name} пройдена: "
        f"{len(entries)} записей"
    )

    return True


# ============================================================
# ОБРАБОТКА ОДНОЙ ГРУППЫ В PDF
# ============================================================

def process_group(pdf, group):
    """
    Обрабатывает одну группу независимо от остальных.

    Возвращает:
    - список занятий, если группа найдена;
    - [] если группа найдена, но занятий нет;
    - None если группа не найдена или произошла ошибка.
    """

    group_code = group["code"]
    group_name = group["name"]

    log.info("-" * 45)

    log.info(
        f"ОБРАБОТКА ГРУППЫ: {group_name}"
    )

    log.info("-" * 45)

    entries = []
    found_group = False

    try:

        for page_number, page in enumerate(
            pdf.pages,
            start=1
        ):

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

                header_row, group_column = result

                log.info(
                    f"Группа {group_code} найдена: "
                    f"страница {page_number}, "
                    f"колонка {group_column + 1}"
                )

                extracted = extract_table_lessons(
                    table,
                    page_number,
                    group_code,
                    header_result=result
                )

                entries.extend(extracted)

        if not found_group:

            log.warning(
                f"Группа {group_code} не найдена в PDF. "
                "Пропускаем только эту группу."
            )

            return None

        entries = remove_duplicates(entries)

        validate_schedule(
            entries,
            group_name
        )

        log.info(
            f"Группа {group_code}: "
            f"обработка завершена, "
            f"занятий: {len(entries)}"
        )

        return entries

    except Exception as error:

        log.exception(
            f"Ошибка обработки группы {group_code}: {error}"
        )

        log.warning(
            f"Пропускаем только группу {group_code}."
        )

        return None


# ============================================================
# ОБРАБОТКА ОДНОГО PDF
# ============================================================

def process_pdf(pdf_data, date, url):
    """
    Открывает PDF и независимо обрабатывает каждую группу.

    Ошибка или отсутствие занятий одной группы
    не мешает обработке другой.
    """

    prepared = {}

    with pdfplumber.open(
        io.BytesIO(pdf_data)
    ) as pdf:

        log.info(
            f"Количество страниц PDF: {len(pdf.pages)}"
        )

        for group in GROUPS:

            entries = process_group(
                pdf,
                group
            )

            if entries is None:

                prepared[group["code"]] = None

                continue

            prepared[group["code"]] = {
                "date": date,
                "url": url,
                "entries": entries,
                "group": group
            }

    return prepared


# ============================================================
# СОХРАНЕНИЕ JSON
# ============================================================

def save_schedule(
    date,
    url,
    entries,
    group,
    output_file
):
    """Создаёт JSON с расписанием."""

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
        f"Файл {output_file} успешно сохранён. "
        f"Занятий: {len(entries)}"
    )


# ============================================================
# СОХРАНЕНИЕ ОДНОЙ ГРУППЫ
# ============================================================

def save_group_result(
    prepared,
    group_code,
    schedule_number
):
    """
    Сохраняет JSON только одной группы.

    schedule_number:
    1 — основной JSON
    2 — второй JSON
    """

    item = prepared.get(group_code)

    if item is None:
        return False

    group = item["group"]

    if schedule_number == 1:

        output_file = group["output"]

    elif schedule_number == 2:

        output_file = group["output_second"]

    else:

        return False

    save_schedule(
        item["date"],
        item["url"],
        item["entries"],
        group,
        output_file
    )

    return True


# ============================================================
# ЗАПУСК
# ============================================================

def main():

    log.info("=" * 50)
    log.info("АВТОМАТИЧЕСКОЕ РАСПИСАНИЕ ПХТТ")
    log.info("Независимая обработка групп")
    log.info(f"Групп: {len(GROUPS)}")
    log.info(
        f"Максимум расписаний на группу: "
        f"{MAX_SCHEDULES_PER_GROUP}"
    )
    log.info("=" * 50)

    try:

        links = get_schedule_links()

        # Счётчик успешных расписаний
        # ведётся отдельно для каждой группы.

        successful_schedules = {
            group["code"]: 0
            for group in GROUPS
        }

        for link in links:

            # Проверяем, всем ли группам
            # уже найдено необходимое количество PDF.

            all_complete = all(
                count >= MAX_SCHEDULES_PER_GROUP
                for count in successful_schedules.values()
            )

            if all_complete:
                break

            date = link["date"]
            url = link["url"]

            # Определяем группы, которым ещё нужны PDF.

            pending_groups = [
                group
                for group in GROUPS
                if successful_schedules[group["code"]]
                < MAX_SCHEDULES_PER_GROUP
            ]

            if not pending_groups:
                break

            log.info("=" * 50)

            log.info(
                f"ПРОВЕРКА РАСПИСАНИЯ {date:%d.%m.%Y}"
            )

            log.info(
                "Группы, которым нужны данные: "
                + ", ".join(
                    group["code"]
                    for group in pending_groups
                )
            )

            log.info("=" * 50)

            pdf_data = download_pdf(url)

            if pdf_data is None:

                log.warning(
                    "PDF пропущен. "
                    "Переходим к следующей ссылке."
                )

                continue

            try:

                prepared = process_pdf(
                    pdf_data,
                    date,
                    url
                )

            except Exception as error:

                log.exception(
                    f"Не удалось обработать PDF "
                    f"{date:%d.%m.%Y}: {error}"
                )

                log.warning(
                    "Переходим к следующему PDF."
                )

                continue

            # Сохраняем каждую группу отдельно.

            for group in pending_groups:

                group_code = group["code"]

                item = prepared.get(group_code)

                if item is None:

                    log.warning(
                        f"{group_code}: данных нет. "
                        "Счётчик не изменяется."
                    )

                    continue

                schedule_number = (
                    successful_schedules[group_code] + 1
                )

                log.info("-" * 45)

                log.info(
                    f"СОХРАНЕНИЕ {group_code}"
                )

                log.info(
                    f"Номер расписания: {schedule_number}"
                )

                log.info(
                    f"Дата: {date:%d.%m.%Y}"
                )

                log.info(
                    f"Количество занятий: "
                    f"{len(item['entries'])}"
                )

                try:

                    saved = save_group_result(
                        prepared,
                        group_code,
                        schedule_number
                    )

                    if saved:

                        successful_schedules[group_code] += 1

                        log.info(
                            f"{group_code}: успешно сохранено."
                        )

                except Exception as error:

                    log.exception(
                        f"Ошибка сохранения {group_code}: {error}"
                    )

                    log.warning(
                        "Счётчик группы не изменён."
                    )

        # ====================================================
        # ИТОГОВЫЙ ОТЧЁТ
        # ====================================================

        log.info("=" * 50)
        log.info("ИТОГ ОБРАБОТКИ")
        log.info("=" * 50)

        total_successful = sum(
            successful_schedules.values()
        )

        for group in GROUPS:

            code = group["code"]
            count = successful_schedules[code]

            log.info(
                f"{code}: обработано PDF — {count}/"
                f"{MAX_SCHEDULES_PER_GROUP}"
            )

        if total_successful == 0:

            raise RuntimeError(
                "Не удалось сохранить ни одного расписания."
            )

        log.info("-" * 50)

        log.info(
            "Основные и вторые JSON обновлялись "
            "независимо для каждой группы."
        )

        for group in GROUPS:

            code = group["code"]
            count = successful_schedules[code]

            if count == 0:

                log.warning(
                    f"{code}: ни одного расписания не сохранено."
                )

            elif count == 1:

                log.info(
                    f"{code}: обновлён основной JSON. "
                    "Второй оставлен без изменений."
                )

            elif count >= 2:

                log.info(
                    f"{code}: обновлены оба JSON."
                )

        log.info("=" * 50)

    finally:

        session.close()


# ============================================================
# ЗАПУСК ПРОГРАММЫ
# ============================================================

if __name__ == "__main__":
    main()
