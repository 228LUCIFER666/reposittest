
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
    if text is None:
        return ""

    text = str(text)
    text = text.replace("\xa0", " ")
    text = text.replace("\u200b", "")
    text = text.replace("\ufeff", "")

    return re.sub(r"\s+", " ", text).strip()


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
    Исправляет разрывы внутри слов, появившиеся при извлечении PDF.

    Примеры:
    Консул ьтация -> Консультация
    экзаме ну -> экзамену
    Афанас ьева -> Афанасьева
    Чер епанова -> Черепанова

    Не использует словари предметов или фамилий.
    """

    text = clean(text)

    # Слова, которые не нужно присоединять к предыдущему.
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

            # Исправление разрыва после мягкого/твёрдого знака.
            if (
                result
                and word
                and word[0] in "ьъЬЪ"
                and re.search(r"[А-ЯЁа-яё]$", result[-1])
            ):
                result[-1] += word
                continue

            # Исправление короткого фрагмента в конце слова.
            # Например: экзаме + ну = экзамену.
            if (
                result
                and word.islower()
                and len(word) <= 3
                and word not in stop_words
                and len(result[-1]) >= 3
                and re.fullmatch(r"[А-ЯЁа-яё-]+", result[-1])
            ):
                result[-1] += word
                continue

            result.append(word)

        return " ".join(result)

    # Обрабатываем преподавателей по отдельности,
    # не склеивая слова через разделитель.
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
    Дополнительно исправляет разрывы фамилий перед инициалами.

    Волков а АС -> Волкова АС
    Рамаза нова РА -> Рамазанова РА
    Чер епанова ТД -> Черепанова ТД

    Поддерживает несколько преподавателей через /.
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
            surname = match.group(1) + match.group(2)

            initials = re.sub(
                r"\s+",
                "",
                match.group(3)
            )

            return surname + " " + initials

        return pattern.sub(replace, part)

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

    Например:
    07.12.pdf
    05.12(1).pdf

    Год выбирается автоматически из ближайших:
    предыдущий, текущий и следующий.

    Это предотвращает ошибку при переходе
    с декабря на январь.
    """

    match = re.search(
        r"(\d{2})\.(\d{2})",
        filename
    )

    if not match:
        return None

    day, month = map(int, match.groups())

    today = datetime.now().date()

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
# ПОЛУЧЕНИЕ ССЫЛОК НА РАСПИСАНИЯ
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
    """Получает все найденные ссылки и сортирует по дате."""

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

    log.info(f"Найдено ссылок на PDF: {len(links)}")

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

    log.info(f"Пробуем скачать: {url}")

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
            log.warning("Получен пустой файл")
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
# ПОИСК НУЖНОЙ ГРУППЫ
# ============================================================

def find_group_column(table, group_code):
    """Определяет колонку указанной группы."""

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
    return clean(period)


# ============================================================
# ИЗВЛЕЧЕНИЕ ЗАНЯТИЙ
# ============================================================

def extract_table_lessons(table, page_number, group_code):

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

        lesson = clean(row[group_column])

        if not lesson:
            continue

        # Восстанавливаем слова и фамилии.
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

    if not entries:
        raise RuntimeError(
            f"Расписание группы {group_name} пустое"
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
# ОБРАБОТКА ОДНОГО PDF ДЛЯ ОБЕИХ ГРУПП
# ============================================================

def process_pdf(pdf_data, date, url):
    """
    Обрабатывает один PDF для обеих групп.

    Если хотя бы одна группа не прошла проверку,
    PDF не обновляет ни один JSON.
    """

    prepared = {}

    with pdfplumber.open(io.BytesIO(pdf_data)) as pdf:

        log.info(
            f"Количество страниц PDF: {len(pdf.pages)}"
        )

        for group in GROUPS:

            group_code = group["code"]
            group_name = group["name"]

            entries = []
            found_group = False

            log.info("=" * 45)
            log.info(f"ОБРАБОТКА ГРУППЫ: {group_name}")
            log.info("=" * 45)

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

                    extracted = extract_table_lessons(
                        table,
                        page_number,
                        group_code
                    )

                    entries.extend(extracted)

            if not found_group:
                raise RuntimeError(
                    f"Группа {group_code} не найдена в PDF"
                )

            entries = remove_duplicates(entries)

            validate_schedule(
                entries,
                group_name
            )

            prepared[group_code] = {
                "date": date,
                "url": url,
                "entries": entries,
                "group": group
            }

    return prepared


# ============================================================
# СОХРАНЕНИЕ JSON
# ============================================================

def save_schedule(date, url, entries, group, output_file):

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
# СОХРАНЕНИЕ РЕЗУЛЬТАТА ОДНОГО PDF
# ============================================================

def save_pdf_result(prepared, schedule_number):
    """
    Сохраняет пару JSON только после успешной обработки
    обеих групп одного PDF.
    """

    log.info("=" * 45)
    log.info(
        f"СОХРАНЕНИЕ РАСПИСАНИЯ №{schedule_number}"
    )
    log.info("=" * 45)

    for group in GROUPS:

        item = prepared[group["code"]]

        if schedule_number == 1:
            output_file = group["output"]
        else:
            output_file = group["output_second"]

        save_schedule(
            item["date"],
            item["url"],
            item["entries"],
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
    log.info("Максимум PDF: 2")
    log.info("Всего JSON-файлов: 4")
    log.info("=" * 45)

    try:

        links = get_schedule_links()

        successful_schedules = 0

        for link in links:

            # Нам нужны максимум два успешных PDF.
            if successful_schedules >= 2:
                break

            date = link["date"]
            url = link["url"]

            log.info("=" * 45)
            log.info(
                f"ПРОВЕРКА РАСПИСАНИЯ {date:%d.%m.%Y}"
            )
            log.info("=" * 45)

            pdf_data = download_pdf(url)

            if pdf_data is None:
                log.warning(
                    "PDF пропущен. Переходим к следующей ссылке."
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
                    f"Ошибка обработки PDF {date:%d.%m.%Y}: {error}"
                )

                log.warning(
                    "Оба JSON этого PDF остаются без изменений."
                )

                continue

            schedule_number = successful_schedules + 1

            save_pdf_result(
                prepared,
                schedule_number
            )

            successful_schedules += 1

            log.info(
                f"Расписание {date:%d.%m.%Y} успешно обработано."
            )

        if successful_schedules == 0:
            raise RuntimeError(
                "Не удалось обработать ни одного PDF. "
                "Все существующие JSON сохранены без изменений."
            )

        log.info("=" * 45)
        log.info(
            f"Успешно обработано PDF: {successful_schedules}"
        )

        if successful_schedules == 1:
            log.info(
                "Обновлены два основных JSON. "
                "Вторые JSON оставлены без изменений."
            )

        elif successful_schedules == 2:
            log.info(
                "Обновлены все четыре JSON."
            )

        log.info("=" * 45)

    finally:
        session.close()


if __name__ == "__main__":
    main()

