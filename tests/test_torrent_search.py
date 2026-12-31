import unittest
from unittest.mock import patch, MagicMock

from bot.utils.torrent import (
    detect_audio_languages,
    detect_audio_languages_strict,
    extract_episode_hint,
    filter_and_rank_torrents,
    format_sources_footer,
    parse_torrent_query,
    resolve_movies,
    score_torrent_candidate,
    search_torrents_detailed,
    _SEARCH_TTL_CACHE,
)
from bot.handlers.search import (
    SEARCH_CACHE,
    get_query_id,
    render_torrent_picker,
    render_torrent_view,
)


class TestTorrentSearchPrecision(unittest.TestCase):
    def setUp(self):
        _SEARCH_TTL_CACHE.clear()

    def test_parse_torrent_query_separates_title_year_language(self):
        r = parse_torrent_query("kiss 2025 tamil")
        self.assertEqual(r.title, "kiss")
        self.assertEqual(r.year, 2025)
        self.assertEqual(r.language, "tamil")

        r2 = parse_torrent_query("kiss tamil 2025")
        self.assertEqual(r2.title, "kiss")
        self.assertEqual(r2.year, 2025)
        self.assertEqual(r2.language, "tamil")

        # Must preserve language words inside actual movie titles
        r3 = parse_torrent_query("The English Patient")
        self.assertEqual(r3.title, "The English Patient")
        self.assertIsNone(r3.language)

    def test_episode_hint_detection(self):
        self.assertEqual(extract_episode_hint("Mirzapur S02E03 Hindi"), (2, 3))
        self.assertEqual(extract_episode_hint("Breaking Bad 1x05"), (1, 5))
        self.assertEqual(extract_episode_hint("Panchayat Season 3"), (3, 1))
        self.assertIsNone(extract_episode_hint("Kiss 2025 Tamil"))

    def test_strict_whole_word_language_detection(self):
        self.assertEqual(detect_audio_languages_strict("Stamp.of.Love.2025.Hotel.The.Thing"), [])
        self.assertEqual(detect_audio_languages_strict("Kiss.2025.1080p.Tamil.WEB-DL.mkv"), ["tamil"])
        self.assertEqual(detect_audio_languages_strict("Kiss.2025.1080p.TAM.AAC.mkv"), ["tamil"])
        # Bare MULTI/DUAL must NOT match Tamil
        self.assertEqual(detect_audio_languages_strict("Kiss.of.the.Spider.Woman.2025.MULTI.1080p"), [])
        self.assertEqual(detect_audio_languages("Kiss.of.the.Spider.Woman.2025.MULTI.1080p"), "Multi-Audio")

    def test_kiss_2025_tamil_rejects_bogus_packs_and_ranks_exact_first(self):
        raw_items = [
            {
                "title": "The Jackie Chan Collection (1976-1997) BDRip 1080p",
                "quality": "1080p", "size": "40 GB", "seeds": 120,
                "hash": "1" * 40, "magnet": "magnet:?xt=urn:btih:" + "1" * 40,
                "_raw_haystack": "The Jackie Chan Collection (1976-1997) BDRip 1080p",
            },
            {
                "title": "Pokémon Movies - Complete Collection (1998-2021)",
                "quality": "1080p", "size": "25 GB", "seeds": 80,
                "hash": "2" * 40, "magnet": "magnet:?xt=urn:btih:" + "2" * 40,
                "_raw_haystack": "Pokémon Movies - Complete Collection (1998-2021)",
            },
            {
                "title": "O Beijo da Mulher Aranha.2025.1080p.WEB-DL.DUAL.5.1",
                "quality": "1080p", "size": "3.1 GB", "seeds": 99,
                "hash": "3" * 40, "magnet": "magnet:?xt=urn:btih:" + "3" * 40,
                "_raw_haystack": "O Beijo da Mulher Aranha.2025.1080p.WEB-DL.DUAL.5.1",
            },
            {
                "title": "Kiss.of.the.Spider.Woman.2025.MULTI.1080p.WEB.DDP5.1",
                "quality": "1080p", "size": "2.9 GB", "seeds": 250,
                "hash": "4" * 40, "magnet": "magnet:?xt=urn:btih:" + "4" * 40,
                "_raw_haystack": "Kiss.of.the.Spider.Woman.2025.MULTI.1080p.WEB.DDP5.1",
            },
            {
                "title": "Kiss.2019.720p.Kannada.HDRip.mkv",
                "quality": "720p", "size": "1.2 GB", "seeds": 40,
                "hash": "5" * 40, "magnet": "magnet:?xt=urn:btih:" + "5" * 40,
                "_raw_haystack": "Kiss.2019.720p.Kannada.HDRip.mkv",
            },
            {
                "title": "Kiss.2025.1080p.Tamil.WEB-DL.x264.AAC.mkv",
                "quality": "1080p", "size": "2.4 GB", "seeds": 12,
                "hash": "6" * 40, "magnet": "magnet:?xt=urn:btih:" + "6" * 40,
                "_raw_haystack": "Kiss.2025.1080p.Tamil.WEB-DL.x264.AAC.mkv",
            },
        ]

        ranked, stats = filter_and_rank_torrents(
            raw_items, target_title="kiss", target_year=2025, requested_lang="tamil"
        )
        # Bogus packs & Kiss of the Spider Woman dropped; exact Kiss (2025) Tamil is #1
        self.assertGreaterEqual(stats["dropped_unrelated"], 4)
        self.assertEqual(ranked[0]["hash"], "6" * 40)
        self.assertEqual(ranked[0]["match_badge"], "✅ Exact")
        self.assertTrue(ranked[0]["has_requested_lang"])
        # No Portuguese/French MULTI/DUAL leak into results
        self.assertNotIn("3" * 40, [r["hash"] for r in ranked])
        self.assertNotIn("4" * 40, [r["hash"] for r in ranked])

    def test_honest_note_when_no_tamil_or_year_match(self):
        raw_items = [
            {
                "title": "Kiss.2019.1080p.Kannada.HDRip.mkv",
                "quality": "1080p", "size": "1.5 GB", "seeds": 5,
                "hash": "A" * 40, "magnet": "magnet:?xt=urn:btih:" + "A" * 40,
                "_raw_haystack": "Kiss.2019.1080p.Kannada.HDRip.mkv",
            }
        ]
        ranked, stats = filter_and_rank_torrents(
            raw_items, target_title="kiss", target_year=2025, requested_lang="tamil"
        )
        self.assertEqual(len(ranked), 1)
        self.assertIn("2025", stats["note"])
        self.assertIn("Tamil", stats["note"])

    def test_resolve_movies_prioritizes_exact_title_and_year(self):
        fake_cinemeta = [
            {"id": "tt30400277", "title": "Kiss of the Spider Woman", "original_title": "", "year": 2025, "language": None, "type": "movie", "poster": None, "source": "Cinemeta"},
            {"id": "tt27148214", "title": "Kiss", "original_title": "", "year": 2025, "language": None, "type": "movie", "poster": None, "source": "Cinemeta"},
        ]
        with patch("bot.utils.torrent._search_cinemeta", return_value=fake_cinemeta), \
             patch("bot.utils.torrent._search_imdb_suggestions", return_value=[]), \
             patch("bot.utils.torrent._search_tmdb_sync", return_value=[]):
            matches = resolve_movies("kiss", 2025, "tamil", limit=6)
        self.assertEqual(matches[0]["id"], "tt27148214")
        self.assertEqual(matches[0]["title"], "Kiss")

    def test_search_torrents_detailed_skips_yts_for_tamil_and_caches(self):
        with patch("bot.utils.torrent.resolve_movies", return_value=[{"id": "tt27148214", "title": "Kiss", "year": 2025, "type": "movie"}]), \
             patch("bot.utils.torrent.search_torrentio", return_value=[]), \
             patch("bot.utils.torrent._fetch_apibay", return_value=[]) as mock_apibay, \
             patch("bot.utils.torrent._fetch_bitsearch", side_effect=__import__("requests").Timeout("slow")), \
             patch("bot.utils.torrent._fetch_yts", return_value=[]) as mock_yts:
            res1 = search_torrents_detailed("kiss 2025 tamil")
            res2 = search_torrents_detailed("kiss 2025 tamil")
        mock_yts.assert_not_called()
        # Apibay should receive Tamil query variants
        called_queries = mock_apibay.call_args[0][0]
        self.assertIn("kiss 2025 tamil", called_queries)
        self.assertIn("kiss tamil", called_queries)
        self.assertEqual(res1["sources"]["BitSearch"], "timeout")
        self.assertIs(res1, res2)  # Served from TTL cache

    def test_picker_and_no_results_callbacks_fit_telegram_limit(self):
        qid = get_query_id("kiss 2025 tamil")
        p1 = get_query_id("pick|kiss 2025 tamil|tt27148214")
        p2 = get_query_id("pick|kiss 2025 tamil|tt30400277")
        SEARCH_CACHE[qid] = {
            "query": "kiss 2025 tamil",
            "clean_title": "kiss (2025) • Tamil",
            "target_year": 2025,
            "requested_lang": "tamil",
            "candidates": [
                {"id": "tt27148214", "title": "Kiss", "year": 2025, "language": "tamil", "type": "movie", "source": "Cinemeta", "pick_qid": p1},
                {"id": "tt30400277", "title": "Kiss of the Spider Woman", "year": 2025, "language": None, "type": "movie", "source": "Cinemeta", "pick_qid": p2},
            ],
            "vault_results": [],
            "torrent_results": [],
            "sources": {"Torrentio": "ok (0)", "BitSearch": "timeout"},
            "dropped_unrelated": 5,
            "elapsed_s": 2.4,
        }
        text, markup = render_torrent_picker(qid)
        self.assertIn("Kiss", text)
        self.assertIn("Kiss of the Spider Woman", text)
        for row in markup.inline_keyboard:
            for btn in row:
                self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

        no_text, no_markup = render_torrent_view(qid, page=0)
        self.assertIn("No matching torrent releases", no_text)
        self.assertIn("BitSearch ⏱", no_text)
        no_cbs = [b.callback_data for r in no_markup.inline_keyboard for b in r]
        self.assertTrue(any(c.startswith("tbroad_yr_") for c in no_cbs))
        self.assertTrue(any(c.startswith("tbroad_lg_") for c in no_cbs))
        for cb in no_cbs:
            self.assertLessEqual(len(cb.encode("utf-8")), 64)

    def test_format_sources_footer(self):
        footer = format_sources_footer({"Torrentio": "ok (2)", "BitSearch": "timeout"}, elapsed_s=3.1, dropped=5)
        self.assertIn("Torrentio (2)", footer)
        self.assertIn("BitSearch ⏱", footer)
        self.assertIn("5 unrelated hidden", footer)
        self.assertIn("3.1s", footer)

    def test_quality_lang_filters_and_dead_toggle(self):
        qid = get_query_id("filter_test_movie")
        SEARCH_CACHE[qid] = {
            "query": "Demo 2025 tamil",
            "clean_title": "Demo (2025)",
            "requested_lang": "tamil",
            "vault_results": [],
            "torrent_results": [
                {"title": "Demo.2025.1080p.Tamil.WEB-DL", "quality": "1080p", "languages": "Tamil", "size": "2 GB", "seeds": 20, "seed_badge": "⚡ 20 Seeds", "hash": "1" * 40},
                {"title": "Demo.2025.720p.English.WEB-DL", "quality": "720p", "languages": "English", "size": "1 GB", "seeds": 10, "seed_badge": "⚡ 10 Seeds", "hash": "2" * 40},
                {"title": "Demo.2025.2160p.Tamil.WEB-DL", "quality": "2160p (4K)", "languages": "Tamil", "size": "6 GB", "seeds": 0, "seed_badge": "❌ 0 Seeds (Dead)", "hash": "3" * 40},
            ],
            "tor_quality_filter": None,
            "tor_lang_filter": None,
            "tor_show_dead": False,
            "torrent_page": 0,
        }
        # Default hides 0-seed dead torrent, shows 2 alive, renders quality/lang/dead buttons
        text, markup = render_torrent_view(qid, page=0)
        self.assertIn("Hiding 1 dead", text)
        self.assertIn("Demo.2025.1080p.Tamil", text)
        self.assertIn("Demo.2025.720p.English", text)
        self.assertNotIn("Demo.2025.2160p.Tamil", text)
        cbs = [b.callback_data for r in markup.inline_keyboard for b in r]
        self.assertIn(f"tfq_1080_{qid}", cbs)
        self.assertIn(f"tfq_720_{qid}", cbs)
        self.assertIn(f"tfl_tamil_{qid}", cbs)
        self.assertIn(f"tfd_{qid}", cbs)
        for cb in cbs:
            self.assertLessEqual(len(cb.encode("utf-8")), 64)

        # Toggle Show dead -> reveals 4K 0-seed release
        SEARCH_CACHE[qid]["tor_show_dead"] = True
        text2, markup2 = render_torrent_view(qid, page=0)
        self.assertIn("Demo.2025.2160p.Tamil", text2)
        labels2 = [b.text for r in markup2.inline_keyboard for b in r]
        self.assertIn("Hide dead (1)", labels2)

        # Filter to Tamil only + 1080p
        SEARCH_CACHE[qid]["tor_lang_filter"] = "tamil"
        SEARCH_CACHE[qid]["tor_quality_filter"] = "1080"
        text3, _ = render_torrent_view(qid, page=0)
        self.assertIn("Demo.2025.1080p.Tamil", text3)
        self.assertNotIn("Demo.2025.720p.English", text3)
        self.assertNotIn("Demo.2025.2160p.Tamil", text3)

    def test_all_dead_releases_still_shown_with_warning(self):
        qid = get_query_id("all_dead_movie")
        SEARCH_CACHE[qid] = {
            "query": "Old 2010",
            "clean_title": "Old (2010)",
            "vault_results": [],
            "torrent_results": [
                {"title": "Old.2010.720p.mkv", "quality": "720p", "languages": "English", "size": "1 GB", "seeds": 0, "seed_badge": "❌ 0 Seeds (Dead)", "hash": "9" * 40},
            ],
            "tor_show_dead": False,
            "torrent_page": 0,
        }
        text, _ = render_torrent_view(qid, page=0)
        self.assertIn("All matching releases currently show 0 seeds", text)
        self.assertIn("Old.2010.720p.mkv", text)

    def test_document_filters_do_not_shadow_each_other(self):
        import asyncio
        from bot.handlers.leech import _is_torrent_document
        from bot.handlers.watch import _is_subtitle_document

        def fake_msg(file_name, mime_type=""):
            m = MagicMock()
            m.document = MagicMock()
            m.document.file_name = file_name
            m.document.mime_type = mime_type
            return m

        async def check():
            tor_msg = fake_msg("Movie.torrent", "application/x-bittorrent")
            srt_msg = fake_msg("Movie.ta.srt", "text/plain")
            vtt_msg = fake_msg("Movie.en.vtt", "text/vtt")
            mkv_msg = fake_msg("Movie.mkv", "video/x-matroska")

            self.assertTrue(await _is_torrent_document(None, None, tor_msg))
            self.assertFalse(await _is_subtitle_document(None, None, tor_msg))

            self.assertFalse(await _is_torrent_document(None, None, srt_msg))
            self.assertTrue(await _is_subtitle_document(None, None, srt_msg))

            self.assertFalse(await _is_torrent_document(None, None, vtt_msg))
            self.assertTrue(await _is_subtitle_document(None, None, vtt_msg))

            self.assertFalse(await _is_torrent_document(None, None, mkv_msg))
            self.assertFalse(await _is_subtitle_document(None, None, mkv_msg))

        asyncio.run(check())


if __name__ == "__main__":
    unittest.main()
