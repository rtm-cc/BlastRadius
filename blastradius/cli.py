"""Command line entry point: `python -m blastradius <command>`.

    run            fetch, curate, write today's board, rebuild the site
    check          validate config/ and list what a run would fetch
    check-feed     fetch one RSS/Atom URL and show what a source would get
    build-site     rebuild public/ from the archive, no fetching

Exit codes, which CI relies on:

    0  a clean run
    1  nothing was published - bad config, no API key, every source failed,
       or every topic failed to curate
    2  the board was published, but at least one topic failed to curate;
       CI shows it as a warning so it gets noticed
"""

from __future__ import annotations

import argparse
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__, crosstopic, curate, env, fetch, opencode, openrouter, pages, site
from . import config as config_module
from .archive import Archive
from .config import SHARED, Config, ConfigError
from .models import Candidate, FetchResult, Source, Story, Topic
from .state import State
from .textutil import is_article_url, is_opaque_interstitial
from .window import Window, resolve, utc_now

EXIT_OK, EXIT_FAILED, EXIT_PARTIAL = 0, 1, 2
LOW_BUDGET_USD = 0.50


def _print(line: str = "") -> None:
    print(line, flush=True)


# --- run ----------------------------------------------------------------------


def _pool(results: list[FetchResult], topic_ids: list[str], limit: int | None) -> dict[str, list[Candidate]]:
    """Each topic's candidates: one per URL, in config order, so when
    two sources carry the same article the one listed first names it. A
    shared source's candidates go to every topic."""
    pools: dict[str, dict[str, Candidate]] = {t: {} for t in topic_ids}
    for result in results:
        for candidate in result.candidates:
            for topic_id in topic_ids if candidate.topic == SHARED else [candidate.topic]:
                pools[topic_id].setdefault(candidate.url, replace(candidate, topic=topic_id))
    out = {}
    for topic_id, by_url in pools.items():
        candidates = list(by_url.values())
        if limit is not None:
            # Newest first, so a smaller prompt is still a predictable one.
            candidates.sort(key=lambda c: c.published or datetime.min.replace(tzinfo=UTC), reverse=True)
            candidates = candidates[:limit]
        out[topic_id] = candidates
    return out


def _report_sources(results: list[FetchResult]) -> None:
    _print("Sources")
    width = max(len(r.source.id) for r in results)
    for r in results:
        cost = f"  ${r.cost_usd:.4f}" if r.cost_usd else ""
        if r.ok:
            line = f"{len(r.candidates):>4} in window of {r.parsed_count:<4}"
        else:
            line = f"FAIL {r.error}"
        _print(f"  {r.source.id:<{width}}  {r.source.type:<11} {line}  {r.elapsed_seconds:5.1f}s{cost}")
    _print()


def _resolve_images(records: list[Story], cfg: Config) -> None:
    """og:image for every card whose feed carried none. Only cards that made
    the board, never every candidate."""
    images = cfg.settings.images
    # A Google News link's page is Google's redirect, whose og:image is
    # Google's logo; the site shows a placeholder instead.
    missing = [r for r in records if not r["image"] and not is_opaque_interstitial(urlsplit(r["url"]).netloc)]
    if not images.resolve or not missing:
        return

    def find(record: Story) -> None:
        page = pages.fetch(record["url"], cfg.settings.fetch.user_agent, images.timeout_seconds)
        if page and page.image:
            record["image"] = page.image

    with ThreadPoolExecutor(max_workers=max(1, images.workers)) as pool:
        list(pool.map(find, missing))


