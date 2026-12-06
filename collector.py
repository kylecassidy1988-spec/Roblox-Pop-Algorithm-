"""Collect repeatable snapshots of Roblox's public charts and game details."""

import argparse
import csv
import fcntl
import json
import logging
import os
import re
import sys
import tempfile
import time
import uuid

import builder_research
import game_ideas
import learning
import research
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

EXPLORE = "https://apis.roblox.com/explore-api/v1/get-sorts"
GAMES = "https://games.roblox.com/v1/games"
TOP_CHART = "top-playing-now"
COMPARISON_CHART = "up-and-coming"
TOP_LIMIT = 25
COMPARISONS_PER_GENRE = 2
SELECTION_FIELDS = (
    "selection_group", "selection_chart", "selection_rank", "selected_at_utc",
    "selection_genre", "selection_player_count",
)
LEGACY_FIELDS = (
    "run_id", "observed_at_utc", "universe_id", "name", "description",
    "genre", "player_count", *SELECTION_FIELDS,
)
FIELDS = (*LEGACY_FIELDS, *research.NEW_FIELDS)
ENRICHMENT_FIELDS = ("upvotes", "downvotes", "icon_url", "thumbnail_urls")
RATE_LIMIT_HEADERS = ("Retry-After", "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset")


class RateLimited(Exception):
    def __init__(self, endpoint, wait_seconds):
        super().__init__(f"{endpoint} returned HTTP 429. Wait at least {wait_seconds:.0f}s.")
        self.wait_seconds = wait_seconds


def retry_delay(error, attempt):
    delay = 2 ** (attempt + 1)
    header = (error.headers or {}).get("Retry-After") if isinstance(error, HTTPError) else None
    if header:
        try:
            seconds = int(header) if header.isdigit() else (
                parsedate_to_datetime(header) - datetime.now(timezone.utc)
            ).total_seconds()
            delay = max(delay, seconds)
        except (ValueError, TypeError, OverflowError):
            pass
    return delay


def get_json(endpoint, **params):
    request = Request(
        endpoint + "?" + urlencode(params),
        headers={"Accept": "application/json", "User-Agent": "RobloxPopularityResearch/1.0"},
    )
    for attempt in range(4):
        time.sleep(3 if endpoint == GAMES else 1)
        try:
            with urlopen(request, timeout=25) as response:
                return json.load(response)
        except (URLError, TimeoutError) as error:
            if isinstance(error, HTTPError):
                if error.code == 429:
                    response_headers = error.headers or {}
                    headers = {name: response_headers[name] for name in RATE_LIMIT_HEADERS if name in response_headers}
                    logging.warning("Roblox rate limit at %s. Headers: %s", endpoint, headers)
                    reset = headers.get("x-ratelimit-reset", "")
                    wait = max(retry_delay(error, attempt), int(reset) if reset.isdigit() else 0)
                    if "Retry-After" not in headers and not reset.isdigit():
                        wait = max(wait, 15 * 60)
                    raise RateLimited(endpoint, wait) from error
                if error.code not in {500, 502, 503, 504}:
                    raise
            if attempt == 3:
                raise
            delay = retry_delay(error, attempt)
            if delay > 90:
                raise RuntimeError(f"Server requested a {delay:.0f}s retry delay; ending run") from error
            logging.warning("%s failed (%s); retrying in %.0fs", endpoint, error, delay)
            time.sleep(delay)


def array(payload, field):
    if not isinstance(payload, dict) or not isinstance(payload.get(field), list):
        raise ValueError(f"Roblox response lacks a {field!r} array")
    return payload[field]


def ranked_games(chart):
    games = {}
    for rank, game in enumerate(array(chart, "games"), 1):
        universe_id = game.get("universeId")
        if type(universe_id) is not int or universe_id <= 0:
            raise ValueError("Invalid universe ID in chart response")
        if not game.get("isSponsored"):
            games.setdefault(universe_id, rank)
    return games


