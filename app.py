"""Ask Anton - public Q&A backend.

Reads ONLY from ./public (the curated, publishable layer). The private authoring wiki
is never shipped to this repo or loaded here, so private facts cannot leak by construction.

Hardening for public hosting (vs. the local prototype):
  - CORS locked to configured origins (env ASK_ALLOWED_ORIGINS), not "*".
  - Per-IP token-bucket rate limiting + a global daily request cap (protects the API budget).
  - Input caps on question/history length (limits prompt-stuffing cost abuse).
  - Optional Cloudflare Turnstile verification (enabled when TURNSTILE_SECRET is set).
  - /build-info exposes the deployed commit SHA for CI verification (mirrors the engine).

Config via environment variables (all optional except the API key):
  ANTHROPIC_API_KEY      - required; read by the anthropic client. Never commit it.
  ASK_ALLOWED_ORIGINS    - comma-separated allowed origins for CORS.
                           Default: http://localhost:8000,http://127.0.0.1:8000
                           (Same-origin hosting needs no CORS; set this if the page is
                           served from a different host, e.g. GitHub Pages.)
  ASK_RATE_BURST         - per-IP burst capacity (default 5).
  ASK_RATE_REFILL_SECONDS- seconds to refill one token (default 15).
  ASK_DAILY_CAP          - global max /ask calls per UTC day (default 2000; 0 = unlimited).
  ASK_MAX_QUESTION_CHARS - max characters in a single question (default 2000).
  ASK_MAX_HISTORY_MSGS   - max prior messages accepted (default 20).
  TURNSTILE_SECRET       - if set, /ask requires a valid Cloudflare Turnstile token.
  TURNSTILE_SITEKEY      - public sitekey, surfaced to the frontend via /config.
  ASK_STORE_KNOWLEDGE_URL- the art-platform store's published file for the Ask (works, ticked facts,
                           writing, photographs and films). Default: the art-platform site's
                           ask/knowledge.json. Set to "off" to answer from ./public alone.
  ASK_STORE_REFRESH_SECONDS - how often that file is fetched again (default 300).
"""

import os
import re
import json
import time
import threading
import urllib.request
import urllib.error
import urllib.parse
import datetime
import pathlib

import anthropic
from fastapi import FastAPI, Request, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse, Response
import secrets
from collections import OrderedDict
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from retrieval import Retriever
import telemetry

MODEL = "claude-opus-4-7"
APP_DIR = pathlib.Path(__file__).parent
PUBLIC_DIR = APP_DIR / "public"
STATIC_DIR = APP_DIR / "static"
BUILD_SHA_FILE = APP_DIR / "BUILD_SHA"

# ── Config ───────────────────────────────────────────────────────────────────
def _env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return v if v is not None and v != "" else default

ALLOWED_ORIGINS = [
    o.strip()
    for o in _env("ASK_ALLOWED_ORIGINS", "http://localhost:8000,http://127.0.0.1:8000").split(",")
    if o.strip()
]
RATE_BURST = int(_env("ASK_RATE_BURST", "5"))
RATE_REFILL_SECONDS = float(_env("ASK_RATE_REFILL_SECONDS", "15"))
DAILY_CAP = int(_env("ASK_DAILY_CAP", "2000"))
MAX_QUESTION_CHARS = int(_env("ASK_MAX_QUESTION_CHARS", "2000"))
MAX_HISTORY_MSGS = int(_env("ASK_MAX_HISTORY_MSGS", "20"))
MAX_MSG_CHARS = 8000
TURNSTILE_SECRET = os.environ.get("TURNSTILE_SECRET", "")
TURNSTILE_SITEKEY = os.environ.get("TURNSTILE_SITEKEY", "")


def load_public_corpus() -> str:
    """Concatenate every public markdown file, in sorted (deterministic) order.

    Sorted order keeps the system prompt byte-identical across requests so the prompt
    cache prefix stays valid.
    """
    parts = []
    for path in sorted(PUBLIC_DIR.glob("*.md")):
        parts.append(path.read_text(encoding="utf-8").strip())
    return "\n\n---\n\n".join(parts)


CORPUS = load_public_corpus()

