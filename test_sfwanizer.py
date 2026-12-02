"""Tests for sfwanizer_scan.py.

Run with:  python3 -m unittest -v test_sfwanizer

The dictionary used here is made up (zorp, fro*b, ...) so that this repository
keeps its promise of storing no real profanity or slurs.
"""

from __future__ import annotations

import datetime
import json
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest import mock
from pathlib import Path

import sfwanizer_scan as scan

SCRIPT = Path(__file__).resolve().parent / "sfwanizer_scan.py"

FAKE_DICT = [
    {"id": "zorp", "match": "zorp", "severity": 4, "tags": ["general"]},
    {"id": "frob", "match": "fro*b", "severity": 3, "tags": ["sexual"]},
    {"id": "snarfle", "match": "snarfle", "severity": 2, "tags": ["racial"]},
    {
        "id": "plain-text",
        "match": "plain text",
        "severity": 3,
        "tags": ["religious"],
        "exceptions": ["unusually *", "very *"],
    },
    {"id": "dash-word", "match": "quux-bar", "severity": 3, "tags": ["shock"]},
    {"id": "long", "match": "lo*ng", "severity": 1, "tags": ["shock"], "exceptions": ["*ing"]},
    {"id": "blarg", "match": "blarg", "severity": 1, "tags": ["lgbtq"]},
    {"id": "blorpy", "match": "blorpy", "severity": 2, "tags": ["lgbtq"]},
    {"id": "qix", "match": "qix", "severity": 4, "tags": ["general"]},
]


def flagged(text: str, entries=FAKE_DICT, tags=("all",), custom=(), min_severity=1, safe_words=frozenset(), compounds=False):
    """Return the matched words for one post, using the real rule pipeline."""
    specs = scan.build_rule_specs(entries, tuple(tags), list(custom), min_severity, compounds)
    rules = scan.compile_rules(specs)
    return [hit["word"] for hit in scan.match_post(text, rules, safe_words)]


class StarSyntax(unittest.TestCase):
    def test_star_means_one_or_more_of_previous_letter(self):
        self.assertTrue(flagged("a frob here"))
        self.assertTrue(flagged("a froooob here"))

    def test_star_does_not_make_the_letter_optional(self):
        self.assertEqual(flagged("a frb here"), [])
        self.assertEqual(flagged("lng"), [])


class WordEndings(unittest.TestCase):
    def test_common_endings_match(self):
        for word in ("zorps", "zorped", "zorping", "zorpin", "zorper", "zorpers", "zorpy"):
            with self.subTest(word=word):
                self.assertEqual(flagged(f"so {word} today"), [word])

    def test_e_ending_stems_drop_e_before_ing(self):
        self.assertEqual(flagged("stop snarfling"), ["snarfling"])
        self.assertEqual(flagged("got snarfled"), ["snarfled"])
        self.assertEqual(flagged("two snarfles"), ["snarfles"])

    def test_doubled_last_letter_before_an_ending(self):
        for word in ("zorpping", "zorpped", "zorpper", "frobbing"):
            with self.subTest(word=word):
                self.assertEqual(flagged(f"so {word} today"), [word])

    def test_y_ending_stems_change_y_to_ie(self):
        for word in ("blorpies", "blorpied", "blorpier", "blorpiest"):
            with self.subTest(word=word):
                self.assertEqual(flagged(f"so {word} today"), [word])

    def test_ier_and_iest_endings(self):
        self.assertEqual(flagged("the zorpier one"), ["zorpier"])
        self.assertEqual(flagged("the zorpiest one"), ["zorpiest"])

    def test_underscore_does_not_hide_a_word(self):
        self.assertEqual(flagged("zorp_you"), ["zorp"])
        self.assertEqual(flagged("#zorp_this"), ["zorp"])

    def test_exceptions_only_cover_whole_words(self):
        self.assertEqual(flagged("every plain text"), ["plain text"])

    def test_word_must_start_at_a_word_boundary(self):
        self.assertEqual(flagged("unzorp"), [])
        self.assertEqual(flagged("zorpify"), [])

    def test_safe_words_are_not_flagged(self):
        self.assertEqual(flagged("so zorpy", safe_words=frozenset({"zorpy"})), [])
        self.assertEqual(flagged("two zorps", safe_words=frozenset({"zorpy"})), ["zorps"])

    def test_built_in_safe_words_cover_everyday_words(self):
        for word in ("cumin", "analysis", "therapist", "skyscraper", "shiite", "shiites", "bloodied"):
            with self.subTest(word=word):
                self.assertIn(word, scan.SAFE_WORDS)

    def test_words_with_a_common_crude_meaning_stay_flaggable(self):
        for word in ("snatched", "snatching", "booby", "spunky", "dicky", "sexes", "craps", "skeeter"):
            with self.subTest(word=word):
                self.assertNotIn(word, scan.SAFE_WORDS)

    def test_scan_path_uses_the_built_in_safe_words(self):
        post = {"created_at": "", "is_rt": False}
        with mock.patch.object(scan, "SAFE_WORDS", frozenset({"zorpy"})):
            scan._WORKER_RULES = scan.compile_rules(scan.build_rule_specs(FAKE_DICT, ("all",), [], 1))
            found = scan._scan_chunk([dict(post, id="1", text="so zorpy"), dict(post, id="2", text="two zorps")])
        self.assertEqual([m["id"] for m in found], ["2"])

    def test_dictionary_exceptions_are_honoured(self):
        self.assertEqual(flagged("I am longing for it"), [])
        self.assertEqual(flagged("a looong wait"), ["looong"])
        self.assertEqual(flagged("Unusually plain text is weird"), [])
        self.assertEqual(flagged("You have very plain text."), [])
        self.assertEqual(flagged("I like plain text!"), ["plain text"])


