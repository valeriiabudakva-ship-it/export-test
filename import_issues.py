#!/usr/bin/env python3
"""
Імпорт рекомендацій з Artemis CSV (title, description, priority) у GitHub Issues.

Змінні середовища (задаються у workflow):
  GITHUB_TOKEN       — токен з правом issues: write
  GITHUB_REPOSITORY  — owner/repo (задається GitHub Actions автоматично)
  CSV_PATH           — шлях до CSV у репозиторії
  DRY_RUN            — "true" => лише показати, що буде створено
  LIMIT              — створити лише перші N рядків (0 = усі)
  IMPORT_LABEL       — мітка, яка ставиться на всі імпортовані issues
"""
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ.get("GITHUB_TOKEN", "")
CSV_PATH = os.environ.get("CSV_PATH", "import/recommendations.csv")
DRY_RUN = os.environ.get("DRY_RUN", "true").lower() == "true"
LIMIT = int(os.environ.get("LIMIT", "0") or 0)
IMPORT_LABEL = os.environ.get("IMPORT_LABEL", "artemis-import").strip()

PAUSE_SECONDS = 3  # пауза між створенням issues, щоб не впертися в secondary rate limit
PRIORITY_COLORS = {
    "Critical": "b60205",
    "High": "d93f0b",
    "Medium": "fbca04",
    "Low": "0e8a16",
}


def api(method, path, payload=None):
    url = f"{API}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for attempt in range(5):
        try:
            with urllib.request.urlopen(req) as resp:
                body = resp.read()
                return resp.status, (json.loads(body) if body else None)
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            # 403/429 з rate limit -> чекаємо й повторюємо
            if e.code in (403, 429) and ("rate limit" in body.lower() or e.headers.get("Retry-After")):
                wait = int(e.headers.get("Retry-After", "60"))
                print(f"  ⏳ Rate limit, чекаю {wait} с (спроба {attempt + 1}/5)")
                time.sleep(wait)
                continue
            return e.code, body
    return 0, "Rate limit: вичерпано спроби"


def read_rows(path):
    # utf-8-sig коректно прибирає BOM з першої колонки
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = {"title", "description"} - set(reader.fieldnames or [])
        if missing:
            sys.exit(f"❌ У CSV немає колонок: {', '.join(sorted(missing))}. Є: {reader.fieldnames}")
        rows = []
        for i, row in enumerate(reader, start=2):  # рядок 1 — заголовки
            title = (row.get("title") or "").strip()
            if not title:
                print(f"⚠️  Рядок {i}: порожній title — пропущено")
                continue
            rows.append({
                "line": i,
                "title": title[:256],
                "body": (row.get("description") or "").strip(),
                "priority": (row.get("priority") or "").strip(),
            })
    return rows


def existing_titles():
    """Заголовки issues, вже створених попередніми запусками (за міткою імпорту)."""
    titles, page = set(), 1
    label_q = urllib.parse.quote(IMPORT_LABEL)
    while True:
        status, data = api("GET", f"/repos/{REPO}/issues?state=all&labels={label_q}&per_page=100&page={page}")
        if status != 200 or not data:
            break
        titles.update(i["title"] for i in data if "pull_request" not in i)
        if len(data) < 100:
            break
        page += 1
    return titles


def ensure_label(name, color, description=""):
    status, _ = api("GET", f"/repos/{REPO}/labels/{urllib.parse.quote(name)}")
    if status == 200:
        return
    status, body = api("POST", f"/repos/{REPO}/labels",
                       {"name": name, "color": color, "description": description})
    if status not in (201, 422):  # 422 = вже існує
        sys.exit(f"❌ Не вдалося створити мітку '{name}': {status} {body}")
    print(f"🏷️  Створено мітку: {name}")


def main():
    rows = read_rows(CSV_PATH)
    if LIMIT > 0:
        rows = rows[:LIMIT]
    print(f"📄 Файл: {CSV_PATH} | рядків до обробки: {len(rows)} | dry_run={DRY_RUN}")

    if DRY_RUN:
        for r in rows:
            prio = f" [priority: {r['priority']}]" if r["priority"] else ""
            print(f"  • (рядок {r['line']}) {r['title'][:100]}{prio}")
        print(f"\n✅ Dry run завершено. Буде створено до {len(rows)} issues. "
              f"Запустіть з dry_run = false, щоб створити їх.")
        return

    if not TOKEN:
        sys.exit("❌ GITHUB_TOKEN не задано")

    ensure_label(IMPORT_LABEL, "5319e7", "Імпортовано з Artemis (рекомендації)")
    for p in sorted({r["priority"] for r in rows if r["priority"]}):
        ensure_label(f"priority: {p}", PRIORITY_COLORS.get(p, "cccccc"))

    already = existing_titles()
    created, skipped, failed = 0, 0, []

    for n, r in enumerate(rows, start=1):
        if r["title"] in already:
            print(f"↷ [{n}/{len(rows)}] вже існує — пропущено: {r['title'][:80]}")
            skipped += 1
            continue
        labels = [IMPORT_LABEL] + ([f"priority: {r['priority']}"] if r["priority"] else [])
        status, data = api("POST", f"/repos/{REPO}/issues",
                           {"title": r["title"], "body": r["body"], "labels": labels})
        if status == 201:
            created += 1
            print(f"✔ [{n}/{len(rows)}] #{data['number']} {r['title'][:80]}")
        else:
            failed.append((r["line"], status, str(data)[:200]))
            print(f"✖ [{n}/{len(rows)}] рядок {r['line']}: {status} {str(data)[:200]}")
        time.sleep(PAUSE_SECONDS)

    print(f"\nПідсумок: створено {created}, пропущено (дублікати) {skipped}, помилок {len(failed)}")
    if failed:
        for line, status, msg in failed:
            print(f"  рядок {line}: {status} {msg}")
        sys.exit(1)


if __name__ == "__main__":
    main()
