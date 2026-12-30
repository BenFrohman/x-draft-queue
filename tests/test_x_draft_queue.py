"""Tests for scripts/x_draft_queue.py (GBS Playbook 07: X Draft Queue).

Offline only: every external call is mocked, and the optional compatibility test
uses x-carousel-publisher's x_queue.py --add, which only copies files.
"""
import contextlib
import importlib.util
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import zlib
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(ROOT, "scripts", "x_draft_queue.py")
EX = os.path.join(ROOT, "examples")
TOPICS = os.path.join(EX, "topics.json")
VOICE = os.path.join(EX, "voice_profile.json")
SIGNALS = os.path.join(EX, "sample-signals.json")
DRAFTS = os.path.join(EX, "sample-drafts.json")
BAD_DRAFTS = os.path.join(EX, "sample-drafts-rejected.json")
NOW = "2026-12-22T12:00:00Z"

spec = importlib.util.spec_from_file_location("x_draft_queue", SCRIPT)
xdq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(xdq)


def run_cli(*args, stdin=None, env=None):
    e = dict(os.environ)
    e.pop("X_BEARER_TOKEN", None)
    e.pop("X_OAUTH2_ACCESS_TOKEN", None)
    if env:
        e.update(env)
    p = subprocess.run([sys.executable, SCRIPT] + list(args), input=stdin, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, env=e, cwd=ROOT)
    return p.returncode, p.stdout.decode("utf-8"), p.stderr.decode("utf-8")


def write_json(path, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    return path


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def tiny_png(path):
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 2, 2, 8, 2, 0, 0, 0))
    raw += chunk(b"IDAT", zlib.compress(b"\x00" + b"\x10\x80\x40" * 2 + b"\x00" + b"\x10\x80\x40" * 2))
    raw += chunk(b"IEND", b"")
    with open(path, "wb") as f:
        f.write(raw)
    return path


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="xdq-test-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def p(self, name):
        return os.path.join(self.tmp, name)


# ------------------------------------------------------------------ length
class LengthTests(unittest.TestCase):
    def test_ascii(self):
        self.assertEqual(xdq.x_length("hello world"), 11)

    def test_url_counts_23(self):
        self.assertEqual(xdq.x_length("see https://github.com/BenFrohman/x-draft-queue/blob/main/README.md"), 4 + 23)
        self.assertEqual(xdq.x_length("x.com"), 23)

    def test_non_latin_counts_2(self):
        self.assertEqual(xdq.x_length("∈ℝ"), 4)
        self.assertEqual(xdq.x_length("👾"), 2)

    def test_matches_x_drop_when_available(self):
        xdrop = os.environ.get("X_CAROUSEL_PUBLISHER_DIR", os.path.join(os.path.dirname(ROOT), "x-carousel-publisher"))
        path = os.path.join(xdrop, "scripts", "x_drop.py")
        if not os.path.isfile(path):
            # Reference implementation not checked out: compare with known x_drop.py counts instead.
            for text, want in [("plain", 5), ("link https://example.com/a?b=1 end", 32), ("∈ ℝ 👾 x", 10)]:
                self.assertEqual(xdq.x_length(text), want, text)
            return
        s = importlib.util.spec_from_file_location("x_drop_ref", path)
        m = importlib.util.module_from_spec(s)
        s.loader.exec_module(m)
        for text in ["plain", "link https://example.com/a?b=1 end", "∈ ℝ 👾 x", "github.com/BenFrohman", "a" * 300,
                     "www.example.org/path", "mail me@example.com", "#tag text"]:
            self.assertEqual(xdq.x_length(text), m.x_length(text), text)

    def test_count_command(self):
        code, out, _ = run_cli("count", "a" * 281)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["weighted"], 281)
        code, out, _ = run_cli("count", "ok")
        self.assertEqual(code, 0)


