import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from bot.utils import library, tmdb
from bot.utils.titles import Reading, parse_file_name, parse_query, title_key
from bot.utils.tmdb import Film


def make_doc(file_name, **extra):
    """A vault record as save_file would create it."""
    parsed = parse_file_name(file_name)
    parsed.pop("is_episode")
    return {"_id": file_name, "unique_id": file_name, "file_id": "f", "file_name": file_name, **parsed, **extra}


class FakeDb:
    """Stands in for the MongoDB queries library search makes."""
    def __init__(self, docs):
        self.docs = docs

    async def find_files(self, query, limit=200):
        (name, wanted), = query.items()
        wanted = set(wanted["$in"]) if isinstance(wanted, dict) else {wanted}
        def values(doc):
            value = doc.get(name)
            return set(value) if isinstance(value, list) else {value}
        return [d for d in self.docs if values(d) & wanted]

    async def search_files(self, query, limit=15):
        return [d for d in self.docs if all(w.lower() in d["file_name"].lower() for w in query.split())]

    async def distinct_title_keys(self):
        return sorted({k for d in self.docs for k in d["title_keys"]})


class TestTitleParsing(unittest.TestCase):
    def test_title_year_language_in_any_order(self):
        expected = Reading("Sample Film", 2015, "tamil")
        for query in ("Sample Film 2015 tamil", "Sample Film tamil 2015", "Sample Film (2015) Tamil",
                      "Sample Film 2015 in tamil", "Sample Film 2015 tamil dubbed movie"):
            self.assertEqual(parse_query(query)[-1], expected, query)
        self.assertEqual(parse_query("Sample Film 2015")[-1], Reading("Sample Film", 2015))
        self.assertEqual(parse_query("Sample Film tamil")[-1], Reading("Sample Film", None, "tamil"))

    def test_language_and_year_words_inside_titles_are_kept(self):
        self.assertEqual(parse_query("The English Patient"), [Reading("The English Patient")])
        self.assertEqual(parse_query("Hindi Medium 2017")[-1], Reading("Hindi Medium", 2017))
        self.assertEqual(parse_query("Scary Movie 2000")[-1], Reading("Scary Movie", 2000))
        self.assertEqual(parse_query("1917"), [Reading("1917")])
        self.assertEqual(parse_query("Blade Runner 2049")[-1], Reading("Blade Runner 2049"))
        self.assertEqual(parse_query("Johnny English")[0], Reading("Johnny English"))

    def test_file_names(self):
        cases = {
            "Grand.Hotel.1932.mkv": ("Grand Hotel", 1932, []),
            "The.English.Patient.1996.1080p.mkv": ("The English Patient", 1996, []),
            "2012.2009.720p.mkv": ("2012", 2009, []),
            "1917.mkv": ("1917", None, []),
            "Sample Film (2015) [1080p - Tamil + Telugu].mkv": ("Sample Film", 2015, ["tamil", "telugu"]),
            "Sample.Film.1080p.tam.part01.mkv": ("Sample Film", None, ["tamil"]),
        }
        for name, expected in cases.items():
            parsed = parse_file_name(name)
            self.assertEqual((parsed["title"], parsed["year"], parsed["languages"]), expected, name)
        self.assertTrue(parse_file_name("My.Show.S01E02.1080p.mkv")["is_episode"])

    def test_title_key(self):
        self.assertEqual(title_key("Schindler’s List"), title_key("schindlers.list"))
        self.assertEqual(title_key("Amélie"), "amelie")
        self.assertEqual(title_key("ராமன் தேடிய சீதை"), "ராமன் தேடிய சீதை")


