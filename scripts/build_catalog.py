"""Build the Relit catalog and individual book assets from reviewed editions."""
import argparse
import hashlib
from urllib.parse import unquote, urlparse
from posixpath import dirname, join, normpath
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from html import escape
from zipfile import BadZipFile, ZipFile
from jsonschema.exceptions import ValidationError

from jsonschema import validate
from lxml import etree

ROOT = Path(__file__).resolve().parents[1]
PARSER = etree.XMLParser(resolve_entities=False, no_network=True)
FORMATS = {"epub", "fb2", "html", "txt"}
INLINE = {"i", "em", "b", "strong", "sup", "sub", "small", "br"}
FB2_TAGS = {"emphasis": "em", "title": "h2", "subtitle": "h3", "cite": "blockquote",
            "epigraph": "blockquote", "poem": "div", "stanza": "div", "v": "p",
            "text-author": "p", "empty-line": "br"}
BLOCK = {"p", "h2", "h3", "h4", "h5", "div", "blockquote", "pre", "li", "ul", "ol"}
DROP = {"script", "style", "img", "figure", "table", "nav", "link", "meta", "audio", "video"}
IDENTIFIER = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
RELEASE_LIMIT = 990
MAX_ASSET = 2_000_000_000


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()


def digest(payload):
    return hashlib.sha256(payload).hexdigest()


def write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(payload)
        temporary = handle.name
    os.replace(temporary, path)


def schema(name, data):
    validate(data, load(ROOT / "schemas" / f"{name}.schema.json"))


def compress(data):
    return subprocess.check_output(["zstd", "-q", "-19", "-c"], input=data)


def decompress(data):
    return subprocess.check_output(["zstd", "-q", "-d", "-c"], input=data)


def download(entry, directory, offline):
    key = entry["key"]
    kind = entry["source_format"]
    if not IDENTIFIER.fullmatch(key) or kind not in FORMATS:
        raise ValueError(f"Недопустимый ключ источника: {key}")
    path = directory / f"{key}.{kind}"
    if path.exists():
        return path
    if offline:
        raise ValueError(f"Нет кеша {path.name}")
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, suffix=".part", delete=False) as handle:
        temporary = Path(handle.name)
    time.sleep(2)
    try:
        subprocess.run(
            ["curl", "--fail", "--silent", "--show-error", "--location",
             "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
             "--max-time", "180", "--max-filesize", "60000000",
             "--user-agent", "RelitLibrary/1.0 (https://github.com/samsara3000/relit-library)",
             "--output", str(temporary), entry["download_url"]],
            check=True,
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def local(node):
    return etree.QName(node).localname.lower() if isinstance(node.tag, str) else ""


def has_class(node, name):
    return name in node.get("class", "").split()


def transform(node, notes, fb2=False):
    tag = local(node)
    if (
        not tag or tag in DROP or re.match(r"^(primecania|oglavlenie)(?:_|$)", node.get("id", "").lower())
        or has_class(node, "mw-references") or has_class(node, "references-small")
        or has_class(node, "mw-cite-backlink")
    ):
        return ""
    if fb2 and tag == "a" and node.get("type") == "note":
        target = node.get("{http://www.w3.org/1999/xlink}href", "").lstrip("#")
        note = notes.get(target)
        return f'<sup data-note="{note}">[{note}]</sup>' if note else ""
    if has_class(node, "mw-ref") or has_class(node, "reference"):
        target = next((a.get("href", "").split("#")[-1] for a in node.iter() if local(a) == "a"), "")
        note = notes.get(target)
        return f'<sup data-note="{note}">[{note}]</sup>' if note else ""
    if fb2 and tag == "title":
        return f'<h2>{escape(" ".join("".join(node.itertext()).split()))}</h2>'
    verse = fb2 and tag in {"poem", "stanza"}
    if fb2:
        tag = FB2_TAGS.get(tag, tag)
    contents = escape(node.text or "") + "".join(
        transform(child, notes, fb2=fb2) + escape(child.tail or "") for child in node
    )
    if tag == "br":
        return "<br/>"
    if tag == "span" and re.search(r"font-style\s*:\s*italic", node.get("style", ""), re.I):
        tag = "em"
    if tag in INLINE or tag in BLOCK:
        if tag == "div" and (has_class(node, "header3") or has_class(node, "header2")):
            tag = "h3"
        decoration = ' class="verse"' if tag in {"p", "div"} and (verse or has_class(node, "poem") or has_class(node, "verse")) else ""
        return f"<{tag}{decoration}>{contents}</{tag}>" if contents.strip() else ""
    return contents


def parse_html(data, rule):
    if rule.get("source_format") == "html":
        from lxml import html
        doc = html.fromstring(data.decode("utf-8"))
    else:
        doc = etree.fromstring(data, PARSER)
    title = doc.xpath('string(//*[local-name()="title"])').strip()
    for item in doc.xpath(rule.get("heading_xpath", "/*[false()]")):
        item.tag = "h2"
    for item in doc.xpath(rule.get("remove_xpath", "/*[false()]")):
        previous = item.getprevious()
        if previous is not None:
            previous.tail = (previous.tail or "") + (item.tail or "")
        else:
            parent = item.getparent()
            parent.text = (parent.text or "") + (item.tail or "")
        item.getparent().remove(item)
    roots = doc.xpath(rule["xpath"])
    if not roots:
        raise ValueError(f"Раздел не найден: {title}")
    approved_notes = {}
    note_text = []
    for element in doc.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," reference-text ")]'):
        text = " ".join("".join(element.itertext()).split())
        note_policy = rule.get("notes")
        keep = (
            note_policy == "historical-edition"
            or (note_policy == "tolstoy-jubilee" and not re.fullmatch(r"\[.*\][* .]*", text))
            or text in rule.get("author_notes", [])
        )
        if keep:
            target = next((e.get("id") for e in element.iterancestors() if local(e) == "li"), None)
            if target:
                note_text.append(text)
                approved_notes[target] = len(note_text)
    return {"title": rule.get("chapter_title", title), "html": "".join(transform(e, approved_notes) for e in roots), "notes": note_text}


