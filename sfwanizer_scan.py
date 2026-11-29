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
import concurrent.futures
import html
import json
import os
import re
import sys
import time
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

DICT_URL = (
    "https://raw.githubusercontent.com/dsojevic/profanity-list/"
    "c27924319aa9bd6f917e3782b4f4b6604a50b652/en.json"
)
DEFAULT_DICT_TAGS = ("racial", "religious", "lgbtq")
DEFAULT_CACHE_PATH = Path.home() / ".cache" / "sfwanizer" / "en.json"


def default_workers() -> int:
    cpus = os.cpu_count() or 4
    # Use multiple cores while keeping CPU usage gentle (2 to 4 workers by default).
    return max(2, min(4, cpus // 2))


def phrase_to_pattern(term: str) -> str:
    parts = [re.escape(p) for p in term.strip().split()]
    return r"\b" + r"\s+".join(parts) + r"\b"


def glob_to_pattern(match: str) -> str:
    out: list[str] = []
    n = len(match)
    for i, ch in enumerate(match):
        if ch == "*" and i > 0:
            out.append(re.escape(match[i - 1]) + "*")
        elif ch == "*" and i == 0:
            out.append(".*")
        elif i + 1 < n and match[i + 1] == "*":
            continue
        else:
            out.append(re.escape(ch))
    return r"\b" + "".join(out) + r"\b"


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
    Blank lines and lines starting with '#' are ignored.
    Optionally prefix a line with 'category: phrase' to group matches.
    """
    if terms_path is None:
        return []
    if not terms_path.is_file():
        raise FileNotFoundError(f"Terms file not found: {terms_path}")

    terms: list[tuple[str, str]] = []
    for raw_line in terms_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" in line:
            group, phrase = line.split(":", 1)
            group = group.strip() or "custom"
            phrase = phrase.strip()
        else:
            group, phrase = "custom", line
        if phrase:
            terms.append((group, phrase))
    return terms


def build_rule_specs(
    dict_entries: list[dict[str, Any]],
    dict_tags: tuple[str, ...],
    custom_terms: list[tuple[str, str]],
) -> list[tuple[str, str, str]]:
    """Return list of (group, term_label, regex_pattern)."""
    specs: list[tuple[str, str, str]] = []
    for group, term in custom_terms:
        specs.append((group, term, phrase_to_pattern(term)))

    use_all_tags = "all" in dict_tags
    for entry in dict_entries:
        if not isinstance(entry, dict) or not entry.get("match"):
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
        for part in str(entry["match"]).split("|"):
            part = part.strip().lower()
            if not part:
                continue
            pat = glob_to_pattern(part)
            try:
                re.compile(pat, re.IGNORECASE)
            except re.error:
                continue
            specs.append((f"dict:{matched_tag}", part.replace("*", ""), pat))
    return specs


# Worker globals (initialized once per worker process)
_WORKER_RULES: list[tuple[str, str, re.Pattern[str]]] = []


def _init_worker(rule_specs: list[tuple[str, str, str]]) -> None:
    global _WORKER_RULES
    try:
        os.nice(10)  # Lower CPU scheduling priority so the system stays snappy
    except OSError:
        pass
    _WORKER_RULES = [
        (group, term, re.compile(pat, re.IGNORECASE))
        for group, term, pat in rule_specs
    ]


def _scan_chunk(chunk: list[dict[str, Any]]) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    for item in chunk:
        text = item["text"]
        hits: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for group, term, regex in _WORKER_RULES:
            if regex.search(text):
                key = (group, term)
                if key not in seen:
                    seen.add(key)
                    hits.append(key)
        if hits:
            matches.append(
                {
                    "id": item["id"],
                    "created_at": item["created_at"],
                    "is_rt": item["is_rt"],
                    "text": text,
                    "group": hits[0][0],
                    "groups": sorted({g for g, _ in hits}),
                    "matched": [t for _, t in hits[:8]],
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
                "is_rt": is_rt,
                "text": text,
            }
        )
    return tweets


def parse_account_handle(raw: str) -> str:
    try:
        data = json.loads(strip_ytd_prefix(raw))
        if isinstance(data, list) and data:
            acc = data[0].get("account", data[0])
            username = acc.get("username")
            if isinstance(username, str) and username.strip():
                return username.strip().lstrip("@")
    except Exception:
        pass
    return ""


def load_archive(source: Path) -> tuple[list[dict[str, Any]], str]:
    """Load tweets and optional account handle from a .zip, directory, or .js/.json file."""
    tweets: list[dict[str, Any]] = []
    handle = ""

    if source.is_file() and source.suffix.lower() == ".zip":
        with zipfile.ZipFile(source, "r") as zf:
            names = zf.namelist()
            for name in names:
                base = name.rsplit("/", 1)[-1].lower()
                if base == "account.js":
                    handle = parse_account_handle(zf.read(name).decode("utf-8", errors="replace"))
            tweet_files = sorted(
                n for n in names
                if re.match(r"(?:^|.*/)tweets?(?:-part\d+)?\.js$", n, re.IGNORECASE)
            )
            if not tweet_files:
                raise FileNotFoundError(f"No tweets.js found inside {source}")
            for name in tweet_files:
                tweets.extend(parse_tweets_payload(zf.read(name).decode("utf-8", errors="replace")))
        return tweets, handle

    if source.is_dir():
        for acc_path in (source / "data" / "account.js", source / "account.js"):
            if acc_path.is_file():
                handle = parse_account_handle(acc_path.read_text(encoding="utf-8", errors="replace"))
                break
        search_dirs = [source / "data", source]
        found_files: list[Path] = []
        for d in search_dirs:
            if d.is_dir():
                for p in sorted(d.iterdir()):
                    if p.is_file() and re.match(r"^tweets?(?:-part\d+)?\.js$", p.name, re.IGNORECASE):
                        found_files.append(p)
                if found_files:
                    break
        if not found_files:
            raise FileNotFoundError(f"No tweets.js found in {source} or {source / 'data'}")
        for p in found_files:
            tweets.extend(parse_tweets_payload(p.read_text(encoding="utf-8", errors="replace")))
        return tweets, handle

    if source.is_file():
        tweets.extend(parse_tweets_payload(source.read_text(encoding="utf-8", errors="replace")))
        acc_sibling = source.parent / "account.js"
        if acc_sibling.is_file():
            handle = parse_account_handle(acc_sibling.read_text(encoding="utf-8", errors="replace"))
        return tweets, handle

    raise FileNotFoundError(f"Path not found: {source}")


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
    own_count = sum(1 for m in matches if not m["is_rt"])
    rt_count = sum(1 for m in matches if m["is_rt"])
    groups = sorted({g for m in matches for g in m["groups"]})

    rows_html: list[str] = []
    for m in matches:
        url = tweet_url(m["id"], handle)
        kind = "rt" if m["is_rt"] else "own"
        badge = "REPOST" if m["is_rt"] else "OWN POST"
        badge_cls = "badge-rt" if m["is_rt"] else "badge-own"
        groups_attr = html.escape(",".join(m["groups"]))
        matched_str = html.escape(", ".join(m["matched"]))
        text_html = html.escape(m["text"]).replace("\n", "<br>")
        date_str = html.escape(m["created_at"])
        tid = html.escape(m["id"])

        rows_html.append(
            f'<div class="card" data-id="{tid}" data-kind="{kind}" data-groups="{groups_attr}">'
            f'  <label class="card-head">'
            f'    <input type="checkbox" class="done-box" data-id="{tid}">'
            f'    <span class="badge {badge_cls}">{badge}</span>'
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
  .group {{ font-size: 12px; color: #f7d98c; }}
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
    <strong>{len(matches):,}</strong> flagged ({own_count:,} own, {rt_count:,} reposts)
  </div>
  <div class="toolbar">
    <select id="kindFilter">
      <option value="all">All types</option>
      <option value="own">Own posts only</option>
      <option value="rt">Reposts only</option>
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
  const searchEl = document.getElementById("searchBox");
  const hideDoneEl = document.getElementById("hideDone");
  const progEl = document.getElementById("progressText");

  function save() {{
    try {{ localStorage.setItem(STORE_KEY, JSON.stringify(done)); }} catch (e) {{}}
  }}

  function apply() {{
    const kind = kindEl.value;
    const grp = groupEl.value;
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

  [kindEl, groupEl, hideDoneEl].forEach(el => el.addEventListener("change", apply));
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
        help="Comma-separated dictionary tags to include, or 'all' (default: racial,religious,lgbtq)",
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
    rule_specs = build_rule_specs(dict_entries, dict_tags, custom_terms)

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

    # Deduplicate by tweet ID while preserving order
    seen_ids: set[str] = set()
    unique_tweets: list[dict[str, Any]] = []
    for tw in tweets:
        if tw["id"] not in seen_ids:
            seen_ids.add(tw["id"])
            unique_tweets.append(tw)

    matches: list[dict[str, Any]] = []
    if unique_tweets:
        chunk_size = max(100, min(500, (len(unique_tweets) + workers * 4 - 1) // (workers * 4)))
        chunks = [unique_tweets[i : i + chunk_size] for i in range(0, len(unique_tweets), chunk_size)]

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

    elapsed = time.perf_counter() - t0
    html_out = render_html(matches, len(unique_tweets), handle, len(rule_specs), elapsed)
    args.output.write_text(html_out, encoding="utf-8")

    if args.json:
        args.json.write_text(json.dumps(matches, indent=2, ensure_ascii=False), encoding="utf-8")

    own_n = sum(1 for m in matches if not m["is_rt"])
    rt_n = sum(1 for m in matches if m["is_rt"])
    print(
        f"Done in {elapsed:.2f}s! Flagged {len(matches):,} of {len(unique_tweets):,} posts "
        f"({own_n:,} own, {rt_n:,} reposts)."
    )
    print(f"Checklist saved to: {args.output.resolve()}")
    if args.json:
        print(f"JSON saved to:      {args.json.resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