class Separators(unittest.TestCase):
    def test_spaces_and_hyphens_are_interchangeable(self):
        for text in ("plain-text", "plaintext", "plain  text", "plain\ntext"):
            with self.subTest(text=text):
                self.assertTrue(flagged(f"I like {text}!"))
        for text in ("quux bar", "quuxbar", "quux-bar"):
            with self.subTest(text=text):
                self.assertTrue(flagged(f"so {text}"))


class TextCleanup(unittest.TestCase):
    def test_other_peoples_handles_are_not_matched(self):
        self.assertEqual(flagged("@zorp you are right"), [])
        self.assertEqual(flagged("@zorp_fan you are right"), [])

    def test_link_codes_are_not_matched(self):
        self.assertEqual(flagged("look https://t.co/zorp"), [])

    def test_own_words_next_to_a_handle_still_match(self):
        self.assertEqual(flagged("@friend total zorp"), ["zorp"])

    def test_html_entities_are_decoded_before_matching(self):
        self.assertEqual(flagged("r&amp;d", custom=[("custom", "r&d")]), ["r&d"])

    def test_fancy_unicode_letters_are_normalised(self):
        self.assertEqual(flagged("\U0001d433\U0001d428\U0001d42b\U0001d429 indeed"), ["zorp"])


class CustomTerms(unittest.TestCase):
    def test_terms_starting_or_ending_with_symbols_match(self):
        for term, text in (("@exboss", "lol @exboss is wrong"), ("#oldtag", "great #oldtag"), ("c++", "I hate c++ today")):
            with self.subTest(term=term):
                self.assertEqual(flagged(text, entries=[], custom=[("custom", term)]), [term])

    def test_custom_terms_stay_exact(self):
        self.assertEqual(flagged("acme corporation", entries=[], custom=[("job", "acme corp")]), [])
        self.assertEqual(flagged("ACME  corp rocks", entries=[], custom=[("job", "acme corp")]), ["acme  corp"])