def _backfill_empty_topics(
    board: dict[str, list[Story]],
    topics: list[Topic],
    archive: Archive,
    today: str,
    taken: list[Story] | None = None,
    max_days: int = 14,
) -> None:
    """For any enabled topic that has fewer stories than its min_items quota
    after curation, top it up with stories from recent archive days (up to
    max_days back) marked with is_carryover=True. Days are read newest first,
    so a normal top-up takes yesterday's cards; the long reach only matters
    for a column with no fresh card for days - Supply Chain had none of its
    own on 11-04 and 11-05, and with carryovers never re-carried, a three-day
    reach would have emptied it on 11-07.

    It runs before the cross-topic review, so the review sees the carryovers
    too, and again after it, because the review can take a column's cards
    away. On 2026-11-04 and 11-05 it moved every Supply Chain card to another
    column, and with nothing refilling it the column vanished from the board.

    A past story is skipped when today's board already carries it in any
    column - or `taken` holds it: cards the review removed, and the cards of
    columns this run leaves as they were - by URL, by cluster (today's update
    of a story joins that story's cluster) or because a card today supersedes
    it. On 2026-11-03 a URL check alone let yesterday's BTCPay card back into
    Active Threats beside today's update of it in Vulnerabilities.
    """
    from datetime import date, timedelta

    from .crosstopic import _story_urls

    today_stories = [s for records in board.values() for s in records] + (taken or [])
    used_urls = {u for s in today_stories for u in _story_urls(s)}
    used_clusters = {s["cluster"] for s in today_stories if s.get("cluster")}
    used_ids = {s["id"] for s in today_stories if s.get("id")} | {
        s["supersedes"] for s in today_stories if s.get("supersedes")
    }

    def on_board_already(s: Story) -> bool:
        return bool(_story_urls(s) & used_urls) or s.get("cluster") in used_clusters or s.get("id") in used_ids

    today_dt = date.fromisoformat(today)
    lookback_days = [(today_dt - timedelta(days=d)).isoformat() for d in range(1, max_days + 1)]

    for topic in topics:
        if not topic.enabled:
            continue

        current_stories = board.get(topic.id, [])
        target_count = max(topic.min_items, 1) if topic.min_items else 3
        needed = target_count - len(current_stories)
        if needed <= 0:
            continue

        carried: list[Story] = []

        for past_day in lookback_days:
            past_stories = archive.load_day(past_day).get(topic.id, [])
            # A past carryover is not carried again: that would chain a card
            # from day to day, past max_days.
            valid_stories = [
                s
                for s in past_stories
                if not s.get("is_carryover") and s.get("url") and is_article_url(s["url"]) and not on_board_already(s)
            ]
            for s in valid_stories:
                if len(carried) >= needed:
                    break
                story_copy = dict(s)
                story_copy["rank"] = len(current_stories) + len(carried) + 1
                story_copy["is_carryover"] = True
                story_copy["coverage"] = [c for c in story_copy.get("coverage", []) if is_article_url(c.get("url", ""))]
                carried.append(story_copy)
                used_urls.update(_story_urls(story_copy))
                if story_copy.get("cluster"):
                    used_clusters.add(story_copy["cluster"])
                if story_copy.get("id"):
                    used_ids.add(story_copy["id"])

            if len(carried) >= needed:
                break

        if carried:
            board[topic.id] = current_stories + carried
            action = "carried over" if not current_stories else "topped up"
            _print(f"  {topic.id}: {action} {len(carried)} story(ies) to reach quota of {target_count}")


def _check_openrouter_key() -> bool:
    try:
        key_status = openrouter.check_key()
    except openrouter.OpenRouterError as exc:
        _print(f"OpenRouter key check failed: {exc}")
        return False
    if key_status is not None:
        if key_status.exhausted:
            _print(
                f"ERROR: OpenRouter key limit exceeded ({key_status.describe()}). "
                "Raise or remove the key limit at https://openrouter.ai/settings/keys, "
                "or update the OPENROUTER_API_KEY secret."
            )
            return False
        if key_status.remaining_usd is not None and key_status.remaining_usd < LOW_BUDGET_USD:
            _print(
                f"WARNING: OpenRouter key budget is low ({key_status.describe()}). "
                "Raise the limit or update OPENROUTER_API_KEY before it runs out."
            )
    return True


