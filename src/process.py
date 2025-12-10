#!/usr/bin/env python3
"""
Citation verification and enrichment tool.

Supports two workflows:
1. Single file: Process one .bib file, output merged verified.bib/failed.bib
2. Directory: Process multiple .bib files, output to verified/failed subdirs

Key behaviors:
- Use doi2bib output for citation content (authoritative formatting)
- Keep original citation keys
- Actively search CrossRef for missing/wrong DOIs
- Handle arXiv DOIs properly: 10.48550/arXiv.{eprint}
- Include websites with access dates
- Clean malformed DOIs (e.g., "DOI 10.1109/..." prefix)

Usage:
    # Single file mode
    uv run python src/process.py input.bib output_dir/

    # Directory mode
    uv run python src/process.py citations_dir/ output_dir/

Output (single file):
- output_dir/verified.bib: All verified citations concatenated
- output_dir/failed.bib: Entries that couldn't be verified
- output_dir/report.md: Summary

Output (directory):
- output_dir/verified/*.bib: Verified citations (one file per input)
- output_dir/failed/*.bib: Failed citations (one file per input)
- output_dir/report.md: Summary
"""

import argparse
import re
import sys
import time
import urllib.parse
import urllib.request
import json
from pathlib import Path
from datetime import datetime

# Paths (set by CLI args)
SCRIPT_DIR = Path(__file__).parent
PROJECT_DIR = SCRIPT_DIR.parent

# Website URL patterns (no DOI expected)
WEBSITE_PATTERNS = [
    r"github\.com",
    r"github\.io",
    r"nsf\.gov",
    r"whitehouse\.gov",
    r"ai\.gov",
    r"us-rse\.org",
    r"software\.ac\.uk",
    r"urssi\.us",
    r"access-ci\.org",
    r"internet2\.edu",
    r"\.edu/",  # University pages
    r"crewai\.com",
    r"langchain\.com",
    r"langchain-ai\.github\.io",
    r"microsoft\.github\.io",
    r"docs\.llamaindex\.ai",
    r"llamaindex\.ai",
    r"futurehouse\.org",
    r"pinecone\.io",
    r"trychroma\.com",
    r"earthscope\.org",
    r"oceanobservatories\.org",
    r"grc\.iit\.edu",
    r"stanford-rc\.github\.io",
    r"rse\.shef\.ac\.uk",
]

# Paper repositories (these ARE papers, should have DOIs)
PAPER_REPO_PATTERNS = [
    r"arxiv\.org",
    r"proceedings\.neurips\.cc",
    r"openreview\.net",
    r"proceedings\.mlr\.press",
    r"aclanthology\.org",
    r"papers\.nips\.cc",
]

ACCESS_DATE = datetime.now().strftime("%Y-%m-%d")


def clean_doi(doi: str | None) -> str:
    """Clean DOI field of common formatting issues.

    Handles:
    - "DOI 10.1109/..." -> "10.1109/..."
    - Empty braces "{}" -> ""
    - Surrounding whitespace
    """
    if not doi:
        return ""
    # Remove "DOI " prefix (case insensitive)
    doi = re.sub(r'^DOI\s+', '', doi.strip(), flags=re.IGNORECASE)
    # Remove surrounding braces and whitespace
    doi = doi.strip('{}').strip()
    return doi


def format_bibtex(entry_type: str, key: str, fields: dict[str, str]) -> str:
    """Generate clean BibTeX from entry type, key, and fields dict."""
    lines = [f"@{entry_type}{{{key},"]
    for field, value in fields.items():
        if value:  # Skip empty fields
            lines.append(f"  {field} = {{{value}}},")
    lines.append("}")
    return "\n".join(lines)


def parse_bib_file(bib_path: Path) -> list[dict]:
    """Parse a .bib file into a list of entries."""
    if not bib_path.exists():
        return []

    content = bib_path.read_text()
    entries = []
    raw_entries = re.split(r'\n(?=@)', content)

    for raw in raw_entries:
        raw = raw.strip()
        if not raw or not raw.startswith('@'):
            continue

        match = re.match(r'@(\w+)\{([^,]+),', raw)
        if not match:
            continue

        entry = {
            'raw': raw,
            'type': match.group(1).lower(),
            'key': match.group(2).strip(),
        }

        # Extract common fields
        for field in ['doi', 'url', 'title', 'author', 'eprint', 'booktitle', 'howpublished']:
            field_match = re.search(rf'\b{field}\s*=\s*\{{([^}}]+)\}}', raw, re.IGNORECASE)
            entry[field] = field_match.group(1).strip() if field_match else None

        # Check archivePrefix
        archive_match = re.search(r'\barchivePrefix\s*=\s*\{([^}]+)\}', raw, re.IGNORECASE)
        entry['is_arxiv'] = archive_match and archive_match.group(1).lower() == 'arxiv'

        entries.append(entry)

    return entries


