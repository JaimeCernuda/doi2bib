# Citation Verification Pipeline

Tool to verify DOIs in BibTeX files against CrossRef, arXiv, and doi2bib databases. Useful for validating citations from research sessions (e.g., Claude Desktop) before adding to bibliographies.

## The Problem

LLMs can hallucinate DOIs. A plausible-looking DOI might:
- Not exist at all
- Point to a completely different paper
- Have wrong metadata

## The Solution

```
Input: refs.bib (with DOIs and titles)
                |
         process.py
                |
      For each entry:
        doi2bib(doi) -> actual_title
        CrossRef search if DOI missing
        arXiv API for preprints
                |
      actual_title matches expected?
                |
    PASS -> verified.bib          FAIL -> failed.bib
```

## Usage

### Setup
```bash
cd doi2bib
uv sync
```

### Basic verification
```bash
uv run python src/process.py input.bib output/
```

### With manual entries to merge
```bash
uv run python src/process.py input.bib output/ --manual manual.bib
```

### Skip verification for specific keys
```bash
# By key name
uv run python src/process.py input.bib output/ --skip-verify kougkas2020chronolog smith2019paper

# From file (one key per line)
uv run python src/process.py input.bib output/ --skip-verify-file skip_keys.txt
```

### Simple DOI lookup (no verification)
```bash
uv run doi2bib 10.1109/TPAMI.2018.2889473
```

## Output

| File | Purpose |
|------|---------|
| `output/verified.bib` | All verified citations (DOI confirmed + websites + manual) |
| `output/failed.bib` | Entries that couldn't be verified (need manual attention) |
| `output/report.md` | Summary with statistics and failed entry details |

## Verification Logic

1. **arXiv papers** (`archivePrefix = {arXiv}`): Fetched from arXiv API, title verified
2. **Websites** (GitHub, .edu, etc.): Passed through with access date added
3. **Papers with DOI**: Verified via doi2bib, title must match
4. **Papers without DOI**: Searched on CrossRef by title/author
5. **Skip-verify keys**: Passed through as-is (for manually verified entries)

## Papers Without DOIs

Some papers (especially older ones or USENIX proceedings) don't have DOIs:
- Paxos Made Simple (Lamport 2001, SIGACT News)
- Raft (Ongaro 2014, USENIX ATC)

For these, either:
- Add to `--manual` file with correct BibTeX
- Use `--skip-verify keyname` to pass through without verification