def cmd_run(args: argparse.Namespace) -> int:
    _print(f"env: {env.load().describe()}")
    cfg = config_module.load()
    settings = cfg.settings
    use_opencode = settings.models.curation_provider == "opencode"
    go_key = opencode.api_key() if use_opencode else ""
    has_openrouter = bool(openrouter.api_key())
    if use_opencode and not go_key:
        _print("Set OPENCODE_API_KEY to run curation with models.curation_provider: opencode.")
        return EXIT_FAILED
    if not use_opencode and not has_openrouter:
        _print("Set OPENROUTER_API_KEY to run curation with models.curation_provider: openrouter.")
        return EXIT_FAILED
    if has_openrouter:
        openrouter.attribute(settings.site.title, settings.site.repo_url)
        openrouter.configure_fallbacks(
            curate=settings.models.openrouter_curate_fallback, search=settings.models.openrouter_search_fallback
        )
    if not use_opencode and not _check_openrouter_key():
        return EXIT_FAILED
    model = settings.models.opencode_curate if use_opencode else settings.models.openrouter_curate
    provider = "OpenCode Go" if use_opencode else "OpenRouter"
    cost_label = "API cost" if use_opencode else "OpenRouter cost"
    _print(f"curation: {provider} ({model})")

    topics = cfg.enabled_topics
    if args.topic:
        unknown = sorted(set(args.topic) - {t.id for t in topics})
        if unknown:
            _print(f"Unknown or disabled topic: {', '.join(unknown)}")
            return EXIT_FAILED
        topics = [t for t in topics if t.id in args.topic]
    topic_ids = [t.id for t in topics]
    sources = [s for s in cfg.enabled_sources if s.topic in topic_ids or s.topic == SHARED]
    if not has_openrouter:
        skipped = sum(s.type == "web_search" for s in sources)
        if skipped:
            _print(f"Skipping {skipped} web_search source(s). Set OPENROUTER_API_KEY to enable them.")
            sources = [s for s in sources if s.type != "web_search"]
    if not sources:
        _print("No enabled sources for these topics.")
        return EXIT_FAILED

    archive = Archive(Path(settings.archive.directory))
    state = State(archive.directory)
    started = utc_now()
    today = started.astimezone(settings.tz).date().isoformat()
    window = resolve(started, state.last_run, settings.window, args.since_hours, state.board_since(today))
    _print(f"board {today}, window {window.hours:.1f}h ({window.reason})")
    _print(f"topics {', '.join(topic_ids)}; {len(sources)} sources\n")

    results = fetch.fetch_all(sources, settings, window)
    _report_sources(results)
    cost = sum(r.cost_usd for r in results)
    if all(not r.ok for r in results):
        _print("Every source failed. Nothing to curate; the board is unchanged.")
        return EXIT_FAILED

    pools = _pool(results, topic_ids, settings.curation.candidate_limit)
    by_id = {t.id: t for t in cfg.topics}
    tags = curate.tag_vocabulary(archive.tag_counts(), {t: c for t, c in pools.items() if c}, by_id)
    existing_today = archive.load_day(today)
    # history_scope board: every topic is shown the same board-wide history,
    # labelled by topic name, so it is read once here rather than per topic.
    board_history: list[Story] | None = None
    topic_names: dict[str, str] | None = None
    if settings.curation.history_scope == "board":
        board_history = archive.recent(None, today, settings.curation.published_days, settings.curation.published_limit)
        topic_names = {t.id: t.name for t in cfg.topics}

    def run_topic(topic_id: str) -> tuple[curate.TopicResult, list[Story]]:
        topic = by_id[topic_id]
        candidates = pools[topic_id]
        if not candidates:
            return curate.TopicResult(topic=topic, candidates=0), []
        published = (
            board_history
            if board_history is not None
            else archive.recent(topic_id, today, settings.curation.published_days, settings.curation.published_limit)
        )
        result = curate.curate_topic(
            topic,
            candidates,
            published,
            tags,
            model,
            settings.curation.max_attempts,
            settings.curation.repair_rounds,
            settings.curation.timeout_seconds,
            chat=opencode.new_chat(go_key) if use_opencode else None,
            topic_names=topic_names,
        )
        by_url = {c.url: c for c in candidates}
        records = curate.to_records(result, today, by_url, published, existing_today.get(topic_id, []))
        return result, records

    with ThreadPoolExecutor(max_workers=max(1, settings.curation.workers)) as pool:
        outcomes = list(pool.map(run_topic, topic_ids))

    _print("Topics")
    board: dict[str, list[Story]] = {}
    failed = []
    for result, records in outcomes:
        cost += result.cost_usd
        name = f"{result.topic.id:<{max(len(t) for t in topic_ids)}}"
        if result.error:
            failed.append(result.topic.id)
            _print(f"  {name}  FAIL {result.error}")
            continue
        if not result.candidates:
            _print(f"  {name}     0 candidates - board left as it was")
            continue
        if records:
            board[result.topic.id] = records
        updates = sum(1 for r in records if r["is_update"])
        _print(
            f"  {name}  {len(records):>3} published of {result.candidates:<4} candidates"
            f"  {len(result.rejected)} rejected  {updates} updates  {result.calls} calls  ${result.cost_usd:.4f}"
        )
        for story, reason in result.rejected:
            _print(f"      rejected: {reason}: {story.get('title', '')[:90]}")

    attempted = [r for r, _ in outcomes if r.candidates]
    if attempted and len(failed) == len(attempted):
        _print(f"\n{cost_label} ${cost:.4f}")
        _print("Every topic failed to curate. The board is unchanged.")
        return EXIT_FAILED

    # Today's cards of topics this run did not curate - a --topic run, or a
    # topic with no candidates on a rerun: they stay as they are, so they are
    # neither topped up nor removed, only checked against.
    fixed = {t: s for t, s in existing_today.items() if t not in board and t in by_id and by_id[t].enabled}
    to_fill = [t for t in topics if t.id not in fixed]
    taken = [s for stories in fixed.values() for s in stories]

    # Before the review, so the review checks carried-over cards as well as
    # fresh ones; a carryover always loses to a fresh card of the same event.
    _backfill_empty_topics(board, to_fill, archive, today, taken)

    if settings.curation.cross_topic_review and board:
        review = crosstopic.review(
            board,
            fixed,
            by_id,
            model,
            settings.curation.max_attempts,
            settings.curation.timeout_seconds,
            chat=opencode.new_chat(go_key) if use_opencode else None,
        )
        cost += review.cost_usd
        _print(f"\nCross-topic review  {len(review.removed)} removed  {review.calls} calls  ${review.cost_usd:.4f}")
        if review.error:
            _print(f"  FAIL {review.error}")
        for r in review.removed:
            _print(
                f"  {r.topic} -> kept in {r.kept_topic}: {r.story['title'][:80]}"
                + (f" ({r.reason})" if r.reason else "")
            )
        # The review can leave a column short, or empty. Top it up again,
        # never with a card the review just removed. A topic still empty
        # stays in `board` as []: publishing it clears that topic for today
        # rather than leaving an earlier rerun's cards behind.
        _backfill_empty_topics(board, to_fill, archive, today, taken + [r.story for r in review.removed])

    # Only now, so no page is fetched for a card the review removed.
    _resolve_images([r for records in board.values() for r in records], cfg)
    _print(f"\n{cost_label} ${cost:.4f}")

    if args.dry_run:
        _print("\nDry run: nothing written. What would have been published:")
        for topic_id, records in board.items():
            _print(f"\n## {by_id[topic_id].name}")
            for card in records:
                flag = " [UPDATE]" if card["is_update"] else (" [CARRYOVER]" if card.get("is_carryover") else "")
                _print(f"{card['rank']:>3}. {card['title']}{flag}\n     {card['url']}")
        return EXIT_PARTIAL if failed else EXIT_OK

    finished = utc_now()
    path = archive.publish(today, board, finished)
    removed = archive.prune(today, settings.archive.keep_days)
    state.record_run(window.until, sum(len(r) for r in board.values()), cost, today, window.since)
    out = site.build(cfg, archive, finished)
    _print(f"\nwrote {path}; site in {out}/")
    if removed:
        _print(f"pruned {len(removed)} days older than {settings.archive.keep_days}: {', '.join(removed)}")
    if failed:
        _print(f"\n{len(failed)} topic(s) failed to curate and kept their previous board: {', '.join(failed)}")
        return EXIT_PARTIAL
    return EXIT_OK