# ------------------------------------------------------------------ intake
class IntakeTests(TempCase):
    def ingest(self, *extra):
        code, out, err = run_cli("ingest", "--topics", TOPICS, "--input", SIGNALS, "--now", NOW, "--json", *extra)
        return code, json.loads(out) if out.strip() else None, err

    def reasons(self, data):
        return {r["id"]: r["reason"] for r in data["rejected"]}

    def test_filters_and_ranking(self):
        code, data, _ = self.ingest()
        self.assertEqual(code, 0)
        ids = [c["id"] for c in data["candidates"]]
        self.assertEqual(len(ids), 5)
        self.assertEqual(ids[0], "900000000000000002")
        scores = [c["score"] for c in data["candidates"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        r = self.reasons(data)
        self.assertEqual(r["900000000000000005"], "retweet")
        self.assertTrue(r["900000000000000006"].startswith("spam"))
        self.assertTrue(r["900000000000000007"].startswith("self-post"))
        self.assertTrue(r["900000000000000008"].startswith("stale"))
        self.assertTrue(r["900000000000000009"].startswith("off-topic"))
        self.assertIn("duplicate", r["900000000000000001"])
        self.assertEqual(data["candidates"][0]["url"], "https://x.com/ci_person/status/900000000000000002")

    def test_fetch_alias(self):
        code, out, _ = run_cli("fetch", "--topics", TOPICS, "--input", SIGNALS, "--now", NOW)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["counts"]["candidates"], 5)

    def test_x_api_v2_shape(self):
        feed = {"data": [
            {"id": "1", "author_id": "u1", "text": "Grok Bot playbook notes", "created_at": "2026-12-22T00:00:00Z"},
            {"id": "2", "author_id": "u2", "text": "Lean 4 proof", "created_at": "2026-12-22T00:00:00Z",
             "referenced_tweets": [{"type": "retweeted", "id": "9"}]},
            {"id": "3", "author_id": "u3", "text": "CI pipeline green", "created_at": "2026-12-22T00:00:00Z"}],
            "includes": {"users": [{"id": "u1", "username": "alice"}, {"id": "u2", "username": "bob"},
                                   {"id": "u3", "username": "Frohmanian"}]}}
        path = write_json(self.p("api.json"), feed)
        code, out, _ = run_cli("ingest", "--topics", TOPICS, "--input", path, "--now", NOW)
        data = json.loads(out)
        self.assertEqual([c["author"] for c in data["candidates"]], ["alice"])
        reasons = sorted(r["reason"].split(":")[0] for r in data["rejected"])
        self.assertEqual(reasons, ["retweet", "self-post"])

    def test_stdin_feed(self):
        with open(SIGNALS, "rb") as f:
            raw = f.read()
        code, out, _ = run_cli("ingest", "--topics", TOPICS, "--input", "-", "--now", NOW, stdin=raw)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["counts"]["candidates"], 5)

    def test_seen_state_and_record(self):
        state = self.p("state.json")
        code, out, _ = run_cli("ingest", "--topics", TOPICS, "--input", SIGNALS, "--now", NOW, "--state", state, "--record")
        self.assertEqual(code, 0)
        self.assertEqual(len(read_json(state)["seen_signals"]), 10)
        code, out, _ = run_cli("ingest", "--topics", TOPICS, "--input", SIGNALS, "--now", NOW, "--state", state)
        data = json.loads(out)
        self.assertEqual(code, 1)
        self.assertEqual(data["counts"]["candidates"], 0)
        self.assertTrue(any(r["reason"].startswith("already seen") for r in data["rejected"]))
        code, out, _ = run_cli("ingest", "--topics", TOPICS, "--input", SIGNALS, "--now", NOW, "--state", state, "--include-seen")
        self.assertEqual(json.loads(out)["counts"]["candidates"], 5)

    def test_source_already_replied_is_rejected(self):
        state = write_json(self.p("state.json"), {"queued": [{"draft_id": "x", "kind": "reply", "source_id": "900000000000000003"}]})
        code, out, _ = run_cli("ingest", "--topics", TOPICS, "--input", SIGNALS, "--now", NOW, "--state", state)
        reasons = {r["id"]: r["reason"] for r in json.loads(out)["rejected"]}
        self.assertIn("already drafted", reasons["900000000000000003"])

    def test_top_n(self):
        t = read_json(TOPICS)
        t["top_n"] = 2
        path = write_json(self.p("topics.json"), t)
        code, out, _ = run_cli("ingest", "--topics", path, "--input", SIGNALS, "--now", NOW)
        data = json.loads(out)
        self.assertEqual(len(data["candidates"]), 2)
        self.assertEqual(sum(1 for r in data["rejected"] if r["reason"] == "below top 2"), 3)

    def test_bad_inputs(self):
        code, _, err = run_cli("ingest", "--topics", TOPICS, "--input", self.p("missing.json"))
        self.assertEqual(code, 2)
        self.assertIn("not found", err)
        bad = self.p("bad.json")
        with open(bad, "w") as f:
            f.write("{not json")
        code, _, err = run_cli("ingest", "--topics", TOPICS, "--input", bad)
        self.assertEqual(code, 2)
        self.assertIn("not valid JSON", err)
        code, _, err = run_cli("ingest", "--topics", write_json(self.p("t.json"), {"topics": []}), "--input", SIGNALS)
        self.assertEqual(code, 2)
        code, _, err = run_cli("ingest", "--topics", TOPICS)
        self.assertEqual(code, 2)
        code, _, err = run_cli("ingest", "--topics", TOPICS, "--input", SIGNALS, "--now", "yesterday")
        self.assertEqual(code, 2)
        code, _, _ = run_cli()
        self.assertEqual(code, 2)