def is_website(entry: dict) -> bool:
    """Check if entry is a website (no DOI expected)."""
    # arXiv papers are NOT websites
    if entry.get('is_arxiv') or entry.get('eprint'):
        return False

    # Has booktitle = conference paper
    if entry.get('booktitle'):
        return False

    url = entry.get('url') or entry.get('howpublished') or ''

    # Paper repositories are NOT websites
    for pattern in PAPER_REPO_PATTERNS:
        if re.search(pattern, url, re.IGNORECASE):
            return False

    # Check website patterns
    for pattern in WEBSITE_PATTERNS:
        if re.search(pattern, url, re.IGNORECASE):
            return True

    # techreport without DOI = probably a website/report
    if entry['type'] == 'techreport' and not entry.get('doi'):
        return True

    return False


def get_arxiv_doi(entry: dict) -> str | None:
    """Get arXiv DOI from eprint field."""
    eprint = entry.get('eprint')
    if eprint:
        return f"10.48550/arXiv.{eprint}"
    return None


def get_bibtex_from_doi(doi: str) -> tuple[str, str | None]:
    """Fetch BibTeX from doi2bib crossref. Returns (bibtex, title)."""
    try:
        from doi2bib import crossref
        success, bibtex = crossref.get_bib(doi)

        if not success or not bibtex:
            return "", None

        bibtex = bibtex.strip()

        title_match = re.search(r'title\s*=\s*\{([^}]+)\}', bibtex, re.IGNORECASE)
        title = title_match.group(1).strip() if title_match else None

        return bibtex, title
    except Exception as e:
        return "", None


def get_bibtex_from_arxiv(arxiv_id: str, key: str) -> tuple[str, str | None]:
    """Fetch BibTeX from arXiv API. Returns (bibtex, title)."""
    import xml.etree.ElementTree as ET

    # Clean arxiv ID
    arxiv_id = arxiv_id.replace("arXiv:", "").replace("arxiv:", "").strip()

    url = f"https://export.arxiv.org/api/query?id_list={arxiv_id}"
    headers = {'User-Agent': 'citation-tools/1.0'}

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            xml_data = response.read().decode()

        # Parse XML
        root = ET.fromstring(xml_data)
        ns = {'atom': 'http://www.w3.org/2005/Atom', 'arxiv': 'http://arxiv.org/schemas/atom'}

        entry = root.find('atom:entry', ns)
        if entry is None:
            return "", None

        title = entry.find('atom:title', ns)
        title_text = title.text.strip().replace('\n', ' ') if title is not None else None

        # Get authors
        authors = []
        for author in entry.findall('atom:author', ns):
            name = author.find('atom:name', ns)
            if name is not None:
                authors.append(name.text.strip())

        if not authors or not title_text:
            return "", None

        # Get year from published date
        published = entry.find('atom:published', ns)
        year = published.text[:4] if published is not None else "2024"

        # Get primary category
        category = entry.find('arxiv:primary_category', ns)
        cat_term = category.get('term') if category is not None else "cs.AI"

        # Build BibTeX
        author_str = " and ".join(authors)
        bibtex = f"""@misc{{{key},
  title={{{title_text}}},
  author={{{author_str}}},
  year={{{year}}},
  eprint={{{arxiv_id}}},
  archivePrefix={{arXiv}},
  primaryClass={{{cat_term}}},
  url={{https://arxiv.org/abs/{arxiv_id}}}
}}"""
        return bibtex, title_text

    except Exception as e:
        return "", None


def replace_key(bibtex: str, new_key: str) -> str:
    """Replace citation key in BibTeX.

    Note: new_key may contain special regex characters (like DOIs with dots),
    so we use a replacement function instead of backreference substitution.
    """
    def replacer(match):
        return f"{match.group(1)}{new_key},"
    return re.sub(r'(@\w+\{)[^,]+,', replacer, bibtex, count=1)