def parse_fb2(doc, entry):
    note_text = {
        section.get("id"): " ".join("".join(section.itertext()).split())
        for section in doc.xpath('//*[local-name()="body"][@name="notes"]/*[local-name()="section"][@id]')
    }
    chapters = []
    for section in doc.xpath('//*[local-name()="body"][not(@name)]/*[local-name()="section"]'):
        title = " ".join(section.xpath('string(./*[local-name()="title"])').split())
        ids = {}
        for link in section.xpath('.//*[local-name()="a"][@type="note"]'):
            target = link.get("{http://www.w3.org/1999/xlink}href", "").lstrip("#")
            if target not in note_text:
                raise ValueError(f"Ссылка FB2 на отсутствующую сноску: {target}")
            if entry.get("notes") == "historical-edition" or note_text[target] in entry.get("author_notes", []):
                if target not in ids:
                    ids[target] = len(ids) + 1
        chapters.append({"title": title, "html": transform(section, ids, fb2=True),
                         "notes": [note_text[target] for target in ids]})
    return chapters


def parse_source(path, entry):
    if entry["source_format"] == "epub":
        with ZipFile(path) as book:
            spine = []
            container = etree.fromstring(book.read("META-INF/container.xml"), PARSER)
            package = container.xpath('//*[local-name()="rootfile"]/@full-path')[0]
            opf = etree.fromstring(book.read(package), PARSER)
            items = {x.get("id"): x.get("href") for x in opf.xpath('//*[local-name()="manifest"]/*')}
            for item in opf.xpath('//*[local-name()="spine"]/*'):
                member = normpath(join(dirname(package), unquote(items[item.get("idref")])))
                if not re.search(entry["members"], member):
                    continue
                if member in spine:
                    if Path(member).name in entry.get("known_duplicate_members", []):
                        continue
                    raise ValueError(f"Дублирован раздел EPUB: {member}")
                spine.append(member)
            if len(spine) != entry["section_count"]:
                raise ValueError(f"Ожидалось разделов: {entry['section_count']}; обнаружено: {len(spine)}")
            if sum(book.getinfo(member).file_size for member in spine) > 80_000_000:
                raise ValueError("Слишком большой распакованный EPUB")
            chapters = [parse_html(book.read(member), entry.get("overrides", {}).get(Path(member).name, entry))
                        for member in spine]
    elif entry["source_format"] == "html":
        chapters = [parse_html(path.read_bytes(), entry)]
    elif entry["source_format"] == "fb2":
        doc = etree.fromstring(path.read_bytes(), PARSER)
        chapters = parse_fb2(doc, entry)
    else:
        text = path.read_text(encoding="utf-8")
        chapters = [{"title": "", "html": "".join("<p>" + "<br/>".join(map(escape, p.splitlines())) + "</p>" for p in text.split("\n\n") if p.strip()), "notes": []}]
    if entry.get("prepend_html"):
        chapters[0]["html"] = entry["prepend_html"] + chapters[0]["html"]
    if entry.get("split_headings"):
        chapters = [part for chapter in chapters for part in split_headings(chapter)]
    return {
        "format_version": 1,
        **{k: entry[k] for k in ("work_id", "edition_id", "title", "author", "language", "translator")},
        "attribution": {
            "source": entry["source_url"],
            "transcription_license": "CC-BY-SA-4.0",
            "changes": "Структурирование и удаление служебных элементов электронной редакции",
        },
        "chapters": chapters,
    }