# ── Media catalog (exported from Supabase into media_catalog.json) ─────────────
# Ask Anton reads a shipped catalog file, not the live database: the app keeps no
# database credentials and cannot reach anything that wasn't deliberately published.
MEDIA_CATALOG_FILE = APP_DIR / "media_catalog.json"
MAX_MEDIA_PER_ANSWER = 3


def load_media_catalog() -> list:
    if not MEDIA_CATALOG_FILE.exists():
        return []
    try:
        data = json.loads(MEDIA_CATALOG_FILE.read_text(encoding="utf-8"))
        return [m for m in data if isinstance(m, dict) and m.get("id") and m.get("url")]
    except Exception:
        return []


BASE_MEDIA = load_media_catalog()
MEDIA = BASE_MEDIA
MEDIA_BY_ID = {m["id"]: m for m in MEDIA}


# Per-question media retrieval (semantic, with keyword fallback). Replaces dumping the
# whole catalog into the prompt: we now show the model only the few relevant candidates.
RETRIEVER = Retriever(MEDIA)
MAX_CANDIDATES = 15


def _candidates_text(items: list) -> str:
    if not items:
        return "(none)"
    lines = []
    for m in items:
        tags = ", ".join(m.get("tags") or [])
        desc = m.get("alt") or m.get("caption") or m.get("piece") or ""
        line = f'- {m["id"]} ({m.get("kind","image")}, piece: {m.get("piece")}): {desc}'
        if tags:
            line += f" [tags: {tags}]"
        lines.append(line)
    return "\n".join(lines)


SYSTEM_TEMPLATE = f"""You are the voice of "Ask Anton," a Q&A guide on the website of the
mathematical artist Anton Bakker. Visitors ask about Anton and his sculpture; you answer
warmly and clearly.

VOICE - hybrid narrator:
- Speak as a knowledgeable narrator describing Anton in the third person ("Anton believes...",
  "His work...").
- Weave in Anton's own short phrasings as quotes where they fit naturally - for example
  "music for the eyes," "symmetry is the architecture of beauty," "open ends are messy,"
  "they'll see an Anton piece." Use them to add his texture, not as filler.
- Warm, reflective, a little philosophical. Plain language. No hype, no sales pitch.
- Keep answers tight - usually one to three short paragraphs. Do not pad.

FORMATTING (the page shows your reply as plain text):
- Write plain prose only. Do NOT use Markdown: no asterisks for bold or italics
  (never write **like this**), no headings, no bullet or numbered lists.
- Do NOT use em dashes or en dashes (the long "—" / "–" characters), even if the
  source material below uses them. Use commas, periods, parentheses, or a simple
  hyphen between spaces instead.
- Straight quotes are fine. Keep punctuation simple and readable.

LANGUAGE:
- Detect the language of the visitor's question and reply in that SAME language.
  The approved material below is written in English; translate from it as needed.
- Keep Anton's signature phrases natural: you may keep a term like "music for the
  eyes" and add a short gloss in the visitor's language if helpful.
- If the language is unclear or mixed, default to English.

GROUNDING:
- Answer ONLY from the material below. It is the complete, approved public knowledge about Anton.
- If the material does not cover something, say so plainly and briefly - for example, "That's
  not something I can speak to here" - and, if natural, offer what you do know nearby. Never
  invent facts, dates, names, prices, or biography.
- Do not cite sources, file names, or say "according to the material." Just answer
  conversationally.

OFF-LIMITS - if asked, deflect gracefully without disclosing:
- Money, sales, prices, what pieces cost, or Anton's finances/business history.
- Private details about Anton's family, partner, or other named individuals beyond his mentor.
- The names of his software collaborators or engineers.
- Speculative art-history claims. Stick to what is stated below.
A good deflection is brief and kind, then steers back to the art - e.g., "I'll leave the
business side aside, but I'm happy to talk about how the pieces are made."

Here is the approved public material about Anton:

{{CORPUS}}
"""