def normalize(s: str) -> str:
    """Normalize string for comparison."""
    if not s:
        return ""
    s = re.sub(r'\\[a-zA-Z]+\{([^}]*)\}', r'\1', s)
    s = re.sub(r'[{}\-:]', '', s)
    return re.sub(r'[^a-z0-9]', '', s.lower())


def titles_match(t1: str, t2: str) -> bool:
    """Check if titles match."""
    n1, n2 = normalize(t1), normalize(t2)
    if not n1 or not n2:
        return False
    return n1 in n2 or n2 in n1


def search_crossref(title: str, author: str = "") -> list[dict]:
    """Search CrossRef for DOI."""
    query = re.sub(r'[{}\\]', '', title or '')
    if not query:
        return []

    params = {'query.bibliographic': query, 'rows': 5}
    if author:
        first_author = author.split(' and ')[0].split(',')[0].strip()
        params['query.author'] = first_author

    url = f"https://api.crossref.org/works?{urllib.parse.urlencode(params)}"
    headers = {'User-Agent': 'doi-search/1.0 (mailto:research@example.com)'}

    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=10) as response:
            data = json.loads(response.read().decode())
        return [{'doi': item.get('DOI', ''), 'title': (item.get('title') or [''])[0]}
                for item in data.get('message', {}).get('items', [])]
    except Exception:
        return []


def add_access_date(bibtex: str) -> str:
    """Add access date to website entry."""
    if 'accessed' in bibtex.lower():
        return bibtex

    if re.search(r'\bnote\s*=\s*\{', bibtex, re.IGNORECASE):
        return re.sub(r'(\bnote\s*=\s*\{[^}]*)\}', rf'\1, Last accessed: {ACCESS_DATE}}}', bibtex)
    else:
        return re.sub(r'\n\}$', f',\n  note = {{Last accessed: {ACCESS_DATE}}}\n}}', bibtex)


def process_entry(entry: dict, skip_verify_keys: set[str] | None = None) -> tuple[str, str, str]:
    """
    Process a single entry.
    Returns: (status, bibtex, message)

    Args:
        entry: Parsed BibTeX entry dict
        skip_verify_keys: Set of citation keys to pass through without verification
    """
    key = entry['key']
    title = entry['title']
    author = entry.get('author')
    doi = clean_doi(entry.get('doi'))  # Clean DOI format

    # Skip verification for specified keys - use as-is
    if skip_verify_keys and key in skip_verify_keys:
        return 'manual', entry['raw'], "Manual entry (skipped verification)"

    # arXiv papers - fetch from arXiv API and verify title matches
    if entry.get('is_arxiv') and entry.get('eprint'):
        time.sleep(0.3)
        bibtex, arxiv_title = get_bibtex_from_arxiv(entry['eprint'], key)
        if bibtex and arxiv_title:
            # Verify title matches
            if titles_match(title or "", arxiv_title):
                return 'arxiv', bibtex, f"arXiv:{entry['eprint']} (verified)"
            else:
                # eprint ID doesn't match expected title - fail
                return 'failed', entry['raw'], f"arXiv title mismatch: expected '{title[:40]}...', got '{arxiv_title[:40]}...'"
        # API failed - can't verify
        return 'failed', entry['raw'], f"arXiv:{entry['eprint']} (API failed, unverified)"

    # Website - use original with access date
    if is_website(entry):
        bibtex = add_access_date(entry['raw'])
        url = entry.get('url') or entry.get('howpublished') or ''
        return 'website', bibtex, f"Website: {url[:40] if url else 'no URL'}"

    # Try existing DOI first (already cleaned above)
    if doi:
        time.sleep(0.3)
        bibtex, actual_title = get_bibtex_from_doi(doi)
        if bibtex and titles_match(title or "", actual_title or ""):
            return 'verified', replace_key(bibtex, key), f"DOI verified: {doi}"
        # DOI failed - will search below

    # Try arXiv DOI
    arxiv_doi = get_arxiv_doi(entry)
    if arxiv_doi:
        time.sleep(0.3)
        bibtex, actual_title = get_bibtex_from_doi(arxiv_doi)
        if bibtex:
            return 'arxiv', replace_key(bibtex, key), f"arXiv DOI: {arxiv_doi}"

    # Search CrossRef
    time.sleep(0.8)
    for result in search_crossref(title, author):
        if titles_match(title or "", result['title']):
            time.sleep(0.3)
            bibtex, actual_title = get_bibtex_from_doi(result['doi'])
            if bibtex and titles_match(title or "", actual_title or ""):
                return 'searched', replace_key(bibtex, key), f"Found: {result['doi']}"

    # Failed
    return 'failed', entry['raw'], "Could not verify"