def split_headings(chapter):
    """Split continuous volumes while keeping verse containers and inline notes intact."""
    fragment = etree.fromstring(f'<div>{chapter["html"]}</div>'.encode(), PARSER)

    def flow(element):
        if element.text and element.text.strip():
            yield "", escape(element.text)
        for node in element:
            if node.tag == "div" and not node.attrib:
                yield from flow(node)
            else:
                heading = "".join(node.itertext()).strip() if node.tag in {"h2", "h3"} else ""
                yield heading, etree.tostring(node, encoding="unicode", with_tail=False)
            if node.tail and node.tail.strip():
                yield "", escape(node.tail)

    parts = []
    title = chapter["title"]
    elements = []
    for heading, markup in flow(fragment):
        if heading and elements and len(" ".join(plain("".join(elements)).split())) >= 35:
            parts.append((title, "".join(elements)))
            elements = []
        if heading:
            title = heading
        elements.append(markup)
    if elements:
        parts.append((title, "".join(elements)))
    result = []
    for title, markup in parts:
        if result and len(" ".join(plain(markup).split())) < 35:
            result[-1][1] += markup
        else:
            result.append([title, markup])
    output = []
    for title, markup in result:
        original = list(dict.fromkeys(int(n) for n in re.findall(r'data-note="(\d+)"', markup)))
        mapping = {old: new for new, old in enumerate(original, 1)}
        markup = re.sub(r'data-note="(\d+)">\[\d+\]', lambda m: f'data-note="{mapping[int(m[1])]}">[{mapping[int(m[1])]}]', markup)
        output.append({"title": title, "html": markup, "notes": [chapter["notes"][n - 1] for n in original]})
    return output


def plain(fragment):
    return " ".join(etree.fromstring(f"<div>{fragment}</div>".encode(), PARSER).itertext())


