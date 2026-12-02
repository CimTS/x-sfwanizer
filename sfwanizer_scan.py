#!/usr/bin/env python3
"""
sfwanizer_scan.py - Offline, multi-core X (Twitter) Data Archive scanner.

Scans an X Data Archive (.zip, extracted folder, or tweets.js) locally against
the pinned dsojevic/profanity-list dictionary and/or an optional local terms
file, and outputs an interactive HTML checklist with direct links to each
flagged post.
"""

from __future__ import annotations

import argparse
import bisect
import concurrent.futures
import datetime
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, NamedTuple

DICT_URL = (
    "https://raw.githubusercontent.com/dsojevic/profanity-list/"
    "c27924319aa9bd6f917e3782b4f4b6604a50b652/en.json"
)
DEFAULT_DICT_TAGS = ("all",)
DEFAULT_CACHE_PATH = Path.home() / ".cache" / "sfwanizer" / "en.json"

# Endings tried after every dictionary word, so plurals and verb forms match
# too ("-s", "-ed", "-ing", "-in'" ...). See dict_part_to_pattern for the
# spelling changes (drop a final "e", "y" -> "ies", doubled last letter).
WORD_ENDINGS = r"(?:s|es|d|ed|r|er|ers|rs|ing|in|y|ies|ier|iest)?"
_DOUBLED_ENDINGS = r"(?:ing|in|ed|er|ers|y|ies|ier|iest)"

# Word edges for dictionary words: a letter or digit may not touch the word, but
# an underscore may, so "word_word" hashtags and names are still read as words.
_WORD_START = r"(?<![^\W_])"
_WORD_END = r"(?![^\W_])"

# --compounds only looks inside longer words for dictionary words at least this
# long and at least this severe; shorter or milder ones hit too many innocent words.
COMPOUND_MIN_LETTERS = 4
COMPOUND_MIN_SEVERITY = 2

# Ordinary words that a dictionary word plus an ending (or, with --compounds,
# inside a longer word) can spell by accident. They are never flagged.
# Found by running the dictionary over ~47k real posts; the dictionary's own
# "exceptions" already cover others such as "spicy", "cocktail" and "raccoon".
# Only words that are innocent nearly every time belong here: a word with a
# common crude meaning ("snatched", "booby") stays flagged for a human to judge.
SAFE_WORDS = frozenset(
    """
    analog analogies analogous analogs analogue analogy analyse analysed analysis
    analyst analysts analytic analytical analytics analyze analyzed analyzes analyzing
    arsenal banal bloodied bloodier bloodiest brimming canal canals cocoon cocoons
    cumin damning dickens dickinson drape draped drapes fagin grape grapefruit grapes
    hancock hitchcock lesotho montenegro nightwatchman pakistan pakistani pakistanis
    parapet parsec physiotherapist psychoanalysis psychotherapist rehearsed retardant
    rubicon scrape scraped scraper scrapers scrapes scraping shiite shiites
    skyscraper skyscrapers smartwatch snigger sniggered sniggering sniggers
    socialism socialist socialists sparse specialist specialists therapeutic
    therapist therapists thorny thumping trapeze trimming trimmings wristwatches
    """.split()
)

# A space or hyphen inside a dictionary entry may appear in a post as a space,
# hyphen, underscore, line break, or nothing at all ("word word", "wordword").
_SEPARATOR = r"[\s_\-]*"

# Severity given to the user's own --terms (sorted above every dictionary level).
CUSTOM_SEVERITY = 5

_URL_RE = re.compile(r"https?://\S+")
_MENTION_RE = re.compile(r"(?<!\w)@\w+")


