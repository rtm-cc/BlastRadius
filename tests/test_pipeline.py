"""The parts around curation: window, config, archive, feeds, site, and a
whole run against fakes."""

import contextlib
import io
import json
import os
import shutil
import tempfile
import textwrap
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import feedparser

from blastradius import cli, config, fetch, googlenews, opencode, openrouter, site
from blastradius.archive import Archive
from blastradius.archive import load as load_yaml
from blastradius.config import ConfigError, WindowSettings
from blastradius.env import load as load_env
from blastradius.models import FetchResult, Source
from blastradius.state import State
from blastradius.window import Window, resolve

from .factories import NOW, candidate, pick
from .test_curate import answer

REPO = Path(__file__).resolve().parent.parent


class WindowTest(unittest.TestCase):
    settings = WindowSettings(default_hours=24, min_hours=6, max_hours=96, overlap_minutes=30)

    def test_since_the_last_run(self):
        window = resolve(NOW, NOW - timedelta(hours=20), self.settings)
        self.assertEqual(window.hours, 20.5)

    def test_first_run(self):
        self.assertEqual(resolve(NOW, None, self.settings).hours, 24)

    def test_clamped(self):
        self.assertEqual(resolve(NOW, NOW - timedelta(days=14), self.settings).hours, 96)
        self.assertEqual(resolve(NOW, NOW - timedelta(hours=1), self.settings).hours, 6)

    def test_a_rerun_covers_the_whole_day(self):
        """A rerun at 10:00 after a 07:00 run replaces the day's columns, so
        it must see from where the 07:00 run's window started - not just 6h."""
        first_since = NOW - timedelta(hours=27)
        window = resolve(NOW, NOW - timedelta(hours=3), self.settings, board_since=first_since)
        self.assertEqual(window.since, first_since)

    def test_since_hours_overrides_a_rerun(self):
        window = resolve(NOW, NOW - timedelta(hours=3), self.settings, 2, board_since=NOW - timedelta(hours=27))
        self.assertEqual(window.hours, 2)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        shutil.copytree(REPO / "config", self.dir, dirs_exist_ok=True)

    def edit(self, name, old, new):
        path = self.dir / name
        text = path.read_text()
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1))

    def test_the_real_config_loads(self):
        cfg = config.load(self.dir)
        self.assertTrue(cfg.enabled_sources)
        self.assertEqual(sorted(i for c in cfg.columns for i in c), sorted(t.id for t in cfg.enabled_topics))

    def test_legacy_openrouter_model_keys(self):
        explicit = config.load_settings(self.dir).models
        path = self.dir / "settings.yaml"
        path.write_text(path.read_text().replace("  openrouter_", "  "))
        self.assertEqual(config.load_settings(self.dir).models, explicit)

    def test_legacy_model_key_conflicts_with_explicit_key(self):
        self.edit("settings.yaml", "  openrouter_curate:", "  curate: old-model\n  openrouter_curate:")
        with self.assertRaisesRegex(ConfigError, r"remove 'models\.curate' when using 'models\.openrouter_curate'"):
            config.load_settings(self.dir)

    def test_unknown_curation_provider(self):
        self.edit("settings.yaml", "curation_provider: opencode", "curation_provider: auto")
        with self.assertRaisesRegex(ConfigError, r"models\.curation_provider must be one of: openrouter, opencode"):
            config.load_settings(self.dir)

    def test_default_curation_provider_is_opencode(self):
        self.edit("settings.yaml", "  curation_provider: opencode\n", "")
        self.assertEqual(config.load_settings(self.dir).models.curation_provider, "opencode")

    def test_unknown_source_type(self):
        self.edit("sources/breaches.yaml", "type: rss", "type: atom")
        with self.assertRaisesRegex(ConfigError, "type 'atom' is unknown"):
            config.load(self.dir)

    def test_each_file_is_its_topic(self):
        cfg = config.load(self.dir)
        self.assertEqual({s.topic for s in cfg.sources if s.id in ("databreaches_net", "hibp_breaches")}, {"breaches"})

    def test_shared_sources_are_marked_shared_and_enabled(self):
        cfg = config.load(self.dir)
        shared = [s for s in cfg.sources if s.topic == config.SHARED]
        self.assertIn("bleeping_computer", [s.id for s in shared])
        self.assertTrue(set(shared) <= set(cfg.enabled_sources) | {s for s in shared if not s.enabled})

    def test_shared_is_not_a_topic_id(self):
        self.edit("topics.yaml", "  - id: policy\n", "  - id: shared\n")
        with self.assertRaisesRegex(ConfigError, "reserved"):
            config.load(self.dir)

    def test_file_named_after_no_topic(self):
        (self.dir / "sources" / "breaches.yaml").rename(self.dir / "sources" / "breach.yaml")
        with self.assertRaisesRegex(ConfigError, "breach.yaml matches no topic id"):
            config.load(self.dir)

    def test_topic_line_contradicting_the_file(self):
        self.edit(
            "sources/breaches.yaml", "  - id: databreaches_net\n", "  - id: databreaches_net\n    topic: policy\n"
        )
        with self.assertRaisesRegex(ConfigError, "contradicts the file"):
            config.load(self.dir)

    def test_ids_are_unique_across_files(self):
        self.edit("sources/breaches.yaml", "  - id: databreaches_net\n", "  - id: bleeping_computer\n")
        with self.assertRaisesRegex(ConfigError, "already used in shared.yaml"):
            config.load(self.dir)

    def test_misspelt_setting(self):
        self.edit("settings.yaml", "max_attempts:", "max_attempt:")
        with self.assertRaisesRegex(ConfigError, "curation.max_attempt"):
            config.load(self.dir)

    def test_unknown_history_scope(self):
        self.edit("settings.yaml", "history_scope: board", "history_scope: everything")
        with self.assertRaisesRegex(ConfigError, "history_scope 'everything' is unknown"):
            config.load(self.dir)

    def test_orphan_brief(self):
        (self.dir / "briefs" / "sport.md").write_text("x")
        with self.assertRaisesRegex(ConfigError, "sport.md"):
            config.load(self.dir)

    def test_topic_missing_from_board_gets_a_column(self):
        self.edit("topics.yaml", "    - [threats]\n", "")
        self.assertEqual(config.load(self.dir).columns[-1], ["threats"])


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.archive = Archive(self.dir)

    def story(self, title):
        return {"id": title, "title": title, "url": f"https://x/{title}", "labels": ["Tag"]}

    def test_publish_replaces_only_the_given_topics(self):
        self.archive.publish("2026-10-27", {"a": [self.story("a1")], "b": [self.story("b1")]}, NOW)
        self.archive.publish("2026-10-27", {"a": [self.story("a2")]}, NOW)
        day = self.archive.load_day("2026-10-27")
        self.assertEqual([s["id"] for s in day["a"]], ["a2"])
        self.assertEqual([s["id"] for s in day["b"]], ["b1"])

    def test_recent_leaves_out_today_and_old_days(self):
        for day in ("2026-10-01", "2026-10-25", "2026-10-26", "2026-10-27"):
            self.archive.publish(day, {"a": [self.story(day)]}, NOW)
        recent = self.archive.recent("a", "2026-10-27", days=10, limit=50)
        self.assertEqual([s["id"] for s in recent], ["2026-10-26", "2026-10-25"])

    def test_recent_for_the_whole_board(self):
        self.archive.publish("2026-10-25", {"a": [self.story("a25")], "b": [self.story("b25")]}, NOW)
        self.archive.publish("2026-10-26", {"b": [self.story("b26")]}, NOW)
        recent = self.archive.recent(None, "2026-10-27", days=10, limit=50)
        # Newest day first, every topic, each story tagged with its topic.
        self.assertEqual([(s["id"], s["topic"]) for s in recent], [("b26", "b"), ("a25", "a"), ("b25", "b")])
        self.assertEqual(len(self.archive.recent(None, "2026-10-27", days=10, limit=2)), 2)

    def test_prune(self):
        for day in ("2026-06-01", "2026-10-26"):
            self.archive.publish(day, {"a": [self.story(day)]}, NOW)
        self.assertEqual(self.archive.prune("2026-10-27", 120), ["2026-06-01"])
        self.assertEqual(self.archive.days(), ["2026-10-26"])
        # The emptied month and year folders go too.
        self.assertFalse((self.dir / "2026" / "06").exists())

    def test_day_files_are_yyyy_mm_dd(self):
        path = self.archive.publish("2026-10-27", {"a": [self.story("x")]}, NOW)
        self.assertEqual(path, self.dir / "2026" / "10" / "27.yaml")

    def test_values_that_look_like_other_types_round_trip(self):
        # Unquoted, YAML would read these back as a date, a bool, a number
        # and null. safe_dump has to quote them.
        tricky = {
            "id": "x",
            "title": "no",
            "summary": "2026-10-27",
            "url": "https://x/1",
            "rank": 1,
            "labels": ["yes", "1.0", "null", "Côja: «fogo»"],
            "published": "2026-10-27T07:00:00+00:00",
            "what_changed": None,
            "is_update": False,
        }
        self.archive.publish("2026-10-27", {"a": [tricky]}, NOW)
        reread = Archive(self.dir).load_day("2026-10-27")["a"][0]
        self.assertEqual(reread, tricky)

    def test_state_reads_the_old_json_and_replaces_it(self):
        (self.dir / "state.json").write_text('{"last_run_utc": "2026-10-27T06:00:00+00:00", "runs": 3}')
        state = State(self.dir)
        self.assertEqual(state.last_run.isoformat(), "2026-10-27T06:00:00+00:00")
        state.record_run(NOW, 5, 0.07)
        self.assertFalse((self.dir / "state.json").exists())
        self.assertEqual(load_yaml((self.dir / "state.yaml").read_text())["runs"], 4)

    def test_state_keeps_where_the_days_first_window_started(self):
        state = State(self.dir)
        first = NOW - timedelta(hours=24)
        state.record_run(NOW, 5, 0.07, "2026-10-27", first)
        # A rerun's window starts there too; recording it changes nothing.
        state.record_run(NOW + timedelta(hours=3), 5, 0.07, "2026-10-27", first)
        self.assertEqual(state.board_since("2026-10-27"), first)
        self.assertEqual(state.last_run, NOW + timedelta(hours=3))
        self.assertIsNone(state.board_since("2026-10-28"))
        # The next day's first run starts a new day.
        state.record_run(NOW + timedelta(days=1), 5, 0.07, "2026-10-28", NOW + timedelta(hours=3))
        self.assertEqual(state.board_since("2026-10-28"), NOW + timedelta(hours=3))


