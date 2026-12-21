"""Reconstruct historical cEDH deck snapshots using Moxfield's deck history API.

Moxfield exposes an unofficial per-deck change history at
`/v2/decks/all/<publicId>/history` (paginated, newest first).  Each entry is a
quantity delta for one card on one board at a timestamp, which is enough to
reconstruct the deck at any point in time.

Example:
    python py/backfill.py --snapshot 2025-04-30 --output /tmp/opencode/cedh-backfill --cards
    python py/backfill.py --snapshot 2026-12-21 --check-current
    python py/backfill.py --backfill-branch backfill-history --start 2025-04-30
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from cardstats import compute_cardstats, load_index

API = "https://api2.moxfield.com/v2/decks/all/"
MOXFIELD_HOSTS = {"moxfield.com", "www.moxfield.com"}


def moxfield_deck_id(link):
    """Return the deck ID for a Moxfield deck URL, accepting www and non-www hosts."""
    if not isinstance(link, str):
        return None
    parsed = urlparse(link.strip())
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in MOXFIELD_HOSTS:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2 or parts[0].lower() != "decks":
        return None
    return parts[1]
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 6.1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/41.0.2228.0 Safari/537.3"
}
MOXFIELD_BOARDS = {
    "mainboard": "mainboard",
    "commanders": "commanders",
    "partners": "commanders",
}


def parse_timestamp(value):
    """Parse an ISO-8601 UTC timestamp, tolerating >6 fractional digits."""
    if value is None:
        return None
    match = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$", value)
    if not match:
        raise ValueError("Unsupported timestamp: %r" % value)
    base, fraction, zone = match.groups()
    if fraction is None:
        fraction = "0"
    fraction = (fraction + "000000")[:6]
    dt = datetime.strptime(base + "." + fraction, "%Y-%m-%dT%H:%M:%S.%f")
    if zone in (None, "Z"):
        return dt.replace(tzinfo=timezone.utc).timestamp()
    sign = 1 if zone[0] == "+" else -1
    hours, minutes = int(zone[1:3]), int(zone[4:6])
    offset = sign * (hours * 3600 + minutes * 60)
    return dt.replace(tzinfo=timezone.utc).timestamp() - offset


def fetch_json(url, retries=5, timeout=60):
    last_error = None
    for attempt in range(retries):
        try:
            req = Request(url, headers=HEADERS)
            with urlopen(req, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            if exc.code == 404:
                raise
            last_error = exc
            if exc.code in (429, 500, 502, 503, 504):
                wait = min(60, 2 ** attempt)
                time.sleep(wait)
                continue
            raise
        except (URLError, TimeoutError) as exc:
            last_error = exc
            time.sleep(min(30, 2 ** attempt))
    raise last_error


class HistoryCache:
    """Cache minimal deck histories and metadata as JSON files."""

    def __init__(self, cache_dir):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.meta_file = self.cache_dir / "metadata.json"
        if self.meta_file.exists():
            self.meta = json.loads(self.meta_file.read_text())
        else:
            self.meta = {}

    def save_meta(self):
        self.meta_file.write_text(json.dumps(self.meta, indent=2, sort_keys=True))

    @staticmethod
    def current_quantities(data):
        boards = {"mainboard": {}, "commanders": {}}
        for source, target in (("mainboard", "mainboard"), ("commanders", "commanders"), ("partners", "commanders")):
            for name, entry in (data.get(source) or {}).items():
                quantity = entry.get("quantity", 1) or 0
                if quantity:
                    boards[target][name] = boards[target].get(name, 0) + quantity
        return boards

    def get_metadata(self, deck_id):
        cached = self.meta.get(deck_id)
        if cached and (cached.get("error") or "mainboard" in cached):
            return cached
        try:
            data = fetch_json(API + deck_id)
            meta = {"name": data.get("name"), **self.current_quantities(data)}
        except HTTPError as exc:
            if exc.code != 404:
                raise
            meta = {"error": 404}
        self.meta[deck_id] = meta
        return meta

    def get_history(self, deck_id):
        path = self.cache_dir / (re.sub(r"[^A-Za-z0-9_.-]", "_", deck_id) + ".json")
        if path.exists():
            return json.loads(path.read_text())
        url = API + deck_id + "/history?pageNumber=1&pageSize=100"
        events = []
        try:
            first = fetch_json(url)
            total_pages = first.get("totalPages", 1) or 1
            pages = [first]
            for page in range(2, total_pages + 1):
                pages.append(fetch_json(API + deck_id + "/history?pageNumber=%d&pageSize=100" % page))
            for payload in pages:
                for entry in payload.get("data", []):
                    board = MOXFIELD_BOARDS.get(entry.get("boardType"))
                    if not board:
                        continue
                    delta = entry.get("quantityDelta", 0)
                    if not delta:
                        continue
                    card = (entry.get("card") or {}).get("name")
                    if not card:
                        continue
                    ts = parse_timestamp(entry.get("updatedAtUtc"))
                    events.append([ts, board, card, delta])
        except HTTPError as exc:
            if exc.code != 404:
                raise
            path.write_text(json.dumps({"error": 404}))
            return {"error": 404}
        events.sort(key=lambda event: (event[0], event[1], event[2]))
        result = {"events": events}
        path.write_text(json.dumps(result, separators=(",", ":"), sort_keys=True))
        return result


def deck_state_at(history, timestamp, current):
    """Return sorted card lists at timestamp by rolling current state back through later events."""
    if isinstance(history, dict) and history.get("error"):
        return None
    quantities = {board: dict(cards) for board, cards in current.items()}
    for ts, board, card, delta in reversed(history.get("events", [])):
        if ts <= timestamp:
            break
        target = quantities.setdefault(board, {})
        target[card] = target.get(card, 0) - delta
    mainboard = sorted(card for card, qty in quantities.get("mainboard", {}).items() if qty > 0)
    commanders = sorted(card for card, qty in quantities.get("commanders", {}).items() if qty > 0)
    return {"mainboard": mainboard, "commanders": commanders}


def get_links_at(repo, commit):
    raw = git_show(repo, commit, "data/links.json")
    links = json.loads(raw)
    seen = set()
    for link in links:
        deck_id = moxfield_deck_id(link)
        if deck_id and deck_id not in seen:
            seen.add(deck_id)
            yield deck_id


def git_show(repo, commit, path):
    import subprocess

    result = subprocess.run(
        ["git", "-C", str(repo), "show", "%s:%s" % (commit, path)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip())
    return result.stdout


def find_snapshot(repo, date):
    import subprocess

    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "log",
            "origin/gh-pages",
            "--before=%s 23:59:59" % date,
            "--date=iso-strict",
            "--pretty=%H %cI",
            "-1",
            "--",
            "data/decks.json",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RuntimeError("No snapshot found before %s" % date)
    commit, committed = result.stdout.strip().split(None, 1)
    return commit, committed


def reconstruct_snapshot(deck_ids, timestamp, cache, skip_errors=True):
    decks = {}
    skipped = []
    for deck_id in deck_ids:
        meta = cache.get_metadata(deck_id)
        if meta.get("error"):
            skipped.append((deck_id, meta["error"]))
            continue
        history = cache.get_history(deck_id)
        current = {"mainboard": meta.get("mainboard", {}), "commanders": meta.get("commanders", {})}
        state = deck_state_at(history, timestamp, current)
        if state is None:
            skipped.append((deck_id, history["error"]))
            continue
        title = (meta.get("name") or deck_id).encode("ascii", "ignore").decode()
        decks[title] = state
        cache.save_meta()
    if skipped and not skip_errors:
        raise RuntimeError("Failed to reconstruct decks: %r" % (skipped,))
    return decks, skipped


def _run_git(repo, *args, input=None, env=None):
    data = None if input is None else (input.encode("utf-8") if isinstance(input, str) else input)
    result = subprocess.run(["git", "-C", str(repo), *args], input=data, capture_output=True, env=env)
    if result.returncode != 0:
        raise RuntimeError("git %s failed: %s" % (" ".join(args), result.stderr.decode("utf-8", "replace").strip()))
    return result.stdout


def list_snapshots(repo, start_date, end_date=None):
    """List origin/gh-pages snapshots in chronological order within inclusive dates."""
    raw = _run_git(
        repo,
        "log",
        "origin/gh-pages",
        "--reverse",
        "--date=iso-strict",
        "--pretty=%H%x00%cI%x00%P",
    ).decode("utf-8")
    start_ts = parse_timestamp(start_date + "T00:00:00Z")
    end_ts = parse_timestamp(end_date + "T23:59:59Z") if end_date else float("inf")
    snapshots = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        sha, timestamp_iso, parents = line.split("\x00")
        timestamp = parse_timestamp(timestamp_iso)
        if timestamp < start_ts or timestamp > end_ts:
            continue
        parent_list = parents.split()
        if not parent_list:
            raise RuntimeError("Snapshot %s has no parent" % sha)
        snapshots.append(
            {
                "sha": sha,
                "timestamp": timestamp,
                "timestamp_iso": timestamp_iso,
                "parent": parent_list[0],
            }
        )
    if not snapshots:
        raise RuntimeError("No snapshots found between %s and %s" % (start_date, end_date or "latest"))
    return snapshots


def precompute_snapshot_states(repo, snapshots, cache):
    """Fetch/cache histories and compute each deck's state at every snapshot where it appears.

    Rolling states are computed once per deck by sweeping timestamps backwards, which
    avoids walking the full history for every daily snapshot.
    """
    needed = {}
    for snapshot in snapshots:
        deck_ids = list(get_links_at(repo, snapshot["sha"]))
        snapshot["deck_ids"] = deck_ids
        for deck_id in deck_ids:
            needed.setdefault(deck_id, set()).add(snapshot["timestamp"])

    print("Unique Moxfield deck IDs in snapshot range:", len(needed))
    metas = {}
    histories = {}
    for index, deck_id in enumerate(sorted(needed), 1):
        meta = cache.get_metadata(deck_id)
        metas[deck_id] = meta
        if not meta.get("error"):
            histories[deck_id] = cache.get_history(deck_id)
        if index % 10 == 0 or index == len(needed):
            cache.save_meta()
            print("Fetched metadata/history %d/%d" % (index, len(needed)), flush=True)
    cache.save_meta()

    states = {}
    for deck_id, timestamps in needed.items():
        meta = metas[deck_id]
        if meta.get("error"):
            continue
        history = histories.get(deck_id)
        if not history or history.get("error"):
            continue
        quantities = {
            "mainboard": dict(meta.get("mainboard", {})),
            "commanders": dict(meta.get("commanders", {})),
        }
        events = history.get("events", [])
        event_index = len(events) - 1
        for timestamp in sorted(timestamps, reverse=True):
            while event_index >= 0 and events[event_index][0] > timestamp:
                _, board, card, delta = events[event_index]
                target = quantities.setdefault(board, {})
                target[card] = target.get(card, 0) - delta
                event_index -= 1
            states[(deck_id, timestamp)] = {
                "mainboard": sorted(card for card, qty in quantities.get("mainboard", {}).items() if qty > 0),
                "commanders": sorted(card for card, qty in quantities.get("commanders", {}).items() if qty > 0),
            }

    titles = {
        deck_id: (meta.get("name") or deck_id).encode("ascii", "ignore").decode()
        for deck_id, meta in metas.items()
        if not meta.get("error")
    }
    return states, titles


def decks_for_snapshot(snapshot, states, titles):
    decks = {}
    for deck_id in snapshot["deck_ids"]:
        state = states.get((deck_id, snapshot["timestamp"]))
        if state is None:
            continue
        decks[titles[deck_id]] = state
    return decks


def build_snapshot_blobs(repo, original_sha, decks, card_index):
    """Build a tree for original_sha with rewritten cEDH data files."""
    decks_json = json.dumps(decks, indent=2)
    decks_js = "const decks =\n" + decks_json + ";"
    cards = compute_cardstats(decks, card_index)
    cards_json = json.dumps(cards, indent=2)
    cards_js = "const cards =\n" + cards_json + ";"

    with tempfile.TemporaryDirectory(prefix="cedh-backfill-index-") as tmpdir:
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(Path(tmpdir) / "index")
        _run_git(repo, "read-tree", original_sha, env=env)
        for name, content in (
            ("data/decks.json", decks_json),
            ("data/decks.js", decks_js),
            ("data/cards.json", cards_json),
            ("data/cards.js", cards_js),
        ):
            blob = _run_git(repo, "hash-object", "-w", "--stdin", input=content.encode("utf-8")).decode().strip()
            _run_git(repo, "update-index", "--add", "--cacheinfo", "100644,%s,%s" % (blob, name), env=env)
        return _run_git(repo, "write-tree", env=env).decode().strip()


def commit_with_original_metadata(repo, tree, parent, original_sha):
    fields = (
        _run_git(
            repo,
            "show",
            "-s",
            "--format=%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B",
            original_sha,
        )
        .decode("utf-8")
        .split("\x00", 6)
    )
    author_name, author_email, author_date, committer_name, committer_email, committer_date, message = fields
    env = os.environ.copy()
    env.update(
        {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_AUTHOR_DATE": author_date,
            "GIT_COMMITTER_NAME": committer_name,
            "GIT_COMMITTER_EMAIL": committer_email,
            "GIT_COMMITTER_DATE": committer_date,
        }
    )
    return (
        _run_git(repo, "commit-tree", tree, "-p", parent, input=message.encode("utf-8"), env=env)
        .decode("utf-8")
        .strip()
    )


def backfill_branch(repo, cache, branch, start_date, end_date=None, force_branch=False):
    exists = (
        subprocess.run(
            ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/heads/" + branch]
        ).returncode
        == 0
    )
    if exists and not force_branch:
        raise RuntimeError("Local branch %s already exists; use --force-branch to overwrite it" % branch)

    snapshots = list_snapshots(repo, start_date, end_date)
    print("Snapshots to rewrite:", len(snapshots), "from", start_date, "to", end_date or "latest", flush=True)
    states, titles = precompute_snapshot_states(repo, snapshots, cache)
    card_index = load_index()
    print("Card index loaded:", len(card_index), "cards", flush=True)

    parent = snapshots[0]["parent"]
    for index, snapshot in enumerate(snapshots, 1):
        decks = decks_for_snapshot(snapshot, states, titles)
        tree = build_snapshot_blobs(repo, snapshot["sha"], decks, card_index)
        commit = commit_with_original_metadata(repo, tree, parent, snapshot["sha"])
        parent = commit
        if index % 10 == 0 or index == len(snapshots):
            print(
                "[%d/%d] %s %s decks=%d"
                % (index, len(snapshots), snapshot["timestamp_iso"][:10], snapshot["sha"][:8], len(decks)),
                flush=True,
            )

    _run_git(repo, "update-ref", "refs/heads/" + branch, parent)
    print("Created local branch %s at %s" % (branch, parent[:8]))
    return parent


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", default=".", help="repository root (default: current directory)")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--snapshot", help="snapshot date (YYYY-MM-DD) or commit SHA")
    mode.add_argument("--backfill-branch", metavar="BRANCH", help="rewrite all snapshots in a date range into a local branch")
    parser.add_argument("--output", type=Path, help="output directory for decks.json/decks.js (with --snapshot)")
    parser.add_argument("--cards", action="store_true", help="also write cards.json/cards.js (with --snapshot)")
    parser.add_argument("--cache", type=Path, default=Path("/tmp/opencode/cedh-history-cache"))
    parser.add_argument("--check-current", action="store_true", help="compare reconstructed decks with current Moxfield decks")
    parser.add_argument("--start", default="2025-04-30", help="first snapshot date for --backfill-branch (default: 2025-04-30)")
    parser.add_argument("--end", default=None, help="last snapshot date for --backfill-branch (default: latest)")
    parser.add_argument("--force-branch", action="store_true", help="overwrite existing local branch for --backfill-branch")
    args = parser.parse_args()

    repo = Path(args.repo).resolve()
    cache = HistoryCache(args.cache)

    if args.backfill_branch:
        backfill_branch(repo, cache, args.backfill_branch, args.start, args.end, args.force_branch)
        return

    if not args.output:
        parser.error("--output is required with --snapshot")

    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", args.snapshot):
        commit, timestamp_iso = find_snapshot(repo, args.snapshot)
    else:
        commit = args.snapshot
        timestamp_iso = _run_git(repo, "show", "-s", "--format=%cI", commit).decode("utf-8").strip()
    timestamp = parse_timestamp(timestamp_iso)
    deck_ids = list(get_links_at(repo, commit))
    print("Snapshot", commit[:8], timestamp_iso, "Moxfield decks in links:", len(deck_ids))

    decks, skipped = reconstruct_snapshot(deck_ids, timestamp, cache)
    print("Reconstructed decks:", len(decks))
    if skipped:
        print("Skipped:", skipped)

    args.output.mkdir(parents=True, exist_ok=True)
    json_string = json.dumps(decks, indent=2)
    (args.output / "decks.json").write_text(json_string)
    (args.output / "decks.js").write_text("const decks =\n" + json_string + ";")
    print("Wrote", args.output / "decks.json")

    if args.cards:
        cards = compute_cardstats(decks, load_index())
        cards_json = json.dumps(cards, indent=2)
        (args.output / "cards.json").write_text(cards_json)
        (args.output / "cards.js").write_text("const cards =\n" + cards_json + ";")
        print("Wrote", args.output / "cards.json")

    if args.check_current:
        mismatches = 0
        for deck_id in deck_ids:
            meta = cache.get_metadata(deck_id)
            history = cache.get_history(deck_id)
            if meta.get("error") or history.get("error"):
                continue
            expected = {
                "mainboard": sorted(meta.get("mainboard", {}).keys()),
                "commanders": sorted(meta.get("commanders", {}).keys()),
            }
            reconstructed = deck_state_at(
                history,
                time.time(),
                {"mainboard": meta.get("mainboard", {}), "commanders": meta.get("commanders", {})},
            )
            if expected != reconstructed:
                mismatches += 1
                print("Mismatch:", deck_id, meta.get("name"))
        print("Current-state mismatches:", mismatches)
        if mismatches:
            sys.exit(1)


if __name__ == "__main__":
    main()