def default_workers() -> int:
    cpus = os.cpu_count() or 4
    # Use multiple cores while keeping CPU usage gentle (2 to 4 workers by default).
    return max(2, min(4, cpus // 2))


def phrase_to_pattern(term: str) -> str:
    """Exact phrase from the user's --terms file; works for '@name', '#tag', 'c++'."""
    parts = [re.escape(p) for p in term.strip().split()]
    return r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)"


def glob_to_core(match: str) -> str:
    """
    Turn a dsojevic match string into a regex body (no boundaries).

    Per the dictionary's README, '*' means "the previous letter appears one or
    more times" ('lo*ng' matches 'long' and 'looong', not 'lng').
    """
    out: list[str] = []
    prev_is_letter = False
    for ch in match:
        if ch == "*":
            if prev_is_letter:
                out.append("+")
                prev_is_letter = False
            continue
        if ch in " -":
            if not out or out[-1] != _SEPARATOR:
                out.append(_SEPARATOR)
            prev_is_letter = False
        else:
            out.append(re.escape(ch))
            prev_is_letter = True
    return "".join(out)


def dict_part_to_pattern(part: str) -> str:
    """Whole-word regex for one dictionary match, plus common word endings."""
    core = glob_to_core(part)
    alternatives = [core + WORD_ENDINGS]
    last = part[-1]
    if len(part) > 2:
        stem = glob_to_core(part[:-1])
        if last == "e":  # "...e" -> "...ing"
            alternatives.append(stem + "(?:ing|in)")
        elif last == "y":  # "...y" -> "...ies", "...ied", "...ier"
            alternatives.append(stem + "(?:ies|ied|ier|iest)")
        elif last.isalpha() and last not in "aeiou":  # "...t" -> "...tting"
            alternatives.append(core + re.escape(last) + _DOUBLED_ENDINGS)
    return _WORD_START + "(?:" + "|".join(alternatives) + ")" + _WORD_END


def compound_part_to_pattern(part: str) -> str:
    """The dictionary word anywhere inside a longer word ('...word...')."""
    return _WORD_START + r"[^\W_]*?" + glob_to_core(part) + r"[^\W_]*" + _WORD_END


def exception_to_pattern(exception: str, part: str) -> str:
    """Dictionary exception, where '*' stands for the matched word ('*ing', 'very *')."""
    word = "(?:" + glob_to_core(part) + WORD_ENDINGS + ")"
    return _WORD_START + word.join(glob_to_core(piece) for piece in exception.split("*")) + _WORD_END


def load_dict_json(dict_path: Path | None, no_dict: bool) -> list[dict[str, Any]]:
    if no_dict:
        return []

    if dict_path is not None:
        if not dict_path.is_file():
            print(f"[warn] Dictionary file not found: {dict_path}.", file=sys.stderr)
            return []
        try:
            data = json.loads(dict_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception as exc:
            print(f"[warn] Failed to parse {dict_path}: {exc}.", file=sys.stderr)
            return []

    # Check local cache first
    if DEFAULT_CACHE_PATH.is_file():
        try:
            data = json.loads(DEFAULT_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except Exception:
            pass

    # Fetch pinned dictionary once and cache it locally
    print(f"Fetching pinned dictionary once (caching to {DEFAULT_CACHE_PATH})...")
    try:
        req = urllib.request.Request(DICT_URL, headers={"User-Agent": "sfwanizer-cli/1.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
        data = json.loads(raw)
        if isinstance(data, list):
            DEFAULT_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
            DEFAULT_CACHE_PATH.write_text(raw, encoding="utf-8")
            return data
    except Exception as exc:
        print(
            f"[warn] Could not fetch dictionary ({exc}).\n"
            f"       You can pass --dict /path/to/en.json or --terms /path/to/terms.txt.",
            file=sys.stderr,
        )
    return []


def load_custom_terms(terms_path: Path | None) -> list[tuple[str, str]]:
    """
    Load optional local terms file (one phrase per line).
    Blank lines and comments ('#' followed by a space, or a lone '#') are ignored,
    so '#hashtag' is a term. Optionally prefix a line with 'category: phrase' to
    group matches; a line with only 'category:' is ignored.
    """
    if terms_path is None:
        return []
    if not terms_path.is_file():
        raise FileNotFoundError(f"Terms file not found: {terms_path}")

    terms: list[tuple[str, str]] = []
    for raw_line in terms_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or re.match(r"#(\s|$)", line):
            continue
        # "category: phrase" needs a name starting with a letter, then a colon and a
        # space, so "12:30", "mailto:x" and "https://..." stay whole terms.
        category = re.match(r"^([A-Za-z][\w .-]*?):(?:\s+(.*))?$", line)
        if category:
            group = category.group(1).strip()
            phrase = (category.group(2) or "").strip()
        else:
            group, phrase = "custom", line
        if phrase:
            terms.append((group, phrase))
    return terms


def _entry_severity(entry: dict[str, Any]) -> int:
    try:
        return int(entry.get("severity", 3))
    except (TypeError, ValueError):
        return 3


def build_rule_specs(
    dict_entries: list[dict[str, Any]],
    dict_tags: tuple[str, ...],
    custom_terms: list[tuple[str, str]],
    min_severity: int = 1,
    compounds: bool = False,
) -> list[dict[str, Any]]:
    """
    Return picklable rule specs: dicts with group, label, pattern, severity,
    kind ('custom', 'dict' or 'compound') and exception patterns.
    Compound rules (opt-in) come last so whole-word hits are found first.
    """
    compound_specs: list[dict[str, Any]] = []
    specs: list[dict[str, Any]] = []
    for group, term in custom_terms:
        specs.append(
            {
                "group": group,
                "label": term,
                "pattern": phrase_to_pattern(term),
                "severity": CUSTOM_SEVERITY,
                "kind": "custom",
                "exceptions": [],
            }
        )

    use_all_tags = "all" in dict_tags
    for entry in dict_entries:
        if not isinstance(entry, dict) or not entry.get("match"):
            continue
        severity = _entry_severity(entry)
        if severity < min_severity:
            continue
        tags = entry.get("tags")
        if not isinstance(tags, list):
            tags = []
        if use_all_tags:
            matched_tag = str(tags[0]) if tags else "general"
        else:
            matched_tag = next((t for t in dict_tags if t in tags), None)
            if not matched_tag:
                continue
        exceptions = [str(x).strip().lower() for x in entry.get("exceptions") or [] if str(x).strip()]
        for part in str(entry["match"]).split("|"):
            part = part.strip().lower()
            if not part:
                continue
            pattern = dict_part_to_pattern(part)
            exception_patterns = [exception_to_pattern(x, part) for x in exceptions]
            try:
                for pat in (pattern, *exception_patterns):
                    re.compile(pat, re.IGNORECASE)
            except re.error:
                continue
            spec = {
                "group": f"dict:{matched_tag}",
                "label": part.replace("*", ""),
                "pattern": pattern,
                "severity": severity,
                "kind": "dict",
                "exceptions": exception_patterns,
            }
            specs.append(spec)
            letters = re.sub(r"[^\w]", "", part)
            if (
                compounds
                and severity >= COMPOUND_MIN_SEVERITY
                and len(letters) >= COMPOUND_MIN_LETTERS
                and not re.search(r"[\s-]", part)
            ):
                compound_specs.append(
                    dict(
                        spec,
                        group=f"compound:{matched_tag}",
                        pattern=compound_part_to_pattern(part),
                        kind="compound",
                        whole_pattern=pattern,
                    )
                )
    return specs + compound_specs


class Rule(NamedTuple):
    group: str
    label: str
    regex: re.Pattern[str]
    severity: int
    kind: str
    exceptions: tuple[re.Pattern[str], ...]
    whole: re.Pattern[str] | None  # compound rules: the same word as a plain whole word


def compile_rules(rule_specs: list[dict[str, Any]]) -> list[Rule]:
    return [
        Rule(
            spec["group"],
            spec["label"],
            re.compile(spec["pattern"], re.IGNORECASE),
            spec["severity"],
            spec["kind"],
            tuple(re.compile(x, re.IGNORECASE) for x in spec["exceptions"]),
            re.compile(spec["whole_pattern"], re.IGNORECASE) if spec.get("whole_pattern") else None,
        )
        for spec in rule_specs
    ]


def normalize_text(text: str) -> str:
    """Decode X's HTML entities (&amp;) and fold styled letters (bold/italic Unicode) to plain."""
    return unicodedata.normalize("NFKC", html.unescape(text))


def strip_mentions_and_links(text: str) -> str:
    """Remove @handles and URLs: other people's names and link codes are not the post's words."""
    return _MENTION_RE.sub(" ", _URL_RE.sub(" ", text))


class _ExceptionSpans:
    """Where a rule's exceptions occur in one post, found once and checked by binary search."""

    def __init__(self, rule: Rule, text: str) -> None:
        spans = sorted(m.span() for exc in rule.exceptions for m in exc.finditer(text))
        self.starts = [s for s, _ in spans]
        self.max_end: list[int] = []
        for _, end in spans:
            self.max_end.append(max(end, self.max_end[-1]) if self.max_end else end)

    def covers(self, start: int, end: int) -> bool:
        i = bisect.bisect_right(self.starts, start) - 1
        return i >= 0 and self.max_end[i] >= end


def match_post(text: str, rules: list[Rule], safe_words: frozenset[str] | None = None) -> list[dict[str, Any]]:
    """
    Return one hit per matching rule for a post's raw archive text.
    A compound hit is skipped when its word was already found whole.
    safe_words defaults to SAFE_WORDS.
    """
    if safe_words is None:
        safe_words = SAFE_WORDS
    normalized = normalize_text(text)
    own_words = strip_mentions_and_links(normalized)
    hits: list[dict[str, Any]] = []
    for rule in rules:
        haystack = normalized if rule.kind == "custom" else own_words
        exception_spans: _ExceptionSpans | None = None
        for m in rule.regex.finditer(haystack):
            word = m.group(0).lower()
            if rule.kind != "custom" and word in safe_words:
                continue
            if rule.kind == "compound" and (
                any(h["word"] == word for h in hits) or (rule.whole and rule.whole.fullmatch(word))
            ):
                continue  # a plain whole word, not a compound
            if rule.exceptions:
                exception_spans = exception_spans or _ExceptionSpans(rule, haystack)
                if exception_spans.covers(m.start(), m.end()):
                    continue
            hits.append(
                {"group": rule.group, "label": rule.label, "word": word, "severity": rule.severity, "kind": rule.kind}
            )
            break
    return hits


# Worker globals (initialized once per worker process)
_WORKER_RULES: list[Rule] = []


def _init_worker(rule_specs: list[dict[str, Any]]) -> None:
    global _WORKER_RULES
    try:
        os.nice(10)  # Lower CPU scheduling priority so the system stays snappy
    except (OSError, AttributeError):  # AttributeError: no os.nice on Windows
        pass
    _WORKER_RULES = compile_rules(rule_specs)


def _scan_chunk(chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for item in chunk:
        hits = match_post(item["text"], _WORKER_RULES)
        if not hits:
            continue
        worst = max(hits, key=lambda h: h["severity"])
        words: list[str] = []
        for h in hits:
            if h["word"] not in words:
                words.append(h["word"])
        matches.append(
            {
                "id": item["id"],
                "created_at": item["created_at"],
                "kind": item.get("kind", "rt" if item["is_rt"] else "own"),
                "is_rt": item["is_rt"],
                "url": item.get("url", ""),
                "text": html.unescape(item["text"]),
                "severity": worst["severity"],
                "group": worst["group"],
                "groups": sorted({h["group"] for h in hits}),
                "matched": words[:8],
            }
        )
    return matches


def strip_ytd_prefix(raw: str) -> str:
    """Strip 'window.YTD.<name>.part0 = ' assignment prefix from X archive .js files."""
    idx_arr = raw.find("[")
    idx_obj = raw.find("{")
    candidates = [i for i in (idx_arr, idx_obj) if i != -1]
    if not candidates:
        return raw
    return raw[min(candidates):]


def parse_tweets_payload(raw: str) -> list[dict[str, Any]]:
    data = json.loads(strip_ytd_prefix(raw))
    if not isinstance(data, list):
        return []
    tweets: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            continue
        t = entry.get("tweet", entry)
        if not isinstance(t, dict):
            continue
        tid = str(t.get("id_str") or t.get("id") or "").strip()
        if not tid:
            continue
        text = str(t.get("full_text") or t.get("text") or "")
        created_at = str(t.get("created_at") or "")
        is_rt = text.startswith("RT @") or bool(t.get("retweeted_status"))
        tweets.append(
            {
                "id": tid,
                "created_at": created_at,
                "kind": "rt" if is_rt else "own",
                "is_rt": is_rt,
                "text": text,
            }
        )
    return tweets


def _first_record(raw: str, key: str) -> dict[str, Any]:
    """First object of a 'window.YTD.x.part0 = [{key: {...}}]' file, or {}."""
    try:
        data = json.loads(strip_ytd_prefix(raw))
    except ValueError:
        return {}
    if isinstance(data, list) and data and isinstance(data[0], dict):
        record = data[0].get(key, data[0])
        return record if isinstance(record, dict) else {}
    return {}


def parse_account_handle(raw: str) -> str:
    username = _first_record(raw, "account").get("username")
    if isinstance(username, str) and username.strip():
        return username.strip().lstrip("@")
    return ""


PROFILE_URL = "https://x.com/settings/profile"


def profile_items(account_raws: list[str], profile_raws: list[str]) -> list[dict[str, Any]]:
    """Display name, bio and location: the first things anyone sees on the profile."""
    fields: list[tuple[str, Any]] = []
    for raw in account_raws:
        fields.append(("profile-name", _first_record(raw, "account").get("accountDisplayName")))
    for raw in profile_raws:
        description = _first_record(raw, "profile").get("description")
        description = description if isinstance(description, dict) else {}
        fields.append(("profile-bio", description.get("bio")))
        fields.append(("profile-location", description.get("location")))
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for field, value in fields:
        if not (isinstance(value, str) and value.strip()) or field in seen:
            continue
        seen.add(field)
        # The ID includes a short fingerprint of the text, so a report checkmark on an
        # old bio doesn't carry over to a new one after a re-scan.
        fingerprint = hashlib.sha1(value.encode("utf-8")).hexdigest()[:8]
        items.append(
            {"id": f"{field}-{fingerprint}", "created_at": "", "kind": "profile", "is_rt": False, "url": PROFILE_URL, "text": value}
        )
    return items


def parse_note_tweets(raw: str) -> list[dict[str, str]]:
    """Long posts (over 280 characters): tweets.js only holds a cut-off copy of these."""
    data = json.loads(strip_ytd_prefix(raw))
    notes: list[dict[str, str]] = []
    if not isinstance(data, list):
        return notes
    for entry in data:
        n = entry.get("noteTweet", entry) if isinstance(entry, dict) else None
        if not isinstance(n, dict):
            continue
        core = n.get("core") if isinstance(n.get("core"), dict) else {}
        text = str(core.get("text") or "")
        if text:
            notes.append({"created_at": str(n.get("createdAt") or ""), "text": text})
    return notes


def _parse_time(value: str) -> datetime.datetime | None:
    """Parse tweets.js or note-tweet.js times; a time without a zone is taken as UTC."""
    for parse in (
        lambda v: datetime.datetime.strptime(v, "%a %b %d %H:%M:%S %z %Y"),
        lambda v: datetime.datetime.fromisoformat(v.replace("Z", "+00:00")),
    ):
        try:
            parsed = parse(value)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.timezone.utc)
    return None


def _comparable_prefix(text: str) -> str:
    """Opening words for matching a long post to its cut-off copy (ignores reply @mentions and links)."""
    text = re.sub(r"https://t\.co/\S+", " ", html.unescape(text))
    text = re.sub(r"^\s*(?:@\w+\s+)+", "", text)
    return re.sub(r"\s+", " ", text).strip().rstrip("…").strip()[:30]


def attach_long_post_text(tweets: list[dict[str, Any]], notes: list[dict[str, str]], window_s: int = 10) -> int:
    """
    Swap each cut-off long post's text for its full text from note-tweet.js.
    The archive does not link them by ID, so match on creation time (within
    window_s seconds) and the opening words; a post is only changed when exactly
    one candidate fits both. Returns how many notes could not be matched.
    """
    timed = sorted(
        ((ts, i) for i, t in enumerate(tweets) if not t["is_rt"] for ts in [_parse_time(t["created_at"])] if ts),
        key=lambda pair: pair[0],
    )
    times = [ts for ts, _ in timed]
    window = datetime.timedelta(seconds=window_s)
    unmatched = 0
    for n in notes:
        n_time = _parse_time(n["created_at"])
        if n_time is None:
            unmatched += 1
            continue
        lo = bisect.bisect_left(times, n_time - window)
        hi = bisect.bisect_right(times, n_time + window)
        note_start = _comparable_prefix(n["text"])
        same_start = [
            tweets[i]
            for _, i in timed[lo:hi]
            if _comparable_prefix(tweets[i]["text"]) and note_start.startswith(_comparable_prefix(tweets[i]["text"]))
        ]
        if len(same_start) == 1:
            same_start[0]["text"] = n["text"]
        else:
            unmatched += 1
    return unmatched


_ARCHIVE_FILES = {
    "tweets": re.compile(r"^tweets?(?:-part\d+)?\.js$", re.IGNORECASE),
    "community": re.compile(r"^community-tweets?(?:-part\d+)?\.js$", re.IGNORECASE),
    "notes": re.compile(r"^note-tweets?(?:-part\d+)?\.js$", re.IGNORECASE),
    "account": re.compile(r"^account\.js$", re.IGNORECASE),
    "profile": re.compile(r"^profile\.js$", re.IGNORECASE),
}


def _kind_of(filename: str) -> str | None:
    base = filename.rsplit("/", 1)[-1]
    return next((kind for kind, rx in _ARCHIVE_FILES.items() if rx.match(base)), None)


def _read_archive_files(source: Path) -> dict[str, list[str]]:
    """Return raw file contents grouped by kind (tweets, community, notes, account)."""
    found: dict[str, list[str]] = {kind: [] for kind in _ARCHIVE_FILES}

    if source.is_file() and source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as zf:
            for name in sorted(zf.namelist()):
                kind = _kind_of(name)
                if kind:
                    found[kind].append(zf.read(name).decode("utf-8", errors="replace"))
        if not found["tweets"]:
            raise FileNotFoundError(f"No tweets.js found inside {source}")
        return found

    if source.is_dir():
        for d in (source / "data", source):
            if d.is_dir() and any(_kind_of(p.name) == "tweets" for p in d.iterdir()):
                folder = d
                break
        else:
            raise FileNotFoundError(f"No tweets.js found in {source} or {source / 'data'}")
    elif source.is_file():
        folder = source.parent
        found["tweets"].append(source.read_text(encoding="utf-8", errors="replace"))
    else:
        raise FileNotFoundError(f"Path not found: {source}")

    for p in sorted(folder.iterdir()):
        kind = _kind_of(p.name)
        if p.is_file() and kind and not (source.is_file() and kind == "tweets"):
            found[kind].append(p.read_text(encoding="utf-8", errors="replace"))
    return found


def _parse_optional(kind: str, raws: list[str], parse) -> list[Any]:
    """Parse extra archive files; a broken one is reported and skipped, not fatal."""
    items: list[Any] = []
    for raw in raws:
        try:
            items.extend(parse(raw))
        except (ValueError, TypeError, AttributeError) as exc:
            print(f"[warn] Skipped an unreadable {kind} file ({exc}).", file=sys.stderr)
    return items


def load_archive(source: Path) -> tuple[list[dict[str, Any]], str]:
    """
    Load everything other people can see from a .zip, extracted folder, or tweets.js:
    profile name/bio/location, posts, replies and reposts (tweets.js), Community
    posts (community-tweet.js), and the full text of long posts (note-tweet.js).
    Posts are de-duplicated by ID. Also returns the account handle.
    """
    found = _read_archive_files(source)
    handle = next((h for h in map(parse_account_handle, found["account"]) if h), "")
    loaded: list[dict[str, Any]] = []
    for raw in found["tweets"]:
        loaded.extend(parse_tweets_payload(raw))
    loaded.extend(_parse_optional("community-tweet.js", found["community"], parse_tweets_payload))
    tweets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for t in loaded:
        if t["id"] not in seen_ids:
            seen_ids.add(t["id"])
            tweets.append(t)
    notes = _parse_optional("note-tweet.js", found["notes"], parse_note_tweets)
    unmatched = attach_long_post_text(tweets, notes)
    if unmatched:
        print(
            f"[warn] {unmatched} long post(s) in note-tweet.js could not be matched to a post; "
            "only their cut-off text was scanned.",
            file=sys.stderr,
        )
    return profile_items(found["account"], found["profile"]) + tweets, handle


def tweet_url(tid: str, handle: str) -> str:
    if handle:
        return f"https://x.com/{handle}/status/{tid}"
    return f"https://x.com/i/web/status/{tid}"


def render_html(
    matches: list[dict[str, Any]],
    total_scanned: int,
    handle: str,
    rule_count: int,
    elapsed_s: float,
) -> str:
    own_count = sum(1 for m in matches if m["kind"] == "own")
    rt_count = sum(1 for m in matches if m["kind"] == "rt")
    profile_count = sum(1 for m in matches if m["kind"] == "profile")
    groups = sorted({g for m in matches for g in m["groups"]})

    rows_html: list[str] = []
    for m in matches:
        url = m.get("url") or tweet_url(m["id"], handle)
        kind = m["kind"]
        badge = {"rt": "REPOST", "profile": "PROFILE"}.get(kind, "OWN POST")
        badge_cls = {"rt": "badge-rt", "profile": "badge-profile"}.get(kind, "badge-own")
        groups_attr = html.escape(",".join(m["groups"]))
        matched_str = html.escape(", ".join(m["matched"]))
        text_html = html.escape(m["text"]).replace("\n", "<br>")
        date_str = html.escape(m["created_at"])
        tid = html.escape(m["id"])
        sev = int(m["severity"])
        sev_label = "custom term" if sev >= CUSTOM_SEVERITY else f"severity {sev}"

        rows_html.append(
            f'<div class="card" data-id="{tid}" data-kind="{kind}" data-groups="{groups_attr}" data-sev="{sev}">'
            f'  <label class="card-head">'
            f'    <input type="checkbox" class="done-box" data-id="{tid}">'
            f'    <span class="badge {badge_cls}">{badge}</span>'
            f'    <span class="sev sev-{sev}">{sev_label}</span>'
            f'    <span class="group">{html.escape(m["group"])}</span>'
            f'    <span class="date">{date_str}</span>'
            f'    <a class="open-link" href="{html.escape(url)}" target="_blank" rel="noopener noreferrer">Open on X &rarr;</a>'
            f'  </label>'
            f'  <div class="matched">Matched: <strong>{matched_str}</strong></div>'
            f'  <div class="tweet-text">{text_html}</div>'
            f'</div>'
        )

    group_options = "".join(
        f'<option value="{html.escape(g)}">{html.escape(g)}</option>' for g in groups
    )
    handle_label = f"@{html.escape(handle)}" if handle else "Unknown handle (using /i/web links)"
    cards_block = "\n".join(rows_html) if rows_html else '<p class="empty">No matches found! Your archive looks clean.</p>'

    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>SFWanizer Offline Report ({len(matches)} matches)</title>
<style>
  :root {{ color-scheme: dark; }}
  body {{ font-family: system-ui, -apple-system, sans-serif; background: #0f1419; color: #e7e9ea; margin: 0; padding: 24px; line-height: 1.45; }}
  .wrap {{ max-width: 900px; margin: 0 auto; }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  .stats {{ color: #8b98a5; font-size: 14px; margin-bottom: 16px; }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 10px; align-items: center; padding: 12px; background: #16181c; border: 1px solid #2f3336; border-radius: 10px; margin-bottom: 16px; position: sticky; top: 8px; z-index: 10; }}
  .toolbar select, .toolbar input[type="search"], .toolbar button {{ background: #202327; color: #e7e9ea; border: 1px solid #38444d; border-radius: 6px; padding: 6px 10px; font-size: 13px; }}
  .toolbar button {{ cursor: pointer; }}
  .toolbar button:hover {{ background: #2c3136; }}
  .toolbar label {{ font-size: 13px; display: inline-flex; align-items: center; gap: 5px; cursor: pointer; }}
  .progress {{ margin-left: auto; font-size: 13px; color: #8b98a5; }}
  .card {{ background: #16181c; border: 1px solid #2f3336; border-radius: 10px; padding: 12px 14px; margin-bottom: 10px; }}
  .card.is-done {{ opacity: 0.45; }}
  .card-head {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; cursor: pointer; margin-bottom: 6px; }}
  .badge {{ font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 999px; }}
  .badge-own {{ background: #1d9bf033; color: #6cb6ff; }}
  .badge-rt {{ background: #00ba7c33; color: #5ce1a8; }}
  .badge-profile {{ background: #f9188033; color: #ff7ab8; }}
  .group {{ font-size: 12px; color: #f7d98c; }}
  .sev {{ font-size: 11px; font-weight: 700; padding: 2px 7px; border-radius: 999px; background: #2f3336; color: #c4cfd6; }}
  .sev-4, .sev-5 {{ background: #f4212e33; color: #ff8a92; }}
  .sev-3 {{ background: #ff7a0033; color: #ffb066; }}
  .date {{ font-size: 12px; color: #8b98a5; }}
  .open-link {{ margin-left: auto; color: #1d9bf0; text-decoration: none; font-size: 13px; font-weight: 600; }}
  .open-link:hover {{ text-decoration: underline; }}
  .matched {{ font-size: 12px; color: #f8b4b4; margin-bottom: 6px; }}
  .tweet-text {{ font-size: 14px; color: #e7e9ea; word-break: break-word; }}
  .empty {{ color: #8b98a5; text-align: center; padding: 40px 0; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>SFWanizer Offline Checklist</h1>
  <div class="stats">
    Account: <strong>{handle_label}</strong> &middot;
    Scanned <strong>{total_scanned:,}</strong> posts against <strong>{rule_count:,}</strong> rules in {elapsed_s:.2f}s &middot;
    <strong>{len(matches):,}</strong> flagged ({profile_count:,} profile, {own_count:,} own, {rt_count:,} reposts)
  </div>
  <div class="toolbar">
    <select id="kindFilter">
      <option value="all">All types</option>
      <option value="own">Own posts only</option>
      <option value="rt">Reposts only</option>
      <option value="profile">Profile only</option>
    </select>
    <select id="sevFilter">
      <option value="1">All severities</option>
      <option value="2">Severity 2+</option>
      <option value="3">Severity 3+</option>
      <option value="4">Severity 4 + custom</option>
    </select>
    <select id="groupFilter">
      <option value="all">All categories</option>
      {group_options}
    </select>
    <input id="searchBox" type="search" placeholder="Filter text or term...">
    <label><input type="checkbox" id="hideDone"> Hide checked</label>
    <button type="button" id="resetChecks">Reset checks</button>
    <span class="progress" id="progressText"></span>
  </div>
  <div id="list">
    {cards_block}
  </div>
</div>
<script>
(function() {{
  const STORE_KEY = "sfwanizer_offline_done_v1";
  let done = {{}};
  try {{ done = JSON.parse(localStorage.getItem(STORE_KEY) || "{{}}"); }} catch (e) {{ done = {{}}; }}
  const cards = Array.from(document.querySelectorAll(".card"));
  const kindEl = document.getElementById("kindFilter");
  const groupEl = document.getElementById("groupFilter");
  const sevEl = document.getElementById("sevFilter");
  const searchEl = document.getElementById("searchBox");
  const hideDoneEl = document.getElementById("hideDone");
  const progEl = document.getElementById("progressText");

  function save() {{
    try {{ localStorage.setItem(STORE_KEY, JSON.stringify(done)); }} catch (e) {{}}
  }}

  function apply() {{
    const kind = kindEl.value;
    const grp = groupEl.value;
    const minSev = Number(sevEl.value);
    const q = searchEl.value.trim().toLowerCase();
    const hideDone = hideDoneEl.checked;
    let visible = 0, checkedCount = 0;

    cards.forEach(c => {{
      const id = c.dataset.id;
      const isDone = !!done[id];
      if (isDone) checkedCount++;
      c.classList.toggle("is-done", isDone);
      const box = c.querySelector(".done-box");
      if (box) box.checked = isDone;

      let show = true;
      if (kind !== "all" && c.dataset.kind !== kind) show = false;
      if (grp !== "all" && !c.dataset.groups.split(",").includes(grp)) show = false;
      if (Number(c.dataset.sev) < minSev) show = false;
      if (hideDone && isDone) show = false;
      if (q && !c.textContent.toLowerCase().includes(q)) show = false;
      c.style.display = show ? "" : "none";
      if (show) visible++;
    }});
    progEl.textContent = `${{checkedCount}}/${{cards.length}} checked · ${{visible}} shown`;
  }}

  cards.forEach(c => {{
    const box = c.querySelector(".done-box");
    if (!box) return;
    box.addEventListener("change", () => {{
      if (box.checked) done[c.dataset.id] = true;
      else delete done[c.dataset.id];
      save();
      apply();
    }});
  }});

  [kindEl, sevEl, groupEl, hideDoneEl].forEach(el => el.addEventListener("change", apply));
  searchEl.addEventListener("input", apply);
  document.getElementById("resetChecks").addEventListener("click", () => {{
    if (!confirm("Clear all checkmarks?")) return;
    done = {{}};
    save();
    apply();
  }});
  apply();
}})();
</script>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Offline, multi-core X Data Archive scanner (no scraping, no X rate limits)."
    )
    parser.add_argument(
        "archive",
        type=Path,
        help="Path to X archive .zip, extracted archive folder, or tweets.js file",
    )
    parser.add_argument(
        "-o", "--output",
        type=Path,
        default=Path("sfwanizer_report.html"),
        help="Output HTML checklist path (default: sfwanizer_report.html)",
    )
    parser.add_argument(
        "--json",
        type=Path,
        default=None,
        help="Optional path to also write raw JSON matches",
    )
    parser.add_argument(
        "--handle",
        type=str,
        default="",
        help="Your X handle (auto-detected from data/account.js if omitted)",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=default_workers(),
        help=f"Number of worker processes (default: {default_workers()} on this PC)",
    )
    parser.add_argument(
        "--dict",
        dest="dict_path",
        type=Path,
        default=None,
        help="Path to local dsojevic en.json (otherwise auto-fetched & cached once)",
    )
    parser.add_argument(
        "--tags",
        type=str,
        default=",".join(DEFAULT_DICT_TAGS),
        help=(
            "Comma-separated dictionary tags to include, or 'all' (default: all). "
            "Tags: general, sexual, racial, religious, lgbtq, shock"
        ),
    )
    parser.add_argument(
        "--min-severity",
        type=int,
        choices=(1, 2, 3, 4),
        default=1,
        help="Skip dictionary words milder than this (1 mild .. 4 severe; default: 1, flag everything)",
    )
    parser.add_argument(
        "--terms",
        type=Path,
        default=None,
        help="Optional local text file of extra phrases to match (one per line, optional 'category: phrase')",
    )
    parser.add_argument(
        "--no-dict",
        action="store_true",
        help="Skip the profanity dictionary (requires --terms)",
    )
    parser.add_argument(
        "--compounds",
        action="store_true",
        help=(
            "Also find dictionary words inside longer words (e.g. a word + 'hole'). "
            "Finds more, but also innocent words; these hits are labelled 'compound:'"
        ),
    )
    args = parser.parse_args()

    workers = max(1, min(args.workers, os.cpu_count() or 4))
    dict_tags = tuple(t.strip().lower() for t in args.tags.split(",") if t.strip()) or DEFAULT_DICT_TAGS
    t0 = time.perf_counter()

    print(f"Loading archive from {args.archive}...")
    try:
        tweets, detected_handle = load_archive(args.archive)
    except Exception as exc:
        print(f"Error loading archive: {exc}", file=sys.stderr)
        return 1

    try:
        custom_terms = load_custom_terms(args.terms)
    except Exception as exc:
        print(f"Error loading terms file: {exc}", file=sys.stderr)
        return 1

    handle = args.handle.strip().lstrip("@") or detected_handle
    dict_entries = load_dict_json(args.dict_path, args.no_dict)
    known_tags = sorted({str(t) for e in dict_entries if isinstance(e, dict) for t in e.get("tags") or []})
    unknown_tags = [t for t in dict_tags if t != "all" and t not in known_tags]
    if dict_entries and unknown_tags:
        print(
            f"[warn] Unknown --tags value(s): {', '.join(unknown_tags)}. "
            f"Available: all, {', '.join(known_tags)}.",
            file=sys.stderr,
        )
    rule_specs = build_rule_specs(dict_entries, dict_tags, custom_terms, args.min_severity, args.compounds)

    if not rule_specs:
        print(
            "Error: No matching rules loaded. Provide a dictionary (--dict or allow auto-fetch) "
            "and/or a local --terms file.",
            file=sys.stderr,
        )
        return 1

    print(
        f"Scanning {len(tweets):,} posts against {len(rule_specs):,} rules "
        f"using {workers} low-priority worker(s)..."
    )

    matches: list[dict[str, Any]] = []
    if tweets:
        chunk_size = max(100, min(500, (len(tweets) + workers * 4 - 1) // (workers * 4)))
        chunks = [tweets[i : i + chunk_size] for i in range(0, len(tweets), chunk_size)]

        if workers == 1 or len(chunks) == 1:
            _init_worker(rule_specs)
            for ch in chunks:
                matches.extend(_scan_chunk(ch))
        else:
            with concurrent.futures.ProcessPoolExecutor(
                max_workers=workers,
                initializer=_init_worker,
                initargs=(rule_specs,),
            ) as pool:
                for res in pool.map(_scan_chunk, chunks):
                    matches.extend(res)

    # Profile first (it's what everyone sees), then worst first: custom terms,
    # then severity 4 down to 1; archive order within a level.
    matches.sort(key=lambda m: (m["kind"] != "profile", -m["severity"]))

    elapsed = time.perf_counter() - t0
    html_out = render_html(matches, len(tweets), handle, len(rule_specs), elapsed)
    args.output.write_text(html_out, encoding="utf-8")

    if args.json:
        args.json.write_text(json.dumps(matches, indent=2, ensure_ascii=False), encoding="utf-8")

    counts = {k: sum(1 for m in matches if m["kind"] == k) for k in ("profile", "own", "rt")}
    print(
        f"Done in {elapsed:.2f}s! Flagged {len(matches):,} of {len(tweets):,} items "
        f"({counts['profile']:,} profile, {counts['own']:,} own, {counts['rt']:,} reposts)."
    )
    print(f"Checklist saved to: {args.output.resolve()}")
    if args.json:
        print(f"JSON saved to:      {args.json.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
