"""Rebuild the Russia popularity list from auditable, independent observations."""
import argparse
import json
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urljoin

from lxml import html

from build_catalog import ROOT, encode, load, write

DATA = ROOT / "data" / "ru"
WEIGHTS = {"reported_reading": 4, "platform_popularity": 2, "reader_ratings": 1}


def normalize(value):
    return " ".join(re.findall(r"\w+", value.casefold().replace("ё", "е")))


def kion_rows(page, url):
    doc = html.fromstring(page)
    state = json.loads(doc.xpath('string(//script[@id="my-app-state"])'))
    collections = [record["b"]["data"] for record in state.values()
                   if isinstance(record, dict) and "/collections/" in record.get("u", "")]
    if len(collections) != 1 or not collections[0]["items"]:
        raise ValueError(f"В ответе нет открытой подборки: {url}")
    records = collections[0]["items"]
    return [
        {"title": row["title"], "author": row.get("authorNames") or "",
         "url": urljoin(url, "/book/" + row["friendlyUrl"])}
        for row in records
    ], collections[0]["totalCount"]


def litres_rows(page, url):
    doc = html.fromstring(page)
    rows = {}
    for link in doc.xpath('//a[starts-with(@href,"/book/") and normalize-space(text())!=""]'):
        author = link.getparent().xpath('string(.//a[starts-with(@href,"/author/")])')
        title = link.text_content().strip()
        if author.strip():
            href = urljoin(url, link.get("href"))
            rows.setdefault(href, {"title": title, "author": author.strip(), "url": href})
    if not rows:
        raise ValueError("В открытом фрагменте Литрес не обнаружены карточки")
    return list(rows.values()), None


def matching_ids(rights, aliases):
    result = {}
    for review in rights:
        key = (normalize(review["title"]), normalize(review["author"]).split()[-1])
        result[key] = review["work_id"]
    for row in aliases:
        result[(normalize(row["title"]), normalize(row["author"]).split()[-1])] = row["work_id"]
    return result


def aggregate(snapshots, identifiers, limit):
    grouped = {}
    for source in snapshots:
        observed = set()
        for position, row in enumerate(source["entries"], 1):
            title = normalize(row["title"])
            author = normalize(row["author"])
            surname = author.split()[-1] if author else ""
            work_id = identifiers.get((title, surname))
            key = work_id or (title, author)
            if key in observed:
                continue
            observed.add(key)
            item = grouped.setdefault(key, {**row, "work_id": work_id, "observations": [], "score": 0.0})
            item["observations"].append({"source": source["id"], "position": position, "url": row["url"]})
            item["score"] += WEIGHTS[source["signal"]] / (20 + position)
    # Stable ties avoid arbitrary ranking changes on repeat builds.
    rows = sorted(grouped.values(), key=lambda row: (-row["score"], normalize(row["title"]), normalize(row["author"])))
    for rank, row in enumerate(rows[:limit], 1):
        row["rank"] = rank
        row["score"] = round(row["score"], 8)
    return rows[:limit], len(rows)


def fetch(config, cache, offline):
    kind = config["parser"]
    if kind == "curated":
        return config["entries"], len(config["entries"])
    path = cache / f'{config["id"]}.html'
    if offline:
        payload = path.read_text(encoding="utf-8")
    else:
        time.sleep(2)
        response = subprocess.check_output(
            ["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "35",
             "--retry", "2", config["url"]]
        )
        payload = response.decode("utf-8")
        write(path, response)
    return {"kion": kion_rows, "litres": litres_rows}[kind](payload, config["url"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=100, choices=range(1, 1001), metavar="1..1000")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "popularity.json")
    parser.add_argument("--cache", type=Path, default=ROOT / ".cache" / "ranking")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    config = load(DATA / "ranking_sources.json")
    snapshots = []
    for source in config["sources"]:
        entries, total = fetch(source, args.cache, args.offline)
        snapshots.append({**{k: source[k] for k in ("id", "url", "signal", "description")},
                          "observed": len(entries), "reported_total": total, "entries": entries})
    identifiers = matching_ids(load(DATA / "rights_review.json"), config["aliases"])
    priority, total = aggregate(snapshots, identifiers, args.limit)
    summaries = [{k: v for k, v in snapshot.items() if k != "entries"} for snapshot in snapshots]
    write(args.output, encode({"territory": "RU", "method": "weighted_reciprocal_rank",
                               "coverage": "Доступные открытые наблюдения российских сервисов",
                               "found": total, "sources": summaries, "priority": priority}))
    print(f"Уникальных записей: {total}; в списке: {len(priority)}")


if __name__ == "__main__":
    main()