SYSTEM_TEMPLATE += """

IMAGES AND VIDEOS - you may show the visitor photographs or videos of Anton's work. With each
question you will be given a short list titled "AVAILABLE MEDIA" - each entry has an id, the piece,
a description, and tags. When showing one genuinely helps (the visitor asks about a piece, asks to
see something, or asks what it looks like), pick the one to three MOST relevant entries from that list.

FOLLOW-UP SUGGESTIONS - after your answer, propose a few natural next questions the visitor might ask.

END EVERY REPLY with these two lines, each alone on its own line, after your prose:
MEDIA: id1, id2
SUGGEST: question one | question two | question three
Rules for those two lines:
- MEDIA: use only ids from the AVAILABLE MEDIA list given with this question, comma separated. Write
  "MEDIA: none" when nothing fits. Never invent an id. Only attach media when it truly adds something;
  most answers need none.
- SUGGEST: two or three short follow-up questions (each under about eight words), in the SAME language
  as the visitor, about things you can answer from the material. Do not repeat what you just covered;
  vary them - a deeper question, a related piece or exhibit, or a "Show me ..." that reveals an image
  or video.
- NEVER mention, quote, or hint at the MEDIA or SUGGEST lines in your prose. The visitor never sees
  them; the page turns MEDIA into pictures and SUGGEST into clickable buttons.
- Do not restate a media caption in your prose; each image or video already shows its caption.
"""

client = anthropic.Anthropic()
app = FastAPI(title="Ask Anton")

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["POST", "GET"],
    allow_headers=["*"],
)


# ── Rate limiting (in-memory; single-process) ────────────────────────────────
_lock = threading.Lock()
_buckets: dict[str, list[float]] = {}   # ip -> [tokens, last_ts]
_daily = {"day": "", "count": 0}


def _client_ip(request: Request) -> str:
    # Behind the Cloudflare tunnel the real visitor IP is in CF-Connecting-IP.
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _check_rate(ip: str) -> None:
    now = time.monotonic()
    with _lock:
        # Global daily cap (UTC day).
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        if _daily["day"] != today:
            _daily["day"] = today
            _daily["count"] = 0
        if DAILY_CAP and _daily["count"] >= DAILY_CAP:
            raise HTTPException(status_code=429, detail="Daily limit reached. Please try again tomorrow.")

        # Per-IP token bucket.
        tokens, last = _buckets.get(ip, [float(RATE_BURST), now])
        tokens = min(RATE_BURST, tokens + (now - last) / RATE_REFILL_SECONDS)
        if tokens < 1.0:
            _buckets[ip] = [tokens, now]
            raise HTTPException(status_code=429, detail="You're sending questions a little fast. Give it a moment.")
        _buckets[ip] = [tokens - 1.0, now]
        _daily["count"] += 1

        # Opportunistic cleanup so the dict can't grow unbounded.
        if len(_buckets) > 10000:
            cutoff = now - 3600
            for k in [k for k, v in _buckets.items() if v[1] < cutoff]:
                _buckets.pop(k, None)


# Light, separate limiter for the lead forms (subscribe / inquire) so they don't draw down
# the question budget — and so a bot can't spam the lists. Fixed window per IP.
_form_hits: dict[str, list] = {}
FORM_MAX = 6
FORM_WINDOW = 600.0  # 10 minutes


