
import re
import io
import json
import logging
from datetime import datetime
from urllib.parse import urljoin

import requests
import pdfplumber
from bs4 import BeautifulSoup

BASE_URL = "https://phtt.ru"
SCHEDULE_PAGE = f"{BASE_URL}/raspisanie_zanyatiy/"

GROUP_NAME = "ИС-23-4 / ИС-23-4К"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)"
}

logging.basicConfig(
    level=logging.INFO,
    format="%(message)s"
)

log = logging.getLogger(__name__)


def clean(text):
    if not text:
        return ""

    return re.sub(r"\s+", " ", str(text)).strip()


def normalize(text):
    return re.sub(
        r"[^А-ЯЁ0-9]",
        "",
        clean(text).upper()
    )


def get_first_corpus_links(soup):
    heading = None

    for tag in soup.find_all(["h1", "h2", "h3", "h4"]):
        if normalize(tag.get_text()) == "1КОРПУС":
            heading = tag
            break

    if heading is None:
        raise RuntimeError(
            "Не найден раздел первого корпуса"
        )

    links = []

    for tag in heading.find_all_next(
        ["a", "h1", "h2", "h3", "h4"]
    ):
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

        day, month = map(int, match.groups())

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

    return links


def get_latest_pdf():
    response = requests.get(
        SCHEDULE_PAGE,
        headers=HEADERS,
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
        f"Найден PDF: {latest['date']:%d.%m.%Y}"
    )

    log.info(latest["url"])

    return latest["date"], latest["url"]


def find_group_column(table):
    for row_index, row in enumerate(table):
        for column_index, cell in enumerate(row):
            value = normalize(cell)

            # Обе надписи должны находиться
            # в одной колонке заголовка.
            if (
                "ИС234" in value
                and "ИС234К" in value
            ):
                return row_index, column_index

    return None


def extract_schedule(date, url):
    response = requests.get(
        url,
        headers=HEADERS,
        timeout=60
    )

    response.raise_for_status()

    entries = []
    found_group = False

    with pdfplumber.open(
        io.BytesIO(response.content)
    ) as pdf:

        for page_number, page in enumerate(
            pdf.pages,
            start=1
        ):

            tables = page.extract_tables()

            for table in tables:

                result = find_group_column(table)

                if result is None:
                    continue

                header_row, group_column = result
                found_group = True

                log.info(
                    f"Группа найдена: страница {page_number}"
                )

                for row_index in range(
                    header_row + 1,
                    len(table)
                ):

                    row = table[row_index]

                    if group_column >= len(row):
                        continue

                    lesson = clean(
                        row[group_column]
                    )

                    if not lesson:
                        continue

                    period = ""

                    if row and row[0]:
                        period = clean(row[0])

                    entries.append({
                        "page": page_number,
                        "row": row_index,
                        "period": period,
                        "lesson": lesson
                    })

    if not found_group:
        raise RuntimeError(
            "Не удалось определить колонку ИС-23-4. "
            "Проверь структуру PDF."
        )

    if not entries:
        raise RuntimeError(
            "Колонка найдена, но занятия не извлечены"
        )

    result = {
        "group": GROUP_NAME,
        "date": date.strftime("%Y-%m-%d"),
        "source": url,
        "updated_at": datetime.utcnow().isoformat(),
        "lessons": entries
    }

    with open(
        "schedule.json",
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
        f"Извлечено строк: {len(entries)}"
    )

    log.info("schedule.json успешно создан")


def main():
    log.info("Проверка расписания ПХТТ")

    date, url = get_latest_pdf()

    extract_schedule(date, url)

    log.info("Обработка завершена успешно!")


if __name__ == "__main__":
    main()