# --- the other commands ---------------------------------------------------


def cmd_check(args: argparse.Namespace) -> int:
    cfg = config_module.load()
    by_topic: dict[str, list[Source]] = {}
    for source in cfg.sources:
        by_topic.setdefault(source.topic, []).append(source)
    shared = by_topic.get(SHARED, [])
    if shared:
        _print(f"shared: every topic sees these {sum(s.enabled for s in shared)} enabled sources")
        for s in shared:
            target = s.url or s.google_topic or s.query
            _print(f"  {'+' if s.enabled else '-'} {s.id:<28} {s.type:<11} {target}")
        _print()
    for topic in cfg.topics:
        state = "" if topic.enabled else "  (disabled)"
        brief = "brief" if topic.brief else "no brief"
        _print(
            f"{topic.id}: {topic.name}, {topic.min_items}-{topic.max_items} items in {topic.language}, {brief}{state}"
        )
        for s in by_topic.get(topic.id, []):
            target = s.url or s.google_topic or s.query
            _print(f"  {'+' if s.enabled else '-'} {s.id:<28} {s.type:<11} {target}")
        if not any(s.enabled for s in by_topic.get(topic.id, []) + shared) and topic.enabled:
            _print("  ! no enabled sources - this topic will never publish")
    _print(f"\nboard columns: {cfg.columns}")
    _print(f"{len(cfg.enabled_sources)} enabled sources in {len(cfg.enabled_topics)} topics. Config OK.")
    return EXIT_OK


