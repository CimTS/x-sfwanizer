# x-sfwanizer

Tired of being gross. Made a tool to fix that. Download your data, run the sfwanizer, clean up your act. You're a professional, act like it.

**x-sfwanizer** is a zero-dependency, offline Python CLI that scans your official **X (Twitter) Data Archive** for red-flag posts and reposts, then generates an interactive HTML checklist with direct links so you can review and clean them up at your own pace.

No profanity or slurs are stored in this repository—matching rules come from an external pinned dictionary file and/or your own local `--terms` file.

## Why Offline?

Browser scripts and bots that scrape X Search or auto-click delete buttons violate X's Terms of Service and frequently trip rate limits, CAPTCHA loops, or account locks. Scanning your official data archive locally:
- Makes **zero requests to X** during scanning
- Catches **every post and repost** you've ever made (including old ones X Search misses)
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
- Click **Open on X →** on any item to jump straight to the post to delete or un-repost it
- Filter by **Own posts vs. Reposts**, category, search text, or **Hide checked**
- Checkboxes are saved in your browser's `localStorage` so you can work through the list across multiple sessions

## CLI Options

| Flag | Default | Description |
| :--- | :--- | :--- |
| `archive` | *(required)* | Path to your X archive `.zip`, extracted folder, or `tweets.js` |
| `-o`, `--output` | `sfwanizer_report.html` | Output HTML checklist path |
| `--workers N` | `2–4` (half of CPU cores, max 4) | Number of low-priority worker processes |
| `--json FILE` | *(none)* | Also export raw matches as JSON |
| `--handle NAME` | *(auto-detected)* | Override the X handle used in generated links (auto-read from `data/account.js`) |
| `--dict FILE` | *(auto-cached)* | Path to a local `dsojevic/profanity-list` `en.json` file |
| `--tags LIST` | `racial,religious,lgbtq` | Comma-separated dictionary tags to include, or `all` |
| `--terms FILE` | *(none)* | Optional local text file of extra words/phrases to match |
| `--no-dict` | `false` | Skip the profanity dictionary (use with `--terms`) |

### Custom `--terms` File Format

Create a local text file (e.g., `my_terms.txt` — ignored by `.gitignore`) with one word or phrase per line. Lines starting with `#` are comments, and you can optionally prefix lines with `category:` to group matches in the report:

```text
# Example local terms file
old-employer: acme corp
cringe: some phrase you regret
another phrase
```

### Examples

```bash
# Default scan (pinned dictionary, racial/religious/lgbtq tags)
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip

# Scan with all dictionary tags + your own local terms file
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip --tags all --terms my_terms.txt

# 100% offline scan using only your own local terms file + JSON export
python3 sfwanizer_scan.py ~/Downloads/twitter-archive.zip --no-dict --terms my_terms.txt --json matches.json
```

## Dictionary Source

On first run (unless `--dict` or `--no-dict` is passed), the script downloads [`dsojevic/profanity-list`](https://github.com/dsojevic/profanity-list) `en.json` pinned to commit `c27924319aa9bd6f917e3782b4f4b6604a50b652` and caches it locally at `~/.cache/sfwanizer/en.json`.

## Privacy

Everything runs locally on your machine. Your archive, custom terms file, and generated report never leave your computer.

## License

See [LICENSE](LICENSE).