# ------------------------------------------------------------------ live search (mocked)
class FakeResp:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class LiveSearchTests(TempCase):
    def call(self, env):
        args = xdq.build_parser().parse_args(["ingest", "--topics", TOPICS, "--live", "--now", NOW])
        out = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=False), contextlib.redirect_stdout(out):
            code = args.func(args)
        return code, out.getvalue()

    def test_live_search_uses_bearer_and_get(self):
        body = json.dumps({"data": [{"id": "5", "author_id": "u1", "text": "Grok Bot playbook", "created_at": "2026-12-22T00:00:00Z"}],
                           "includes": {"users": [{"id": "u1", "username": "alice"}]}}).encode()
        seen = {}

        def fake_open(req, timeout=None):
            seen["method"] = req.get_method()
            seen["url"] = req.full_url
            seen["auth"] = req.get_header("Authorization")
            return FakeResp(body)

        env = {"X_BEARER_TOKEN": "secret-bearer-value", "X_OAUTH2_ACCESS_TOKEN": ""}
        with mock.patch.object(xdq.urllib.request, "urlopen", fake_open):
            code, out = self.call(env)
        self.assertEqual(code, 0)
        self.assertEqual(seen["method"], "GET")
        self.assertTrue(seen["url"].startswith("https://api.x.com/2/tweets/search/recent?"))
        self.assertIn("-is%3Aretweet", seen["url"])
        self.assertEqual(seen["auth"], "Bearer secret-bearer-value")
        self.assertNotIn("secret-bearer-value", out)
        self.assertEqual(json.loads(out)["candidates"][0]["author"], "alice")

    def test_live_search_falls_back_to_oauth_token(self):
        def fake_open(req, timeout=None):
            self.assertEqual(req.get_header("Authorization"), "Bearer oauth-value")
            return FakeResp(b'{"data": []}')
        with mock.patch.object(xdq.urllib.request, "urlopen", fake_open):
            code, out = self.call({"X_BEARER_TOKEN": "", "X_OAUTH2_ACCESS_TOKEN": "oauth-value"})
        self.assertEqual(code, 1)
        self.assertNotIn("oauth-value", out)

    def test_live_without_token(self):
        code, _, err = run_cli("ingest", "--topics", TOPICS, "--live")
        self.assertEqual(code, 2)
        self.assertIn("X_BEARER_TOKEN", err)

    def test_live_http_error_does_not_leak_token(self):
        def fake_open(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, None)
        args = xdq.build_parser().parse_args(["ingest", "--topics", TOPICS, "--live"])
        with mock.patch.dict(os.environ, {"X_BEARER_TOKEN": "secret-bearer-value"}), \
                mock.patch.object(xdq.urllib.request, "urlopen", fake_open):
            with self.assertRaises(xdq.InputError) as cm:
                args.func(args)
        self.assertIn("HTTP 401", str(cm.exception))
        self.assertNotIn("secret-bearer-value", str(cm.exception))

    def test_input_and_live_conflict(self):
        code, _, err = run_cli("ingest", "--topics", TOPICS, "--live", "--input", SIGNALS)
        self.assertEqual(code, 2)

    def test_no_write_endpoints_in_source(self):
        with open(SCRIPT, encoding="utf-8") as f:
            src = f.read()
        self.assertNotIn('method="POST"', src)
        self.assertNotIn("/2/tweets\"", src)
        self.assertEqual(src.count("urllib.request.Request("), 1)