class TermsFile(unittest.TestCase):
    def test_hashtags_handles_urls_and_categories(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "terms.txt"
            path.write_text(
                "# a comment\n#\n#oldtag\n@exboss\nhttps://example.com/x\njob: acme corp\n",
                encoding="utf-8",
            )
            self.assertEqual(
                scan.load_custom_terms(path),
                [("custom", "#oldtag"), ("custom", "@exboss"), ("custom", "https://example.com/x"), ("job", "acme corp")],
            )

    def test_colons_that_are_not_a_category(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "terms.txt"
            path.write_text("12:30\nmailto:me@example.com\nempty:\nc++: rules\n", encoding="utf-8")
            self.assertEqual(
                scan.load_custom_terms(path),
                [("custom", "12:30"), ("custom", "mailto:me@example.com"), ("custom", "c++: rules")],
            )


class Compounds(unittest.TestCase):
    def test_off_by_default(self):
        self.assertEqual(flagged("what a zorphole"), [])

    def test_finds_the_word_inside_a_longer_word(self):
        self.assertEqual(flagged("what a zorphole", compounds=True), ["zorphole"])
        self.assertEqual(flagged("total dipzorp", compounds=True), ["dipzorp"])

    def test_compound_hits_are_labelled(self):
        rules = scan.compile_rules(scan.build_rule_specs(FAKE_DICT, ("all",), [], 1, True))
        self.assertEqual([h["group"] for h in scan.match_post("a zorphole", rules)], ["compound:general"])

    def test_whole_word_hit_wins_over_compound(self):
        rules = scan.compile_rules(scan.build_rule_specs(FAKE_DICT, ("all",), [], 1, True))
        self.assertEqual([h["group"] for h in scan.match_post("zorp", rules)], ["dict:general"])

    def test_compound_label_never_goes_on_a_plain_word(self):
        rules = scan.compile_rules(scan.build_rule_specs(FAKE_DICT, ("all",), [], 1, True))
        self.assertEqual([h["group"] for h in scan.match_post("zorping zorp zorps", rules)], ["dict:general"])
        self.assertEqual(
            [h["group"] for h in scan.match_post("zorping and a zorphole", rules)], ["dict:general", "compound:general"]
        )

    def test_skips_short_and_mild_words(self):
        self.assertEqual(flagged("a qixhole", compounds=True), [])
        self.assertEqual(flagged("a blargface", compounds=True), [])

    def test_safe_words_apply(self):
        self.assertEqual(flagged("a zorphole", compounds=True, safe_words=frozenset({"zorphole"})), [])


class Speed(unittest.TestCase):
    def test_many_exception_words_in_one_long_post(self):
        rules = scan.compile_rules(scan.build_rule_specs(FAKE_DICT, ("all",), [], 1))
        started = time.perf_counter()
        scan.match_post("longing " * 6000, rules)
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_matching_many_long_posts(self):
        base = datetime.datetime(2020, 1, 1, tzinfo=datetime.timezone.utc)
        tweets = [
            {"id": str(i), "is_rt": False, "text": f"post number {i} …",
             "created_at": (base + datetime.timedelta(seconds=60 * i)).strftime("%a %b %d %H:%M:%S %z %Y")}
            for i in range(30000)
        ]
        notes = [
            {"created_at": (base + datetime.timedelta(seconds=60 * i)).isoformat(), "text": f"post number {i} in full"}
            for i in range(0, 30000, 10)
        ]
        started = time.perf_counter()
        self.assertEqual(scan.attach_long_post_text(tweets, notes), 0)
        self.assertLess(time.perf_counter() - started, 5.0)
        self.assertEqual(tweets[10]["text"], "post number 10 in full")


class LongPosts(unittest.TestCase):
    def test_long_reply_whose_full_text_leaves_out_the_mentions(self):
        when = "Sun Mar 01 12:00:00 +0000 2026"
        tweets = [{"id": "9", "is_rt": False, "created_at": when, "text": "@alice @bob I think this is a long reply that X cut…"}]
        notes = [{"created_at": "2026-03-01T12:00:00.000Z", "text": "I think this is a long reply that X cut off, zorp"}]
        self.assertEqual(scan.attach_long_post_text(tweets, notes), 0)
        self.assertIn("zorp", tweets[0]["text"])


class Profile(unittest.TestCase):
    def test_ids_change_when_the_text_changes(self):
        def bio_id(bio: str) -> str:
            return scan.profile_items([], [profile_js(bio)])[0]["id"]

        self.assertTrue(bio_id("old bio").startswith("profile-bio-"))
        self.assertNotEqual(bio_id("old bio"), bio_id("new bio"))
        self.assertEqual(bio_id("old bio"), bio_id("old bio"))


class Portability(unittest.TestCase):
    def test_worker_setup_without_os_nice(self):
        saved = getattr(scan.os, "nice", None)
        try:
            if saved is not None:
                del scan.os.nice
            scan._init_worker([])
        finally:
            if saved is not None:
                scan.os.nice = saved


class Filtering(unittest.TestCase):
    def test_min_severity_drops_milder_entries(self):
        self.assertEqual(flagged("blarg", min_severity=2), [])
        self.assertEqual(flagged("snarfle", min_severity=2), ["snarfle"])

    def test_tag_filter_still_works(self):
        self.assertEqual(flagged("zorp blarg", tags=("lgbtq",)), ["blarg"])


# ---------------------------------------------------------------- end to end


def tweet(tid: str, text: str, created: str = "Sun Mar 01 12:00:00 +0000 2026") -> dict:
    return {"id_str": tid, "id": tid, "full_text": text, "created_at": created}


def note(text: str, created: str = "2026-03-01T12:00:00.000Z") -> dict:
    return {"noteTweetId": "555", "createdAt": created, "updatedAt": created, "core": {"text": text}}


def make_archive(folder: Path, tweets: list[dict], community=None, notes=None, extra=None, display_name="Tester") -> Path:
    """Write a minimal X archive zip. extra maps archive paths to raw file content."""
    path = folder / "archive.zip"

    def js(name: str, key: str, items: list[dict]) -> str:
        return f"window.YTD.{name}.part0 = " + json.dumps([{key: i} for i in items])

    with zipfile.ZipFile(path, "w") as zf:
        account = {"username": "tester", "accountDisplayName": display_name}
        zf.writestr("data/account.js", js("account", "account", [account]))
        zf.writestr("data/tweets.js", js("tweets", "tweet", tweets))
        if community is not None:
            zf.writestr("data/community-tweet.js", js("community_tweet", "tweet", community))
        if notes is not None:
            zf.writestr("data/note-tweet.js", js("note_tweet", "noteTweet", notes))
        for name, content in (extra or {}).items():
            zf.writestr(name, content)
    return path


def profile_js(bio: str, location: str = "") -> str:
    profile = {"description": {"bio": bio, "website": "", "location": location}}
    return "window.YTD.profile.part0 = " + json.dumps([{"profile": profile}])


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.dict_path = self.tmp / "dict.json"
        self.dict_path.write_text(json.dumps(FAKE_DICT), encoding="utf-8")

    def tearDown(self):
        self._tmp.cleanup()

    def run_cli(self, archive: Path, *extra: str, dict_path: Path | None = None, use_dict: bool = True):
        out_html = self.tmp / "report.html"
        out_json = self.tmp / "matches.json"
        cmd = [sys.executable, "-I", str(SCRIPT), str(archive), "-o", str(out_html), "--json", str(out_json), "--workers", "1"]
        if use_dict:
            cmd += ["--dict", str(dict_path or self.dict_path)]
        proc = subprocess.run(cmd + list(extra), capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc, json.loads(out_json.read_text(encoding="utf-8")), out_html.read_text(encoding="utf-8")

    def test_profile_bio_and_display_name_are_scanned(self):
        archive = make_archive(
            self.tmp, [tweet("1", "hello")], display_name="Zorp King", extra={"data/profile.js": profile_js("I love zorp")}
        )
        _, matches, report = self.run_cli(archive)
        self.assertEqual(sorted(m["id"].rsplit("-", 1)[0] for m in matches), ["profile-bio", "profile-name"])
        self.assertTrue(all(m["kind"] == "profile" for m in matches))
        self.assertIn("https://x.com/settings/profile", report)
        self.assertIn('data-kind="profile"', report)

    def test_long_post_with_a_different_opening_is_left_alone(self):
        archive = make_archive(
            self.tmp, [tweet("7", "something else entirely…")], notes=[note("a totally different post about zorp")]
        )
        proc, matches, _ = self.run_cli(archive)
        self.assertEqual(matches, [])
        self.assertIn("could not be matched", proc.stderr)

    def test_long_post_time_without_timezone(self):
        cut = tweet("7", "this is a long post that X cut off…")
        archive = make_archive(self.tmp, [cut], notes=[note("this is a long post that X cut off, zorp", "2026-03-01T12:00:00.000")])
        _, matches, _ = self.run_cli(archive)
        self.assertEqual([m["id"] for m in matches], ["7"])

    def test_broken_optional_file_only_warns(self):
        archive = make_archive(
            self.tmp, [tweet("1", "zorp")],
            extra={"data/note-tweet.js": "window.YTD.note_tweet.part0 = [ {broken", "data/community-tweet.js": "nonsense"},
        )
        proc, matches, _ = self.run_cli(archive)
        self.assertEqual([m["id"] for m in matches], ["1"])
        self.assertIn("note-tweet", proc.stderr)
        self.assertIn("community-tweet", proc.stderr)

    def test_duplicate_post_still_gets_its_long_text(self):
        cut = tweet("7", "this is a long post that X cut off…")
        archive = make_archive(self.tmp, [cut, dict(cut)], notes=[note("this is a long post that X cut off, zorp")])
        _, matches, _ = self.run_cli(archive)
        self.assertEqual([m["id"] for m in matches], ["7"])

    def test_compounds_flag(self):
        archive = make_archive(self.tmp, [tweet("1", "what a zorphole"), tweet("2", "zorp")])
        _, plain, _ = self.run_cli(archive)
        _, with_compounds, report = self.run_cli(archive, "--compounds")
        self.assertEqual([m["id"] for m in plain], ["2"])
        self.assertEqual(sorted(m["id"] for m in with_compounds), ["1", "2"])
        self.assertIn("compound:general", report)

    def test_several_workers_give_the_same_result(self):
        posts = [tweet(str(i), "zorp" if i % 7 == 0 else "fine") for i in range(1, 251)]
        archive = make_archive(self.tmp, posts)
        _, one, _ = self.run_cli(archive)
        _, two, _ = self.run_cli(archive, "--workers", "2")
        self.assertEqual(one, two)
        self.assertEqual(len(one), 35)

    def test_extracted_folder_and_single_file(self):
        archive = make_archive(self.tmp, [tweet("1", "zorp")], community=[tweet("2", "frob")])
        folder = self.tmp / "extracted"
        with zipfile.ZipFile(archive) as zf:
            zf.extractall(folder)
        for source in (folder, folder / "data", folder / "data" / "tweets.js"):
            with self.subTest(source=source.name):
                _, matches, report = self.run_cli(source)
                self.assertEqual(sorted(m["id"] for m in matches), ["1", "2"])
                self.assertIn("https://x.com/tester/status/1", report)

    def test_terms_only_scan(self):
        terms = self.tmp / "my_terms.txt"
        terms.write_text("# my list\n#oldtag\njob: acme corp\n", encoding="utf-8")
        archive = make_archive(self.tmp, [tweet("1", "great #oldtag"), tweet("2", "left Acme Corp"), tweet("3", "zorp")])
        _, matches, _ = self.run_cli(archive, "--no-dict", "--terms", str(terms), use_dict=False)
        self.assertEqual(sorted(m["id"] for m in matches), ["1", "2"])

    def test_handle_override_in_links(self):
        archive = make_archive(self.tmp, [tweet("1", "zorp")])
        _, _, report = self.run_cli(archive, "--handle", "@someone_else")
        self.assertIn("https://x.com/someone_else/status/1", report)

    def test_default_scan_covers_every_tag(self):
        archive = make_archive(self.tmp, [tweet("1", "zorp"), tweet("2", "frob"), tweet("3", "blarg")])
        _, matches, _ = self.run_cli(archive)
        self.assertEqual(sorted(m["id"] for m in matches), ["1", "2", "3"])

    def test_unknown_tag_warns(self):
        archive = make_archive(self.tmp, [tweet("1", "zorp")])
        proc, _, _ = self.run_cli(archive, "--tags", "general,genral")
        self.assertIn("genral", proc.stderr)

    def test_community_posts_are_scanned(self):
        archive = make_archive(self.tmp, [tweet("1", "hello")], community=[tweet("2", "zorp")])
        _, matches, _ = self.run_cli(archive)
        self.assertEqual([m["id"] for m in matches], ["2"])

    def test_long_posts_are_scanned_in_full(self):
        cut = tweet("7", "this is a long post that X cut off in the archive…")
        full = note("this is a long post that X cut off in the archive and it ends with zorp")
        archive = make_archive(self.tmp, [cut], notes=[full])
        _, matches, _ = self.run_cli(archive)
        self.assertEqual([m["id"] for m in matches], ["7"])
        self.assertIn("ends with zorp", matches[0]["text"])

    def test_report_lists_worst_first_with_severity(self):
        archive = make_archive(self.tmp, [tweet("1", "blarg"), tweet("2", "zorp"), tweet("3", "snarfle")])
        _, matches, report = self.run_cli(archive)
        self.assertEqual([m["id"] for m in matches], ["2", "3", "1"])
        self.assertEqual([m["severity"] for m in matches], [4, 2, 1])
        self.assertLess(report.index('data-id="2"'), report.index('data-id="1"'))

    def test_report_does_not_double_escape(self):
        archive = make_archive(self.tmp, [tweet("1", "zorp &gt; everything &amp; more")])
        _, matches, report = self.run_cli(archive)
        self.assertEqual(matches[0]["text"], "zorp > everything & more")
        self.assertNotIn("&amp;gt;", report)
        self.assertNotIn("&amp;amp;", report)


if __name__ == "__main__":
    unittest.main()