class TestLibrarySearch(unittest.IsolatedAsyncioTestCase):
    async def search(self, query, docs, films=None):
        """Runs a search. `films` maps a title key to the TMDB answer for it."""
        async def search_films(title, year=None):
            return (films or {}).get(title_key(title), [])
        with patch.object(library, "db", FakeDb(docs)), patch.object(tmdb, "search_films", search_films):
            return await library.search_library(query)

    def names(self, result):
        return [f["file_name"] for f in result.files]

    async def test_year_and_language_rank_results(self):
        docs = [
            make_doc("Sample.Film.2015.2160p.hindi.mkv"),
            make_doc("Sample.Film.2015.720p.tamil.mkv"),
            make_doc("Sample.Film.2015.1080p.tamil.mkv"),
            make_doc("Sample.Film.1980.1080p.tamil.mkv"),
        ]
        result = await self.search("sample film tamil 2015", docs)
        self.assertEqual(self.names(result), [
            "Sample.Film.2015.1080p.tamil.mkv", "Sample.Film.2015.720p.tamil.mkv", "Sample.Film.2015.2160p.hindi.mkv",
        ])
        self.assertIsNone(result.note)

    async def test_probed_audio_beats_file_name(self):
        docs = [make_doc("Sample.Film.2015.tamil.mkv", audio_languages=["hindi"]),
                make_doc("Sample.Film.2015.mkv", audio_languages=["tamil"])]
        result = await self.search("sample film tamil", docs)
        self.assertEqual(self.names(result)[0], "Sample.Film.2015.mkv")

    async def test_missing_year_or_language_is_explained(self):
        docs = [make_doc("Sample.Film.1980.hindi.mkv")]
        result = await self.search("sample film 2015 tamil", docs)
        self.assertEqual(len(result.files), 1)
        self.assertIn("No 2015 version", result.note)
        self.assertIn("Tamil", result.note)

    async def test_title_ending_in_a_language(self):
        docs = [make_doc("Johnny.English.2003.mkv"), make_doc("Johnny.1980.mkv")]
        for query in ("johnny english", "johnny english 2003"):
            self.assertEqual(self.names(await self.search(query, docs)), ["Johnny.English.2003.mkv"], query)

    async def test_real_film_missing_from_library_is_named(self):
        films = {"johnny english": [Film(1, "Johnny English", "Johnny English", 2003, "english", None)]}
        result = await self.search("johnny english", [make_doc("Johnny.1980.mkv")], films)
        self.assertEqual(self.names(result), ["Johnny.1980.mkv"])
        self.assertIn("“johnny english” is not in your library", result.note)

    async def test_alternative_title_through_tmdb(self):
        docs = [make_doc("Spirited.Away.2001.mkv", tmdb_id=129), make_doc("Other.2001.mkv", tmdb_id=5)]
        films = {"sen to chihiro": [Film(129, "Spirited Away", "千と千尋の神隠し", 2001, None, None)]}
        self.assertEqual(self.names(await self.search("sen to chihiro", docs, films)), ["Spirited.Away.2001.mkv"])

    async def test_misspelling_and_no_match(self):
        docs = [make_doc("Interstellar.2014.mkv")]
        result = await self.search("intersteller", docs)
        self.assertEqual(self.names(result), ["Interstellar.2014.mkv"])
        self.assertIn("closest", result.note)
        self.assertEqual((await self.search("zzzzqqq", docs)).files, [])

    async def test_short_title_ignores_matches_inside_words(self):
        docs = [make_doc("Leo.2023.mkv"), make_doc("Galileo.1975.mkv")]
        self.assertEqual(self.names(await self.search("leo", docs)), ["Leo.2023.mkv"])

    async def test_films_sharing_a_title(self):
        docs = [
            make_doc("Sample.2023.a.mkv", title_keys=["sample"], tmdb_id=1, original_language="tamil"),
            make_doc("Sample.2023.b.mkv", title_keys=["sample"], tmdb_id=2, original_language="malayalam"),
            make_doc("Sample.1980.mkv"),
        ]
        choices = library.films_to_choose_from(await self.search("sample", docs))
        self.assertEqual(sorted(f["year"] for f in choices), [1980, 2023, 2023])
        self.assertEqual(library.films_to_choose_from(await self.search("sample tamil", docs)), [])
        self.assertEqual(library.films_to_choose_from(await self.search("sample 2023", docs)), [])


class TestIdentifyFilm(unittest.IsolatedAsyncioTestCase):
    async def identify(self, answers, *args):
        async def search_films(title, year=None):
            return answers.get((title, year), [])
        with patch.object(tmdb, "search_films", search_films):
            return await tmdb.identify_film(*args)

    async def test_same_title_and_year_uses_audio_language(self):
        tamil = Film(1, "Sample", "Sample", 2023, "tamil", None)
        malayalam = Film(2, "Sample", "Sample", 2023, "malayalam", None)
        answers = {("Sample", 2023): [tamil, malayalam]}
        self.assertEqual(await self.identify(answers, "Sample", 2023, ["malayalam"]), (malayalam, True))
        self.assertEqual(await self.identify(answers, "Sample", 2023, []), (None, True))

    async def test_neighbouring_year_and_year_in_title(self):
        film = Film(1, "Sample", "Sample", 2016, "tamil", None)
        self.assertEqual((await self.identify({("Sample", None): [film]}, "Sample", 2015, []))[0], film)
        film = Film(2, "Wonder Woman 1984", "Wonder Woman 1984", 2020, "english", None)
        answers = {("Wonder Woman 1984", None): [film]}
        self.assertEqual((await self.identify(answers, "Wonder Woman", 1984, []))[0], film)

    async def test_unreachable_tmdb_is_retried_later(self):
        saved = AsyncMock()
        with patch.object(tmdb, "search_films", AsyncMock(return_value=None)), \
             patch.object(library, "probe_audio_languages", AsyncMock(return_value=None)), \
             patch.object(library, "db", MagicMock(set_file_details=saved)):
            self.assertFalse(await library.refresh_file(make_doc("Sample.2015.mkv")))
        self.assertNotIn("metadata_version", saved.await_args.args[1])


class TestVaultViews(unittest.TestCase):
    def test_picker_and_note(self):
        from bot.handlers import search
        files = [make_doc("Sample.2023.mkv"), make_doc("Sample.1980.mkv")]
        qid = search.cache_library_result("sample", library.LibraryResult("Sample", files=files, note="A note"))
        text, markup = search.render_film_picker(qid)
        choices = [row[0].callback_data for row in markup.inline_keyboard]
        self.assertEqual(len(choices), 3)
        self.assertTrue(all(len(c.encode()) <= 64 for c in choices))
        film_text, film_markup = search.render_vault_view(choices[0].split("_", 1)[1])
        self.assertIn("Sample.2023.mkv", film_text)
        self.assertNotIn("Sample.1980.mkv", film_text)
        self.assertIn(f"flb_{qid}", [b.callback_data for row in film_markup.inline_keyboard for b in row])
        self.assertIn("A note", search.render_vault_view(qid)[0])


if __name__ == "__main__":
    unittest.main()