def check_book(book, entry):
    schema("book", book)
    if entry.get("chapter_count") is not None and len(book["chapters"]) != entry["chapter_count"]:
        raise ValueError("Неверное количество разделов")
    texts = [" ".join(plain(chapter["html"]).split()) for chapter in book["chapters"]]
    if min(map(len, texts)) < 30:
        raise ValueError("Обнаружен пустой раздел")
    if len(texts) != len(set(texts)):
        raise ValueError("Обнаружены дубликаты разделов")
    if sum(map(len, texts)) < entry["min_chars"]:
        raise ValueError("Объём текста ниже порога полноты")
    if any(re.search(r"править\s*\|\s*править код|политика конфиденциальности|это произведение перешло в общественное достояние", text, re.I) for text in texts):
        raise ValueError("Обнаружены элементы сайта")
    for chapter in book["chapters"]:
        markers = {int(n) for n in re.findall(r'data-note="(\d+)"', chapter["html"])}
        if markers != set(range(1, len(chapter["notes"]) + 1)):
            raise ValueError("Разорвана связь с авторской сноской")
    return sum(map(len, texts))


def approved(rights, entry, territory):
    return (
        rights.get("status") == "APPROVED" and rights.get("edition_id") == entry["edition_id"]
        and rights.get("commercial_use") is True and territory in rights.get("territories", [])
        and rights.get("redistribution") is True and bool(rights.get("evidence"))
        and bool(re.fullmatch(r"[a-f0-9]{64}", rights.get("book_sha256", "")))
    )


def packing_benchmark(book, original, payload, packed):
    chapters = book["chapters"]
    header = f'{book["title"]} — {book["author"]}'
    html_chapters = (
        f'<section><h2>{escape(c["title"])}</h2>{c["html"]}'
        + ("<ol>" + "".join(f"<li>{escape(note)}</li>" for note in c["notes"]) + "</ol>" if c["notes"] else "")
        + "</section>" for c in chapters
    )
    html = (f"<article><h1>{escape(header)}</h1>" + "".join(html_chapters) + "</article>").encode()
    txt = (header + "\n\n" + "\n\n".join(
        "\n".join([c["title"], plain(c["html"]), *c["notes"]]) for c in chapters
    )).encode()
    epub = original.read_bytes()
    options = [
        ("txt-zstd", compress(txt), txt, decompress),
        ("json-zstd", packed, payload, decompress),
        ("html-zstd", compress(html), html, decompress),
    ]
    rows = []
    from statistics import median
    for name, blob, raw, decoder in options:
        times = []
        for _ in range(5):
            start = time.perf_counter_ns()
            if decoder(blob) != raw:
                raise ValueError("Ошибка бенчмарка")
            times.append((time.perf_counter_ns() - start) / 1e6)
        rows.append({"format": name, "bytes": len(blob), "raw_bytes": len(raw), "decode_ms": round(median(times), 3)})
    times = []
    for _ in range(5):
        start = time.perf_counter_ns()
        from io import BytesIO
        with ZipFile(BytesIO(epub)) as archive:
            for name in archive.namelist():
                if name.endswith((".html", ".xhtml")):
                    archive.read(name)
        times.append((time.perf_counter_ns() - start) / 1e6)
    return rows + [{"format": "epub", "bytes": len(epub), "decode_ms": round(median(times), 3)}]