RSS = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>Feed</title>
<item><title>New &amp; fresh</title><link>https://example.com/new?utm_source=rss</link>
<description>&lt;p&gt;Body&lt;/p&gt;</description><pubDate>Tue, 27 Oct 2026 06:00:00 GMT</pubDate>
<enclosure url="https://example.com/i.jpg" type="image/jpeg" length="1"/></item>
<item><title>Old</title><link>https://example.com/old</link><pubDate>Mon, 19 Oct 2026 06:00:00 GMT</pubDate></item>
<item><title>Undated</title><link>https://example.com/undated</link></item>
</channel></rss>"""

GOOGLE = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>World - Latest - Google News</title>
<item><title>Summit ends - Reuters</title><link>https://news.google.com/rss/articles/CBMi1?oc=5</link>
<pubDate>Tue, 27 Oct 2026 05:00:00 GMT</pubDate><description>Summit ends</description>
<source url="https://www.reuters.com">Reuters</source></item>
</channel></rss>"""


class FeedTest(unittest.TestCase):
    window = Window(NOW - timedelta(hours=24), NOW, "test")

    def fetch(self, body, source):
        settings = config.Settings()
        with mock.patch.object(fetch, "_download", return_value=body):
            return fetch.fetch_source(source, settings, self.window)

    def test_rss_window_and_cleanup(self):
        result = self.fetch(RSS, Source(id="f", topic="t", type="rss", name="Feed", url="https://example.com/feed"))
        self.assertEqual(result.parsed_count, 3)
        [c] = result.candidates
        self.assertEqual(
            (c.title, c.url, c.excerpt, c.image),
            ("New & fresh", "https://example.com/new", "Body", "https://example.com/i.jpg"),
        )

    def test_google_news_publisher(self):
        result = self.fetch(GOOGLE, Source(id="g", topic="t", type="google_news", name="GN", google_topic="WORLD"))
        [c] = result.candidates
        self.assertEqual(
            (c.title, c.source_name, c.url), ("Summit ends", "Reuters", "https://news.google.com/rss/articles/CBMi1")
        )

    KEV = Source(id="k", topic="t", type="cisa_kev", name="CISA KEV", url="https://example.com/kev.json")

    def test_cisa_kev_entries_added_in_the_window(self):
        def entry(cve, added, **extra):
            return {
                "cveID": cve,
                "vulnerabilityName": f"Acme {cve} Flaw",
                "dateAdded": added,
                "shortDescription": "Acme <b>Widget</b> has a flaw.",
                **extra,
            }

        body = json.dumps(
            {
                "vulnerabilities": [
                    entry("CVE-2026-1", "2026-10-25"),  # the day before: an earlier run's
                    entry("CVE-2026-2", "2026-10-26", knownRansomwareCampaignUse="Known", dueDate="2026-11-16"),
                    entry("CVE-2026-3", "not a date"),
                ]
            }
        ).encode()
        result = self.fetch(body, self.KEV)
        self.assertEqual(result.parsed_count, 3)
        [c] = result.candidates
        self.assertEqual(c.url, "https://nvd.nist.gov/vuln/detail/CVE-2026-2")
        self.assertEqual(c.title, "CISA adds CVE-2026-2 to Known Exploited Vulnerabilities: Acme CVE-2026-2 Flaw")
        self.assertEqual(
            c.excerpt,
            "Acme Widget has a flaw. Known ransomware use: Known. US federal agencies must fix it by 2026-11-16.",
        )
        self.assertEqual((c.source_name, c.published.isoformat()), ("CISA KEV", "2026-10-26T12:00:00+00:00"))

    def test_a_kev_payload_that_is_not_the_catalog_is_an_error(self):
        self.assertIn("not a KEV catalog", self.fetch(b'{"error": "maintenance"}', self.KEV).error)
        self.assertTrue(self.fetch(b"<html>Access Denied</html>", self.KEV).error)

    def test_a_broken_feed_is_a_value(self):
        result = self.fetch(
            b"<html>nope</html>", Source(id="f", topic="t", type="rss", name="Feed", url="https://example.com/feed")
        )
        self.assertIn("no items in feed", result.error)

    def test_google_news_urls(self):
        section = Source(id="g", topic="t", type="google_news", name="g", google_topic="world")
        self.assertEqual(
            googlenews.feed_url(section),
            "https://news.google.com/rss/headlines/section/topic/WORLD?hl=en-US&gl=US&ceid=US:en",
        )
        search = Source(
            id="g",
            topic="t",
            type="google_news",
            name="g",
            query="nasa",
            max_age_hours=24,
            language="pt-BR",
            country="BR",
        )
        self.assertEqual(
            googlenews.feed_url(search), "https://news.google.com/rss/search?q=nasa+when:1d&hl=pt-BR&gl=BR&ceid=BR:pt"
        )