# ------------------------------------------------------------------ lint
class LintTests(TempCase):
    def lint(self, drafts, *extra, voice=VOICE):
        path = drafts if isinstance(drafts, str) else write_json(self.p("d.json"), {"drafts": drafts})
        code, out, err = run_cli("lint", path, "--voice", voice, "--json", *extra)
        return code, json.loads(out) if out.strip() else None, err

    def errors(self, data, i=0):
        return " | ".join(data["drafts"][i]["errors"])

    def test_sample_drafts_pass(self):
        code, data, _ = self.lint(DRAFTS)
        self.assertEqual(code, 0)
        self.assertTrue(data["ok"])
        self.assertEqual([d["kind"] for d in data["drafts"]], ["post", "carousel", "reply"])

    def test_rejected_samples_fail(self):
        code, data, _ = self.lint(BAD_DRAFTS)
        self.assertEqual(code, 1)
        self.assertTrue(all(not d["ok"] for d in data["drafts"]))
        self.assertIn("DM", self.errors(data, 0))
        self.assertIn("game-changer", self.errors(data, 0))
        self.assertIn("outbound link", self.errors(data, 1))
        self.assertIn("306/280", self.errors(data, 2))
        self.assertIn("needs source_id", self.errors(data, 3))

    def test_dm_variants(self):
        for text in ["DM me for details, 3 tests pass", "Slide into DMs, CI is green", "Send a direct message, 2 repos",
                     "PM me about the repo", "Check your DMs for the repo"]:
            code, data, _ = self.lint([{"id": "a", "main_text": text}])
            self.assertEqual(code, 1, text)
            self.assertIn("no DM invites", self.errors(data), text)
        code, data, _ = self.lint([{"id": "a", "main_text": "Admin tools and DMI checks in CI: 4 tests."}])
        self.assertEqual(code, 0)

    def test_weighted_limit_with_url_in_reply(self):
        d = [{"id": "c", "kind": "carousel", "main_text": "Repo is green on CI, 3 tests.",
              "reply_text": "Code: https://example.com/x " + "word " * 60}]
        code, data, _ = self.lint(d)
        self.assertIn("reply_text is 330/280", self.errors(data))
        d[0]["reply_text"] = "MIT repo: https://example.com/x " + "word " * 10
        code, data, _ = self.lint(d)
        self.assertEqual(code, 0)

    def test_emoji_exclamation_hashtags(self):
        code, data, _ = self.lint([{"id": "a", "main_text": "CI is green 🚀 3 tests"}])
        self.assertIn("emoji", self.errors(data))
        code, data, _ = self.lint([{"id": "a", "main_text": "CI is green! 3 tests!"}])
        self.assertIn("exclamation", self.errors(data))
        code, data, _ = self.lint([{"id": "a", "main_text": "CI #a #b #c 3 tests"}])
        self.assertIn("hashtags", self.errors(data))

    def test_links_allowed_by_profile(self):
        v = read_json(VOICE)
        v["allow_links_in_main"] = True
        vp = write_json(self.p("v.json"), v)
        code, data, _ = self.lint([{"id": "a", "main_text": "Repo: https://github.com/example/cli"}], voice=vp)
        self.assertEqual(code, 0)

    def test_concrete_warning_only(self):
        code, data, _ = self.lint([{"id": "a", "main_text": "Plain words about nothing in particular"}])
        self.assertEqual(code, 0)
        self.assertTrue(any("concrete" in w for w in data["drafts"][0]["warnings"]))

    def test_reply_source_from_url(self):
        code, data, _ = self.lint([{"id": "r", "kind": "reply", "source_url": "https://x.com/alice/status/12345",
                                    "main_text": "@alice CI ran 3 tests."}])
        self.assertEqual(code, 0)
        self.assertEqual(data["drafts"][0]["source_id"], "12345")
        self.assertEqual(data["drafts"][0]["source_handle"], "alice")

    def test_duplicate_reply_source_in_batch_and_history(self):
        ds = [{"id": "r1", "kind": "reply", "source_id": "77", "main_text": "@a CI ran 3 tests."},
              {"id": "r2", "kind": "reply", "source_id": "77", "main_text": "@a Different words about Lean proofs."}]
        code, data, _ = self.lint(ds)
        self.assertEqual(code, 1)
        self.assertIn("another draft in this batch", self.errors(data, 1))
        st = write_json(self.p("s.json"), {"queued": [{"draft_id": "old", "kind": "reply", "source_id": "77"}]})
        code, data, _ = self.lint(ds[:1], "--state", st)
        self.assertIn("already drafted or queued", self.errors(data))

    def test_duplicate_topic_and_near_duplicate_text(self):
        ds = [{"id": "a", "kind": "post", "topic_id": "ci", "main_text": "CI ran 3 tests on Python 3.9."},
              {"id": "b", "kind": "post", "topic_id": "ci", "main_text": "Lean proofs build in 2 minutes."}]
        code, data, _ = self.lint(ds)
        self.assertIn("topic 'ci' already drafted in this batch", self.errors(data, 1))
        st = write_json(self.p("s.json"), {"queued": [{"draft_id": "old", "kind": "post", "topic_id": "lean",
                                                        "text": "Something else entirely"}]})
        code, data, _ = self.lint([{"id": "c", "topic_id": "lean", "main_text": "New angle, 4 repos."}], "--state", st)
        self.assertIn("topic 'lean' was already drafted", self.errors(data))
        st = write_json(self.p("s2.json"), {"queued": [{"draft_id": "old", "kind": "post",
                                                         "text": "CI ran 3 tests on Python 3.9 and 3.12"}]})
        code, data, _ = self.lint([{"id": "d", "main_text": "CI ran 3 tests on Python 3.9 and 3.12."}], "--state", st)
        self.assertIn("near-duplicate of draft 'old'", self.errors(data))

    def test_failed_draft_does_not_block_later_same_topic(self):
        ds = [{"id": "a", "topic_id": "ci", "main_text": "DM me about CI, 3 tests"},
              {"id": "b", "topic_id": "ci", "main_text": "CI ran 3 tests on Python 3.12."}]
        code, data, _ = self.lint(ds)
        self.assertFalse(data["drafts"][0]["ok"])
        self.assertTrue(data["drafts"][1]["ok"])

    def test_ready_at_and_carousel_rules(self):
        code, data, _ = self.lint([{"id": "a", "main_text": "CI ran 3 tests.", "ready_at": "tomorrow"}])
        self.assertIn("ready_at is not a valid", self.errors(data))
        code, data, _ = self.lint([{"id": "a", "kind": "carousel", "main_text": "CI ran 3 tests."}])
        self.assertIn("carousel draft needs main_images", self.errors(data))
        tiny_png(self.p("carousel.png"))
        code, data, _ = self.lint([{"id": "a", "kind": "carousel", "main_text": "CI ran 3 tests.",
                                    "main_images": ["carousel.png"]}])
        self.assertEqual(code, 0, data)
        code, data, _ = self.lint([{"id": "a", "main_text": "CI ran 3 tests.", "ready_at": "2026-12-23T15:00:00Z"}])
        self.assertEqual(code, 0)

    def test_missing_image(self):
        code, data, _ = self.lint([{"id": "a", "main_text": "CI ran 3 tests.", "main_images": ["nope.png"]}])
        self.assertIn("image not found", self.errors(data))

    def test_bad_draft_file(self):
        code, _, err = self.lint([{"id": "a", "kind": "thread", "main_text": "x"}])
        self.assertEqual(code, 2)
        code, _, err = run_cli("lint", DRAFTS, "--voice", self.p("missing.json"))
        self.assertEqual(code, 2)


