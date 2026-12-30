import json
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from build_catalog import approved, check_book, compress, decompress, load, parse_html, parse_source, schema
from discover_books import aggregate, matching_ids
from discover_wikisource import find_entries, source_key
from prepare_release import stage_release


class LibraryTests(unittest.TestCase):
    def entry(self):
        return {
            "work_id": "author-work", "edition_id": "author-work-ru-001", "title": "Произведение",
            "author": "Автор", "translator": None, "language": "ru", "section_count": 1,
            "min_chars": 25, "source_url": "https://example.org/source", "source_format": "epub",
            "members": r"part\.xhtml$", "xpath": '//*[local-name()="div"][@class="text"]',
            "split_headings": True, "notes": "tolstoy-jubilee",
        }

    def make_epub(self, path, repeated=False):
        references = (
            '<sup class="reference"><a href="#n1">1</a></sup>'
            '<sup class="reference"><a href="#n2">2</a></sup>'
        )
        with ZipFile(path, "w") as book:
            book.writestr("META-INF/container.xml", '<container><rootfile full-path="main.opf"/></container>')
            spine = '<itemref idref="a"/>' * (2 if repeated else 1)
            book.writestr("main.opf", '<package><manifest><item id="a" href="part.xhtml"/></manifest>'
                          f'<spine>{spine}</spine></package>')
            book.writestr("part.xhtml", '<html><head><title>Том</title></head><body><nav>Меню</nav>'
                          '<div class="text"><h2>Глава I</h2><p>Это <i>тестовый</i> абзац с сохранённой сноской.'
                          f'{references}</p><h2>Глава II</h2>'
                          '<div class="poem"><p>Первая строка<br/>Вторая строка</p></div></div>'
                          '<ol class="references"><li id="n1"><span class="reference-text">Авторская сноска.</span></li>'
                          '<li id="n2"><span class="reference-text">[Редакторская сноска.]</span></li></ol></body></html>')

    def test_epub_keeps_structure_and_author_note(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "book.epub"
            self.make_epub(path)
            entry = self.entry()
            book = parse_source(path, entry)
            self.assertGreater(check_book(book, entry), 60)
            first, second = book["chapters"]
            self.assertEqual(first["notes"], ["Авторская сноска."])
            self.assertIn("<i>тестовый</i>", first["html"])
            self.assertIn('data-note="1"', first["html"])
            self.assertNotIn("Меню", first["html"])
            self.assertIn('class="verse"', second["html"])
            self.assertIn("<br/>", second["html"])

    def test_unreviewed_duplicate_epub_spine_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "book.epub"
            self.make_epub(path, repeated=True)
            with self.assertRaisesRegex(ValueError, "Дублирован раздел"):
                parse_source(path, self.entry())

    def test_fb2_italic_and_poetry(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "book.fb2"
            path.write_text(
                '<FictionBook><body><section><title><p>Глава I</p></title>'
                '<p>Здесь <emphasis>сохраняется курсив</emphasis>.</p>'
                '<poem><stanza><v>Строка первая.</v><v>Строка вторая.</v></stanza></poem>'
                '</section></body></FictionBook>', encoding="utf-8"
            )
            entry = {**self.entry(), "source_format": "fb2", "split_headings": False}
            book = parse_source(path, entry)
            self.assertGreater(check_book(book, entry), 40)
            self.assertIn("<em>сохраняется курсив</em>", book["chapters"][0]["html"])
            self.assertIn('<p>Строка первая.</p><p>Строка вторая.</p>', book["chapters"][0]["html"])

    def test_edition_markup_preserves_text_after_line_number(self):
        source = b'<html><title>Title</title><body><div class="chapter">I</div><p>First <span class="linenum">100</span>second.</p></body></html>'
        rule = {"xpath": "//body/*", "heading_xpath": "//div[@class='chapter']",
                "remove_xpath": "//span[@class='linenum']"}
        chapter = parse_html(source, rule)
        self.assertEqual(chapter["html"], "<h2>I</h2><p>First second.</p>")

    def test_rights_gate(self):
        entry = self.entry()
        rights = {"edition_id": entry["edition_id"], "status": "APPROVED", "territories": ["RU"],
                  "redistribution": True, "commercial_use": True, "evidence": ["https://example.org"],
                  "book_sha256": "a" * 64}
        self.assertTrue(approved(rights, entry, "RU"))
        for revision in ({"commercial_use": False}, {"status": "CONDITIONAL"}, {"status": "REJECTED"},
                         {"status": "UNKNOWN"}, {"evidence": []}, {"book_sha256": ""}, {"territories": ["US"]}):
            self.assertFalse(approved({**rights, **revision}, entry, "RU"))

    def test_reciprocal_rank_prioritizes_reading(self):
        rows = [{"title": "Анна Каренина", "author": "Лев Толстой", "url": "https://example.org/1"},
                {"title": "Книга", "author": "Писатель", "url": "https://example.org/2"}]
        keys = matching_ids([{"title": "Анна Каренина", "author": "Лев Толстой", "work_id": "tolstoy-anna"}], [])
        ranking, count = aggregate([
            {"id": "ratings", "signal": "reader_ratings", "entries": list(reversed(rows))},
            {"id": "reading", "signal": "reported_reading", "entries": rows},
        ], keys, 2)
        self.assertEqual(count, 2)
        self.assertEqual(ranking[0]["work_id"], "tolstoy-anna")
        self.assertEqual(len(ranking[0]["observations"]), 2)

    def test_wikisource_queue_keeps_unreviewed_prose_only(self):
        page = """<div class="mw-parser-output"><h2>Проза</h2><h3>Повести</h3>
        <a href="/wiki/First" title="Первое (Автор)">Первое</a>
        <a href="/wiki/First/Глава" title="Первое/Глава (Автор)">Глава</a>
        <a href="/wiki/Second" title="Второе (Автор)">Второе</a>
        <a href="/wiki/Missing" class="new" title="Пропуск (Автор)">Пропуск</a>
        <h3>Письма</h3><a href="/wiki/Letter" title="Письмо (Автор)">Письмо</a></div>"""
        index = {"url": "https://ru.wikisource.org/wiki/Автор", "surname": "Автор",
                 "author": "Иван Автор", "death_year": 1890}
        known = {source_key("https://ru.wikisource.org/wiki/Second")}
        candidates = list(find_entries(page.encode(), index, set(), known))
        self.assertEqual([(r["title"], r["rights_status"]) for r in candidates], [("Первое", "UNKNOWN")])

    def test_zstd_round_trip(self):
        raw = json.dumps({"text": "абзац"}, ensure_ascii=False).encode("utf-8")
        self.assertEqual(decompress(compress(raw)), raw)

    def test_release_refuses_empty_catalog(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "catalog.json").write_text("[]")
            with self.assertRaisesRegex(ValueError, "Пустой каталог"):
                stage_release(root, "library-v1", root / "release", "RU")

    def test_review_schema_and_identity(self):
        directory = ROOT / "data" / "ru"
        reviews = load(directory / "rights_review.json")
        for review in reviews:
            schema("rights", review)
        ids = {review["edition_id"] for review in reviews}
        self.assertEqual(len(ids), len(reviews))
        self.assertTrue({row["edition_id"] for row in load(directory / "sources.json")} <= ids)


if __name__ == "__main__":
    unittest.main()
