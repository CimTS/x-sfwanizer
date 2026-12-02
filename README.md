# x-sfwanizer

Tired of being gross. Made a tool to fix that. Download your data, run the sfwanizer, clean up your act. You're a professional, act like it.

**x-sfwanizer** is a zero-dependency, offline Python CLI that scans your official **X (Twitter) Data Archive** for red-flag posts and reposts, then generates an interactive HTML checklist with direct links so you can review and clean them up at your own pace.

No profanity or slurs are stored in this repository—matching rules come from an external pinned dictionary file and/or your own local `--terms` file.

## Why Offline?

Browser scripts and bots that scrape X Search or auto-click delete buttons violate X's Terms of Service and frequently trip rate limits, CAPTCHA loops, or account locks. Scanning your official data archive locally:
- Makes **zero requests to X** during scanning
- Covers the posts, replies, reposts, and Community posts in your archive, including old ones X Search misses (see [What gets scanned](#what-gets-scanned) for the limits)
- Never asks for your X login, cookies, or API keys
- Uses multiple CPU cores at low scheduling priority (`nice`) so it finishes in seconds without bogging down your PC

## Requirements

- **Python 3.9+** (standard library only — no `pip install` needed)

## Quick Start

### 1. Request your X Data Archive
On X, go to **Settings and privacy → Your account → Download an archive of your data**. X usually takes ~24 hours to prepare the `.zip`.

### 2. Clone this repo
```bash
git clone https://github.com/CimTS/x-sfwanizer.git
cd x-sfwanizer
```

### 3. Run the scanner
Point `sfwanizer_scan.py` directly at your downloaded `.zip` (or an unzipped archive folder, or `data/tweets.js`):

```bash
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip
```

### 4. Open the checklist
Open `sfwanizer_report.html` in any browser:
- Your **profile** (display name, bio, location) comes first. Posts follow **worst first**: your custom terms, then severity 4 down to 1
- Click **Open on X →** on any item to jump straight to the post to delete or un-repost it (profile items open your profile settings)
- Filter by **Profile / Own posts / Reposts**, severity, category, search text, or **Hide checked**
- Checkboxes are saved in your browser's `localStorage` so you can work through the list across multiple sessions

## What gets scanned

| Archive file | What it is | Scanned? |
| :--- | :--- | :--- |
| `account.js`, `profile.js` | Your display name, bio and location | Yes: listed first, linked to your profile settings |
| `tweets.js` (and `tweets-partN.js`) | Your posts, replies and reposts | Yes |
| `community-tweet.js` | Posts you made inside X Communities | Yes |
| `note-tweet.js` | Full text of long posts (over 280 characters) | Yes: replaces the cut-off copy in `tweets.js` |
| `like.js` | Posts you liked | No: likes are hidden on X by default |
| Direct messages | Private messages | No: not public |

**How words are matched**
- Every dictionary tag is used by default. The tags are `general` (everyday swearing), `sexual`, `racial`, `religious`, `lgbtq` and `shock`.
- Common word endings are included, so a word in the dictionary also catches its `-s`, `-ed`, `-ing`, `-in'`, `-er`, `-y` and `-ier` forms. The usual spelling changes are covered too: a dropped final `e`, `y` becoming `ies`, and a doubled last letter (`-tting`, `-tty`).
- A space or hyphen in a dictionary entry also matches a space, hyphen, underscore or no gap at all. An underscore next to a word doesn't hide it (`word_word`).
- **`--compounds`** (off by default) also finds a dictionary word *inside* a longer word, such as a word with `hole` or `head` attached. It only does this for words of at least 4 letters with severity 2 or higher. These hits are labelled `compound:` in the category filter, because they include more innocent words.
- The dictionary's own `exceptions` are honoured. A short built-in list of words that are innocent nearly every time (e.g. "cumin", "therapist") is never flagged. A word with a common crude meaning stays flagged so you can judge it yourself.
- Other people's `@handles` and link codes are ignored for dictionary words, because they aren't your words. Your own `--terms` are matched against the full text, so you can search for a handle.
- X's HTML entities (`&amp;`) are decoded, and styled Unicode letters (𝐛𝐨𝐥𝐝, 𝘪𝘵𝘢𝘭𝘪𝘤) are folded to plain letters.

**Known limits**
- **Reposts are often cut off.** The archive stores a repost as `RT @user: …` trimmed to about 140 characters. Words after the cut can't be scanned, so skim long reposts yourself.
- Matching is word-based. Creative misspellings can still slip through. So can words hidden inside longer words or hashtags (`#wordword`) unless you use `--compounds`. Add the ones you know about to a `--terms` file.
- Words that aren't in the dictionary at all are never found. Some common compound insults are missing from it, so add them to your `--terms` file.

## CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `archive` | *(required)* | Path to your X archive `.zip`, extracted folder, or `tweets.js` |
| `-o`, `--output` | `sfwanizer_report.html` | Output HTML checklist path |
| `--workers N` | `2–4` (half of CPU cores, max 4) | Number of low-priority worker processes |
| `--json FILE` | *(none)* | Also export raw matches as JSON |
| `--handle NAME` | *(auto-detected)* | Override the X handle used in generated links (auto-read from `data/account.js`) |
| `--dict FILE` | *(auto-cached)* | Path to a local `dsojevic/profanity-list` `en.json` file |
| `--tags LIST` | `all` | Comma-separated dictionary tags to include: `general`, `sexual`, `racial`, `religious`, `lgbtq`, `shock`, or `all` |
| `--min-severity N` | `1` | Skip dictionary words milder than this (1 mild, 2 medium, 3 strong, 4 severe) |
| `--terms FILE` | *(none)* | Optional local text file of extra words/phrases to match (exact phrase, any case) |
| `--no-dict` | `false` | Skip the profanity dictionary (use with `--terms`) |
| `--compounds` | `false` | Also find dictionary words inside longer words (see above) |

### Custom `--terms` File Format

Create a local text file (e.g., `my_terms.txt` — ignored by `.gitignore`) with one word or phrase per line.
- A line starting with `#` and then a space is a comment. A line like `#hashtag` is a term.
- You can prefix a line with a category name, a colon and a space (`work: acme corp`) to group its matches in the report. Text like `12:30` or `https://example.com` has no space after the colon, so it is kept whole.

```text
# Example local terms file
old-employer: acme corp
cringe: some phrase you regret
#oldhashtag
@an_old_account
another phrase
```

### Examples

```bash
# Default scan (pinned dictionary, every tag, every severity)
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip

# Skip the mildest words (severity 1) and add your own local terms file
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip --min-severity 2 --terms my_terms.txt

# Also look inside longer words (finds more, check these hits carefully)
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip --compounds

# Only slurs
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip --tags racial,lgbtq

# 100% offline scan using only your own local terms file + JSON export
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip --no-dict --terms my_terms.txt --json matches.json
```

## Dictionary Source

On first run (unless `--dict` or `--no-dict` is passed), the script downloads [`dsojevic/profanity-list`](https://github.com/dsojevic/profanity-list) `en.json` pinned to commit `c27924319aa9bd6f917e3782b4f4b6604a50b652` and caches it locally at `~/.cache/sfwanizer/en.json`.

## Tests

```bash
python3 -m unittest -v test_sfwanizer
```

The tests use a made-up dictionary, so the repository still stores no real profanity.

## Privacy

Everything runs locally on your machine. Your archive, custom terms file, and generated report never leave your computer.

## License

See [LICENSE](LICENSE).