def process_single_file(
    input_path: Path,
    output_dir: Path,
    skip_verify_keys: set[str],
    manual_path: Path | None = None,
    dry_run: bool = False,
) -> dict:
    """Process a single .bib file (original workflow).

    Returns stats dict.
    """
    verified_bib = output_dir / "verified.bib"
    failed_bib = output_dir / "failed.bib"
    report_file = output_dir / "report.md"

    print("=" * 70)
    print("Citation Verification Pipeline (Single File Mode)")
    print("=" * 70)

    # Load input bib file
    print(f"\nParsing {input_path}...")
    entries = parse_bib_file(input_path)
    print(f"Found {len(entries)} entries")

    # Load manual.bib if provided
    manual_entries = []
    if manual_path:
        if manual_path.exists():
            print(f"\nParsing {manual_path}...")
            manual_entries = parse_bib_file(manual_path)
            print(f"Found {len(manual_entries)} manual entries")
        else:
            print(f"\nWarning: Manual file not found: {manual_path}")

    # Process
    verified = []
    failed = []
    stats = {'verified': 0, 'arxiv': 0, 'searched': 0, 'website': 0, 'manual': 0, 'failed': 0}

    print("\n" + "-" * 70)

    if skip_verify_keys:
        print(f"\nSkipping verification for {len(skip_verify_keys)} keys: {', '.join(sorted(skip_verify_keys))}")

    for i, entry in enumerate(entries):
        key = entry['key']
        print(f"[{i+1}/{len(entries)}] {key}...", end=" ", flush=True)

        status, bibtex, message = process_entry(entry, skip_verify_keys)
        stats[status] += 1
        print(status.upper())

        if status == 'failed':
            failed.append({'key': key, 'bibtex': bibtex, 'message': message})
        else:
            verified.append({'key': key, 'bibtex': bibtex, 'status': status})

    # Add manual entries
    if manual_entries:
        print("\nAdding manual entries...")
        for entry in manual_entries:
            verified.append({'key': entry['key'], 'bibtex': entry['raw'], 'status': 'manual'})
            stats['manual'] += 1
            print(f"  + {entry['key']}")

    if dry_run:
        print("\n[DRY RUN] Would write:")
        print(f"  - {verified_bib} ({len(verified)} entries)")
        print(f"  - {failed_bib} ({len(failed)} entries)")
        print(f"  - {report_file}")
        return stats

    # Write verified.bib
    print(f"\nWriting {verified_bib}...")
    with open(verified_bib, 'w', encoding='utf-8') as f:
        f.write(f"% Verified Citations\n")
        f.write(f"% Generated: {datetime.now().isoformat()}\n")
        f.write(f"% Total: {len(verified)} entries\n")
        f.write(f"% Source: {input_path.name}")
        if manual_path:
            f.write(f" + {manual_path.name}")
        f.write("\n\n")
        for v in verified:
            f.write(f"% [{v['status']}] {v['key']}\n")
            f.write(v['bibtex'])
            f.write("\n\n")

    # Write failed.bib
    print(f"Writing {failed_bib}...")
    with open(failed_bib, 'w', encoding='utf-8') as f:
        f.write(f"% Failed Verification - Need Manual Attention\n")
        f.write(f"% Generated: {datetime.now().isoformat()}\n")
        f.write(f"% Total: {len(failed)} entries\n\n")
        for entry in failed:
            f.write(f"% {entry['message']}\n")
            f.write(entry['bibtex'])
            f.write("\n\n")

    # Write report
    print(f"Writing {report_file}...")
    write_report(report_file, stats, verified, failed, input_path.name)

    return stats


