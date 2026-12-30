"""Verify release files and stage a local package. This command has no network operations."""
import argparse
import json
from pathlib import Path
from urllib.parse import unquote, urlparse
from zipfile import ZIP_DEFLATED, ZipFile

from build_catalog import ROOT, approved, decompress, digest, encode, load, schema, write

REPO = "samsara3000/relit-library"


def stage_release(build, tag, output, territory):
    catalog_path = build / "catalog.json"
    catalog = load(catalog_path)
    schema("catalog", catalog)
    if not catalog:
        raise ValueError("Пустой каталог")
    technical = {row["edition_id"]: row for row in load(build / "technical_review.json")}
    if any(row["technical_status"] == "FAILED" for row in technical.values()):
        raise ValueError("Сборка содержит ошибки; сначала выполните её повторно")
    reviews = {}
    for language in {row["language"] for row in catalog}:
        directory = ROOT / "data" / language
        reviews.update({row["edition_id"]: row for row in load(directory / "rights_review.json")})
        language_path = build / f"catalog_{language}.json"
        if load(language_path) != [row for row in catalog if row["language"] == language]:
            raise ValueError(f"Языковой каталог не совпадает с общим: {language}")
    assets = {path.name: path for path in (build / "assets").glob("part-*/*.json.zst")}
    files = {f"{tag}/catalog.json": catalog_path}
    for path in build.glob("catalog_*.json"):
        files[f"{tag}/{path.name}"] = path
    files[f"{tag}/NOTICE.md"] = ROOT / "NOTICE.md"
    editions = set()
    for row in catalog:
        ident = row["edition_id"]
        url = urlparse(row["download_url"])
        name = Path(unquote(url.path)).name
        asset = assets[name]
        part = asset.parent.name
        asset_tag = tag if part == "part-001" else f"{tag}-{part}"
        if url.scheme != "https" or url.netloc != "github.com" or url.path != f"/{REPO}/releases/download/{asset_tag}/{name}" or url.query or url.fragment:
            raise ValueError(f"Некорректная версия URL: {ident}")
        if ident in editions or not approved(reviews.get(ident, {}), row, territory):
            raise ValueError(f"Редакция без допуска или дубликат: {ident}")
        editions.add(ident)
        if technical.get(ident, {}).get("technical_status") != "PASSED":
            raise ValueError(f"Редакция без технического допуска: {ident}")
        packed = asset.read_bytes()
        raw = decompress(packed)
        if (len(packed), len(raw), digest(packed), digest(raw)) != (
            row["compressed_size"], row["uncompressed_size"], row["sha256"], reviews[ident]["book_sha256"]
        ):
            raise ValueError(f"Хеш или размер не совпадает: {ident}")
        book = json.loads(raw.decode("utf-8"))
        schema("book", book)
        if any(book[key] != row[key] for key in ("work_id", "edition_id", "language", "title", "author", "translator")):
            raise ValueError(f"Метаданные книги не совпадают с каталогом: {ident}")
        files[f"{asset_tag}/{name}"] = asset
    manifests = {}
    for dest, path in sorted(files.items()):
        group, name = dest.split("/", 1)
        manifests.setdefault(group, []).append({"name": name, "bytes": path.stat().st_size, "sha256": digest(path.read_bytes())})
    if any(len(entries) > 1000 for entries in manifests.values()):
        raise ValueError("Слишком много вложений GitHub Releases")
    output.mkdir(parents=True, exist_ok=True)
    package = output / f"{tag}-release.zip"
    temporary = package.with_suffix(".part")
    with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
        for dest, path in sorted(files.items()):
            archive.write(path, dest)
    with ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise ValueError("Повреждён архив релиза")
    temporary.replace(package)
    write(output / f"{tag}-manifest.json", encode({"territory": territory, "latest_tag": tag, "groups": manifests}))
    return package


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--build", type=Path, default=ROOT / "dist")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "release")
    parser.add_argument("--territory", default="RU")
    args = parser.parse_args()
    from build_catalog import IDENTIFIER
    if not IDENTIFIER.fullmatch(args.tag):
        parser.error("Неверный тег релиза")
    print(stage_release(args.build, args.tag, args.output, args.territory))


if __name__ == "__main__":
    main()