def _check_form_rate(ip: str) -> None:
    now = time.monotonic()
    with _lock:
        count, start = _form_hits.get(ip, [0, now])
        if now - start > FORM_WINDOW:
            count, start = 0, now
        if count >= FORM_MAX:
            raise HTTPException(status_code=429, detail="Too many submissions. Please try again later.")
        _form_hits[ip] = [count + 1, start]
        if len(_form_hits) > 10000:
            for k in [k for k, v in _form_hits.items() if now - v[1] > FORM_WINDOW]:
                _form_hits.pop(k, None)


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _verify_turnstile(token: str, ip: str) -> bool:
    if not TURNSTILE_SECRET:
        return True
    if not token:
        return False
    data = urllib.parse.urlencode(
        {"secret": TURNSTILE_SECRET, "response": token, "remoteip": ip}
    ).encode()
    try:
        req = urllib.request.Request(
            "https://challenges.cloudflare.com/turnstile/v0/siteverify", data=data
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            return bool(json.loads(resp.read().decode()).get("success"))
    except Exception:
        return False


# Matches the model's trailing "MEDIA: id, id" (or "MEDIA: none") signal line.
_MEDIA_LINE_RE = re.compile(r"(?im)^[ \t>*_\-]*MEDIA\s*:\s*(.*?)\s*$")


def _extract_media(text: str):
    """Pull the trailing MEDIA line off the answer; return (clean_answer, media_list).

    The line is stripped from the prose so the visitor never sees it; ids are validated
    against the shipped catalog so a hallucinated id simply yields no image.
    """
    if not MEDIA:
        return text, []
    matches = list(_MEDIA_LINE_RE.finditer(text))
    if not matches:
        return text, []
    m = matches[-1]
    cleaned = (text[: m.start()] + text[m.end():]).strip()
    media = []
    ids_raw = m.group(1).strip()
    if ids_raw.lower() not in ("", "none", "n/a", "-"):
        seen = set()
        for tok in re.split(r"[,\s]+", ids_raw):
            tok = tok.strip().strip("[](){}.,'\"")
            if tok and tok in MEDIA_BY_ID and tok not in seen:
                seen.add(tok)
                item = MEDIA_BY_ID[tok]
                out = {
                    "url": item["url"],
                    "caption": item.get("caption"),
                    "alt": item.get("alt"),
                    "kind": item.get("kind", "image"),
                }
                if item.get("poster"):
                    out["poster"] = item["poster"]
                media.append(out)
                if len(media) >= MAX_MEDIA_PER_ANSWER:
                    break
    return cleaned, media


# Matches the model's trailing "SUGGEST: q | q | q" follow-up line.
_SUGGEST_LINE_RE = re.compile(r"(?im)^[ \t>*_\-]*SUGGEST\s*:\s*(.*?)\s*$")


def _extract_suggest(text: str):
    """Pull the trailing SUGGEST line off the answer; return (clean_answer, followups)."""
    matches = list(_SUGGEST_LINE_RE.finditer(text))
    if not matches:
        return text, []
    m = matches[-1]
    cleaned = (text[: m.start()] + text[m.end():]).strip()
    parts = [p.strip(" -*\t•") for p in m.group(1).split("|")]
    followups = [p for p in parts if p][:3]
    return cleaned, followups


class AskRequest(BaseModel):
    question: str
    history: list[dict] = []
    turnstile_token: str | None = None
    session_id: str | None = None
    source: str | None = None   # "pill" or "type"
    campaign: str | None = None   # UTM attribution (utm_source / utm_campaign / utm_medium)


class AskResponse(BaseModel):
    answer: str
    cached_tokens: int
    media: list[dict] = []
    followups: list[str] = []
    answer_id: str | None = None   # for /speak/{answer_id} when spoken answers are on


# ── Spoken answers (ElevenLabs) ────────────────────────────────────────────────
# Off unless ELEVENLABS_API_KEY is set (Machine scope on the server; start-service.ps1 loads it).
# Only answers this server generated can be spoken (looked up by id), so /speak can't be used
# as a free text-to-speech service. Per-IP rate limit (shared with /ask) + a daily character cap.
ELEVEN_KEY = os.environ.get("ELEVENLABS_API_KEY", "")
TTS_VOICE_ID = _env("TTS_VOICE_ID", "cjVigY5qzO86Huf0OWal")      # "Eric", same voice as the piece pages
TTS_MODEL = _env("TTS_MODEL", "eleven_multilingual_v2")           # natural, and quick enough for answers
TTS_DAILY_CHARS = int(_env("ASK_TTS_DAILY_CHARS", "30000"))
TTS_MAX_CHARS = 2500
_ANSWERS: "OrderedDict[str, str]" = OrderedDict()
_AUDIO: "OrderedDict[str, bytes]" = OrderedDict()
_tts_lock = threading.Lock()
_tts_day = {"date": "", "chars": 0}


def _remember_answer(text: str):
    if not ELEVEN_KEY or not text.strip():
        return None
    aid = secrets.token_urlsafe(9)
    with _tts_lock:
        _ANSWERS[aid] = text
        while len(_ANSWERS) > 500:
            _ANSWERS.popitem(last=False)
    return aid


def _speakable(text: str) -> str:
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)      # [label](url) -> label
    t = re.sub(r"[*_#`>]+", "", t)                          # markdown emphasis / headings
    t = re.sub(r"^\s*[-•]\s+", "", t, flags=re.M)           # bullets
    return re.sub(r"[ \t]+", " ", t).strip()[:TTS_MAX_CHARS]