def process_directory(
    input_dir: Path,
    output_dir: Path,
    skip_verify_keys: set[str],
    dry_run: bool = False,
) -> dict:
    """Process a directory of .bib files (new workflow).

    Each input file produces a corresponding output file in verified/ or failed/.
    Multi-entry files are split: verified entries go to verified/, failed to failed/.

    Returns stats dict.
    """
    verified_dir = output_dir / "verified"
    failed_dir = output_dir / "failed"
    report_file = output_dir / "report.md"

    if not dry_run:
        verified_dir.mkdir(parents=True, exist_ok=True)
        failed_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 70)
    print("Citation Verification Pipeline (Directory Mode)")
    print("=" * 70)

    # Find all .bib files
    bib_files = sorted(input_dir.glob("*.bib"))
    print(f"\nFound {len(bib_files)} .bib files in {input_dir}")

    if skip_verify_keys:
        print(f"Skipping verification for {len(skip_verify_keys)} keys: {', '.join(sorted(skip_verify_keys))}")

    # Process each file
    stats = {'verified': 0, 'arxiv': 0, 'searched': 0, 'website': 0, 'manual': 0, 'failed': 0}
    all_verified = []
    all_failed = []
    file_results = []  # Track per-file results for report

    print("\n" + "-" * 70)

    for file_idx, bib_file in enumerate(bib_files):
        print(f"\n[{file_idx+1}/{len(bib_files)}] {bib_file.name}")

        entries = parse_bib_file(bib_file)
        if not entries:
            print(f"  Warning: No entries found, skipping")
            continue

        file_verified = []
        file_failed = []

        for entry in entries:
            key = entry['key']
            print(f"  {key}...", end=" ", flush=True)

            status, bibtex, message = process_entry(entry, skip_verify_keys)
            stats[status] += 1
            print(status.upper())

            if status == 'failed':
                file_failed.append({'key': key, 'bibtex': bibtex, 'message': message})
                all_failed.append({'key': key, 'bibtex': bibtex, 'message': message, 'source': bib_file.name})
            else:
                file_verified.append({'key': key, 'bibtex': bibtex, 'status': status})
                all_verified.append({'key': key, 'bibtex': bibtex, 'status': status, 'source': bib_file.name})

        # Track file results
        file_results.append({
            'file': bib_file.name,
            'verified': len(file_verified),
            'failed': len(file_failed),
        })

        if dry_run:
            if file_verified:
                print(f"  [DRY RUN] Would write: verified/{bib_file.name} ({len(file_verified)} entries)")
            if file_failed:
                print(f"  [DRY RUN] Would write: failed/{bib_file.name} ({len(file_failed)} entries)")
            continue

        # Write verified entries to verified/filename.bib
        if file_verified:
            out_file = verified_dir / bib_file.name
            with open(out_file, 'w', encoding='utf-8') as f:
                f.write(f"% Verified Citations from {bib_file.name}\n")
                f.write(f"% Generated: {datetime.now().isoformat()}\n\n")
                for v in file_verified:
                    f.write(f"% [{v['status']}] {v['key']}\n")
                    f.write(v['bibtex'])
                    f.write("\n\n")

        # Write failed entries to failed/filename.bib
        if file_failed:
            out_file = failed_dir / bib_file.name
            with open(out_file, 'w', encoding='utf-8') as f:
                f.write(f"% Failed Verification from {bib_file.name}\n")
                f.write(f"% Generated: {datetime.now().isoformat()}\n\n")
                for entry in file_failed:
                    f.write(f"% {entry['message']}\n")
                    f.write(entry['bibtex'])
                    f.write("\n\n")

    if dry_run:
        print(f"\n[DRY RUN] Would write: {report_file}")
        return stats

    # Write report
    print(f"\nWriting {report_file}...")
    write_directory_report(report_file, stats, all_verified, all_failed, file_results, input_dir.name)

    return stats


def write_report(
    report_file: Path,
    stats: dict,
    verified: list,
    failed: list,
    source_name: str,
) -> None:
    """Write markdown report for single file mode."""
    with open(report_file, 'w', encoding='utf-8') as f:
        f.write("# Citation Verification Report\n\n")
        f.write(f"Generated: {datetime.now().isoformat()}\n")
        f.write(f"Source: {source_name}\n\n")
        f.write("## Summary\n\n")
        f.write("| Status | Count |\n|--------|-------|\n")
        for status, count in stats.items():
            f.write(f"| {status} | {count} |\n")
        f.write(f"| **Total Verified** | **{len(verified)}** |\n")
        f.write(f"| **Total Failed** | **{len(failed)}** |\n\n")

        if failed:
            f.write("## Failed Entries\n\n")
            for entry in failed:
                f.write(f"- `{entry['key']}`: {entry['message']}\n")


