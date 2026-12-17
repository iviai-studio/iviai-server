"""Calculate required storage for runpod-forgehub manifests and sync header comments.

Queries HTTP HEAD (with Range GET fallback) for every active TSV entry in
`manifests/*.txt` without downloading model weights, summarizes GiB/GB totals
per manifest and profile bundle, and updates `# Estimated storage:` in headers.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as dt
from pathlib import Path
import re
import sys
import urllib.error
import urllib.request

ESTIMATED_RE = re.compile(r"^#\s*Estimated storage:.*$")


def _fetch_content_length(url: str, timeout: float = 20.0) -> int:
    """Return remote file size in bytes via HTTP HEAD, falling back to Range GET."""
    headers = {"User-Agent": "runpod-forgehub-manifest-storage/1.0"}
    req = urllib.request.Request(url, method="HEAD", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            for h in ("X-Linked-Size", "Content-Length"):
                val = resp.headers.get(h)
                if val and val.isdigit():
                    return int(val)
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 405):
            raise

    # Fallback: 1-byte Range GET to read Content-Range: bytes 0-0/<total>
    range_req = urllib.request.Request(
        url,
        method="GET",
        headers={**headers, "Range": "bytes=0-0"},
    )
    with urllib.request.urlopen(range_req, timeout=timeout) as resp:
        cr = resp.headers.get("Content-Range", "")
        if "/" in cr:
            total = cr.rsplit("/", 1)[-1].strip()
            if total.isdigit():
                return int(total)
        val = resp.headers.get("Content-Length")
        if val and val.isdigit():
            return int(val)
    raise RuntimeError(f"Could not determine Content-Length for {url}")


def _parse_manifest_entries(path: Path) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) != 3:
            raise ValueError(f"{path.name}: expected 3 TSV columns, got {len(parts)}")
        entries.append((parts[0], parts[1], parts[2]))
    return entries


def _fmt_gib(num_bytes: int) -> float:
    return num_bytes / (1024 ** 3)


def _fmt_gb(num_bytes: int) -> float:
    return num_bytes / (1000 ** 3)


def _update_header(path: Path, total_bytes: int, file_count: int, today: str) -> bool:
    lines = path.read_text(encoding="utf-8").splitlines()
    new_line = (
        f"# Estimated storage: {_fmt_gib(total_bytes):.2f} GiB "
        f"({_fmt_gb(total_bytes):.2f} GB) — {file_count} files (verified {today})"
    )

    for idx, line in enumerate(lines):
        if ESTIMATED_RE.match(line):
            if line == new_line:
                return False
            lines[idx] = new_line
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return True

    # Insert right after "# Format (tab-separated): ..." if present, else after first comment block
    insert_at = 0
    for idx, line in enumerate(lines):
        if not line.strip().startswith("#"):
            insert_at = idx
            break
        if "Format (tab-separated):" in line:
            insert_at = idx + 1
            break
        insert_at = idx + 1

    lines.insert(insert_at, new_line)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute and sync manifest storage headers.")
    parser.add_argument(
        "--manifests-dir",
        type=Path,
        default=Path(__file__).resolve().parents[4] / "manifests",
        help="Path to runpod-forgehub/manifests",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true", help="Update `# Estimated storage:` headers")
    mode.add_argument("--check", action="store_true", help="Verify headers exist and match remote sizes")
    parser.add_argument("--workers", type=int, default=8, help="Parallel HTTP HEAD workers")
    args = parser.parse_args(argv)

    manifests_dir: Path = args.manifests_dir.resolve()
    manifest_files = sorted(manifests_dir.glob("*.txt"))
    if not manifest_files:
        print(f"No manifest files found in {manifests_dir}", file=sys.stderr)
        return 1

    parsed: dict[Path, list[tuple[str, str, str]]] = {
        p: _parse_manifest_entries(p) for p in manifest_files
    }
    unique_urls = {url for entries in parsed.values() for _, _, url in entries}

    sizes: dict[str, int] = {}
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        fut_map = {pool.submit(_fetch_content_length, url): url for url in sorted(unique_urls)}
        for fut in as_completed(fut_map):
            url = fut_map[fut]
            try:
                sizes[url] = fut.result()
            except Exception as exc:
                errors.append(f"{url}: {exc}")

    if errors:
        print("Failed to resolve remote sizes:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    today = dt.date.today().isoformat()
    profile_totals: dict[str, int] = {}
    all_seen_files: dict[tuple[str, str], int] = {}
    outdated: list[str] = []

    print(f"{'Manifest':<16} {'Files':>5} {'GiB':>10} {'GB':>10}")
    print("-" * 45)
    for p in manifest_files:
        entries = parsed[p]
        total_bytes = sum(sizes[url] for _, _, url in entries)
        profile_totals[p.stem] = total_bytes
        for sub, fname, url in entries:
            all_seen_files[(sub, fname)] = sizes[url]
        print(f"{p.name:<16} {len(entries):>5} {_fmt_gib(total_bytes):>10.2f} {_fmt_gb(total_bytes):>10.2f}")

        if args.update:
            changed = _update_header(p, total_bytes, len(entries), today)
            if changed:
                print(f"  -> updated header in {p.name}")
        elif args.check:
            expected_prefix = (
                f"# Estimated storage: {_fmt_gib(total_bytes):.2f} GiB "
                f"({_fmt_gb(total_bytes):.2f} GB) — {len(entries)} files"
            )
            text = p.read_text(encoding="utf-8")
            if expected_prefix not in text:
                outdated.append(p.name)

    dedup_total = sum(all_seen_files.values())
    core_mmh3 = profile_totals.get("core", 0) + profile_totals.get("mmh3", 0)
    qwen_all = (
        profile_totals.get("qwen21", 0)
        + profile_totals.get("krea2", 0)
        + profile_totals.get("pimpmypony", 0)
    )
    print("-" * 45)
    print(f"{'core + mmh3':<16} {'-':>5} {_fmt_gib(core_mmh3):>10.2f} {_fmt_gb(core_mmh3):>10.2f}")
    print(f"{'qwen-all':<16} {'-':>5} {_fmt_gib(qwen_all):>10.2f} {_fmt_gb(qwen_all):>10.2f}")
    print(f"{'ALL (dedup)':<16} {len(all_seen_files):>5} {_fmt_gib(dedup_total):>10.2f} {_fmt_gb(dedup_total):>10.2f}")

    if args.check and outdated:
        print(f"\nOutdated or missing storage headers: {', '.join(outdated)}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
