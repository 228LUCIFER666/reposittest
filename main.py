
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
SCHEDULE_PAGE = "https://phtt.ru/raspisanie_zanyatiy/"
GROUPS = ["ИС-23-4", "ИС-23-4К"]

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger(__name__)


def get_latest_pdf():
    response = requests.get(SCHEDULE_PAGE, timeout=30)
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    candidates = []

    for link in soup.find_all("a", href=True):
        href = link["href"]
        filename = href.split("/")[-1]

        if not filename.lower().endswith(".pdf"):
            continue

        if "расписание" not in href.lower() and "%d1%80" not in href.lower():
            continue

        # Файлы первого корпуса не имеют суффикса корпуса.
        if "корп" in filename.lower() or "%d0%ba%d0%be%d1%80%d0%bf" in href.lower():
            continue

        match = re.search(r"(\d{2})\.(\d{2})", filename)
        if not match:
            continue

        day, month = map(int, match.groups())
        year = datetime.now().year

        try:
            date = datetime(year, month, day)
            candidates.append((date, urljoin(BASE_URL, href)))
        except ValueError:
            continue

    if not candidates:
        raise RuntimeError("PDF первого корпуса не найден на сайте")

    candidates.sort(key=lambda item: item[0], reverse=True)
    date, url = candidates[0]

    log.info(f"Найдено расписание: {date:%d.%m.%Y}")
    log.info(f"PDF: {url}")

    return date, url


def extract_pdf(date, url):
    response = requests.get(url, timeout=60)
    response.raise_for_status()

    pages = []

    with pdfplumber.open(io.BytesIO(response.content)) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            pages.append({
                "page": page_number,
                "text": text
            })

    result = {
        "group": "ИС-23-4 / ИС-23-4К",
        "date": date.strftime("%Y-%m-%d"),
        "source": url,
        "pages": pages,
        "updated_at": datetime.utcnow().isoformat()
    }

    with open("schedule_raw.json", "w", encoding="utf-8") as file:
        json.dump(result, file, ensure_ascii=False, indent=2)

    log.info("PDF успешно скачан и обработан")
    log.info(f"Страниц: {len(pages)}")
    log.info("Создан файл schedule_raw.json")

    # Проверяем, что нужная группа есть в PDF.
    full_text = "\n".join(p["text"] for p in pages)

    if not any(group in full_text for group in GROUPS):
        raise RuntimeError("Группа ИС-23-4 не найдена в PDF")

    log.info("Группа ИС-23-4 найдена!")


def main():
    date, url = get_latest_pdf()
    extract_pdf(date, url)


if __name__ == "__main__":
    main()
