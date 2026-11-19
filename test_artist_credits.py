"""Offline tests of conservative artist-credit parsing and identity evidence."""

from dataclasses import FrozenInstanceError
import unittest

from artist_credits import artist_variants, candidate_identity, credit_info, normalize


class ArtistCreditTests(unittest.TestCase):
    def test_unicode_and_ampersand_normalization(self):
        self.assertEqual(normalize("Beyonc\u00e9 & STRA\u1e9eE / D\u00e9j\u00e0_vu"),
                         "beyonce and strasse deja vu")
        self.assertEqual(normalize("A and B"), normalize("A & B"))
        self.assertEqual(normalize(None), "")

    def test_unstructured_bands_are_never_split(self):
        for name in ("Earth, Wind & Fire", "Tyler, The Creator", "X & Ivy", "A and B", "A x B"):
            with self.subTest(name=name):
                info = credit_info({"artist": name})
                self.assertEqual(info.primary, (name,))
                self.assertFalse(info.structured)
                self.assertEqual(artist_variants({"artist": name}), [name])

    def test_explicit_feature_spellings(self):
        for marker in ("feat.", "feat", "ft.", "ft", "featuring", "FEAT."):
            info = credit_info({"artist": "Main " + marker + " Guest", "title": "Song"})
            self.assertEqual(info.primary, ("Main",))
            self.assertEqual(info.featured, ("Guest",))
            self.assertEqual(info.full, "Main " + marker + " Guest")
        self.assertEqual(credit_info({"artist": "  Main feat. Guest  "}).full,
                         "  Main feat. Guest  ")

    def test_structured_artists_preferred_and_features_excluded(self):
        info = credit_info({"artist": "A & B feat. C", "artists": ["A", "B", "C"]})
        self.assertTrue(info.structured)
        self.assertEqual(info.primary, ("A", "B"))
        self.assertEqual(info.featured, ("C",))
        self.assertEqual(info.full, "A & B feat. C")

    def test_structured_feature_list_and_absent_raw(self):
        info = credit_info({"artists": ["A", "Guest", "B"], "featured_artists": ["Guest"]})
        self.assertEqual(info.full, "A & B feat. Guest")
        self.assertEqual(info.primary, ("A", "B"))
        self.assertEqual(info.featured, ("Guest",))

    def test_structured_group_features_resolve_identities(self):
        info = credit_info({"artist": "A feat. B & C", "artists": ["A", "B", "C"]})
        self.assertEqual(info.primary, ("A",))
        self.assertEqual(info.featured, ("B", "C"))

    def test_invalid_credits_are_not_stringified(self):
        info = credit_info({"artist": {"name": "No"}, "artists": [None, {}, "A", ""],
                            "featured_artists": [None, {}], "title": None})
        self.assertEqual((info.full, info.primary, info.featured, info.title), ("A", ("A",), (), ""))
        self.assertEqual(credit_info({"artist": None, "artists": "A"}).primary, ())

    def test_credit_info_is_frozen(self):
        info = credit_info({"artist": "A"})
        with self.assertRaises(FrozenInstanceError):
            info.full = "B"

    def test_title_features_removed_but_named_mix_preserved(self):
        for title in ("Song (feat. Guest) (DJ Named Remix)",
                      "Song feat. Guest (DJ Named Remix)",
                      "Song [ft. Guest] (DJ Named Remix)"):
            info = credit_info({"artist": "A", "title": title})
            self.assertEqual(info.title, "Song (DJ Named Remix)")
            self.assertEqual(info.featured, ("Guest",))

    def test_ambiguous_mix_feature_group_is_retained(self):
        for title in ("Song (feat. Guest Remix)", "Song (DJ Remix feat. Guest)",
                      "Song feat. Guest Version"):
            self.assertEqual(credit_info({"artist": "A", "title": title}).title, title)

    def test_title_feature_identity_excluded_from_structured_primary(self):
        info = credit_info({"artist": "A & Guest", "artists": ["A", "Guest"],
                            "title": "Song (featuring Guest)"})
        self.assertEqual(info.primary, ("A",))
        self.assertEqual(info.title, "Song")

    def test_variant_order_bounds_and_dedupe(self):
        item = {"artist": "A & B & C & D", "artists": ["A", "B", "C", "D"]}
        expected = ["A", "B", "C", item["artist"]]
        self.assertEqual(artist_variants(item), expected)
        self.assertEqual(artist_variants(item, 99), expected)
        self.assertEqual(artist_variants(item, 2), expected[:2])
        self.assertEqual(artist_variants(item, 0), [])
        self.assertEqual(artist_variants({"artist": "Beyonc\u00e9", "artists": ["BEYONCE"]}), ["BEYONCE"])

    def test_variants_never_emit_featured_only_queries(self):
        self.assertEqual(artist_variants({"artist": "A feat. Guest"}), ["A", "A feat. Guest"])
        self.assertEqual(artist_variants({"artist": "Guest", "featured_artists": ["Guest"]}), [])

    def test_filename_prefix_and_track_number(self):
        info = credit_info({"artist": "A", "title": "Song"})
        for filename in ("01 - A - Song.flac", "01. A - Song.mp3", "01 A - Song.wav"):
            result = candidate_identity(info, filename, "Music/Album/" + filename)
            self.assertEqual((result.title, result.artist_ok, result.source), ("Song", True, "filename"))

    def test_structured_reordered_group_prefix(self):
        info = credit_info({"artist": "A & B", "artists": ["A", "B"], "title": "Song"})
        for prefix in ("B, A", "B & A", "B and A", "B x A", "A"):
            result = candidate_identity(info, prefix + " - Song.mp3", "")
            self.assertTrue(result.artist_ok, prefix)
            self.assertEqual(result.title, "Song")
        self.assertFalse(candidate_identity(info, "A & Stranger - Song.mp3", "").artist_ok)

    def test_band_whole_identity_before_group_comparison(self):
        info = credit_info({"artists": ["Earth, Wind & Fire", "B"]})
        for prefix in ("Earth, Wind & Fire", "B & Earth, Wind & Fire"):
            self.assertTrue(candidate_identity(info, prefix + " - Song.mp3", "").artist_ok)
        self.assertFalse(candidate_identity(info, "Earth - Song.mp3", "").artist_ok)

    def test_unstructured_band_cannot_be_reordered(self):
        info = credit_info({"artist": "X & Ivy"})
        self.assertTrue(candidate_identity(info, "X & Ivy - Song.mp3", "").artist_ok)
        self.assertFalse(candidate_identity(info, "Ivy & X - Song.mp3", "").artist_ok)

    def test_exact_folder_confirms_unprefixed_title(self):
        info = credit_info({"artist": "A"})
        result = candidate_identity(info, "02 Song.mp3", r"Music\A\Album\02 Song.mp3")
        self.assertEqual((result.title, result.artist_ok, result.source), ("Song", True, "folder"))

    def test_unknown_prefix_is_not_stripped_by_known_folder(self):
        result = candidate_identity(credit_info({"artist": "A"}), "Wrong - Song.mp3", "A/Album/Wrong - Song.mp3")
        self.assertEqual((result.title, result.artist_ok, result.source), ("Wrong - Song", True, "folder"))
        result = candidate_identity(credit_info({"artist": "A feat. Guest"}),
                                    "Wrong feat. Guest - Song.mp3", "A/Album/")
        self.assertEqual((result.title, result.artist_ok, result.source), ("Wrong - Song", True, "folder"))

    def test_primary_name_only_in_song_is_not_evidence(self):
        result = candidate_identity(credit_info({"artist": "A"}), "Song About A.mp3", "Music/Album/Song About A.mp3")
        self.assertFalse(result.artist_ok)
        self.assertEqual(result.source, "")

    def test_featured_only_prefix_or_folder_not_evidence(self):
        info = credit_info({"artist": "A feat. Guest"})
        for filename, path in (("Guest - Song.mp3", "Music/Guest/Guest - Song.mp3"),
                               ("Song.mp3", "Guest/Album/Song.mp3")):
            self.assertFalse(candidate_identity(info, filename, path).artist_ok)

    def test_no_username_or_partial_artist_match(self):
        info = credit_info({"artist": "Foo"})
        for filename, path in (("Song.mp3", "Music/Album/Song.mp3"),
                               ("Foo Tribute Band - Song.mp3", "Music/Foo Tribute Band/")):
            self.assertFalse(candidate_identity(info, filename, path).artist_ok)

    def test_missing_or_matching_features_allowed_wrong_rejected(self):
        info = credit_info({"artist": "A feat. Guest", "title": "Song"})
        for filename in ("A - Song.mp3", "A ft. Guest - Song.mp3", "A - Song (feat. Guest).mp3"):
            result = candidate_identity(info, filename, "")
            self.assertTrue(result.artist_ok, filename)
            self.assertEqual(result.title, "Song")
        for filename in ("A feat. Wrong - Song.mp3", "A - Song (ft. Wrong).mp3"):
            result = candidate_identity(info, filename, "A/Album/" + filename)
            self.assertFalse(result.artist_ok)
            self.assertIn("conflicting", result.reason)

    def test_unprefixed_title_features_and_named_remix(self):
        info = credit_info({"artist": "A", "featured_artists": ["Guest"]})
        result = candidate_identity(info, "Song (feat. Guest) (DJ Remix).mp3", "A/Album/")
        self.assertEqual(result.title, "Song (DJ Remix)")
        self.assertEqual(result.source, "folder")

    def test_unicode_prefix_and_missing_source_feature_metadata(self):
        info = credit_info({"artist": "Beyonc\u00e9"})
        self.assertTrue(candidate_identity(info, "BEYONCE - Song.mp3", "").artist_ok)
        self.assertTrue(candidate_identity(info, "Beyonce - Song feat. Guest.mp3", "").artist_ok)

    def test_known_feature_can_be_written_as_collaborator_but_not_replace_primary(self):
        info = credit_info({'artist': 'Alpha feat. Guest', 'artists': ['Alpha', 'Guest']})
        self.assertTrue(candidate_identity(info, 'Guest & Alpha - Song.mp3', '').artist_ok)
        self.assertFalse(candidate_identity(info, 'Guest - Song.mp3', '').artist_ok)
        self.assertTrue(candidate_identity(info, 'Song.mp3', 'Music/Guest & Alpha/').artist_ok)
        self.assertFalse(candidate_identity(info, 'Song.mp3', 'Music/Guest/').artist_ok)

    def test_role_marker_does_not_confuse_featured_artist_named_dub_with_remix(self):
        info = credit_info({'artist': 'Alpha feat. Dub', 'artists': ['Alpha', 'Dub'],
                            'title': 'Song (Named Remix)'})
        self.assertEqual(info.primary, ('Alpha',))
        self.assertEqual(info.featured, ('Dub',))
        self.assertEqual(info.title, 'Song (Named Remix)')
        self.assertTrue(candidate_identity(info, 'Alpha ft. Dub - Song (Named Remix).mp3', '').artist_ok)

    def test_numeric_artist_name_is_not_removed_as_a_track_number(self):
        info = credit_info({'artist': '808 State', 'title': 'Pacific'})
        for filename in ('808 State - Pacific.mp3', '01 - 808 State - Pacific.mp3'):
            identity = candidate_identity(info, filename, '')
            self.assertTrue(identity.artist_ok)
            self.assertEqual(identity.title, 'Pacific')

    def test_numeric_song_title_is_not_removed_as_a_track_number(self):
        info = credit_info({'artist': 'Artist', 'title': '99 Problems (Radio Edit)'})
        identity = candidate_identity(info, '99 Problems (Extended Mix).mp3', 'Artist/Album/')
        self.assertTrue(identity.artist_ok)
        self.assertEqual(identity.title, '99 Problems (Extended Mix)')

    def test_vs_joiner_only_combines_individually_known_identities(self):
        info = credit_info({'artist': 'Alpha vs. Bravo', 'artists': ['Alpha', 'Bravo']})
        self.assertTrue(candidate_identity(info, 'Bravo versus Alpha - Song.mp3', '').artist_ok)
        unstructured = credit_info({'artist': 'Alpha vs. Bravo'})
        self.assertEqual(unstructured.primary, ('Alpha vs. Bravo',))
        self.assertFalse(candidate_identity(unstructured, 'Alpha - Song.mp3', '').artist_ok)

    def test_explicit_feature_clause_inside_structured_entry_has_a_separate_role(self):
        info = credit_info({'artists': ['Alpha feat. Guest', 'Bravo'], 'title': 'Song'})
        self.assertEqual(info.primary, ('Alpha', 'Bravo'))
        self.assertEqual(info.featured, ('Guest',))
        self.assertEqual(info.full, 'Alpha & Bravo feat. Guest')
        self.assertEqual(artist_variants({'artists': ['Alpha feat. Guest', 'Bravo']}),
                         ['Alpha', 'Bravo', 'Alpha & Bravo feat. Guest'])
        roundtrip = credit_info({'artist': info.full, 'artists': list(info.primary),
                                  'featured_artists': list(info.featured), 'title': info.title})
        self.assertEqual((roundtrip.primary, roundtrip.featured), (info.primary, info.featured))

    def test_full_query_includes_structured_credits_missing_from_scalar_artist(self):
        item = {'artist': 'Alpha', 'artists': ['Alpha', 'Bravo'], 'featured_artists': ['Guest']}
        self.assertEqual(artist_variants(item), ['Alpha', 'Bravo', 'Alpha & Bravo feat. Guest'])
        self.assertEqual(credit_info(item).full, 'Alpha')

    def test_trailing_feature_clause_preserves_a_dash_style_named_remix(self):
        info = credit_info({'artist': 'Alpha', 'title': 'Song feat. Guest - Named Remix'})
        self.assertEqual(info.title, 'Song - Named Remix')
        self.assertEqual(info.featured, ('Guest',))

    def test_ambiguous_artist_prefix_does_not_consume_a_song_title_as_feature_credit(self):
        info = credit_info({'artist': 'Known Artist', 'title': 'Different Artist feat. Guest - Actual Song'})
        self.assertEqual(info.title, 'Different Artist feat. Guest - Actual Song')
        self.assertEqual(info.featured, ())


if __name__ == "__main__":
    unittest.main()