def fetch_details(universe_ids, saved_batch=None):
    observations = {}
    ids = sorted(universe_ids)
    for offset in range(0, len(ids), 50):
        batch = ids[offset:offset + 50]
        games = array(get_json(GAMES, universeIds=",".join(map(str, batch))), "data")
        observed_at = utc_now()
        batch_ids = set(batch)
        batch_details = {}
        for game in games:
            universe_id = game.get("id") if isinstance(game, dict) else None
            if isinstance(universe_id, str) and universe_id.isascii() and universe_id.isdecimal():
                universe_id = int(universe_id)
            if type(universe_id) is not int or universe_id not in batch_ids:
                logging.warning("Skipping a game details record outside the requested batch (ID %r)", universe_id)
                continue
            if universe_id in batch_details:
                logging.warning("Skipping repeated game details for universe %d", universe_id)
                continue
            genre = game.get("genre_l1") or game.get("genre")
            count = game.get("playing")
            batch_details[universe_id] = {
                **research.metadata(game),
                "observed_at_utc": observed_at,
                "name": game.get("name"),
                "description": game.get("description"),
                "genre": genre if genre and genre.strip().casefold() not in {"all", "na", "n/a"} else None,
                "player_count": count if type(count) is int and count >= 0 else None,
            }
        observations.update(batch_details)
        if saved_batch is not None:
            saved_batch(batch, batch_details)
    return observations


def select_games(tracked, top, comparisons, details):
    def add(universe_id, group, chart, rank):
        game = details.get(universe_id, {})
        tracked.setdefault(universe_id, dict(zip(SELECTION_FIELDS, (
            group, chart, rank, game.get("observed_at_utc") or utc_now(),
            game.get("genre"), game.get("player_count"),
        ))))

    minimum_top_counts = {}
    top_ids = list(top)[:TOP_LIMIT]
    for universe_id in top_ids:
        add(universe_id, "popular", TOP_CHART, top[universe_id])
        game = details.get(universe_id, {})
        genre, count = game.get("genre"), game.get("player_count")
        if genre and count is not None:
            minimum_top_counts[genre] = min(count, minimum_top_counts.get(genre, count))

    # Prefer the Up-and-Coming chart, then the lower positions of Top Playing Now.
    candidates = {universe_id: (COMPARISON_CHART, rank) for universe_id, rank in comparisons.items()}
    for universe_id, rank in top.items():
        candidates.setdefault(universe_id, (TOP_CHART, rank))
    picked = {}
    for universe_id, (chart, rank) in candidates.items():
        if universe_id in top_ids:
            continue
        game = details.get(universe_id, {})
        genre, count = game.get("genre"), game.get("player_count")
        if genre not in minimum_top_counts or count is None or count >= minimum_top_counts[genre]:
            continue
        existing = tracked.get(universe_id)
        if existing and existing["selection_group"] != "comparison":
            continue
        if picked.get(genre, 0) < COMPARISONS_PER_GENRE:
            add(universe_id, "comparison", chart, rank)
            picked[genre] = picked.get(genre, 0) + 1
    logging.info("Same-genre comparison coverage this run: %s", picked)


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def read_rows(path):
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) not in (LEGACY_FIELDS, FIELDS):
            raise ValueError(f"Unexpected CSV header in {path}")
        for row in reader:
            if None in row or any(value is None for value in row.values()):
                raise ValueError(f"Malformed CSV row in {path}")
            yield {**dict.fromkeys(research.NEW_FIELDS, ""), **row}