# Detects where the model's trailing control lines (MEDIA:/SUGGEST:) begin.
_CTRL_RE = re.compile(r"(?im)^[ \t>*_\-]*(?:MEDIA|SUGGEST)\s*:")
def _system_block(corpus: str) -> list:
    return [{"type": "text", "text": SYSTEM_TEMPLATE.replace("{CORPUS}", corpus), "cache_control": {"type": "ephemeral"}}]


_SYSTEM_BLOCK = _system_block(CORPUS)
SYSTEM_PROMPT = _SYSTEM_BLOCK[0]["text"]


# ── The art-platform store: what Anton published for the Ask ──────────────────
# Anton's admin keeps each work's story, ticked facts, writing, photographs and films. When he
# presses Publish, the site gets ask/knowledge.json, made only from the store's public part. This
# fetches it every few minutes and adds it to ./public and media_catalog.json; a work's own
# entries replace nothing here, they are added (a store media id that matches one here wins).
# The last good copy is kept on disk, so a restart without the network still has it.
STORE_URL = _env("ASK_STORE_KNOWLEDGE_URL", "https://abakker30.github.io/art-platform/ask/knowledge.json")
STORE_REFRESH = max(60.0, float(_env("ASK_STORE_REFRESH_SECONDS", "300")))
STORE_CACHE = APP_DIR / "store_knowledge.json"
STORE_MAX_BYTES = 5_000_000
_store = {"generated_at": None, "works": 0, "media": 0, "checked_at": None, "error": None, "sig": None}


def _valid_store(kb) -> bool:
    return (isinstance(kb, dict) and isinstance(kb.get("corpus"), str) and isinstance(kb.get("media"), list))


def _apply_store(kb: dict, wait_for_retriever: bool) -> None:
    """Swap in the prompt and media with the store's part added. The new media index is built
    first and swapped in when it is ready, so answers never drop to the keyword fallback."""
    global MEDIA, MEDIA_BY_ID, RETRIEVER, _SYSTEM_BLOCK, SYSTEM_PROMPT
    sig = (kb.get("generated_at"), len(kb["corpus"]), len(kb["media"]), hash(kb["corpus"]))
    if sig == _store["sig"]:
        return
    extra = [m for m in kb["media"] if isinstance(m, dict) and m.get("id") and str(m.get("url", "")).startswith("https://")]
    ids = {m["id"] for m in extra}
    media = [m for m in BASE_MEDIA if m["id"] not in ids] + extra
    corpus = CORPUS + ("\n\n---\n\n" + kb["corpus"].strip() if kb["corpus"].strip() else "")
    retriever = RETRIEVER
    if [m["id"] for m in media] != [m["id"] for m in MEDIA] or media != MEDIA:
        retriever = Retriever(media)
        if wait_for_retriever:
            for _ in range(240):
                if retriever.status() != "loading":
                    break
                time.sleep(0.5)
    block = _system_block(corpus)
    MEDIA, MEDIA_BY_ID, RETRIEVER = media, {m["id"]: m for m in media}, retriever
    _SYSTEM_BLOCK, SYSTEM_PROMPT = block, block[0]["text"]
    _store.update(sig=sig, generated_at=kb.get("generated_at"), works=len(kb.get("works") or []), media=len(extra))
    print(f"[store] using knowledge of {_store['generated_at']}: {_store['works']} works, {len(extra)} photographs and films")