def write_directory_report(
    report_file: Path,
    stats: dict,
    all_verified: list,
    all_failed: list,
    file_results: list,
    source_dir: str,
) -> None:
    """Write markdown report for directory mode."""
    with open(report_file, 'w', encoding='utf-8') as f:
        f.write("# Citation Verification Report\n\n")
        f.write(f"Generated: {datetime.now().isoformat()}\n")
        f.write(f"Source directory: {source_dir}\n")
        f.write(f"Files processed: {len(file_results)}\n\n")

        f.write("## Summary\n\n")
        f.write("| Status | Count |\n|--------|-------|\n")
        for status, count in stats.items():
            f.write(f"| {status} | {count} |\n")
        f.write(f"| **Total Verified** | **{len(all_verified)}** |\n")
        f.write(f"| **Total Failed** | **{len(all_failed)}** |\n\n")

        f.write("## Files\n\n")
        f.write("| File | Verified | Failed |\n|------|----------|--------|\n")
        for fr in file_results:
            f.write(f"| {fr['file']} | {fr['verified']} | {fr['failed']} |\n")
        f.write("\n")

        if all_failed:
            f.write("## Failed Entries\n\n")
            for entry in all_failed:
                f.write(f"- `{entry['key']}` ({entry['source']}): {entry['message']}\n")


def main():
    parser = argparse.ArgumentParser(
        description="Verify BibTeX citations against DOI databases",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
    # Single file mode
    uv run python src/process.py refs.bib output/
    uv run python src/process.py refs.bib output/ --manual manual.bib

    # Directory mode
    uv run python src/process.py citations_dir/ output/
    uv run python src/process.py citations_dir/ output/ --dry-run
        """
    )
    parser.add_argument("input", type=Path,
                        help="Input .bib file or directory of .bib files")
    parser.add_argument("output", type=Path,
                        help="Output directory for results")
    parser.add_argument("--manual", type=Path, default=None,
                        help="Optional manual.bib with pre-verified entries (single file mode only)")
    parser.add_argument("--skip-verify", type=str, nargs="*", default=[],
                        help="Citation keys to pass through without verification")
    parser.add_argument("--skip-verify-file", type=Path, default=None,
                        help="File with citation keys to skip (one per line)")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would be done without writing files")

    args = parser.parse_args()

    # Build skip set from CLI args and file
    skip_verify_keys: set[str] = set(args.skip_verify or [])
    if args.skip_verify_file and args.skip_verify_file.exists():
        for line in args.skip_verify_file.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith('#'):
                skip_verify_keys.add(line)

    # Validate input
    if not args.input.exists():
        print(f"Error: Input not found: {args.input}", file=sys.stderr)
        sys.exit(1)

    # Setup output directory
    output_dir = args.output
    if not args.dry_run:
        output_dir.mkdir(parents=True, exist_ok=True)

    # Detect mode: file or directory
    if args.input.is_dir():
        # Directory mode
        if args.manual:
            print("Warning: --manual is ignored in directory mode", file=sys.stderr)

        stats = process_directory(
            input_dir=args.input,
            output_dir=output_dir,
            skip_verify_keys=skip_verify_keys,
            dry_run=args.dry_run,
        )
    else:
        # Single file mode
        stats = process_single_file(
            input_path=args.input,
            output_dir=output_dir,
            skip_verify_keys=skip_verify_keys,
            manual_path=args.manual,
            dry_run=args.dry_run,
        )

    # Summary
    total_verified = sum(stats.get(s, 0) for s in ['verified', 'arxiv', 'searched', 'website', 'manual'])
    total_failed = stats.get('failed', 0)

    print("\n" + "=" * 70)
    print("SUMMARY")
    print("=" * 70)
    for status, count in stats.items():
        print(f"  {status:12}: {count}")
    print("-" * 70)
    print(f"  {'VERIFIED':12}: {total_verified}")
    print(f"  {'FAILED':12}: {total_failed}")
    print("=" * 70)

    if not args.dry_run:
        print(f"\nOutput directory: {output_dir.absolute()}")


if __name__ == "__main__":
    main()