# ------------------------------------------------------------------ draft + export
class ExportTests(TempCase):
    def test_draft_writes_passing_set(self):
        out = self.p("drafts.json")
        code, _, _ = run_cli("draft", BAD_DRAFTS, "--voice", VOICE, "--out", out)
        self.assertEqual(code, 1)
        d = read_json(out)
        self.assertEqual(d["drafts"], [])
        self.assertEqual(len(d["rejected"]), 4)
        code, _, _ = run_cli("draft", DRAFTS, "--voice", VOICE, "--out", out)
        self.assertEqual(code, 0)
        self.assertEqual(len(read_json(out)["drafts"]), 3)

    def test_export_is_dry_run_by_default(self):
        out = self.p("drops")
        code, stdout, _ = run_cli("export", DRAFTS, "--voice", VOICE, "--out", out, "--queue-dir", self.p("q"))
        self.assertEqual(code, 0)
        self.assertIn("DRY RUN", stdout)
        self.assertIn("queue handoff skipped", stdout)
        self.assertFalse(os.path.exists(out))
        self.assertFalse(os.path.exists(self.p("q")))

    def test_export_write_schema(self):
        out = self.p("drops")
        code, _, _ = run_cli("enqueue", DRAFTS, "--voice", VOICE, "--out", out, "--write")
        self.assertEqual(code, 0)
        names = sorted(os.listdir(out))
        self.assertEqual(names, ["p07-ci-cache.json", "p07-playbook-carousel.json", "p07-reply-usage.json"])
        allowed = {"name", "main_text", "main_images", "reply_text", "reply_images", "ready_at"}
        for n in names:
            m = read_json(os.path.join(out, n))
            self.assertTrue(set(m) <= allowed, m)
            self.assertIsInstance(m["main_text"], str)
            self.assertIsInstance(m["name"], str)
        car = read_json(os.path.join(out, "p07-playbook-carousel.json"))
        self.assertEqual(car["ready_at"], "2026-12-23T15:00:00Z")
        self.assertIn("reply_text", car)
        self.assertEqual(xdq.find_links(car["main_text"]), [])
        rep = read_json(os.path.join(out, "p07-reply-usage.json"))
        self.assertIn("reply draft for @usage_watcher", rep["name"])
        self.assertNotIn("reply_text", rep)

    def test_export_skips_failed_and_exits_1(self):
        out = self.p("drops")
        code, _, _ = run_cli("export", BAD_DRAFTS, "--voice", VOICE, "--out", out, "--write")
        self.assertEqual(code, 1)
        self.assertEqual([n for n in os.listdir(out) if n.endswith(".json")], [])

    def test_export_records_history_and_blocks_repeat(self):
        st = self.p("state.json")
        code, _, _ = run_cli("export", DRAFTS, "--voice", VOICE, "--out", self.p("drops"), "--write", "--state", st)
        self.assertEqual(code, 0)
        self.assertEqual(len(read_json(st)["queued"]), 3)
        code, stdout, _ = run_cli("export", DRAFTS, "--voice", VOICE, "--out", self.p("drops2"), "--state", st)
        self.assertEqual(code, 1)
        self.assertIn("already drafted or queued", stdout)

    def test_images_copied_relative(self):
        tiny_png(self.p("card.png"))
        d = write_json(self.p("d.json"), {"drafts": [{"id": "img", "kind": "carousel", "main_text": "CI ran 3 tests.",
                                                      "main_images": ["card.png"], "reply_text": "MIT repo: https://github.com/example/x"}]})
        code, _, _ = run_cli("export", d, "--voice", VOICE, "--out", self.p("drops"), "--write", "--queue-dir", self.p("q"))
        self.assertEqual(code, 0)
        m = read_json(self.p("drops/img.json"))
        self.assertEqual(m["main_images"], ["img/main_01.png"])
        self.assertTrue(os.path.isfile(self.p("drops/img/main_01.png")))
        q = read_json(self.p("q/img.json"))
        self.assertEqual(q["main_images"], ["img/main_01.png"])
        self.assertTrue(os.path.isfile(self.p("q/img/main_01.png")))

    def test_direct_queue_copy_dedupes_ids(self):
        for _ in range(2):
            code, stdout, _ = run_cli("export", DRAFTS, "--voice", VOICE, "--out", self.p("drops"), "--write",
                                      "--queue-dir", self.p("q"))
            self.assertEqual(code, 0)
        self.assertTrue(os.path.isfile(self.p("q/p07-ci-cache.json")))
        self.assertTrue(os.path.isfile(self.p("q/p07-ci-cache-2.json")))

    def test_queue_script_missing(self):
        code, _, err = run_cli("export", DRAFTS, "--voice", VOICE, "--out", self.p("drops"), "--write",
                               "--queue-dir", self.p("q"), "--queue-script", self.p("nope.py"))
        self.assertEqual(code, 2)
        self.assertIn("queue script not found", err)

    def test_run_dry_then_write(self):
        out = self.p("run")
        st = self.p("state.json")
        base = ["run", "--topics", TOPICS, "--input", SIGNALS, "--voice", VOICE, "--drafts", DRAFTS,
                "--out", out, "--state", st, "--now", NOW]
        code, stdout, _ = run_cli(*base)
        self.assertEqual(code, 0, stdout)
        self.assertIn("DRY RUN", stdout)
        self.assertTrue(os.path.isfile(os.path.join(out, "candidates.json")))
        self.assertFalse(os.path.exists(os.path.join(out, "drops")))
        self.assertFalse(os.path.exists(st))
        code, stdout, _ = run_cli(*(base + ["--write"]))
        self.assertEqual(code, 0, stdout)
        self.assertEqual(len(os.listdir(os.path.join(out, "drops"))), 3)
        self.assertEqual(len(read_json(st)["queued"]), 3)
        code, stdout, _ = run_cli(*(base + ["--write"]))
        self.assertEqual(code, 1)
        self.assertIn("already seen", stdout)

    def test_demo_script(self):
        p = subprocess.run(["bash", os.path.join(EX, "dry_run.sh")], stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=ROOT)
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        self.assertIn("Dry run: no drop manifests", out)
        self.assertIn("already seen", out)
        self.assertIn("[FAIL] p07-bad-dm-invite", out)


