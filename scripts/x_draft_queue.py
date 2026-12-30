#!/usr/bin/env python3
"""x_draft_queue.py - GBS Playbook 07: X Draft Queue.

Research public signals about your topics, draft X posts in your voice, lint every
draft against your voice and guardrails, and hand the passing drafts to the
x-carousel-publisher phone approval queue (scripts/x_queue.py --add).

Zero-dependency (Python 3.9+ stdlib only). This tool never posts, replies, likes,
or sends or reads DMs. It has no code path that writes to X. Posting stays behind
the human's Approve tap in the approval queue.

  python3 scripts/x_draft_queue.py run --topics examples/topics.json \
      --input examples/sample-signals.json --voice examples/voice_profile.json \
      --drafts examples/sample-drafts.json --out drops            # dry run (default)
  python3 scripts/x_draft_queue.py export drops/drafts.json --out drops --write

Exit codes: 0 = ok, 1 = lint / validation failure or nothing usable, 2 = usage or input error.
Tokens for the optional read-only search are read only from X_BEARER_TOKEN or
X_OAUTH2_ACCESS_TOKEN, never printed, logged or written to any file.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

VERSION = "1.0.0"
MAX_CHARS = 280
STATE_VERSION = 1
TOKEN_ENVS = ("X_BEARER_TOKEN", "X_OAUTH2_ACCESS_TOKEN")
SEARCH_URL = "https://api.x.com/2/tweets/search/recent"
# Keys x_drop.py (x-carousel-publisher) knows. ready_at is read by x_queue.py.
DROP_KEYS = ("name", "main_text", "main_images", "reply_text", "reply_images", "ready_at")
DRAFT_KINDS = ("post", "carousel", "reply")

# X counts every URL as 23 characters (t.co wrapping). Same pattern as x_drop.py.
URL_RE = re.compile(
    r"(?i)(?<![\w@./-])(?:(?:https?://|www\.)[^\s<>\"']+"
    r"|(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:com|org|net|io|dev|ai|app|co|xyz|me|gg|sh|ly|to|info|edu|gov|us|uk|so|fm|tv|link|page|site|tech|cloud|chat|social|news|blog)"
    r"(?:/[^\s<>\"']*)?)"
)
HASHTAG_RE = re.compile(r"(?<![\w&])#(\w*[^\W\d]\w*)", re.UNICODE)
STATUS_URL_RE = re.compile(r"(?i)(?:https?://)?(?:www\.|mobile\.)?(?:x|twitter)\.com/(?:#!/)?([A-Za-z0-9_]{1,15})/status(?:es)?/(\d+)")

DEFAULT_SPAM_PATTERNS = [
    r"\bgiveaway\b", r"\bairdrop\b", r"\bclaim (?:your|now)\b", r"\bfree (?:crypto|tokens|money|nft)\b",
    r"\bfollow (?:me|back|for follow)\b", r"\bf4f\b", r"\bdm (?:me|us)\b", r"\bpromo code\b",
    r"\b100x\b", r"\bpresale\b", r"\b(?:whatsapp|telegram)\b.*\b(?:dm|message)\b",
]
DEFAULT_BANNED_PHRASES = [
    "game-changer", "game changer", "revolutionary", "mind-blowing", "mind blowing", "unlock",
    "supercharge", "delve", "dive in", "let's dive", "in today's fast-paced", "cutting-edge",
    "seamless", "seamlessly", "leverage", "elevate", "unleash", "thrilled to announce",
    "excited to announce", "here's the thing", "the future is here", "next level", "10x",
]
DEFAULT_DM_PATTERNS = [
    r"\bdm\b", r"\bdms\b", r"\bdirect messages?\b", r"\bprivate messages?\b", r"\bpm me\b",
    r"\binbox me\b", r"\bslide into\b",
]


class InputError(Exception):
    """Bad input file, config or arguments (exit 2)."""


# ------------------------------------------------------------------ helpers
def now_utc():
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt):
    return dt.astimezone(datetime.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_when(value):
    """Parse ISO-8601; naive times are read as UTC. Returns aware datetime or None."""
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


def read_json(path):
    if path == "-":
        raw = sys.stdin.buffer.read()
        label = "stdin"
    else:
        if not os.path.isfile(path):
            raise InputError("file not found: %s" % path)
        with open(path, "rb") as f:
            raw = f.read()
        label = path
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError:
        raise InputError("%s is not valid UTF-8" % label)
    except ValueError as e:
        raise InputError("%s is not valid JSON: %s" % (label, e))


def write_json(path, obj):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def norm_text(text):
    t = unicodedata.normalize("NFC", text or "").lower()
    t = URL_RE.sub(" ", t)
    t = re.sub(r"[^\w\s]", " ", t)
    return " ".join(t.split())


def token_set(text):
    return set(norm_text(text).split())


def jaccard(a, b):
    if not a or not b:
        return 0.0
    return len(a & b) / float(len(a | b))


def safe_name(s):
    s = re.sub(r"[^A-Za-z0-9._-]", "-", s or "").strip("-.")
    return s[:100] or "draft"


# ------------------------------------------------------------------ X length
def _weight(cp):
    if cp <= 4351 or 8192 <= cp <= 8205 or 8208 <= cp <= 8223 or 8242 <= cp <= 8247:
        return 1
    return 2


def x_length(text):
    """Approximate X weighted length: NFC, URLs = 23, most Latin/punct = 1, else 2."""
    text = unicodedata.normalize("NFC", text)
    total = 0
    pos = 0
    for m in URL_RE.finditer(text):
        total += sum(_weight(ord(c)) for c in text[pos:m.start()])
        total += 23
        pos = m.end()
    total += sum(_weight(ord(c)) for c in text[pos:])
    return total


def find_links(text):
    return [m.group(0) for m in URL_RE.finditer(text)]


def find_hashtags(text):
    return [m.group(0) for m in HASHTAG_RE.finditer(text)]


# ------------------------------------------------------------------ state
def load_state(path):
    st = {"version": STATE_VERSION, "seen_signals": {}, "drafted": [], "queued": []}
    if path and os.path.isfile(path):
        data = read_json(path)
        if not isinstance(data, dict):
            raise InputError("state file must be a JSON object: %s" % path)
        for k in ("seen_signals", "drafted", "queued"):
            if k in data:
                st[k] = data[k]
        if not isinstance(st["seen_signals"], dict) or not isinstance(st["drafted"], list) \
                or not isinstance(st["queued"], list):
            raise InputError("state file has the wrong shape: %s" % path)
    return st


def save_state(path, st):
    write_json(path, st)


def history_records(st):
    return list(st.get("drafted", [])) + list(st.get("queued", []))


# ------------------------------------------------------------------ topics
def load_topics(path):
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("topics"), list) or not data["topics"]:
        raise InputError("topics file needs a non-empty 'topics' list: %s" % path)
    topics = []
    for i, t in enumerate(data["topics"]):
        if not isinstance(t, dict) or not isinstance(t.get("id"), str) or not t["id"]:
            raise InputError("topics[%d] needs a string 'id'" % i)
        kws = t.get("keywords")
        if not isinstance(kws, list) or not kws or not all(isinstance(k, str) and k.strip() for k in kws):
            raise InputError("topic %s needs a non-empty 'keywords' list of strings" % t["id"])
        w = t.get("weight", 1)
        if not isinstance(w, (int, float)) or isinstance(w, bool) or w <= 0:
            raise InputError("topic %s: weight must be a positive number" % t["id"])
        topics.append({"id": t["id"], "label": t.get("label", t["id"]),
                       "keywords": [k.strip().lower() for k in kws], "weight": float(w)})
    cfg = {
        "topics": topics,
        "exclude_handles": [str(h).lstrip("@").lower() for h in data.get("exclude_handles", [])],
        "spam_patterns": list(data.get("spam_patterns", DEFAULT_SPAM_PATTERNS)),
        "max_age_days": data.get("max_age_days", 7),
        "min_score": float(data.get("min_score", 1.0)),
        "top_n": int(data.get("top_n", 10)),
    }
    if not isinstance(cfg["max_age_days"], (int, float)) or cfg["max_age_days"] <= 0:
        raise InputError("max_age_days must be a positive number")
    for p in cfg["spam_patterns"]:
        try:
            re.compile(p)
        except re.error as e:
            raise InputError("bad spam pattern %r: %s" % (p, e))
    return cfg


# ------------------------------------------------------------------ signals
def normalize_signal(raw, users=None):
    """Accept a simple feed item or an X API v2 tweet object. Returns dict or None."""
    if not isinstance(raw, dict):
        return None
    sid = raw.get("id")
    if sid is None:
        return None
    sid = str(sid)
    text = raw.get("text")
    if not isinstance(text, str):
        return None
    handle = raw.get("author") or raw.get("username") or raw.get("handle") or ""
    if not handle and users and raw.get("author_id") is not None:
        handle = users.get(str(raw.get("author_id")), "")
    handle = str(handle).lstrip("@")
    refs = raw.get("referenced_tweets") or []
    is_rt = bool(raw.get("is_retweet")) or text.startswith("RT @") or any(
        isinstance(r, dict) and r.get("type") == "retweeted" for r in refs)
    metrics = raw.get("public_metrics") or raw.get("metrics") or {}
    if not isinstance(metrics, dict):
        metrics = {}
    url = raw.get("url") or ("https://x.com/%s/status/%s" % (handle or "i", sid))
    return {"id": sid, "text": text, "author": handle, "created_at": raw.get("created_at"),
            "is_retweet": is_rt, "metrics": metrics, "url": url, "lang": raw.get("lang")}


def load_feed(data):
    """Return a list of normalized signals from a list, {"posts": [...]}, {"signals": [...]},
    or an X API v2 search response {"data": [...], "includes": {"users": [...]}}."""
    users = {}
    if isinstance(data, dict):
        inc = data.get("includes") or {}
        for u in (inc.get("users") or []) if isinstance(inc, dict) else []:
            if isinstance(u, dict) and u.get("id") is not None:
                users[str(u["id"])] = str(u.get("username", ""))
        for key in ("posts", "signals", "data"):
            if key in data:
                data = data[key]
                break
        else:
            raise InputError("feed must be a list or an object with 'posts', 'signals' or 'data'")
    if data is None:
        data = []
    if not isinstance(data, list):
        raise InputError("feed items must be a list")
    out = []
    for raw in data:
        s = normalize_signal(raw, users)
        if s:
            out.append(s)
    return out


def _read_token():
    for name in TOKEN_ENVS:
        v = os.environ.get(name, "")
        if v.strip():
            return v.strip(), name
    return None, None


def build_query(cfg):
    terms = []
    for t in cfg["topics"]:
        for k in t["keywords"]:
            q = '"%s"' % k.replace('"', "") if " " in k else k
            if q not in terms:
                terms.append(q)
    query = "(%s) -is:retweet -is:reply lang:en" % " OR ".join(terms)
    return query[:512]


def live_search(cfg, max_results=50, opener=None):
    """Read-only GET to X recent search. Never logs or returns the token."""
    token, env_name = _read_token()
    if not token:
        raise InputError("live search needs %s or %s in the environment" % TOKEN_ENVS)
    params = urllib.parse.urlencode({
        "query": build_query(cfg), "max_results": max(10, min(int(max_results), 100)),
        "tweet.fields": "created_at,public_metrics,author_id,referenced_tweets,lang",
        "expansions": "author_id", "user.fields": "username"})
    req = urllib.request.Request(SEARCH_URL + "?" + params, method="GET",
                                 headers={"Authorization": "Bearer " + token,
                                          "User-Agent": "x-draft-queue/" + VERSION})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=30) as resp:
            body = resp.read()
    except urllib.error.HTTPError as e:
        raise InputError("X search returned HTTP %d (check token and API access; token from %s)" % (e.code, env_name))
    except (urllib.error.URLError, OSError) as e:
        raise InputError("X search unreachable: %s" % e.__class__.__name__)
    try:
        return json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise InputError("X search returned a non-JSON response")


def _engagement(m):
    def g(*keys):
        for k in keys:
            v = m.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return max(0, v)
        return 0
    return g("like_count", "likes") + 2 * g("retweet_count", "reposts") + 2 * g("reply_count", "replies") \
        + g("quote_count", "quotes")


def score_signal(sig, cfg, now):
    text = sig["text"].lower()
    matched = []
    score = 0.0
    for t in cfg["topics"]:
        hits = sum(1 for k in t["keywords"] if k in text)
        if hits:
            matched.append(t["id"])
            score += t["weight"] * min(hits, 3)
    eng = _engagement(sig["metrics"])
    if eng:
        import math
        score += min(3.0, math.log10(1 + eng))
    created = parse_when(sig.get("created_at"))
    age_days = None
    if created:
        age_days = max(0.0, (now - created).total_seconds() / 86400.0)
        score += max(0.0, 1.0 - age_days / float(cfg["max_age_days"]))
    return round(score, 3), matched, age_days


def ingest(cfg, signals, state, now=None, include_seen=False):
    now = now or now_utc()
    spam = [re.compile(p, re.I) for p in cfg["spam_patterns"]]
    seen_state = state.get("seen_signals", {})
    drafted_sources = set()
    for r in history_records(state):
        if r.get("source_id"):
            drafted_sources.add(str(r["source_id"]))
    batch = set()
    candidates, rejected = [], []

    def reject(sig, reason):
        rejected.append({"id": sig["id"], "author": sig["author"], "reason": reason})

    for sig in signals:
        sid = sig["id"]
        if sid in batch:
            reject(sig, "duplicate: same post id appears twice in this feed")
            continue
        batch.add(sid)
        if sig["is_retweet"]:
            reject(sig, "retweet")
            continue
        if sig["author"].lower() in cfg["exclude_handles"]:
            reject(sig, "self-post: @%s is in exclude_handles" % sig["author"])
            continue
        if any(p.search(sig["text"]) for p in spam):
            reject(sig, "spam or giveaway")
            continue
        if sid in drafted_sources:
            reject(sig, "already drafted or queued a reply to this post")
            continue
        if not include_seen and sid in seen_state:
            reject(sig, "already seen on %s" % seen_state[sid])
            continue
        created = parse_when(sig.get("created_at"))
        if sig.get("created_at") and created is None:
            reject(sig, "unreadable created_at")
            continue
        score, matched, age = score_signal(sig, cfg, now)
        if age is not None and age > cfg["max_age_days"]:
            reject(sig, "stale: %.1f days old (max %s)" % (age, cfg["max_age_days"]))
            continue
        if not matched:
            reject(sig, "off-topic: no topic keyword")
            continue
        if score < cfg["min_score"]:
            reject(sig, "low score %.2f (min %.2f)" % (score, cfg["min_score"]))
            continue
        candidates.append({"id": sid, "url": sig["url"], "author": sig["author"], "text": sig["text"],
                           "created_at": sig.get("created_at"), "topics": matched, "score": score,
                           "engagement": _engagement(sig["metrics"])})
    candidates.sort(key=lambda c: (-c["score"], c["id"]))
    top = candidates[:cfg["top_n"]]
    for c in candidates[cfg["top_n"]:]:
        rejected.append({"id": c["id"], "author": c["author"], "reason": "below top %d" % cfg["top_n"]})
    return top, rejected


# ------------------------------------------------------------------ voice
def load_voice(path):
    data = read_json(path) if path else {}
    if not isinstance(data, dict):
        raise InputError("voice profile must be a JSON object")
    v = {
        "name": data.get("name", "default"),
        "handle": str(data.get("handle", "")).lstrip("@"),
        "max_weighted_chars": int(data.get("max_weighted_chars", MAX_CHARS)),
        "max_hashtags": int(data.get("max_hashtags", 2)),
        "allow_links_in_main": bool(data.get("allow_links_in_main", False)),
        "banned_phrases": [str(p).lower() for p in data.get("banned_phrases", DEFAULT_BANNED_PHRASES)],
        "dm_patterns": list(data.get("dm_patterns", DEFAULT_DM_PATTERNS)),
        "banned_patterns": list(data.get("banned_patterns", [])),
        "require_concrete": bool(data.get("require_concrete", False)),
        "concrete_terms": [str(t).lower() for t in data.get("concrete_terms", [])],
        "max_emoji": int(data.get("max_emoji", 0)),
        "duplicate_similarity": float(data.get("duplicate_similarity", 0.8)),
        "reply_prefix_handle": bool(data.get("reply_prefix_handle", True)),
    }
    for p in v["dm_patterns"] + v["banned_patterns"]:
        try:
            re.compile(p)
        except re.error as e:
            raise InputError("bad voice pattern %r: %s" % (p, e))
    return v


EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF\u2600-\u27BF]")


def _phrase_re(phrase):
    return re.compile(r"(?<!\w)" + re.escape(phrase).replace(r"\ ", r"\s+") + r"(?!\w)", re.I)


def lint_text(text, voice, part, allow_links):
    """Return (errors, warnings, info) for one post text."""
    errors, warnings = [], []
    n = x_length(text)
    if not text.strip():
        errors.append("%s is empty" % part)
    if n > voice["max_weighted_chars"]:
        errors.append("%s is %d/%d X-weighted characters" % (part, n, voice["max_weighted_chars"]))
    links = find_links(text)
    if links and not allow_links:
        errors.append("%s has outbound link(s): %s (remove the link; use the plain repo name)" % (part, ", ".join(links)))
    tags = find_hashtags(text)
    if len(tags) > voice["max_hashtags"]:
        errors.append("%s has %d hashtags (max %d)" % (part, len(tags), voice["max_hashtags"]))
    for p in voice["dm_patterns"]:
        m = re.search(p, text, re.I)
        if m:
            errors.append("%s invites or mentions DMs (%r); no DM invites" % (part, m.group(0)))
            break
    for phrase in voice["banned_phrases"]:
        if _phrase_re(phrase).search(text):
            errors.append("%s uses hype/slop phrase %r" % (part, phrase))
    for p in voice["banned_patterns"]:
        m = re.search(p, text, re.I)
        if m:
            errors.append("%s matches banned pattern %r (%r)" % (part, p, m.group(0)))
    if text.count("!") > 1:
        errors.append("%s has %d exclamation marks (max 1)" % (part, text.count("!")))
    emo = len(EMOJI_RE.findall(text))
    if emo > voice["max_emoji"]:
        errors.append("%s has %d emoji (max %d)" % (part, emo, voice["max_emoji"]))
    if re.search(r"\b[A-Z]{4,}(?:\s+[A-Z]{4,}){2,}", text):
        warnings.append("%s has a run of ALL-CAPS words" % part)
    return errors, warnings, {"length": n, "links": links, "hashtags": tags}


def is_concrete(texts, voice):
    joined = "\n".join(texts)
    if re.search(r"\d", joined):
        return True
    low = joined.lower()
    return any(t in low for t in voice["concrete_terms"])


def normalize_draft(raw, idx):
    if not isinstance(raw, dict):
        raise InputError("drafts[%d] must be an object" % idx)
    d = dict(raw)
    kind = d.get("kind", "post")
    if kind not in DRAFT_KINDS:
        raise InputError("drafts[%d]: kind must be one of %s" % (idx, ", ".join(DRAFT_KINDS)))
    d["kind"] = kind
    d["id"] = str(d.get("id") or "draft-%02d" % (idx + 1))
    for k in ("main_text", "reply_text"):
        if d.get(k) is None:
            d[k] = ""
        if not isinstance(d[k], str):
            raise InputError("draft %s: %s must be a string" % (d["id"], k))
    for k in ("main_images", "reply_images"):
        if d.get(k) is None:
            d[k] = []
        if not isinstance(d[k], list) or not all(isinstance(p, str) for p in d[k]):
            raise InputError("draft %s: %s must be a list of paths" % (d["id"], k))
    return d


def load_drafts(path):
    data = read_json(path)
    if isinstance(data, dict):
        data = data.get("drafts")
    if not isinstance(data, list):
        raise InputError("drafts file must be a list or an object with a 'drafts' list")
    return [normalize_draft(r, i) for i, r in enumerate(data)]


def source_ref(d):
    """Return (source_id, source_url, handle) for a reply draft."""
    sid = str(d["source_id"]) if d.get("source_id") not in (None, "") else None
    url = d.get("source_url") if isinstance(d.get("source_url"), str) else None
    handle = str(d.get("source_handle") or "").lstrip("@") or None
    if url:
        m = STATUS_URL_RE.search(url)
        if m:
            sid = sid or m.group(2)
            handle = handle or m.group(1)
    if sid and not url:
        url = "https://x.com/%s/status/%s" % (handle or "i", sid)
    return sid, url, handle


def lint_drafts(drafts, voice, state=None, base_dir=".", candidates=None, now=None):
    """Validate drafts. Returns a list of result dicts."""
    now = now or now_utc()
    state = state or {"drafted": [], "queued": []}
    hist = history_records(state)
    hist_ids = set(str(r.get("draft_id")) for r in hist if r.get("draft_id"))
    hist_sources = set(str(r.get("source_id")) for r in hist if r.get("source_id"))
    hist_topics = {}
    for r in hist:
        if r.get("topic_id") and r.get("kind") != "reply":
            hist_topics.setdefault(str(r["topic_id"]), r.get("at"))
    hist_tokens = [(r.get("draft_id"), token_set(r.get("text", ""))) for r in hist if r.get("text")]
    cand_ids = None
    if candidates is not None:
        cand_ids = set(str(c.get("id")) for c in candidates)
    results = []
    seen_ids, seen_sources, seen_topics, seen_tokens = set(), set(), set(), []
    for d in drafts:
        errors, warnings = [], []
        kind = d["kind"]
        if d["id"] in seen_ids:
            errors.append("duplicate draft id %r in this batch" % d["id"])
        seen_ids.add(d["id"])
        if d["id"] in hist_ids:
            errors.append("duplicate: draft id %r was already drafted or queued" % d["id"])

        main_allow = voice["allow_links_in_main"]
        e, w, info_main = lint_text(d["main_text"], voice, "main_text", main_allow)
        errors += e
        warnings += w
        info_reply = None
        has_reply = bool(d["reply_text"].strip() or d["reply_images"])
        if kind == "carousel" and not has_reply and not d["main_images"]:
            errors.append("carousel draft needs main_images (or an optional first reply)")
        if kind != "carousel" and has_reply:
            warnings.append("%s draft has a first reply; exported as main + reply" % kind)
        if has_reply:
            e, w, info_reply = lint_text(d["reply_text"] or " ", voice, "reply_text", True)
            if not d["reply_text"].strip():
                e = [x for x in e if x != "reply_text is empty"]
            errors += e
            warnings += w
        for k in ("main_images", "reply_images"):
            if len(d[k]) > 4:
                errors.append("%s has %d images; X allows at most 4" % (k, len(d[k])))
            for p in d[k]:
                full = p if os.path.isabs(p) else os.path.join(base_dir, p)
                if not os.path.isfile(full):
                    errors.append("%s image not found: %s" % (k, p))
        if voice["require_concrete"] and not is_concrete([d["main_text"], d["reply_text"]], voice):
            warnings.append("no concrete number or artifact named; add one if you can")

        sid = url = handle = None
        if kind == "reply":
            sid, url, handle = source_ref(d)
            if not sid:
                errors.append("reply draft needs source_id or a source_url like https://x.com/<handle>/status/<id>")
            else:
                if sid in seen_sources:
                    errors.append("duplicate: another draft in this batch replies to post %s" % sid)
                if sid in hist_sources:
                    errors.append("duplicate: a reply to post %s was already drafted or queued" % sid)
                if cand_ids is not None and sid not in cand_ids:
                    warnings.append("source post %s is not in the current candidate list" % sid)
            if handle and voice["reply_prefix_handle"] and not d["main_text"].lstrip().lower().startswith("@" + handle.lower()):
                warnings.append("reply text does not start with @%s" % handle)
        elif d.get("source_id") or d.get("source_url"):
            sid = str(d.get("source_id")) if d.get("source_id") else source_ref(d)[0]

        topic = d.get("topic_id")
        if topic and kind != "reply":
            topic = str(topic)
            if topic in seen_topics:
                errors.append("duplicate: topic %r already drafted in this batch" % topic)
            if topic in hist_topics:
                errors.append("duplicate: topic %r was already drafted or queued (%s)" % (topic, hist_topics[topic]))

        ra = d.get("ready_at")
        if ra not in (None, ""):
            if parse_when(ra) is None:
                errors.append("ready_at is not a valid ISO-8601 time: %r" % (ra,))
            elif parse_when(ra) < now - datetime.timedelta(days=1):
                warnings.append("ready_at %s is in the past" % ra)

        toks = token_set(d["main_text"])
        for other_id, other in seen_tokens + hist_tokens:
            sim = jaccard(toks, other)
            if sim >= voice["duplicate_similarity"]:
                errors.append("near-duplicate of draft %r (similarity %.2f)" % (other_id, sim))
                break
        if not errors:
            if sid and kind == "reply":
                seen_sources.add(sid)
            if topic and kind != "reply":
                seen_topics.add(str(topic))
            seen_tokens.append((d["id"], toks))

        results.append({"id": d["id"], "kind": kind, "ok": not errors, "errors": errors, "warnings": warnings,
                        "main_length": info_main["length"],
                        "reply_length": info_reply["length"] if info_reply else None,
                        "source_id": sid, "source_url": url, "source_handle": handle, "draft": d})
    return results


# ------------------------------------------------------------------ export
def to_drop(res):
    """Convert a linted draft into an x-carousel-publisher drop manifest (x_queue.py --add)."""
    d = res["draft"]
    if d["kind"] == "reply":
        who = "@" + res["source_handle"] if res["source_handle"] else "post " + str(res["source_id"])
        name = d.get("name") or "GBS Playbook 07 reply draft for %s (post by hand as a reply)" % who
    else:
        name = d.get("name") or "GBS Playbook 07 draft - %s" % d["id"]
    out = {"name": name, "main_text": d["main_text"]}
    if d["main_images"]:
        out["main_images"] = list(d["main_images"])
    if d["reply_text"].strip() or d["reply_images"]:
        out["reply_text"] = d["reply_text"]
        if d["reply_images"]:
            out["reply_images"] = list(d["reply_images"])
    if d.get("ready_at"):
        out["ready_at"] = d["ready_at"]
    return out


def history_entry(res, at, where):
    d = res["draft"]
    return {"draft_id": d["id"], "kind": d["kind"], "topic_id": d.get("topic_id"),
            "source_id": res.get("source_id"), "text": d["main_text"], "at": at, "where": where}


def export_drops(results, out_dir, write, state=None, state_path=None, base_dir=".", queue_dir=None,
                 queue_script=None, now=None, include_failed=False):
    now = now or now_utc()
    at = iso(now)
    written, skipped = [], []
    manifest_paths = []
    for res in results:
        if not res["ok"] and not include_failed:
            skipped.append({"id": res["id"], "reason": "failed lint"})
            continue
        drop = to_drop(res)
        fname = safe_name(res["id"]) + ".json"
        path = os.path.join(out_dir, fname)
        manifest_paths.append((res, path, drop))
    if write:
        os.makedirs(out_dir, exist_ok=True)
    for res, path, drop in manifest_paths:
        d = res["draft"]
        if write:
            # Copy images next to the manifest so paths stay relative and portable.
            drop = dict(drop)
            for k in ("main_images", "reply_images"):
                if k in drop:
                    rels = []
                    img_dir = safe_name(res["id"])
                    for i, p in enumerate(drop[k], 1):
                        src = p if os.path.isabs(p) else os.path.join(base_dir, p)
                        ext = os.path.splitext(p)[1].lower() or ".png"
                        dst_rel = "%s/%s_%02d%s" % (img_dir, "main" if k == "main_images" else "reply", i, ext)
                        os.makedirs(os.path.join(out_dir, img_dir), exist_ok=True)
                        shutil.copyfile(src, os.path.join(out_dir, dst_rel))
                        rels.append(dst_rel)
                    drop[k] = rels
            write_json(path, drop)
        written.append({"id": res["id"], "kind": res["kind"], "manifest": path, "drop": drop,
                        "source_url": res.get("source_url")})
    queued = []
    if write and (queue_dir or queue_script):
        if not queue_dir:
            raise InputError("--queue-script needs --queue-dir")
        for w in written:
            if queue_script:
                if not os.path.isfile(queue_script):
                    raise InputError("queue script not found: %s" % queue_script)
                p = subprocess.run([sys.executable, queue_script, "--queue", queue_dir, "--add", w["manifest"]],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                if p.returncode != 0:
                    raise InputError("x_queue.py --add failed for %s: %s" % (w["id"], p.stderr.decode("utf-8", "replace").strip()))
                queued.append(p.stdout.decode("utf-8", "replace").strip())
            else:
                queued.append(copy_into_queue(w["manifest"], queue_dir))
    if write and state is not None and state_path:
        for res, _, _ in manifest_paths:
            state.setdefault("queued", []).append(history_entry(res, at, "queue" if queued else "export"))
        save_state(state_path, state)
    return written, skipped, queued


def copy_into_queue(manifest, queue_dir):
    """Same result as x_queue.py --add for manifests whose images sit beside them."""
    with open(manifest, encoding="utf-8") as f:
        data = json.load(f)
    os.makedirs(queue_dir, exist_ok=True)
    stem = safe_name(os.path.splitext(os.path.basename(manifest))[0])
    item_id, n = stem, 2
    while os.path.exists(os.path.join(queue_dir, item_id + ".json")):
        item_id = "%s-%d" % (stem, n)
        n += 1
    base = os.path.dirname(os.path.abspath(manifest))
    out = dict(data)
    for key, part in (("main_images", "main"), ("reply_images", "reply")):
        if key not in data:
            continue
        rels = []
        for i, p in enumerate(data[key] or [], 1):
            src = p if os.path.isabs(p) else os.path.join(base, p)
            if not os.path.isfile(src):
                raise InputError("cannot queue: image missing: %s" % p)
            ext = os.path.splitext(p)[1].lower()
            if ext not in (".png", ".jpg", ".jpeg"):
                ext = ".png"
            os.makedirs(os.path.join(queue_dir, item_id), exist_ok=True)
            name = "%s_%02d%s" % (part, i, ".jpg" if ext == ".jpeg" else ext)
            shutil.copyfile(src, os.path.join(queue_dir, item_id, name))
            rels.append(item_id + "/" + name)
        out[key] = rels
    write_json(os.path.join(queue_dir, item_id + ".json"), out)
    return "added %s to %s" % (item_id, queue_dir)


# ------------------------------------------------------------------ CLI
def _print_json(obj):
    print(json.dumps(obj, indent=2, ensure_ascii=False))


def _get_signals(args, cfg):
    if getattr(args, "live", False):
        if args.input:
            raise InputError("use either --input or --live, not both")
        return load_feed(live_search(cfg, args.max_results)), "live X recent search"
    if not args.input:
        raise InputError("give --input FEED.json (or '-' for stdin) or --live")
    return load_feed(read_json(args.input)), args.input


def cmd_ingest(args):
    cfg = load_topics(args.topics)
    signals, src = _get_signals(args, cfg)
    state = load_state(args.state)
    now = parse_when(args.now) if args.now else now_utc()
    if now is None:
        raise InputError("--now is not a valid ISO-8601 time")
    top, rejected = ingest(cfg, signals, state, now, args.include_seen)
    out = {"tool": "x-draft-queue " + VERSION, "source": src, "generated_at": iso(now),
           "counts": {"signals": len(signals), "candidates": len(top), "rejected": len(rejected)},
           "candidates": top, "rejected": rejected}
    if args.out:
        write_json(args.out, out)
    if args.state and args.record:
        for s in signals:
            state["seen_signals"].setdefault(s["id"], iso(now))
        save_state(args.state, state)
    if args.json or not args.out:
        _print_json(out)
    else:
        print("ingest: %d signals -> %d candidates, %d rejected -> %s" % (len(signals), len(top), len(rejected), args.out))
    return 0 if top else 1


def _candidates_from(path):
    if not path:
        return None
    data = read_json(path)
    if isinstance(data, dict):
        data = data.get("candidates", [])
    return data if isinstance(data, list) else []


def _lint_report(results):
    lines = []
    for r in results:
        lines.append("[%s] %-28s %-8s main %s/%d%s" % (
            "PASS" if r["ok"] else "FAIL", r["id"], r["kind"], r["main_length"], MAX_CHARS,
            ("  reply %d/%d" % (r["reply_length"], MAX_CHARS)) if r["reply_length"] is not None else ""))
        for e in r["errors"]:
            lines.append("    ERROR %s" % e)
        for w in r["warnings"]:
            lines.append("    warn  %s" % w)
    return "\n".join(lines)


def _public_results(results):
    return [{k: v for k, v in r.items() if k != "draft"} for r in results]


def cmd_lint(args):
    voice = load_voice(args.voice)
    drafts = load_drafts(args.drafts)
    state = load_state(args.state)
    results = lint_drafts(drafts, voice, state, os.path.dirname(os.path.abspath(args.drafts)) if args.drafts != "-" else ".",
                          _candidates_from(args.candidates))
    if args.json:
        _print_json({"drafts": _public_results(results), "ok": all(r["ok"] for r in results)})
    else:
        print(_lint_report(results))
    return 0 if results and all(r["ok"] for r in results) else 1


def cmd_draft(args):
    """Lint drafts and write the passing ones as a validated draft set (drafts.json)."""
    voice = load_voice(args.voice)
    drafts = load_drafts(args.drafts)
    state = load_state(args.state)
    base = os.path.dirname(os.path.abspath(args.drafts)) if args.drafts != "-" else "."
    results = lint_drafts(drafts, voice, state, base, _candidates_from(args.candidates))
    passing = [r for r in results if r["ok"]]
    out = {"tool": "x-draft-queue " + VERSION, "voice": voice["name"], "generated_at": iso(now_utc()),
           "drafts": [dict(r["draft"], _lint={"main_length": r["main_length"], "reply_length": r["reply_length"],
                                             "warnings": r["warnings"], "source_id": r["source_id"],
                                             "source_url": r["source_url"], "source_handle": r["source_handle"]})
                      for r in passing],
           "rejected": [{"id": r["id"], "errors": r["errors"]} for r in results if not r["ok"]]}
    if args.out:
        write_json(args.out, out)
    if args.state and args.record:
        for r in passing:
            state["drafted"].append(history_entry(r, iso(now_utc()), "draft"))
        save_state(args.state, state)
    print(_lint_report(results))
    if args.out:
        print("draft: %d passed, %d rejected -> %s" % (len(passing), len(results) - len(passing), args.out))
    return 0 if passing and len(passing) == len(results) else 1


def cmd_export(args):
    voice = load_voice(args.voice)
    drafts = load_drafts(args.drafts)
    state = load_state(args.state)
    base = os.path.dirname(os.path.abspath(args.drafts)) if args.drafts != "-" else "."
    results = lint_drafts(drafts, voice, state, base)
    if args.write and (args.queue_dir or args.queue_script) is None and args.queue_script:
        pass
    written, skipped, queued = export_drops(
        results, args.out, args.write, state, args.state, base,
        queue_dir=args.queue_dir if args.write else None,
        queue_script=args.queue_script if args.write else None)
    print(_lint_report(results))
    mode = "WRITE" if args.write else "DRY RUN"
    print("\nexport (%s): %d drop manifest(s), %d skipped" % (mode, len(written), len(skipped)))
    for w in written:
        print("  %s  %s%s" % (w["id"], w["manifest"], "" if args.write else "  (not written)"))
        if w["kind"] == "reply":
            print("      reply draft for %s: the approval queue posts it as a new post; reply by hand instead" % w["source_url"])
    for q in queued:
        print("  " + q)
    if (args.queue_dir or args.queue_script) and not args.write:
        print("  queue handoff skipped: add --write to copy into the approval queue")
    if not args.write:
        print("  re-run with --write to write files. Nothing is ever posted by this tool.")
    if args.json_out:
        write_json(args.json_out, {"mode": mode.lower(), "written": written, "skipped": skipped, "queued": queued})
    failed = [r for r in results if not r["ok"]]
    return 0 if written and not failed else 1


def cmd_run(args):
    cfg = load_topics(args.topics)
    signals, src = _get_signals(args, cfg)
    state = load_state(args.state)
    now = parse_when(args.now) if args.now else now_utc()
    if now is None:
        raise InputError("--now is not a valid ISO-8601 time")
    top, rejected = ingest(cfg, signals, state, now, args.include_seen)
    os.makedirs(args.out, exist_ok=True)
    cand_path = os.path.join(args.out, "candidates.json")
    write_json(cand_path, {"tool": "x-draft-queue " + VERSION, "source": src, "generated_at": iso(now),
                           "counts": {"signals": len(signals), "candidates": len(top), "rejected": len(rejected)},
                           "candidates": top, "rejected": rejected})
    print("1/3 ingest: %d signals -> %d candidates, %d rejected -> %s" % (len(signals), len(top), len(rejected), cand_path))
    for c in top:
        print("    %.2f  %-20s %s" % (c["score"], "@" + c["author"] if c["author"] else c["id"], ", ".join(c["topics"])))
    reasons = {}
    for r in rejected:
        key = r["reason"].split(":")[0].split(" on ")[0].split(" (")[0]
        reasons[key] = reasons.get(key, 0) + 1
    if reasons:
        print("    rejected: " + ", ".join("%s %d" % (k, v) for k, v in sorted(reasons.items())))
    voice = load_voice(args.voice)
    drafts = load_drafts(args.drafts)
    base = os.path.dirname(os.path.abspath(args.drafts))
    results = lint_drafts(drafts, voice, state, base, top, now)
    print("2/3 lint:")
    print("\n".join("    " + l for l in _lint_report(results).split("\n")))
    drops_dir = os.path.join(args.out, "drops")
    written, skipped, queued = export_drops(results, drops_dir, args.write, state, args.state, base,
                                            queue_dir=args.queue_dir if args.write else None,
                                            queue_script=args.queue_script if args.write else None, now=now)
    print("3/3 export (%s): %d drop manifest(s), %d skipped" % ("WRITE" if args.write else "DRY RUN", len(written), len(skipped)))
    for w in written:
        print("    %s -> %s%s" % (w["id"], w["manifest"], "" if args.write else "  (not written)"))
    for q in queued:
        print("    " + q)
    if args.write and args.state:
        for s in signals:
            state["seen_signals"].setdefault(s["id"], iso(now))
        save_state(args.state, state)
    if not args.write:
        print("Dry run: no drop manifests, queue items or state written. Add --write to write them.")
        print("Next: python3 <x-carousel-publisher>/scripts/x_queue.py --queue my-queue --add <drop>.json")
    failed = [r for r in results if not r["ok"]]
    return 0 if written and not failed else 1


def cmd_count(args):
    text = args.text if args.text is not None else sys.stdin.read()
    n = x_length(text)
    _print_json({"weighted": n, "limit": MAX_CHARS, "ok": n <= MAX_CHARS})
    return 0 if n <= MAX_CHARS else 1


def build_parser():
    p = argparse.ArgumentParser(prog="x_draft_queue.py",
                                description="GBS Playbook 07: research topics, draft X posts in your voice, lint them, "
                                            "and hand them to the x-carousel-publisher approval queue. Never posts.")
    p.add_argument("--version", action="version", version="x-draft-queue " + VERSION)
    sub = p.add_subparsers(dest="cmd")

    def add_intake(sp):
        sp.add_argument("--topics", required=True, help="topics config JSON")
        sp.add_argument("--input", help="local feed JSON, or '-' for stdin (an agent's search results)")
        sp.add_argument("--live", action="store_true", help="read-only X recent search; token from X_BEARER_TOKEN or X_OAUTH2_ACCESS_TOKEN")
        sp.add_argument("--max-results", type=int, default=50, help="live search page size, 10-100 (default 50)")
        sp.add_argument("--state", help="history/state JSON (seen ids, drafted and queued history)")
        sp.add_argument("--include-seen", action="store_true", help="do not reject signals already in the state file")
        sp.add_argument("--now", help="override current time (ISO-8601), for reproducible runs")

    def add_drafts(sp):
        sp.add_argument("drafts", help="drafts JSON (list or {'drafts': [...]})")
        sp.add_argument("--voice", required=True, help="voice profile JSON")
        sp.add_argument("--state", help="history/state JSON")

    sp = sub.add_parser("ingest", aliases=["fetch"], help="filter, score and rank candidate signals")
    add_intake(sp)
    sp.add_argument("--out", help="write candidates JSON here")
    sp.add_argument("--record", action="store_true", help="record every signal id in --state as seen")
    sp.add_argument("--json", action="store_true", help="print JSON even when --out is given")
    sp.set_defaults(func=cmd_ingest)

    sp = sub.add_parser("lint", help="check drafts against the voice profile, guardrails and history")
    add_drafts(sp)
    sp.add_argument("--candidates", help="candidates JSON from ingest, to warn on unknown reply sources")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_lint)

    sp = sub.add_parser("draft", help="lint drafts and write the passing set")
    add_drafts(sp)
    sp.add_argument("--candidates", help="candidates JSON from ingest")
    sp.add_argument("--out", help="write validated drafts JSON here")
    sp.add_argument("--record", action="store_true", help="record passing drafts in --state")
    sp.set_defaults(func=cmd_draft)

    sp = sub.add_parser("export", aliases=["enqueue"], help="export linted drafts as x_queue.py drop manifests")
    add_drafts(sp)
    sp.add_argument("--out", default="drops", help="folder for drop manifests (default ./drops)")
    sp.add_argument("--write", action="store_true", help="actually write files (default is a dry run)")
    sp.add_argument("--queue-dir", help="with --write: also copy the drops into this x_queue.py queue folder")
    sp.add_argument("--queue-script", help="with --write and --queue-dir: hand off via this x_queue.py --add instead")
    sp.add_argument("--json-out", help="write an export report JSON here")
    sp.set_defaults(func=cmd_export)

    sp = sub.add_parser("run", help="ingest + lint + export in one go (dry run unless --write)")
    add_intake(sp)
    sp.add_argument("--voice", required=True)
    sp.add_argument("--drafts", required=True)
    sp.add_argument("--out", default="draft-queue-run", help="output folder (default ./draft-queue-run)")
    sp.add_argument("--write", action="store_true", help="write drop manifests (and queue items) and record history")
    sp.add_argument("--queue-dir", help="with --write: also copy the drops into this x_queue.py queue folder")
    sp.add_argument("--queue-script", help="with --write and --queue-dir: hand off via this x_queue.py --add instead")
    sp.set_defaults(func=cmd_run)

    sp = sub.add_parser("count", help="X weighted character count")
    sp.add_argument("text", nargs="?")
    sp.set_defaults(func=cmd_count)
    return p


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        return 2
    try:
        return args.func(args)
    except InputError as e:
        print("ERROR: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
