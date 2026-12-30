"""Find Russian prose and plays for rights review using public Wikisource author indexes."""
import argparse
import json
import re
import subprocess
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

from lxml import html

from build_catalog import IDENTIFIER, ROOT, digest, load, write

DATA = ROOT / "data" / "ru"
WORKS = re.compile(r"роман|повест|рассказ|пьес|драматурги|комеди|сказк|юмореск|сборник|басни", re.I)
OTHER = re.compile(r"письма|эпистол|перевод|библиограф|литература о|дневник|примечани|ссылки|см\. также|не разобран", re.I)


def normalized(text):
    return " ".join(re.findall(r"\w+", text.casefold().replace("ё", "е")))


def source_key(url):
    path = unquote(urlparse(url).path)
    return path.replace("_", " ").casefold().replace("ё", "е")


def find_entries(payload, index, excluded, known_sources=()):
    page = html.fromstring(payload.decode("utf-8"))
    content = page.xpath('//div[contains(concat(" ",normalize-space(@class)," ")," mw-parser-output ")]')[0]
    suffix = f' ({index["surname"]})'
    headings = {}
    seen = set()
    for element in content.iter():
        tag = element.tag
        if tag in {"h2", "h3", "h4", "h5", "h6"}:
            level = int(tag[1])
            headings = {n: title for n, title in headings.items() if n < level}
            headings[level] = " ".join(element.text_content().split())
        if tag != "a" or "new" in element.get("class", "").split():
            continue
        heading_path = " / ".join(headings.values())
        if not WORKS.search(heading_path) or OTHER.search(heading_path):
            continue
        title = element.get("title", "")
        address = urlparse(element.get("href", ""))
        path = unquote(address.path).removeprefix("/wiki/")
        if address.netloc or address.query or address.fragment or not address.path.startswith("/wiki/"):
            continue
        if not title.endswith(suffix) or "/" in path or ":" in path.split("(", 1)[0]:
            continue
        title = title.removesuffix(suffix)
        identity = (normalized(index["surname"]), normalized(title))
        source_url = urljoin(index["url"], address.path)
        if identity in excluded or identity in seen or source_key(source_url) in known_sources:
            continue
        seen.add(identity)
        yield {
            "candidate_id": digest("|".join(identity).encode())[:20],
            "title": title, "author": index["author"], "author_death_year": index["death_year"],
            "bibliography_section": heading_path, "bibliography_url": index["url"],
            "source_url": source_url,
            "rights_status": "UNKNOWN",
        }


def collect(indexes, cache, offline, limit):
    grouped = defaultdict(deque)
    reviewed = load(DATA / "rights_review.json")
    known_sources = {source_key(row["source_url"]) for row in load(DATA / "sources.json")}
    excluded = {
        (normalized(row["author"]).split()[-1], normalized(row["title"])) for row in reviewed
    }
    for index in indexes:
        slug = index["id"]
        if not IDENTIFIER.fullmatch(slug):
            raise ValueError(f"Недопустимый идентификатор автора: {slug}")
        cached = cache / f"{slug}.html"
        if not offline:
            time.sleep(2)
            payload = subprocess.check_output([
                "curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
                "--max-time", "35", "--retry", "2",
                "--user-agent", "RelitLibrary/1.0 (https://github.com/samsara3000/relit-library)",
                index["url"],
            ])
            write(cached, payload)
        # Compare with the exact catalogue byline before using its short index qualifier.
        names = {normalized(index["author"]), *(normalized(n) for n in index.get("bylines", []))}
        index_exclusions = excluded | {
            (normalized(index["surname"]), normalized(row["title"]))
            for row in reviewed if normalized(row["author"]) in names
        }
        grouped[slug].extend(find_entries(cached.read_bytes(), index, index_exclusions, known_sources))
    total = sum(map(len, grouped.values()))
    result = []
    active = [queue for queue in grouped.values() if queue]
    while active and len(result) < limit:
        for queue in active:
            if len(result) == limit:
                break
            result.append(queue.popleft())
        active = [queue for queue in active if queue]
    return result, total


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=1000)
    parser.add_argument("--indexes", type=Path, default=DATA / "wikisource_indexes.json")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "wikisource_candidates.jsonl")
    parser.add_argument("--cache", type=Path, default=ROOT / ".cache" / "wikisource-indexes")
    parser.add_argument("--offline", action="store_true")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit должен быть положительным")
    indexes = load(args.indexes)
    rows, found = collect(indexes, args.cache, args.offline, args.limit)
    write(args.output, "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows).encode())
    print(f"Библиографии: {len(indexes)}. Найдено кандидатов: {found}. В очереди: {len(rows)}.")


if __name__ == "__main__":
    main()
