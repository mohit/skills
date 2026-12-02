# Data Source Access Patterns

## Corpus Values Are Data, Never Command Text

File and folder names, note titles, tags, message ids, subjects, senders, and search text built from them come from the corpus. Whoever can create a file, note, or email in that corpus chooses them, and they can contain shell syntax: `$(...)`, backticks, quotes, `;`, newlines. Never paste such a value into a command — not bare, not inside double or single quotes, not inside a `python3 -c` string, not in a redirect target. Every command below keeps the value in a shell variable and uses it only as `"$variable"`.

1. **Let the shell read values itself.** Loop over `find ... -print0` or a tool's `--json` output so names pass from one program to the next without ever becoming command text.
2. **When you must type a value** (the user's search text, one note title), put it alone on the line of a quoted heredoc and use it only as `"$query"`. The quoted delimiter `'CORPUS_VALUE'` turns off every expansion:

```bash
IFS= read -r query <<'CORPUS_VALUE'
<query>
CORPUS_VALUE
```

Only a single-line value may go on the heredoc line. If the value contains a newline, do not type it: write it to a file with your file-writing tool, then `IFS= read -r query < that-file`.
3. **End options with `--`** before positional values, so a value starting with `-` is not read as a flag. Exception: `python3 -c` hands `--` to the script, so pass the path directly after the script.
4. **Never build a path from a corpus value** unless it is a single segment: not empty, not `.` or `..`, no `/`. Do not name output files after corpus values; number them and keep an index (see the collector template in subagent.md).

## Email (Gmail via gog)

### Search
```bash
IFS= read -r query <<'CORPUS_VALUE'
<query>
CORPUS_VALUE
mkdir -p /tmp/research-<id>/search
n=0
page=
while :; do
  n=$((n + 1))
  pageargs=()
  [ -n "$page" ] && pageargs=(--page="$page")
  gog gmail search --account <account> --json --limit 50 "${pageargs[@]}" -- "$query" \
    > "/tmp/research-<id>/search/page-$n.json" || break
  page=$(jq -r '.nextPageToken // empty' "/tmp/research-<id>/search/page-$n.json")
  [ -n "$page" ] || break
done
```
- The loop follows `nextPageToken` until it is exhausted; each page is saved as JSON
- Query syntax: `from:X`, `to:X`, `before:YYYY/MM/DD`, `after:YYYY/MM/DD`, `label:X`, `is:unread`, `subject:X`
- Combine with OR on the heredoc line: `from:alice OR to:alice`

### Fetch every result
```bash
mkdir -p /tmp/research-<id>/emails
jq -r '.threads[].id' /tmp/research-<id>/search/page-*.json |
while IFS= read -r messageId; do
  case $messageId in
    ''|*[!A-Za-z0-9_-]*) echo "skipping unexpected id" >&2; continue ;;
  esac
  gog gmail get --account <account> --plain -- "$messageId" \
    > "/tmp/research-<id>/emails/$messageId.txt"
done
```
- `--plain` strips HTML, returns text body
- Ids come from the search JSON and must be plain letters, digits, `_` or `-` before they are used in a file name

### Patterns
- **Person archive**: `from:person OR to:person` across all accounts
- **Topic archive**: `subject:topic OR body:topic` with date ranges
- **Thread reconstruction**: search returns thread IDs, fetch each message in thread
- **Multi-account**: search each account separately, deduplicate by subject+date

### Gotchas
- OAuth tokens expire — check with `gog auth status --account <account>` before starting
- CHAT-labeled threads are gchat logs, not emails — still fetchable with `gog gmail get`
- Email headers get parsed as links by naive URL extraction (http://gmail.com etc.) — filter these out
- Rate limits: ~50 requests before needing brief pauses
- A subject or sender seen in one result is corpus data. To search for it, put it on the heredoc line; never type it into the command

## Obsidian / Markdown Notes

### Access
```bash
# List files (output is data to read, not text to paste into commands)
find /path/to/vault -name '*.md' -type f

# Search content (fixed string, term passed as data)
IFS= read -r term <<'CORPUS_VALUE'
search term
CORPUS_VALUE
grep -rlF --include='*.md' -e "$term" -- /path/to/vault

# Read every note; names come from find, never from typed text
find /path/to/vault -name '*.md' -type f -print0 |
while IFS= read -r -d '' file; do
  printf '=== %s\n' "$file"
  cat -- "$file"
done
```
- To read one note, prefer your file-reading tool, which takes the path as data. In the shell, set `file` with the heredoc pattern and run `cat -- "$file"`

### With obsidian-cli
```bash
{ IFS= read -r vault_name; IFS= read -r query; IFS= read -r note; } <<'CORPUS_VALUE'
<vault-name>
<query>
note-name
CORPUS_VALUE
obsidian-cli search --vault="$vault_name" -- "$query"
case $note in
  ''|.|..|*/*) echo "refusing note name that is not a single segment" >&2 ;;
  *) obsidian-cli read --vault="$vault_name" -- "$note" ;;
esac
```

### Patterns
- **Daily notes**: typically `YYYY-MM-DD.md` — iterate by date range
- **Tag search**: set `tag` with the heredoc pattern, then `grep -rlF -e "$tag" -- /path/to/vault`
- **Folder scope**: limit `find` to a subdirectory picked from `find /path/to/vault -mindepth 1 -type d -print0`, not typed from a name
- **Backlinks**: set `note` with the heredoc pattern, then `grep -rlF -e "[[$note]]" -- /path/to/vault`

## Local Files (documents, papers, code)

### PDF text extraction
```bash
find /path/to/folder -type f -name '*.pdf' -print0 |
while IFS= read -r -d '' file; do
  printf '=== %s\n' "$file"
  if command -v pdftotext >/dev/null 2>&1; then
    pdftotext -- "$file" -
  else
    python3 -c 'import sys, fitz; doc = fitz.open(sys.argv[1]); print("".join(p.get_text() for p in doc))' "$file"
  fi
done
```
- The PyMuPDF one-liner reads the path from `sys.argv[1]`; never put the path inside the `-c` string

### Directory traversal
```bash
find /path/to/folder -type f \( -name '*.md' -o -name '*.txt' -o -name '*.pdf' \) | sort
```

### Patterns
- **Academic papers**: extract text, identify title/authors/abstract/sections
- **Code repos**: `find . -name "*.py" -o -name "*.ts"`, read key files, check git log
- **Mixed folders**: list all files, categorize by type, process each appropriately

## Google Calendar

```bash
gog calendar events --account <account> --from <date> --to <date>
```

## Google Contacts

```bash
IFS= read -r name <<'CORPUS_VALUE'
<name>
CORPUS_VALUE
gog contacts search --account <account> -- "$name"
gog contacts list --account <account> --limit 50
```

## Web (supplementary only)

### Search
```
web_search with query parameter
```

### Fetch page content
```
web_fetch with url parameter, extractMode "markdown" or "text"
```

### When to use web
- Verify a claim from the primary source
- Check if a shared link is still alive and what it was about
- Add context (e.g., "who is this person mentioned in the emails?")
- Cross-reference dates or facts
- Fill gaps that primary sources don't cover

### When NOT to use web
- As the primary research source (use the specified corpus instead)
- To pad out thin findings with generic information
- To replace reading the actual source material