class SiteTest(unittest.TestCase):
    def test_unsafe_values_never_reach_the_page(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        archive = Archive(tmp / "archive")
        archive.publish(
            "2026-10-27",
            {
                "tech": [
                    {
                        "id": "s1",
                        "rank": 1,
                        "title": "</script><b>x",
                        "url": "javascript:alert(1)",
                        "image": "data:x",
                        "cluster": "s1",
                    }
                ]
            },
            NOW,
        )
        cfg = config.load(REPO / "config")
        cfg = config.Config(
            settings=config.Settings(site=config.SiteSettings(directory=str(tmp / "public"), title="T")),
            topics=cfg.topics,
            columns=cfg.columns,
            sources=cfg.sources,
        )
        out = site.build(cfg, archive, NOW)
        page = (out / "index.html").read_text()
        self.assertNotIn("</script><b>", page)
        card = json.loads((out / "days" / "2026-10-27.json").read_text())["stories"][0]
        self.assertEqual((card["url"], card["image"]), ("", ""))
        self.assertIn(["tech"], json.loads(page.split('id="boot">')[1].split("</script>")[0])["columns"])
        self.assertTrue((out / "search.json.gz").exists())
        self.assertTrue((out / "feed.xml").exists())
        self.assertTrue((out / "feed").exists())
        self.assertTrue((out / "feed.xml.gz").exists())
        self.assertTrue((out / "feed.gz").exists())
        self.assertTrue((out / "rss.xml").exists())
        self.assertTrue((out / "rss").exists())
        self.assertIn('<link rel="alternate" type="application/rss+xml"', page)
        self.assertIn('href="feed.xml"', page)
        self.assertIn('class="icon-btn rss-link"', page)
        self.assertIn('class="rss-icon"', page)
        self.assertIn('rel="alternate noopener"', page)
        self.assertIn('http-equiv="Content-Security-Policy"', page)
        self.assertIn('http-equiv="X-Content-Type-Options"', page)
        self.assertNotIn('type="application/rss+xml"', page.split('class="icon-btn rss-link"')[0].split("<a")[-1])

        feed = feedparser.parse((out / "feed.xml").read_text(encoding="utf-8"))
        self.assertFalse(feed.bozo)
        self.assertEqual(feed.feed.title, "T")
        self.assertEqual(len(feed.entries), 1)
        entry = feed.entries[0]
        self.assertEqual(entry.id, "s1")
        self.assertNotIn("javascript:", entry.link)
        self.assertIn("#s1", entry.link)

    def test_last_run_at_tracks_run_not_rebuild(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        archive = Archive(tmp / "archive")
        cfg = config.load(REPO / "config")
        cfg = config.Config(
            settings=config.Settings(site=config.SiteSettings(directory=str(tmp / "public"), title="T")),
            topics=cfg.topics,
            columns=cfg.columns,
            sources=cfg.sources,
        )

        # Empty archive -> no lastRunAt.
        out = site.build(cfg, archive, NOW)
        page = (out / "index.html").read_text()
        boot = json.loads(page.split('id="boot">')[1].split("</script>")[0])
        self.assertIsNone(boot["lastRunAt"])
        self.assertIn('id="run-status"', page)
        self.assertIn('<span class="desc-pill">past 24 hours</span>', page)

        # Published archive + rebuild days later -> lastRunAt stays at the run time.
        run_time = NOW - timedelta(hours=40)
        archive.publish("2026-10-25", {"tech": [{"id": "s1", "rank": 1, "title": "x", "url": "https://x/1"}]}, run_time)
        out = site.build(cfg, archive, NOW)
        boot = json.loads((out / "index.html").read_text().split('id="boot">')[1].split("</script>")[0])
        self.assertEqual(boot["lastRunAt"], run_time.isoformat(timespec="seconds"))

        # A newer State.last_run wins (e.g. a run that recorded state after the newest archived day).
        state_time = NOW - timedelta(hours=5)
        State(archive.directory).record_run(state_time, 1, 0.01)
        out = site.build(cfg, archive, NOW)
        boot = json.loads((out / "index.html").read_text().split('id="boot">')[1].split("</script>")[0])
        self.assertEqual(boot["lastRunAt"], state_time.isoformat(timespec="seconds"))


class RunTest(unittest.TestCase):
    """A whole run, with the network replaced."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        cwd = os.getcwd()
        os.chdir(self.dir)
        self.addCleanup(os.chdir, cwd)
        config_dir = self.dir / "config"
        (config_dir / "briefs").mkdir(parents=True)
        (config_dir / "settings.yaml").write_text(
            "timezone: Europe/Lisbon\nimages:\n  resolve: false\nmodels:\n  curation_provider: openrouter\n"
        )
        (config_dir / "topics.yaml").write_text(
            textwrap.dedent("""\
            topics:
              - {id: tech, name: Technology}
              - {id: space, name: Space}
            """)
        )
        (config_dir / "sources").mkdir()
        (config_dir / "sources" / "tech.yaml").write_text(
            'sources:\n  - {id: t, type: rss, name: T, url: "https://t.example/feed"}\n'
        )
        (config_dir / "sources" / "space.yaml").write_text(
            'sources:\n  - {id: s, type: rss, name: S, url: "https://s.example/feed"}\n'
        )
        (config_dir / "sources" / "shared.yaml").write_text(
            'sources:\n  - {id: x, type: rss, name: X, url: "https://x.example/feed"}\n'
        )
        patches = [
            mock.patch.object(config, "CONFIG_DIR", config_dir),
            mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test", "OPENCODE_API_KEY": ""}),
            mock.patch.object(cli.env, "load", return_value=cli.env.Loaded()),
            mock.patch.object(openrouter, "check_key", return_value=None),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def run_with(self, replies, results, args=()):
        """`replies` maps a topic name to what the model answers for it.
        Topics are curated in parallel, so routing by topic rather than by
        call order keeps the test deterministic."""

        def fake_fetch(sources, settings, window):
            return [FetchResult(source=s, candidates=results.get(s.id, []), parsed_count=1) for s in sources]

        def chat(model, system, user, timeout):
            if "## Topic: " not in user:  # the cross-topic review
                return openrouter.Reply(content=replies.get("review", '{"duplicates": []}'), cost_usd=0.001)
            name = user.split("## Topic: ", 1)[1].split("\n", 1)[0]
            return openrouter.Reply(content=replies[name], cost_usd=0.01)

        with mock.patch.object(cli.fetch, "fetch_all", fake_fetch), mock.patch.object(openrouter, "chat_json", chat):
            with contextlib.redirect_stdout(io.StringIO()):
                return cli.main(["run", *args])

    def seed(self, day, topic_id, *names):
        """An earlier board: one card per name in topic_id."""
        archive = Archive(self.dir / "archive")
        stories = []
        for rank, name in enumerate(names, start=1):
            url = f"https://{topic_id}.example/{name}"
            stories.append(
                {
                    "id": f"{topic_id}-{name}",
                    "rank": rank,
                    "title": f"Earlier story {name}",
                    "summary": "",
                    "url": url,
                    "image": "",
                    "sources": ["S"],
                    "labels": [],
                    "coverage": [{"title": name, "url": url, "source": "S"}],
                }
            )
        archive.save_day(day, {**archive.load_day(day), topic_id: stories}, NOW)

    def today(self):
        return cli.utc_now().astimezone(config.load().settings.tz).date()

    def test_a_column_the_review_empties_is_refilled(self):
        """2026-11-04: the review moved every Supply Chain card to another
        column, and the column vanished from the board."""
        yesterday = (self.today() - timedelta(days=1)).isoformat()
        self.seed(yesterday, "space", "old1", "old2", "old3")
        # Board order: s1 tech's card; s2 space's own, s3 and s4 the
        # carryovers old1 and old2. The review takes all three from space.
        review = json.dumps({"duplicates": [{"keep": "s1", "remove": ["s2", "s3", "s4"], "reason": "same"}]})
        code = self.run_with(
            {
                "Technology": answer(pick("https://t.example/1", title="Launch slips a week")),
                "Space": answer(pick("https://s.example/1", title="Rocket launch delayed", topic="Space")),
                "review": review,
            },
            {
                "t": [candidate("https://t.example/1", title="Launch slips a week", topic="tech")],
                "s": [candidate("https://s.example/1", title="Rocket launch delayed", topic="space")],
            },
        )
        self.assertEqual(code, cli.EXIT_OK)
        board = Archive(self.dir / "archive").load_day(self.today().isoformat())
        # Refilled, but never with a card the review just removed.
        self.assertEqual([s["url"] for s in board["space"]], ["https://space.example/old3"])
        self.assertTrue(board["space"][0]["is_carryover"])

    def test_a_topic_run_leaves_the_other_columns_alone(self):
        today = self.today().isoformat()
        self.seed((self.today() - timedelta(days=1)).isoformat(), "space", "old1", "old2")
        self.seed(today, "space", "earlier-run")
        code = self.run_with(
            {"Technology": answer(pick("https://t.example/1"))},
            {"t": [candidate("https://t.example/1", topic="tech")]},
            args=["--topic", "tech"],
        )
        self.assertEqual(code, cli.EXIT_OK)
        board = Archive(self.dir / "archive").load_day(today)
        self.assertEqual([s["url"] for s in board["space"]], ["https://space.example/earlier-run"])

    def test_publishes_and_builds(self):
        code = self.run_with(
            {"Technology": answer(pick("https://t.example/1"))},
            {"t": [candidate("https://t.example/1", topic="tech")]},
        )
        self.assertEqual(code, cli.EXIT_OK)
        [path] = (self.dir / "archive").glob("*/*/*.yaml")
        self.assertEqual(list(load_yaml(path.read_text())["topics"]), ["tech"])
        self.assertTrue((self.dir / "archive" / "state.yaml").exists())
        self.assertTrue((self.dir / "public" / "index.html").exists())

    def test_a_shared_source_reaches_every_topic(self):
        code = self.run_with(
            {
                "Technology": answer(pick("https://x.example/1")),
                "Space": answer(pick("https://x.example/2", topic="Space")),
            },
            {
                "x": [
                    candidate("https://x.example/1", topic="shared"),
                    candidate("https://x.example/2", topic="shared"),
                ]
            },
        )
        self.assertEqual(code, cli.EXIT_OK)
        [path] = (self.dir / "archive").glob("*/*/*.yaml")
        self.assertEqual(sorted(load_yaml(path.read_text())["topics"]), ["space", "tech"])

    def test_a_failed_topic_is_partial_and_keeps_the_rest(self):
        code = self.run_with(
            {"Technology": "nope", "Space": answer(pick("https://s.example/1", topic="Space"))},
            {
                "t": [candidate("https://t.example/1", topic="tech")],
                "s": [candidate("https://s.example/1", topic="space")],
            },
        )
        self.assertEqual(code, cli.EXIT_PARTIAL)
        [path] = (self.dir / "archive").glob("*/*/*.yaml")
        self.assertEqual(list(load_yaml(path.read_text())["topics"]), ["space"])

    def test_every_topic_failing_writes_nothing(self):
        code = self.run_with({"Technology": "nope"}, {"t": [candidate("https://t.example/1", topic="tech")]})
        self.assertEqual(code, cli.EXIT_FAILED)
        self.assertFalse((self.dir / "archive" / "state.yaml").exists())

    def test_every_source_failing_writes_nothing(self):
        def broken(sources, settings, window):
            return [FetchResult(source=s, error="HTTP 500") for s in sources]

        with mock.patch.object(cli.fetch, "fetch_all", broken), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["run"]), cli.EXIT_FAILED)
        self.assertFalse((self.dir / "archive").exists())

    def test_exhausted_key_fails_fast_without_fetching(self):
        status = openrouter.KeyStatus(limit_usd=5.0, spend_usd=5.04, remaining_usd=-0.04, resets_at="2026-12-01T00:00Z")
        buf = io.StringIO()
        with (
            mock.patch.object(openrouter, "check_key", return_value=status),
            mock.patch.object(cli.fetch, "fetch_all", side_effect=AssertionError("should not fetch")),
            contextlib.redirect_stdout(buf),
        ):
            self.assertEqual(cli.main(["run"]), cli.EXIT_FAILED)
        self.assertIn("ERROR: OpenRouter key limit exceeded", buf.getvalue())
        self.assertIn("$5.04 of $5.00 used", buf.getvalue())

    def test_low_budget_prints_warning(self):
        status = openrouter.KeyStatus(limit_usd=5.0, spend_usd=4.70, remaining_usd=0.30, resets_at="2026-12-01T00:00Z")
        buf = io.StringIO()

        def fake_fetch(sources, settings, window):
            return [
                FetchResult(
                    source=s,
                    candidates=[candidate("https://t.example/1", topic="tech")] if s.id == "t" else [],
                    parsed_count=1,
                )
                for s in sources
            ]

        def chat(model, system, user, timeout):
            return openrouter.Reply(content=answer(pick("https://t.example/1")), cost_usd=0.01)

        with (
            mock.patch.object(openrouter, "check_key", return_value=status),
            mock.patch.object(cli.fetch, "fetch_all", fake_fetch),
            mock.patch.object(openrouter, "chat_json", chat),
            contextlib.redirect_stdout(buf),
        ):
            self.assertEqual(cli.main(["run"]), cli.EXIT_OK)
        self.assertIn("WARNING: OpenRouter key budget is low", buf.getvalue())

    def test_opencode_curation_with_optional_openrouter_search(self):
        settings_file = self.dir / "config" / "settings.yaml"
        settings_file.write_text(
            settings_file.read_text().replace("curation_provider: openrouter", "curation_provider: opencode")
        )
        source_file = self.dir / "config" / "sources" / "tech.yaml"
        with source_file.open("a") as source:
            source.write('  - {id: web, type: web_search, name: Web, query: "Technology news"}\n')
        (self.dir / ".env").write_text("OPENCODE_API_KEY=test-go\n")
        candidates = {
            "t": candidate("https://t.example/1", topic="tech"),
            "s": candidate("https://s.example/1", topic="space"),
        }

        def fake_fetch(sources, settings, window):
            return [FetchResult(source=s, candidates=[candidates[s.id]] if s.id in candidates else []) for s in sources]

        def fake_post(url, *, headers, json, timeout):
            prompt = json["messages"][-1]["content"]
            if "## Topic: Technology" in prompt:
                content = answer(pick("https://t.example/1"))
            elif "## Topic: Space" in prompt:
                content = answer(pick("https://s.example/1", topic="Space"))
            else:
                content = '{"duplicates": []}'
            response = mock.Mock(ok=True)
            response.json.return_value = {"choices": [{"message": {"content": content}}], "usage": {"cost": 0.01}}
            return response

        for search_key in ("", "test-router"):
            with (
                self.subTest(search_key=bool(search_key)),
                mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": search_key}),
                mock.patch.object(cli.env, "load", side_effect=lambda: load_env(self.dir)),
                mock.patch.object(cli.fetch, "fetch_all", side_effect=fake_fetch) as fetch_all,
                mock.patch.object(openrouter, "check_key") as check_key,
                mock.patch("requests.post", side_effect=fake_post) as post,
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(cli.main(["run", "--dry-run"]), cli.EXIT_OK)
                self.assertIn("Cross-topic review", output.getvalue())
                self.assertIn("API cost $0.0300", output.getvalue())
                check_key.assert_not_called()
                sources = fetch_all.call_args.args[0]
                self.assertEqual(any(s.type == "web_search" for s in sources), bool(search_key))
                self.assertEqual(post.call_count, 3)
                sessions = set()
                for call in post.call_args_list:
                    self.assertEqual(call.args[0], opencode.URL)
                    self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-go")
                    self.assertTrue(call.kwargs["headers"]["User-Agent"].startswith("BlastRadius/"))
                    self.assertEqual(call.kwargs["json"]["model"], "deepseek-v4.1-flash")
                    self.assertEqual(call.kwargs["json"]["response_format"], {"type": "json_object"})
                    sessions.add(call.kwargs["headers"]["x-opencode-session"])
                self.assertEqual(len(sessions), 3)
        self.assertFalse((self.dir / "archive" / "state.yaml").exists())

    def test_explicit_openrouter_curation_with_both_keys(self):
        with (
            mock.patch.dict(os.environ, {"OPENCODE_API_KEY": "test-go"}),
            mock.patch.object(opencode, "new_chat") as go_chat,
        ):
            code = self.run_with(
                {"Technology": answer(pick("https://t.example/1"))},
                {"t": [candidate("https://t.example/1", topic="tech")]},
                args=["--dry-run"],
            )
        self.assertEqual(code, cli.EXIT_OK)
        go_chat.assert_not_called()

    def test_missing_selected_provider_key_fails_before_fetching(self):
        settings_file = self.dir / "config" / "settings.yaml"
        for provider, missing_key, other_key in (
            ("opencode", "OPENCODE_API_KEY", "OPENROUTER_API_KEY"),
            ("openrouter", "OPENROUTER_API_KEY", "OPENCODE_API_KEY"),
        ):
            settings_file.write_text(f"models:\n  curation_provider: {provider}\n")
            with (
                self.subTest(provider=provider),
                mock.patch.dict(os.environ, {missing_key: "", other_key: "test-key"}),
                mock.patch.object(cli.fetch, "fetch_all") as fetch_all,
                contextlib.redirect_stdout(io.StringIO()) as output,
            ):
                self.assertEqual(cli.main(["run", "--dry-run"]), cli.EXIT_FAILED)
                self.assertIn(f"Set {missing_key}", output.getvalue())
                fetch_all.assert_not_called()


class OpenRouterTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(openrouter.configure_fallbacks)
        p = mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "test-key"})
        p.start()
        self.addCleanup(p.stop)

    def _response(self, status_code: int, payload: object) -> mock.Mock:
        resp = mock.Mock()
        resp.status_code = status_code
        resp.ok = 200 <= status_code < 300
        text = json.dumps(payload) if isinstance(payload, dict) else str(payload)
        resp.text = text
        resp.content = text.encode()
        resp.json.return_value = payload
        return resp

    def test_check_key_parses_exhausted_budget(self):
        payload = {
            "data": {
                "limit": 5,
                "limit_remaining": 0,
                "limit_reset": "monthly",
                "effective_budget": {
                    "limit_usd": 5,
                    "spend_usd": 5.04,
                    "remaining_usd": -0.04,
                    "reset_interval": "monthly",
                    "resets_at": "2026-12-01T00:00:00.000Z",
                },
            }
        }
        with mock.patch("requests.get", return_value=self._response(200, payload)):
            status = openrouter.check_key()
        assert status is not None
        self.assertTrue(status.exhausted)
        self.assertEqual((status.limit_usd, status.spend_usd, status.remaining_usd), (5.0, 5.04, -0.04))
        self.assertIn("$5.04 of $5.00 used", status.describe())

    def test_check_key_raises_on_401_and_ignores_transient_503(self):
        with mock.patch("requests.get", return_value=self._response(401, {"error": "bad key"})):
            with self.assertRaises(openrouter.OpenRouterError) as ctx:
                openrouter.check_key()
            self.assertFalse(ctx.exception.retryable)
        with mock.patch("requests.get", return_value=self._response(503, "down")):
            self.assertIsNone(openrouter.check_key())

    def test_post_does_not_retry_403_but_retries_503(self):
        with mock.patch("requests.post", return_value=self._response(403, {"error": "limit"})) as post:
            with self.assertRaises(openrouter.OpenRouterError) as ctx:
                openrouter._post({"model": "m"}, 10)
            self.assertFalse(ctx.exception.retryable)
            self.assertEqual(post.call_count, 1)

        ok = self._response(200, {"choices": [{"message": {"content": "{}"}}], "usage": {"cost": 0.01}})
        with (
            mock.patch("requests.post", side_effect=[self._response(503, "busy"), ok]) as post,
            mock.patch("blastradius.llm.time.sleep"),
        ):
            data = openrouter._post({"model": "m"}, 10)
        self.assertEqual(post.call_count, 2)
        self.assertEqual(data["usage"]["cost"], 0.01)

    def test_chat_json_falls_back_on_404_but_not_on_403(self):
        openrouter.configure_fallbacks(curate="fallback-model")
        ok = self._response(200, {"choices": [{"message": {"content": '{"stories": []}'}}], "usage": {"cost": 0.01}})
        with mock.patch("requests.post", side_effect=[self._response(404, {"error": "no model"}), ok]) as post:
            reply = openrouter.chat_json("primary-model", "sys", "usr", 10)
        self.assertEqual(reply.content, '{"stories": []}')
        self.assertEqual([c.kwargs["json"]["model"] for c in post.call_args_list], ["primary-model", "fallback-model"])

        with mock.patch("requests.post", return_value=self._response(403, {"error": "limit"})) as post:
            with self.assertRaises(openrouter.OpenRouterError):
                openrouter.chat_json("primary-model", "sys", "usr", 10)
            self.assertEqual(post.call_count, 1)


if __name__ == "__main__":
    unittest.main()