# ------------------------------------------------------------------ compatibility with x-carousel-publisher
def _publisher_dir():
    return os.environ.get("X_CAROUSEL_PUBLISHER_DIR", os.path.join(os.path.dirname(ROOT), "x-carousel-publisher"))


class QueueCompatTests(TempCase):
    def test_drop_schema_matches_x_queue_contract(self):
        """Always runs: exported keys are exactly the keys x_drop.py / x_queue.py read."""
        out = self.p("drops")
        code, stdout, err = run_cli("export", DRAFTS, "--voice", VOICE, "--out", out, "--write")
        self.assertEqual(code, 0, stdout + err)
        known = {"name", "main_text", "main_images", "reply_text", "reply_images"}  # x_drop.KNOWN_KEYS
        for n in os.listdir(out):
            m = read_json(os.path.join(out, n))
            self.assertIn("main_text", m)
            self.assertTrue(set(m) <= known | {"ready_at"}, m)
            if "ready_at" in m:
                self.assertIsNotNone(xdq.parse_when(m["ready_at"]))
            self.assertLessEqual(xdq.x_length(m["main_text"]), 280)
            self.assertEqual(xdq.find_links(m["main_text"]), [])

    def test_exported_drops_accepted_by_x_queue_add(self):
        pub = _publisher_dir()
        if not os.path.isfile(os.path.join(pub, "scripts", "x_queue.py")):
            # Not checked out (e.g. in CI): fall back to the schema contract check.
            self.test_drop_schema_matches_x_queue_contract()
            return
        tiny_png(self.p("card.png"))
        drafts = read_json(DRAFTS)
        drafts["drafts"][1]["main_images"] = ["card.png"]
        dpath = write_json(self.p("drafts.json"), drafts)
        q = self.p("queue")
        code, stdout, err = run_cli("export", dpath, "--voice", VOICE, "--out", self.p("drops"), "--write",
                                   "--queue-dir", q, "--queue-script", os.path.join(pub, "scripts", "x_queue.py"))
        self.assertEqual(code, 0, stdout + err)
        self.assertEqual(stdout.count("added "), 3)
        items = sorted(n for n in os.listdir(q) if n.endswith(".json"))
        self.assertEqual(len(items), 3)
        for n in items:
            v = subprocess.run([sys.executable, os.path.join(pub, "scripts", "x_drop.py"), "validate", os.path.join(q, n)],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            self.assertEqual(v.returncode, 0, v.stdout.decode() + v.stderr.decode())
        # Also feed one drop through x_queue.py --add directly.
        q2 = self.p("queue2")
        a = subprocess.run([sys.executable, os.path.join(pub, "scripts", "x_queue.py"), "--queue", q2, "--add",
                            self.p("drops/p07-playbook-carousel.json")], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(a.returncode, 0, a.stderr.decode())
        m = read_json(os.path.join(q2, "p07-playbook-carousel.json"))
        self.assertEqual(m["ready_at"], "2026-12-23T15:00:00Z")
        self.assertEqual(m["main_images"], ["p07-playbook-carousel/main_01.png"])
        # The queue's own lint (which reads ready_at) accepts the item.
        s = importlib.util.spec_from_file_location("xq_ref", os.path.join(pub, "scripts", "x_queue.py"))
        xq = importlib.util.module_from_spec(s)
        sys.path.insert(0, os.path.join(pub, "scripts"))
        try:
            s.loader.exec_module(xq)
        finally:
            sys.path.pop(0)
        queue = xq.Queue(q2, demo=True)
        res, ready_at, _ = queue.lint("p07-playbook-carousel")
        self.assertTrue(res["ok"], res["errors"])
        self.assertIsNotNone(ready_at)
        view = queue.item_view("p07-playbook-carousel")
        self.assertTrue(view["lint_ok"])
        self.assertEqual(view["ready_at"], "2026-12-23T15:00:00Z")


if __name__ == "__main__":
    unittest.main()
