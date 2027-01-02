#!/usr/bin/env python3
"""Build the Relit 280-book static site payload from the supplied ZIP.

Usage: python3 scripts/build_site.py /path/to/Relit-download.zip
Run from the site root. `scripts/source_ids.json` keeps IDs compatible with
existing Relit installs; catalog sha256/size always describe the served FB2.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
from pathlib import PurePosixPath
import shutil
import tempfile
from urllib.parse import unquote, urlsplit
import zipfile

BASE_URL = "https://samsara3000.github.io/relit-library/"
CSV_MEMBER = "download/tables/Relit-280.csv"
BOOK_PREFIX = "download/collection280/"
REQUIRED = ["Название", "Автор / источник", "Раздел", "Ссылка на скачивание", "Файл в архиве"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", help="original Relit-download.zip")
    parser.add_argument("--base-url", default=BASE_URL)
    args = parser.parse_args()
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    base_url = args.base_url.rstrip("/") + "/"
    with open(os.path.join(root, "scripts", "source_ids.json"), encoding="utf-8") as f:
        id_doc = json.load(f)
    ids = id_doc.get("entries", [])
    by_path = {x["path"]: x["sha256"].lower() for x in ids}
    if len(ids) != 280 or len(by_path) != 280:
        raise SystemExit("source_ids.json must contain 280 unique source paths")

    with zipfile.ZipFile(args.archive) as z:
        names = set(z.namelist())
        if CSV_MEMBER not in names:
            raise SystemExit(f"missing {CSV_MEMBER}")
        rows = list(csv.DictReader(z.read(CSV_MEMBER).decode("utf-8-sig").splitlines(), delimiter=";"))
        if len(rows) != 280 or any(not all(row.get(k) for k in REQUIRED) for row in rows):
            raise SystemExit("expected 280 complete rows in Relit-280.csv")
        entries = []
        payloads = {}
        seen_titles, seen_ids, seen_paths = set(), set(), set()
        for row in rows:
            archive_rel = row["Файл в архиве"]
            rel = PurePosixPath(archive_rel)
            if rel.is_absolute() or ".." in rel.parts or rel.suffix.lower() != ".fb2":
                raise SystemExit(f"unsafe or non-FB2 path: {archive_rel}")
            member = BOOK_PREFIX + archive_rel
            if member not in names:
                raise SystemExit(f"missing archive member: {member}")
            data = z.read(member)
            served_sha = hashlib.sha256(data).hexdigest()
            if row.get("SHA-256 файла FB2", "").lower() != served_sha:
                raise SystemExit(f"CSV hash mismatch: {archive_rel}")
            source_url = unquote(urlsplit(row["Ссылка на скачивание"]).path)
            source_path = next((p for p in by_path if source_url.endswith("/" + p)), None)
            if source_path is None:
                raise SystemExit(f"no compatibility source path for {archive_rel}")
            id_sha = by_path[source_path]
            if len(id_sha) != 64 or any(ch not in "0123456789abcdef" for ch in id_sha):
                raise SystemExit(f"invalid source sha256 for {source_path}")
            book_id = "src_" + id_sha[:24]
            if book_id in seen_ids or source_path in seen_paths:
                raise SystemExit(f"duplicate book id or source path: {book_id}")
            seen_ids.add(book_id)
            seen_paths.add(source_path)
            title = row["Название"].strip()
            if title in seen_titles:
                raise SystemExit(f"duplicate title: {title}")
            seen_titles.add(title)
            entries.append({
                "id": book_id,
                "title": title,
                "author": row["Автор / источник"].strip(),
                "genre": row["Раздел"].strip(),
                "translator": row["Перевод / переложение"].strip(),
                "url": base_url + f"books/{book_id}.fb2",
                "size": len(data),
                "sha256": served_sha,
            })
            payloads[book_id] = data

    if len(payloads) != 280:
        raise SystemExit(f"expected 280 unique bodies, got {len(payloads)}")
    tmp_books = tempfile.mkdtemp(prefix=".books-build-", dir=root)
    try:
        for book_id, data in payloads.items():
            with open(os.path.join(tmp_books, book_id + ".fb2"), "wb") as f:
                f.write(data)
        target_books = os.path.join(root, "books")
        if os.path.isdir(target_books):
            shutil.rmtree(target_books)
        os.replace(tmp_books, target_books)
    except Exception:
        if os.path.isdir(tmp_books):
            shutil.rmtree(tmp_books)
        raise
    api_dir = os.path.join(root, "api", "v1")
    os.makedirs(api_dir, exist_ok=True)
    with open(os.path.join(api_dir, "catalog.json"), "w", encoding="utf-8", newline="\n") as f:
        json.dump({"schema": 1, "books": entries}, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Built {len(entries)} books; unique IDs, source mapping and FB2 hashes verified.")


if __name__ == "__main__":
    main()