def build(args):
    if urlparse(args.asset_base).scheme != "https" or not urlparse(args.asset_base).netloc:
        raise ValueError("Укажите HTTPS-адрес immutable assets")
    combined = []
    diagnostics = []
    benchmark = {}
    stage = args.output / "assets"
    stage.mkdir(parents=True, exist_ok=True)
    for language_dir in sorted((ROOT / "data").iterdir()):
        if not (language_dir / "sources.json").exists():
            continue
        language = language_dir.name
        sources = load(language_dir / "sources.json")
        rights = {}
        for review in load(language_dir / "rights_review.json"):
            schema("rights", review)
            if review["edition_id"] in rights:
                raise ValueError(f'Повтор решения: {review["edition_id"]}')
            rights[review["edition_id"]] = review
        if len({entry["edition_id"] for entry in sources}) != len(sources):
            raise ValueError(f"Повтор редакции в {language}")
        ranking_path = args.popularity if language == "ru" and args.popularity else language_dir / "popularity.json"
        rankings = load(ranking_path)
        popularity = {row["work_id"]: row.get("rank") for row in rankings["priority"] if row.get("work_id")}
        catalog = []
        for entry in sources:
            decision = rights.get(entry["edition_id"], {})
            row = {"edition_id": entry["edition_id"], "rights_status": decision.get("status", "UNKNOWN"),
                   "technical_status": "SKIPPED", "downloaded": False, "converted": False}
            diagnostics.append(row)
            if not args.audit and not approved(decision, entry, args.territory):
                continue
            try:
                original = download(entry, args.cache / language, args.offline)
                row["downloaded"] = True
                book = parse_source(original, entry)
                chars = check_book(book, entry)
                payload = encode(book)
                checksum = digest(payload)
                row.update(technical_status="PASSED", book_sha256=checksum, chars=chars, chapters=len(book["chapters"]), converted=True)
                if args.audit:
                    continue
                if checksum != decision["book_sha256"]:
                    raise ValueError("Текст изменился после проверки прав и полноты")
                filename = f'{entry["edition_id"]}-v{entry["version"]}-{checksum[:12]}.json.zst'
                asset_shard = 1 + (len(combined) + len(catalog)) // RELEASE_LIMIT
                asset = stage / f"part-{asset_shard:03d}" / filename
                packed = asset.read_bytes() if asset.is_file() else compress(payload)
                if len(packed) >= MAX_ASSET or decompress(packed) != payload:
                    raise ValueError("Не пройдена проверка сжатого файла")
                if args.benchmark and original.suffix == ".epub":
                    benchmark[entry["edition_id"]] = packing_benchmark(book, original, payload, packed)
                if not asset.exists():
                    write(asset, packed)
                url = f"{args.asset_base.rstrip('/')}{'-part-' + str(asset_shard).zfill(3) if asset_shard > 1 else ''}/{filename}"
                catalog.append({
                    **{k: entry[k] for k in ("work_id", "edition_id", "title", "author", "language", "translator", "genres", "version")},
                    "description": entry.get("description", ""), "popularity_rank": popularity.get(entry["work_id"]),
                    "format": "relit-json-zstd", "format_version": 1, "download_url": url,
                    "compressed_size": len(packed), "uncompressed_size": len(payload), "sha256": digest(packed),
                    "cover_url": None, "rights_status": "APPROVED", "publish_approved": True,
                })
            except (ValueError, KeyError, IndexError, AssertionError, OSError, BadZipFile,
                    ValidationError, subprocess.SubprocessError, etree.XMLSyntaxError) as error:
                logging.error("%s — %s", entry["edition_id"], error)
                row.update(technical_status="FAILED", error=str(error))
        catalog.sort(key=lambda r: (r["popularity_rank"] is None, r["popularity_rank"] or 0, r["title"]))
        combined.extend(catalog)
        if not args.audit:
            schema("catalog", catalog)
            write(args.output / f"catalog_{language}.json", encode(catalog))
    if not args.audit:
        schema("catalog", combined)
        write(args.output / "catalog.json", encode(combined))
    write(args.output / "technical_review.json", encode(diagnostics))
    if benchmark:
        write(args.output / "benchmark.json", encode(benchmark))
    logging.info("Готово к публикации: %s книг, %s байт", len(combined), sum(r["compressed_size"] for r in combined))
    return any(row["technical_status"] == "FAILED" for row in diagnostics)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--asset-base", required=True, help="Адрес версионного релиза или префикса R2")
    parser.add_argument("--territory", default="RU")
    parser.add_argument("--output", type=Path, default=ROOT / "dist")
    parser.add_argument("--cache", type=Path, default=ROOT / ".cache")
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--popularity", type=Path, help="Снимок обновлённого рейтинга RU")
    parser.add_argument("--audit", action="store_true", help="Провести технический аудит источников без файлов публикации")
    parser.add_argument("--benchmark", action="store_true")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    raise SystemExit(build(parser.parse_args()))


if __name__ == "__main__":
    main()
