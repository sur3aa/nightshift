"""
Example job: open each URL with Playwright (headless Chromium) and record
its title and HTTP status.

    python controller.py run-script examples/scrape_titles.py --input examples/urls.txt --split --timeout 1800

INPUT_FILE has one URL per line; results/<job>/merged/titles.json is one list.
Be polite: all 12 nodes share the lab's internet connection / public IP, so
keep the delay, respect robots.txt and the sites' terms.
"""
import json
import os
import time

from playwright.sync_api import sync_playwright

DELAY = float(os.environ.get("DELAY_SECONDS", "2"))

urls = [u.strip() for u in open(os.environ["INPUT_FILE"], encoding="utf-8") if u.strip()]
results = []
with sync_playwright() as p:
    browser = p.chromium.launch(headless=True, args=["--disable-dev-shm-usage"])
    page = browser.new_page()
    for url in urls:
        row = {"url": url, "node": os.environ.get("NODE_NAME")}
        try:
            resp = page.goto(url, timeout=30000, wait_until="domcontentloaded")
            row.update(status=resp.status if resp else None, title=page.title())
        except Exception as e:
            row.update(status=None, error=str(e)[:300])
        results.append(row)
        print(json.dumps(row, ensure_ascii=False))
        time.sleep(DELAY)
    browser.close()

with open(os.path.join(os.environ["OUTPUT_DIR"], "titles.json"), "w", encoding="utf-8") as f:
    json.dump(results, f, ensure_ascii=False, indent=1)