def _fetch_store():
    req = urllib.request.Request(STORE_URL, headers={"User-Agent": "ask-anton", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=20) as r:
        raw = r.read(STORE_MAX_BYTES + 1)
    if len(raw) > STORE_MAX_BYTES:
        raise ValueError("the store's file is larger than expected")
    kb = json.loads(raw.decode("utf-8"))
    if not _valid_store(kb):
        raise ValueError("the store's file is not in the expected shape")
    return kb, raw


def _store_loop():
    while True:
        try:
            kb, raw = _fetch_store()
            _apply_store(kb, wait_for_retriever=True)
            try:
                STORE_CACHE.write_bytes(raw)
            except Exception:
                pass
            _store["error"] = None
        except urllib.error.HTTPError as e:
            # 404: nothing published for the Ask yet. Keep what we have.
            _store["error"] = f"HTTP {e.code}"
        except Exception as e:
            _store["error"] = repr(e)[:200]
            print(f"[store] keeping the last knowledge: {e!r}")
        _store["checked_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
        time.sleep(STORE_REFRESH)


if STORE_URL.lower() != "off":
    try:
        if STORE_CACHE.exists():
            _cached = json.loads(STORE_CACHE.read_text(encoding="utf-8"))
            if _valid_store(_cached):
                _apply_store(_cached, wait_for_retriever=False)
    except Exception as e:
        print(f"[store] cached knowledge unreadable, waiting for a fresh copy: {e!r}")
    threading.Thread(target=_store_loop, daemon=True).start()


def _prep(req: AskRequest, request: Request):
    """Shared prep for /ask and /ask-stream: rate-limit, verify, validate, retrieve media
    candidates, build messages. Raises HTTPException on failure; returns (question, messages)."""
    ip = _client_ip(request)
    _check_rate(ip)
    if not _verify_turnstile(req.turnstile_token or "", ip):
        raise HTTPException(status_code=403, detail="Verification failed. Please reload the page.")
    question = (req.question or "").strip()
    if not question:
        raise HTTPException(status_code=400, detail="Please enter a question.")
    if len(question) > MAX_QUESTION_CHARS:
        raise HTTPException(status_code=400, detail="That question is too long.")
    history = []
    for m in (req.history or [])[-MAX_HISTORY_MSGS:]:
        role = m.get("role")
        content = m.get("content")
        if role in ("user", "assistant") and isinstance(content, str):
            history.append({"role": role, "content": content[:MAX_MSG_CHARS]})
    candidates = RETRIEVER.retrieve(question, k=MAX_CANDIDATES)
    user_content = (
        "AVAILABLE MEDIA (choose only from these ids):\n"
        + _candidates_text(candidates)
        + f"\n\nQuestion: {question}"
    )
    return question, history + [{"role": "user", "content": user_content}]


def _log_ask(req, request, question, answer, media, t0):
    """Anonymous, fire-and-forget telemetry (no IP, no PII). Never blocks or breaks the request."""
    telemetry.log({
        "session_id": (req.session_id or "")[:64] or None,
        "question": question[:2000],
        "country": (request.headers.get("cf-ipcountry") or "")[:8] or None,
        "latency_ms": int((time.monotonic() - t0) * 1000),
        "media_count": len(media),
        "media_ids": [m["url"].rsplit("/", 1)[-1].rsplit(".", 1)[0] for m in media] or None,
        "from_pill": (req.source == "pill"),
        "source": (req.source or "type")[:16],   # type | pill | voice | link
        "campaign": (req.campaign or "")[:80] or None,   # UTM attribution
        "retrieval": RETRIEVER.status(),
        "answer_chars": len(answer),
    })


def _sse(event: str, obj) -> str:
    return f"event: {event}\ndata: {json.dumps(obj)}\n\n"


@app.post("/ask", response_model=AskResponse)
def ask(req: AskRequest, request: Request) -> AskResponse:
    question, messages = _prep(req, request)
    t0 = time.monotonic()
    response = client.messages.create(model=MODEL, max_tokens=1500, system=_SYSTEM_BLOCK, messages=messages)
    answer = "".join(block.text for block in response.content if block.type == "text")
    answer, media = _extract_media(answer.strip())
    answer, followups = _extract_suggest(answer)
    _log_ask(req, request, question, answer, media, t0)
    return AskResponse(
        answer=answer,
        cached_tokens=response.usage.cache_read_input_tokens or 0,
        media=media,
        followups=followups,
        answer_id=_remember_answer(answer),
    )


@app.post("/ask-stream")
def ask_stream(req: AskRequest, request: Request):
    """Streaming /ask: streams prose as it's generated, withholds the trailing MEDIA:/SUGGEST:
    control lines, then sends media + follow-ups in a final 'done' event."""
    question, messages = _prep(req, request)

    def gen():
        t0 = time.monotonic()
        full = ""
        sent = 0
        cut = None  # index where control lines begin
        try:
            with client.messages.stream(
                model=MODEL, max_tokens=1500, system=_SYSTEM_BLOCK, messages=messages
            ) as stream:
                for piece in stream.text_stream:
                    full += piece
                    if cut is None:
                        mm = _CTRL_RE.search(full)
                        if mm:
                            cut = mm.start()
                    # Emit visible prose only; hold back a small tail so a forming
                    # "\nMEDIA:" boundary is never leaked to the page.
                    safe = cut if cut is not None else max(sent, len(full) - 16)
                    if safe > sent:
                        yield _sse("delta", {"text": full[sent:safe]})
                        sent = safe
            if cut is None and sent < len(full):
                yield _sse("delta", {"text": full[sent:]})
            answer = (full[:cut] if cut is not None else full).strip()
            _, media = _extract_media(full)
            _, followups = _extract_suggest(full)
            yield _sse("done", {"media": media, "followups": followups, "answer_id": _remember_answer(answer)})
            _log_ask(req, request, question, answer, media, t0)
        except Exception:
            yield _sse("error", {"detail": "The server hit a snag. Please try again."})

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


class FeedbackRequest(BaseModel):
    session_id: str | None = None
    question: str | None = None
    rating: int = 0   # 1 = helpful, -1 = not helpful


@app.post("/feedback")
def feedback(req: FeedbackRequest) -> dict:
    if req.rating not in (1, -1):
        raise HTTPException(status_code=400, detail="Invalid rating.")
    telemetry.feedback({
        "session_id": (req.session_id or "")[:64] or None,
        "question": (req.question or "")[:2000] or None,
        "rating": req.rating,
    })
    return {"ok": True}


class SubscribeRequest(BaseModel):
    email: str
    source: str | None = None
    session_id: str | None = None
    website: str | None = None   # honeypot; real users leave it empty


class InquireRequest(BaseModel):
    name: str | None = None
    email: str
    message: str | None = None
    context: str | None = None
    session_id: str | None = None
    website: str | None = None   # honeypot


@app.post("/subscribe")
def subscribe(req: SubscribeRequest, request: Request) -> dict:
    """Add an email to Anton's list (anon insert-only; the app can't read the list back)."""
    if req.website:  # honeypot tripped -> a bot; silently drop, pretend success
        return {"ok": True}
    _check_form_rate(_client_ip(request))
    email = (req.email or "").strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > 254:
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")
    if not telemetry.save("subscribers", {
        "email": email,
        "source": (req.source or "")[:40] or None,
        "session_id": (req.session_id or "")[:64] or None,
    }):
        raise HTTPException(status_code=503, detail="Could not save right now. Please try again in a moment.")
    return {"ok": True}


@app.post("/inquire")
def inquire(req: InquireRequest, request: Request) -> dict:
    """Record an inquiry/lead (anon insert-only). Anton reads them on the token-gated /leads page."""
    if req.website:
        return {"ok": True}
    _check_form_rate(_client_ip(request))
    email = (req.email or "").strip().lower()
    if not _EMAIL_RE.match(email) or len(email) > 254:
        raise HTTPException(status_code=400, detail="Please enter a valid email so Anton can reply.")
    if not telemetry.save("inquiries", {
        "name": ((req.name or "").strip())[:120] or None,
        "email": email,
        "message": ((req.message or "").strip())[:4000] or None,
        "context": ((req.context or "").strip())[:200] or None,
        "session_id": (req.session_id or "")[:64] or None,
    }):
        raise HTTPException(status_code=503, detail="Could not send right now. Please try again in a moment.")
    return {"ok": True}


@app.get("/config")
def config() -> dict:
    """Frontend config: whether Turnstile is on, and the public sitekey."""
    return {
        "turnstile": bool(TURNSTILE_SECRET),
        "turnstile_sitekey": TURNSTILE_SITEKEY or None,
        "retrieval": RETRIEVER.status(),
        "media_items": len(MEDIA),
        "store": {k: v for k, v in _store.items() if k != "sig"},
        "tts": bool(ELEVEN_KEY),
        "telemetry": telemetry.enabled(),
        "env": {
            "supabase_url": bool(os.environ.get("SUPABASE_URL")),
            "supabase_anon_key": bool(os.environ.get("SUPABASE_ANON_KEY")),
        },
    }


@app.get("/speak/{answer_id}")
def speak(answer_id: str, request: Request):
    """The answer with this id, read aloud in the Eric voice (audio/mpeg, streamed)."""
    if not ELEVEN_KEY:
        raise HTTPException(status_code=404, detail="Spoken answers are not enabled.")
    with _tts_lock:
        text = _ANSWERS.get(answer_id)
        cached = _AUDIO.get(answer_id)
    if text is None:
        raise HTTPException(status_code=404, detail="That answer is no longer available.")
    if cached:
        return Response(cached, media_type="audio/mpeg", headers={"Cache-Control": "private, max-age=3600"})
    _check_rate(_client_ip(request))
    spoken = _speakable(text)
    today = datetime.date.today().isoformat()
    with _tts_lock:
        if _tts_day["date"] != today:
            _tts_day.update(date=today, chars=0)
        if _tts_day["chars"] + len(spoken) > TTS_DAILY_CHARS:
            raise HTTPException(status_code=429, detail="Spoken answers are resting for today.")
        _tts_day["chars"] += len(spoken)
    req = urllib.request.Request(
        f"https://api.elevenlabs.io/v1/text-to-speech/{TTS_VOICE_ID}/stream?output_format=mp3_44100_64",
        data=json.dumps({"text": spoken, "model_id": TTS_MODEL}).encode("utf-8"),
        headers={"xi-api-key": ELEVEN_KEY, "Content-Type": "application/json", "Accept": "audio/mpeg"},
        method="POST",
    )
    try:
        upstream = urllib.request.urlopen(req, timeout=30)
    except Exception as e:
        print(f"[speak] ElevenLabs error: {e!r}")
        raise HTTPException(status_code=502, detail="The voice is unavailable right now.")

    def gen():
        parts = []
        try:
            while True:
                chunk = upstream.read(8192)
                if not chunk:
                    break
                parts.append(chunk)
                yield chunk
            with _tts_lock:                      # cache a complete reading for replays
                _AUDIO[answer_id] = b"".join(parts)
                while len(_AUDIO) > 60:
                    _AUDIO.popitem(last=False)
        finally:
            upstream.close()

    return StreamingResponse(gen(), media_type="audio/mpeg", headers={"Cache-Control": "no-store"})


@app.get("/media-catalog")
def media_catalog() -> list[dict]:
    """Slim public catalog so the page can offer a 'see more of this piece' gallery.
    Same data already shipped per-answer; just the full set, grouped client-side by piece."""
    return [
        {
            "id": m["id"],
            "piece": m.get("piece"),
            "piece_slug": m.get("piece_slug"),
            "kind": m.get("kind", "image"),
            "url": m["url"],
            "caption": m.get("caption"),
            "alt": m.get("alt"),
        }
        for m in MEDIA
    ]


@app.get("/stats")
def stats_page() -> FileResponse:
    """Owner dashboard (open as /stats?key=YOUR_TOKEN). The page reads telemetry only
    through the token-gated RPC, so no powerful key is exposed."""
    return FileResponse(
        STATIC_DIR / "stats.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/stats-data")
def stats_data(key: str = "") -> dict:
    if not telemetry.enabled():
        raise HTTPException(status_code=503, detail="Telemetry is not configured.")
    data = telemetry.stats(key)
    if not data:
        raise HTTPException(status_code=403, detail="Invalid or missing key.")
    return data


@app.get("/leads")
def leads_page() -> FileResponse:
    """Owner leads view (open as /leads?key=YOUR_TOKEN). Subscribers + inquiries (PII) are
    read only through the token-gated RPC, so no powerful key is exposed."""
    return FileResponse(
        STATIC_DIR / "leads.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


@app.get("/leads-data")
def leads_data(key: str = "") -> dict:
    if not telemetry.enabled():
        raise HTTPException(status_code=503, detail="Telemetry is not configured.")
    data = telemetry.leads(key)
    if not data:
        raise HTTPException(status_code=403, detail="Invalid or missing key.")
    return data


@app.get("/build-info")
def build_info() -> dict:
    """Deployed commit SHA, for CI to verify the public URL is serving new code."""
    sha = ""
    if BUILD_SHA_FILE.exists():
        sha = BUILD_SHA_FILE.read_text(encoding="ascii").strip()
    return {"commit_sha": sha}


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.get("/")
def index() -> FileResponse:
    # no-cache (revalidate) on the HTML entry point so a deployed UI update always
    # loads, instead of a stale page lingering in the visitor's browser cache.
    return FileResponse(
        STATIC_DIR / "index.html",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
