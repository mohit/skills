# Data Source Access Patterns

## Email (Gmail via gog)

### Search
```bash
gog gmail search --account <account> "<query>" --limit 50 [--page <token>]
```
- Paginate with `--page` token from output until exhausted
- Query syntax: `from:X`, `to:X`, `before:YYYY/MM/DD`, `after:YYYY/MM/DD`, `label:X`, `is:unread`, `subject:X`
- Combine with OR: `"from:alice OR to:alice"`
- Add `--json` for structured output

### Fetch single email
```bash
gog gmail get <messageId> --account <account> --plain
```
- `--plain` strips HTML, returns text body
- Dump to file for processing: `> /tmp/research-<id>/emails/<messageId>.txt`

### Patterns
- **Person archive**: `"from:person OR to:person"` across all accounts
- **Topic archive**: `"subject:topic OR body:topic"` with date ranges
- **Thread reconstruction**: search returns thread IDs, fetch each message in thread
- **Multi-account**: search each account separately, deduplicate by subject+date

### Gotchas
- OAuth tokens expire — check with `gog auth status --account <account>` before starting
- CHAT-labeled threads are gchat logs, not emails — still fetchable with `gog gmail get`
- Email headers get parsed as links by naive URL extraction (http://gmail.com etc.) — filter these out
- Rate limits: ~50 requests before needing brief pauses

## Obsidian / Markdown Notes

### Access
```bash
# List files
find /path/to/vault -name "*.md" -type f

# Search content
grep -rl "search term" /path/to/vault --include="*.md"

# Read file
export CORPUS_ROOT="/path/to/vault" CANDIDATE="/path/to/vault/filename.md" MAX_BYTES="${MAX_BYTES:-1048576}"
python3 - <<'PY'
import os, stat, sys

def open_in_root(root, candidate):
    cand = os.path.abspath(candidate)
    for base in (os.path.abspath(root), os.path.realpath(root)):
        rel = os.path.relpath(cand, base)
        if rel not in (".", "..") and not rel.startswith("../"):
            break
    else:
        raise PermissionError("outside the corpus root")
    *dirs, name = rel.split("/")
    dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in dirs:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=dfd)
    finally:
        os.close(dfd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise PermissionError("not a regular file")
    return fd

cand, cap = os.environ["CANDIDATE"], int(os.environ["MAX_BYTES"])
try:
    fd = open_in_root(os.environ["CORPUS_ROOT"], cand)
except OSError as exc:
    sys.exit(f"skipped {cand}: {exc.strerror or exc}")
data = bytearray()
while len(data) < cap:
    chunk = os.read(fd, min(cap - len(data), 1 << 20))
    if not chunk:
        break
    data += chunk
sys.stdout.buffer.write(data)
if len(data) == cap and os.read(fd, 1):
    print(f"truncated {cand} at {cap} bytes", file=sys.stderr)
PY
```

Never read corpus files with `cat`, `less`, `head`, or an editor. `CORPUS_ROOT` is the folder the user asked you to research. The reader walks from it one component at a time and refuses symlinks, fifos, devices, and anything outside it. It copies at most `MAX_BYTES` from a single file.

### With obsidian-cli
```bash
obsidian-cli search "query" --vault <vault-name>
obsidian-cli read "note-name" --vault <vault-name>
```

### Patterns
- **Daily notes**: typically `YYYY-MM-DD.md` — iterate by date range
- **Tag search**: `grep -rl "#tagname" /path/to/vault`
- **Folder scope**: limit `find` to specific subdirectory
- **Backlinks**: grep for `[[note-name]]` across vault

## Local Files (documents, papers, code)

Read every local file through the "Read file" command above (text, markdown, code) or the PDF command below. Set `CORPUS_ROOT` to the folder being researched. Do not pass corpus paths to `cat`, `pdftotext`, `fitz.open`, or `open()` directly: they follow symlinks out of the folder and read devices without end.

### PDF text extraction
```bash
# Uses pdftotext if available, otherwise PyMuPDF; both read the already-opened file
export CORPUS_ROOT="/path/to/folder" CANDIDATE="file.pdf" MAX_BYTES="${MAX_BYTES:-1048576}"
python3 - <<'PY'
import os, shutil, stat, subprocess, sys

def open_in_root(root, candidate):
    cand = os.path.abspath(candidate)
    for base in (os.path.abspath(root), os.path.realpath(root)):
        rel = os.path.relpath(cand, base)
        if rel not in (".", "..") and not rel.startswith("../"):
            break
    else:
        raise PermissionError("outside the corpus root")
    *dirs, name = rel.split("/")
    dfd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in dirs:
            nxt = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dfd)
            os.close(dfd)
            dfd = nxt
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=dfd)
    finally:
        os.close(dfd)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise PermissionError("not a regular file")
    return fd

cand, cap = os.environ["CANDIDATE"], int(os.environ["MAX_BYTES"])
try:
    fd = open_in_root(os.environ["CORPUS_ROOT"], cand)
except OSError as exc:
    sys.exit(f"skipped {cand}: {exc.strerror or exc}")
out = b""
if shutil.which("pdftotext"):
    proc = subprocess.Popen(["pdftotext", "-", "-"], stdin=fd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)
    out = proc.stdout.read(cap + 1)
    proc.kill()
    proc.wait()
else:
    import pymupdf
    with os.fdopen(fd, "rb") as fh:
        doc = pymupdf.open(stream=fh.read(), filetype="pdf")
    for page in doc:
        out += page.get_text().encode()
        if len(out) > cap:
            break
sys.stdout.buffer.write(out[:cap])
if len(out) > cap:
    print(f"truncated {cand} at {cap} bytes", file=sys.stderr)
PY
```

### Directory traversal
```bash
find /path/to/folder -type f \( -name "*.md" -o -name "*.txt" -o -name "*.pdf" \) | sort
```
- Keep `-type f` applying to every name, as above. Never use `find -L`, `grep -R`, or `ls -L`, which follow symlinks.

### Patterns
- **Academic papers**: extract text, identify title/authors/abstract/sections
- **Code repos**: `find . -type f \( -name "*.py" -o -name "*.ts" \)`, read key files with the reader above, check git log
- **Mixed folders**: list regular files only, categorize by type, process each with the readers above

## Google Calendar

```bash
gog calendar events --account <account> --from <date> --to <date>
```

## Google Contacts

```bash
gog contacts search --account <account> "<name>"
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