def write_rows(path, rows):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=".observations-", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            writer = csv.DictWriter(handle, FIELDS)
            writer.writeheader()
            if path.exists():
                writer.writerows(read_rows(path))
            writer.writerows(rows)
            handle.flush()
            os.fsync(handle.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def update_reports(directory, now):
    research.weekly_report(directory, now, read_rows)
    try:
        learning.refresh(directory, read_rows)
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        # A learning failure must not prevent GitHub Actions from saving raw data.
        logging.exception("Daily learning report could not refresh; will retry next run")
    try:
        builder_research.report(directory, now, read_rows)
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        logging.exception("Builder research report could not refresh; will retry next run")
    try:
        game_ideas.publish(directory, now, read_rows)
    except (OSError, ValueError, KeyError, TypeError, csv.Error):
        logging.exception("Game idea pool could not refresh; will retry next run")


def collect(output_dir, run_id):
    output_dir.mkdir(parents=True, exist_ok=True)
    with (output_dir / ".collector.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        tracked = {}
        previous = {}
        files = sorted(output_dir.glob("????-??-??.csv"), reverse=True)
        for index, path in enumerate(files):
            for row in read_rows(path):
                if row["run_id"] == run_id:
                    logging.info("Run %s is already in %s", run_id, path)
                    # Rebuild the report after an interrupted write, using the latest saved data.
                    last = max(r["observed_at_utc"] for r in read_rows(files[0]))
                    update_reports(output_dir, research.moment(last))
                    return []
                # Each successful run includes the complete tracked cohort.
                uid = int(row["universe_id"])
                if index <= 1 and row["name"]:
                    prior = previous.get(uid)
                    if prior is None or row["observed_at_utc"] >= prior["observed_at_utc"]:
                        previous[uid] = row
                if index == 0:
                    tracked.setdefault(int(row["universe_id"]), {
                        field: row[field] for field in SELECTION_FIELDS
                    })

        return collect_snapshot(output_dir, run_id, tracked, previous)


def discovery_charts():
    payload = get_json(EXPLORE, device="computer", country="all", sessionId=str(uuid.uuid4()))
    charts = {chart.get("sortId"): chart for chart in array(payload, "sorts")}
    if TOP_CHART not in charts:
        raise ValueError("Roblox response is missing the Top Playing Now chart")
    top = ranked_games(charts[TOP_CHART])
    if not top:
        raise ValueError("Top Playing Now has no eligible games")
    comparisons = {}
    if COMPARISON_CHART in charts:
        comparisons = ranked_games(charts[COMPARISON_CHART])
    if not comparisons:
        logging.warning("No eligible Up-and-Coming games; using lower ranks of Top Playing Now")
    # Other game charts add genre-specific and less visible discovery sources.
    chart_ranks = {TOP_CHART: top, COMPARISON_CHART: comparisons}
    for name, chart in charts.items():
        if (name and name not in chart_ranks and isinstance(chart.get("games"), list)
                and all(isinstance(g, dict) and type(g.get("universeId")) is int
                        and g["universeId"] > 0 for g in chart["games"])):
            chart_ranks[name] = ranked_games(chart)
    sources = {}
    positions = {}
    for name, ranks in chart_ranks.items():
        for uid, rank in ranks.items():
            sources.setdefault(uid, (name, rank))
            positions.setdefault(uid, {})[name] = rank
    return top, comparisons, sources, positions


def checkpoint_details(ids, pending, save):
    details = {int(uid): game for uid, game in pending["details"].items()}
    fetched = set(pending["fetched"])

    def save_batch(batch, games):
        fetched.update(batch)
        details.update(games)
        pending["fetched"] = sorted(fetched)
        pending["details"] = details
        save()

    fetch_details(set(ids) - fetched, save_batch)
    return details


def collect_snapshot(directory, run_id, tracked, previous):
    state_path = directory / "collection-state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}

    def save():
        learning.replace_text(state_path, json.dumps(state, ensure_ascii=False, separators=(",", ":")) + "\n")

    now = research.moment(utc_now())
    if state.get("resume_after") and now < research.moment(state["resume_after"]):
        report_pause(f"Roblox rate limit. Collection can resume after {state['resume_after']}.")
        return []

    pending = state.get("pending")
    if pending:
        # Recover if the process stopped after the CSV write but before clearing the checkpoint.
        snapshot = directory / f"{pending['started_at'][:10]}.csv"
        if snapshot.exists() and any(row["run_id"] == pending["run_id"] for row in read_rows(snapshot)):
            if "charts" in pending:
                state["last_discovery"] = snapshot.stem
            del state["pending"]
            save()
            pending = None
    if pending is None:
        pending = {"run_id": run_id, "started_at": utc_now(), "details": {}, "fetched": []}
        state["pending"] = pending
    started_at = pending["started_at"]
    day = research.moment(started_at).date()
    discover = not tracked or state.get("last_discovery") != day.isoformat()
    research_week = day.strftime("%G-W%V")
    research_due = discover and state.get("last_research_week") != research_week
    original_ids = set(tracked)

    try:
        if discover:
            if "charts" not in pending:
                pending["charts"] = discovery_charts()
                save()
            top, comparisons, sources, positions = (
                {int(uid): value for uid, value in mapping.items()} for mapping in pending["charts"]
            )
        else:
            sources = {}
            positions = {}

        details = checkpoint_details(tracked.keys() | sources.keys(), pending, save)
        if not details:
            raise ValueError("Roblox returned no game details")
        if discover:
            select_games(tracked, top, comparisons, details)
        if research_due:
            try:
                if "creator_sources" not in pending:
                    pending["creator_sources"] = research.creator_games(details, pending["run_id"], get_json)
                    save()
                creators = {int(uid): source for uid, source in pending["creator_sources"].items()}
            except RateLimited as error:
                record_cooldown(state, error)
                report_pause(f"{error} Core observations are complete. Creator research was deferred.")
                creators = {}
            if creators:
                details = checkpoint_details(creators, pending, save)
                for uid, source in creators.items():
                    sources.setdefault(uid, (source, None))
        if discover:
            research.broaden(tracked, details, sources, research.moment(started_at))
    except RateLimited as error:
        record_cooldown(state, error)
        save()
        report_pause(f"{error} Saved {len(pending['details'])} game records. The next eligible run will resume.")
        return []

    # Votes and artwork come from separate APIs. Keep the last known values
    # through regular snapshots and refresh them on discovery runs when due.
    for uid, game in details.items():
        for field in ENRICHMENT_FIELDS:
            if previous.get(uid, {}).get(field):
                game.setdefault(field, previous[uid][field])
    enrichment_ids = set(tracked) if research_due else tracked.keys() - original_ids
    if not state.get("resume_after") or research.moment(utc_now()) >= research.moment(state["resume_after"]):
        try:
            if enrichment_ids:
                research.enrich({uid: tracked[uid] for uid in enrichment_ids}, details, get_json)
            if research_due:
                state["last_research_week"] = research_week
        except RateLimited as error:
            record_cooldown(state, error)
            report_pause(f"{error} Core observations are complete. Optional research was deferred.")

    missing = tracked.keys() - details.keys()
    if missing:
        logging.warning("Roblox omitted details for %d tracked games: %s", len(missing), sorted(missing))
    rows = [
        {
            "run_id": pending["run_id"], "universe_id": universe_id,
            "observed_at_utc": started_at, **details.get(universe_id, {}), **selection,
            "chart_positions": (json.dumps(positions.get(universe_id, {}), sort_keys=True) if discover
                                else previous.get(universe_id, {}).get("chart_positions") or "{}"),
            "changes_observed": research.observed_changes(previous.get(universe_id), details.get(universe_id)),
        }
        for universe_id, selection in sorted(tracked.items())
    ]
    path = directory / f"{day.isoformat()}.csv"
    write_rows(path, rows)
    if discover:
        state["last_discovery"] = day.isoformat()
    del state["pending"]
    if state.get("resume_after") and research.moment(utc_now()) >= research.moment(state["resume_after"]):
        del state["resume_after"]
    save()
    update_reports(directory, research.moment(utc_now()))
    logging.info("Saved %d observations (%d with game details) in %s", len(rows), len(rows) - len(missing), path)
    return rows


def record_cooldown(state, error):
    state["resume_after"] = (research.moment(utc_now()) + timedelta(seconds=error.wait_seconds)).isoformat(
        timespec="milliseconds"
    )


def report_pause(message):
    logging.warning("%s", message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as handle:
            handle.write(f"### Roblox collection rate limit\n\n{message}\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path(__file__).resolve().parent / "data/observations")
    parser.add_argument("--run-id", help="Reuse this ID to retry the same snapshot")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    slot = now.replace(hour=now.hour // 6 * 6, minute=0, second=0, microsecond=0)
    github_id = os.environ.get("GITHUB_RUN_ID")
    run_id = args.run_id or (f"github-{github_id}" if github_id else f"local-{slot:%Y%m%dT%HZ}")
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", run_id):
        parser.error("run ID must have 1–128 letters, digits, periods, underscores, or hyphens")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        collect(args.output_dir, run_id)
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError, csv.Error) as error:
        logging.error("Collection failed: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