def cmd_check_feed(args: argparse.Namespace) -> int:
    settings = config_module.load_settings()
    source = Source(id="check", topic="check", type="rss", name="check", url=args.url)
    now = utc_now()
    window = Window(now - timedelta(days=args.days), now, f"last {args.days} days")
    result = fetch.fetch_source(source, settings, window)
    if not result.ok:
        _print(f"FAIL {result.error}")
        return EXIT_FAILED
    _print(f"{result.parsed_count} items in the feed, {len(result.candidates)} from the last {args.days} days:")
    for c in result.candidates[: args.limit]:
        when = c.published.strftime("%Y-%m-%d %H:%M") if c.published else "no date"
        _print(f"  {when}  {c.title[:100]}")
    if result.candidates:
        span = (now - min(c.published for c in result.candidates if c.published)).total_seconds() / 86400
        _print(f"\nabout {len(result.candidates) / max(span, 1):.1f} items/day")
    return EXIT_OK


def cmd_build_site(args: argparse.Namespace) -> int:
    cfg = config_module.load()
    out = site.build(cfg, Archive(Path(cfg.settings.archive.directory)), utc_now())
    _print(f"site in {out}/")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m blastradius", description=__doc__.split("\n\n")[0])
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="fetch, curate and publish today's board")
    run.add_argument("--dry-run", action="store_true", help="curate and print, write nothing")
    run.add_argument("--since-hours", type=float, help="override the window, in hours")
    run.add_argument("--topic", action="append", help="only this topic id (repeatable)")
    run.set_defaults(handler=cmd_run)

    commands.add_parser("check", help="validate config/").set_defaults(handler=cmd_check)

    feed = commands.add_parser("check-feed", help="fetch one RSS/Atom URL")
    feed.add_argument("url")
    feed.add_argument("--days", type=int, default=7)
    feed.add_argument("--limit", type=int, default=20)
    feed.set_defaults(handler=cmd_check_feed)

    commands.add_parser("build-site", help="rebuild public/ from the archive").set_defaults(handler=cmd_build_site)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING, format="%(levelname)s %(name)s: %(message)s"
    )
    try:
        return args.handler(args)
    except ConfigError as exc:
        _print(f"Config error: {exc}")
        return EXIT_FAILED
