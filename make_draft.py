import os
import re
import sys
import glob
import json
import math
import time
import shutil
import argparse
from datetime import datetime, timedelta, timezone
from google import genai
from google.genai import types
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(BASE_DIR, "yt_token.json")

STYLE_BIBLE_FILE = os.path.join(BASE_DIR, "style_bible.json")
EPISODIC_MEMORY_FILE = os.path.join(BASE_DIR, "video_memory.jsonl")
LEARNED_PATTERNS_FILE = os.path.join(BASE_DIR, "learned_patterns.json")
ANALYTICS_CACHE_FILE = os.path.join(BASE_DIR, "channel_analytics.json")
COMPETITOR_TRENDS_FILE = os.path.join(BASE_DIR, "competitor_trends.json")
PENDING_BATCH_FILE = os.path.join(BASE_DIR, "pending_batch.json")
UPLOADED_DIR = os.path.join(BASE_DIR, "uploaded")
THUMBNAILS_DIR = os.path.join(BASE_DIR, "thumbnails")

MAX_BATCH_SIZE = 10
COMPETITOR_AUTO_REFRESH_MAX_QUEUE = 5
COMPETITOR_CACHE_TTL_SEC = 24 * 3600
ANALYTICS_CACHE_TTL_SEC = 6 * 3600
MAX_THUMBNAIL_BYTES = 2 * 1024 * 1024


class YouTubeQuotaError(RuntimeError):
    """Raised when YouTube Data API rejects an upload due to quota or daily upload limit."""


def is_youtube_quota_error(err: Exception) -> bool:
    """Detect quotaExceeded / uploadLimitExceeded / dailyLimitExceeded on YouTube API errors."""
    text = str(err or "").lower()
    return any(
        k in text
        for k in ("quotaexceeded", "uploadlimitexceeded", "dailylimitexceeded", "ratelimitexceeded")
    )

TEXT_MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite")
IMAGE_MODEL = "gemini-2.5-flash-image"

YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]

DEFAULT_STYLE_BIBLE = {
    "channel": "@twisthub123",
    "format": "YouTube Shorts comedy (hook -> twist -> unexpected punchline)",
    "tone": "Natural Hindi/Hinglish with quirky, relatable characters",
    "naming_rule": "1 or 2 lowercase English words joined by underscore (e.g. time_charger, wrong_portal)",
    "title_rule": "Punchy, curiosity-driven Hindi/Hinglish title under 90 chars with #shorts, never spoiling the ending twist",
    "description_rule": "4-5 line engaging summary matching the clip with 5-8 relevant hashtags including #shorts",
}

DEFAULT_LEARNED_PATTERNS = {
    "distilled_rules": [
        "Always base short_name, title, description, and tags on what actually happens in the video.",
        "Keep short_name strictly to 1 or 2 clear lowercase English words.",
        "Model title hooks and pacing on the top-performing videos in channel_analytics.json.",
    ],
    "last_distilled_count": 0,
}


def latin_safe(text: str) -> str:
    """Strip Devanagari and non-ASCII chars so terminal logs stay Latin/ASCII clean."""
    cleaned = re.sub(r"[\u0900-\u097F]+", "", str(text or ""))
    cleaned = cleaned.encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", cleaned).strip()


def log_step(tag: str, msg: str):
    """Print a compact, Latin-only progress line."""
    print(f"[{tag}] {latin_safe(msg)}", flush=True)


def load_json_file(path: str, default=None):
    """Safely read a JSON file, returning default on missing or corrupt files."""
    if not os.path.exists(path):
        return {} if default is None else default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else ({} if default is None else default)
    except Exception:
        return {} if default is None else default


def save_json_file(path: str, data: dict):
    """Write a JSON dictionary cleanly with UTF-8 encoding."""
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def ensure_memory_files():
    if not os.path.exists(STYLE_BIBLE_FILE):
        save_json_file(STYLE_BIBLE_FILE, DEFAULT_STYLE_BIBLE)

    if not os.path.exists(LEARNED_PATTERNS_FILE):
        save_json_file(LEARNED_PATTERNS_FILE, DEFAULT_LEARNED_PATTERNS)

    if not os.path.exists(EPISODIC_MEMORY_FILE):
        with open(EPISODIC_MEMORY_FILE, "w", encoding="utf-8"):
            pass


def load_style_bible() -> dict:
    ensure_memory_files()
    merged = dict(DEFAULT_STYLE_BIBLE)
    merged.update(load_json_file(STYLE_BIBLE_FILE))
    return merged


def load_learned_patterns() -> dict:
    ensure_memory_files()
    data = load_json_file(LEARNED_PATTERNS_FILE)
    rules = data.get("distilled_rules")
    return {
        "distilled_rules": rules or list(DEFAULT_LEARNED_PATTERNS["distilled_rules"]),
        "last_distilled_count": int(data.get("last_distilled_count", 0) or 0),
    }


def save_learned_patterns(data: dict):
    save_json_file(LEARNED_PATTERNS_FILE, data)


def load_episodes(limit: int | None = 100) -> list[dict]:
    ensure_memory_files()
    rows = []
    with open(EPISODIC_MEMORY_FILE, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows[-limit:] if limit is not None else rows


def count_episodes() -> int:
    return len(load_episodes(limit=None))


def is_fallback_episode(ep: dict) -> bool:
    if ep.get("type") == "feedback":
        return False
    if ep.get("is_fallback"):
        return True
    slug = str(ep.get("short_name", "")).strip()
    if not slug:
        return False
    fallback_label = slug.replace("_", " ").title()
    return (
        str(ep.get("summary", "")).strip() == fallback_label
        and str(ep.get("title", "")).strip() == f"{fallback_label} #shorts"
    )


def append_episode(entry: dict):
    ensure_memory_files()
    with open(EPISODIC_MEMORY_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def find_client_secret() -> str:
    exact = os.path.join(BASE_DIR, "client_secret.json")
    if os.path.exists(exact):
        return exact
    matches = sorted(glob.glob(os.path.join(BASE_DIR, "client_secret*.json")))
    if matches:
        return matches[0]
    raise FileNotFoundError(f"No client_secret JSON found in {BASE_DIR}")


def get_youtube_credentials() -> Credentials:
    secret_path = find_client_secret()
    creds = None
    if os.path.exists(TOKEN_FILE):
        try:
            creds = Credentials.from_authorized_user_file(TOKEN_FILE, YOUTUBE_SCOPES)
        except Exception:
            creds = None

    if not creds or not creds.valid:
        refreshed = False
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                refreshed = True
            except Exception:
                refreshed = False

        if not refreshed:
            flow = InstalledAppFlow.from_client_secrets_file(
                secret_path,
                YOUTUBE_SCOPES,
                redirect_uri="http://localhost",
            )
            auth_url, _ = flow.authorization_url(prompt="consent", access_type="offline")
            print("\n1. Ctrl+Click this URL to authorize in your browser:\n" + auth_url)
            redirect_response = input(
                "\n2. Paste the FULL redirect URL from your browser address bar here:\n> "
            ).strip()
            os.environ["OAUTHLIB_INSECURE_TRANSPORT"] = "1"
            flow.fetch_token(authorization_response=redirect_response)
            creds = flow.credentials

        with open(TOKEN_FILE, "w", encoding="utf-8") as f:
            f.write(creds.to_json())
    return creds


def is_cache_fresh(path: str, ttl_sec: int) -> bool:
    return os.path.exists(path) and (time.time() - os.path.getmtime(path)) < ttl_sec


def parse_iso8601_duration(duration_str: str) -> int:
    """Parse an ISO-8601 YouTube duration (e.g. PT1M12S) into seconds."""
    m = re.match(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?$", (duration_str or "").strip())
    if not m:
        return 0
    hours = int(m.group(1) or 0)
    mins = int(m.group(2) or 0)
    secs = int(m.group(3) or 0)
    return hours * 3600 + mins * 60 + secs


def sync_channel_analytics(force: bool = False) -> dict:
    if not force and is_cache_fresh(ANALYTICS_CACHE_FILE, ANALYTICS_CACHE_TTL_SEC):
        cached = load_json_file(ANALYTICS_CACHE_FILE)
        if cached:
            log_step("ANALYTICS", "Using cached channel_analytics.json.")
            return cached

    creds = get_youtube_credentials()
    yt = build("youtube", "v3", credentials=creds)

    ch_res = yt.channels().list(part="snippet,statistics,contentDetails", mine=True).execute()
    items = ch_res.get("items") or []
    if not items:
        return {"error": "No YouTube channel found for authorized account."}

    channel = items[0]
    uploads_playlist = channel["contentDetails"]["relatedPlaylists"]["uploads"]

    video_ids = []
    next_page = None
    while len(video_ids) < 200:
        pl_res = yt.playlistItems().list(
            part="contentDetails",
            playlistId=uploads_playlist,
            maxResults=50,
            pageToken=next_page,
        ).execute()
        for item in pl_res.get("items") or []:
            vid = item.get("contentDetails", {}).get("videoId")
            if vid:
                video_ids.append(vid)
        next_page = pl_res.get("nextPageToken")
        if not next_page:
            break

    videos_map = {}
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        v_res = yt.videos().list(part="snippet,statistics,status", id=",".join(batch)).execute()
        for v in v_res.get("items") or []:
            stats = v.get("statistics") or {}
            snip = v.get("snippet") or {}
            status = v.get("status") or {}
            videos_map[v["id"]] = {
                "video_id": v["id"],
                "title": snip.get("title", ""),
                "published_at": snip.get("publishedAt", ""),
                "privacy": status.get("privacyStatus", ""),
                "tags": (snip.get("tags") or [])[:12],
                "views": int(stats.get("viewCount", 0)),
                "likes": int(stats.get("likeCount", 0)),
                "comments": int(stats.get("commentCount", 0)),
            }

    analytics_status = "ok"
    try:
        yt_analytics = build("youtubeAnalytics", "v2", credentials=creds)
        end_dt = datetime.now(timezone.utc).date()
        start_dt = end_dt - timedelta(days=90)
        report = yt_analytics.reports().query(
            ids="channel==MINE",
            startDate=start_dt.isoformat(),
            endDate=end_dt.isoformat(),
            metrics="views,estimatedMinutesWatched,averageViewDuration,averageViewPercentage,subscribersGained",
            dimensions="video",
            sort="-views",
            maxResults=200,
        ).execute()
        for row in report.get("rows") or []:
            vid_id = row[0]
            if vid_id in videos_map:
                videos_map[vid_id]["analytics_90d"] = {
                    "views": row[1],
                    "watch_minutes": round(float(row[2]), 2),
                    "avg_view_sec": round(float(row[3]), 1),
                    "avg_view_pct": round(float(row[4]), 1),
                    "subs_gained": int(row[5]),
                }
    except Exception as e:
        analytics_status = f"skipped ({e})"

    public_videos = [v for v in videos_map.values() if v.get("privacy") == "public"]
    public_videos.sort(key=lambda x: x.get("views", 0), reverse=True)

    summary = {
        "synced_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "channel_id": channel.get("id", ""),
        "channel_title": channel.get("snippet", {}).get("title", "@twisthub123"),
        "channel_stats": channel.get("statistics", {}),
        "analytics_api_status": analytics_status,
        "top_performing_videos": public_videos[:8],
        "lower_performing_videos": public_videos[-4:] if len(public_videos) > 8 else [],
    }
    save_json_file(ANALYTICS_CACHE_FILE, summary)
    log_step("ANALYTICS", f"Synced {len(public_videos)} public videos (API: {analytics_status}).")
    return summary


def sync_competitor_trends(
    force: bool = False,
    queued_count: int = 0,
    own_channel_id: str = "",
) -> dict:
    """Fetch top Hindi/Hinglish relatable comedy Shorts and distill viral hook patterns."""
    cached = load_json_file(COMPETITOR_TRENDS_FILE)

    if not force:
        if queued_count >= COMPETITOR_AUTO_REFRESH_MAX_QUEUE:
            log_step(
                "COMPETITORS",
                f"Queue={queued_count} (>=5), skipping API search to protect upload quota.",
            )
            return cached
        if cached and is_cache_fresh(COMPETITOR_TRENDS_FILE, COMPETITOR_CACHE_TTL_SEC):
            count = len(cached.get("top_competitor_videos") or [])
            log_step("COMPETITORS", f"Using cached competitor_trends.json ({count} viral Shorts).")
            return cached

    log_step("COMPETITORS", "Querying YouTube Data API for viral Hindi/Hinglish comedy Shorts...")
    creds = get_youtube_credentials()
    yt = build("youtube", "v3", credentials=creds)

    published_after = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")
    queries = (
        {"q": "hindi comedy shorts relatable", "relevanceLanguage": "hi"},
        {"q": "hinglish comedy skit shorts papa dost", "relevanceLanguage": "hi"},
    )

    candidate_ids = []
    seen_ids = set()
    for q_params in queries:
        res = yt.search().list(
            part="id",
            q=q_params["q"],
            type="video",
            videoDuration="short",
            order="viewCount",
            regionCode="IN",
            relevanceLanguage=q_params["relevanceLanguage"],
            publishedAfter=published_after,
            maxResults=25,
        ).execute()
        for item in res.get("items") or []:
            vid_id = item.get("id", {}).get("videoId")
            if vid_id and vid_id not in seen_ids:
                seen_ids.add(vid_id)
                candidate_ids.append(vid_id)

    scored_videos = []
    for i in range(0, len(candidate_ids), 50):
        batch = candidate_ids[i : i + 50]
        v_res = yt.videos().list(part="snippet,statistics,contentDetails", id=",".join(batch)).execute()
        for v in v_res.get("items") or []:
            snip = v.get("snippet") or {}
            if own_channel_id and snip.get("channelId") == own_channel_id:
                continue
            stats = v.get("statistics") or {}
            duration_sec = parse_iso8601_duration(v.get("contentDetails", {}).get("duration", ""))
            if duration_sec <= 0 or duration_sec > 65:
                continue
            views = int(stats.get("viewCount", 0))
            likes = int(stats.get("likeCount", 0))
            comments = int(stats.get("commentCount", 0))
            if views < 1000:
                continue

            like_ratio = likes / max(views, 1)
            viral_score = math.log10(max(views, 10)) * (1.0 + min(like_ratio * 25.0, 2.5))
            scored_videos.append({
                "video_id": v["id"],
                "title": snip.get("title", ""),
                "channel_title": snip.get("channelTitle", ""),
                "duration_sec": duration_sec,
                "views": views,
                "likes": likes,
                "comments": comments,
                "like_to_view_pct": round(like_ratio * 100, 2),
                "viral_score": round(viral_score, 3),
                "tags": (snip.get("tags") or [])[:10],
            })

    scored_videos.sort(key=lambda x: x["viral_score"], reverse=True)
    top_competitors = scored_videos[:15]

    intel = {
        "winning_hook_patterns": [],
        "top_topics": [],
        "title_structures": [],
        "engagement_triggers": [],
    }
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if api_key and top_competitors:
        try:
            client = genai.Client(api_key=api_key)
            prompt = f"""
Analyze these top-performing Indian Hindi/Hinglish comedy Shorts (ranked by views + like-to-view engagement).
Write EVERY string in clean Latin English/Hinglish ONLY (no Devanagari script).

Competitor Shorts:
{json.dumps(top_competitors, indent=2, ensure_ascii=False)}

Extract actionable patterns for YouTube Shorts comedy channel @twisthub123.
Return ONLY valid JSON:
{{
  "winning_hook_patterns": ["5 to 7 concise hook formulas that stop scrolling in first 50 chars"],
  "top_topics": ["5 to 7 relatable Indian comedy themes performing best"],
  "title_structures": ["5 to 7 reusable title templates with <55 char hook + #shorts"],
  "engagement_triggers": ["4 to 5 comment/share triggers used by top performers"]
}}
"""
            parsed, _ = generate_json_with_retry(client, prompt)
            for key in intel:
                intel[key] = [str(x).strip() for x in (parsed.get(key) or []) if str(x).strip()][:7]
        except Exception as e:
            log_step("WARN", f"Gemini pattern extraction skipped: {e}")

    trends = {
        "synced_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "query_count": len(queries),
        "analyzed_shorts_count": len(scored_videos),
        "winning_hook_patterns": intel["winning_hook_patterns"],
        "top_topics": intel["top_topics"],
        "title_structures": intel["title_structures"],
        "engagement_triggers": intel["engagement_triggers"],
        "top_competitor_videos": top_competitors[:10],
    }
    save_json_file(COMPETITOR_TRENDS_FILE, trends)
    log_step(
        "COMPETITORS",
        f"Saved {len(top_competitors)} top Shorts & {len(intel['winning_hook_patterns'])} hook patterns to competitor_trends.json.",
    )
    return trends


def generate_json_with_retry(client: genai.Client, contents) -> tuple[dict, str]:
    """Call Gemini with transient-error retries and flash-lite fallback, returning parsed JSON and model name."""
    resp = None
    last_err = None
    used_model = TEXT_MODELS[0]
    for model_name in TEXT_MODELS:
        for attempt, wait_sec in enumerate((3, 6, 10), start=1):
            try:
                resp = client.models.generate_content(
                    model=model_name,
                    contents=contents,
                    config={"response_mime_type": "application/json"},
                )
                used_model = model_name
                break
            except Exception as e:
                last_err = e
                err_upper = str(e).upper()
                is_transient = any(
                    k in err_upper for k in ("503", "429", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "TIMEOUT")
                )
                if is_transient and "LIMIT: 0" not in err_upper:
                    log_step("GEMINI", f"Busy on {model_name} (try {attempt}/3), waiting {wait_sec}s...")
                    time.sleep(wait_sec)
                else:
                    if model_name != TEXT_MODELS[-1] and is_transient:
                        break
                    raise
        if resp is not None:
            break

    if resp is None:
        raise RuntimeError(f"All retries failed: {last_err}")

    raw = (resp.text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE | re.DOTALL).strip()
    return json.loads(raw), used_model


def distill_memory(force: bool = False):
    style = load_style_bible()
    patterns = load_learned_patterns()
    total_episodes = count_episodes()
    episodes = [ep for ep in load_episodes(limit=40) if not is_fallback_episode(ep)]

    if not force and total_episodes == patterns.get("last_distilled_count", 0):
        return

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not episodes:
        patterns["last_distilled_count"] = total_episodes
        save_learned_patterns(patterns)
        return

    analytics = load_json_file(ANALYTICS_CACHE_FILE)
    competitors = load_json_file(COMPETITOR_TRENDS_FILE)

    try:
        client = genai.Client(api_key=api_key)
        prompt = f"""
You are maintaining long-term growth and metadata rules for YouTube Shorts channel @twisthub123.
Stay strictly aligned with the channel's Hindi/Hinglish relatable comedy identity in the Style Bible (ignore any off-niche test clips).

Channel Style Bible:
{json.dumps(style, indent=2, ensure_ascii=False)}

Top-Performing Channel Videos:
{json.dumps(analytics.get("top_performing_videos", [])[:5], indent=2, ensure_ascii=False)}

Competitor Viral Hook Patterns & Topics:
{json.dumps({k: competitors.get(k, []) for k in ("winning_hook_patterns", "top_topics", "title_structures")}, indent=2, ensure_ascii=False)}

Current Rules:
{json.dumps(patterns.get("distilled_rules", []), indent=2, ensure_ascii=False)}

Recent Video Episodes & Feedback:
{json.dumps(episodes[-20:], indent=2, ensure_ascii=False)}

Distill these into up to 12 sharp, non-repetitive rules so future runs replicate high-view/high-retention comedy hooks and avoid past mistakes.
Return ONLY valid JSON:
{{
  "distilled_rules": ["rule 1", "rule 2"]
}}
"""
        data, _ = generate_json_with_retry(client, prompt)
        new_rules = [str(r).strip() for r in (data.get("distilled_rules") or []) if str(r).strip()][:12]
        if new_rules:
            save_learned_patterns({
                "distilled_rules": new_rules,
                "last_distilled_count": total_episodes,
            })
            log_step("MEMORY", f"Updated learned_patterns.json ({len(new_rules)} rules).")
    except Exception as e:
        log_step("WARN", f"Memory distillation skipped: {e}")


def record_feedback(note: str):
    clean = (note or "").strip()
    if not clean:
        print('Usage: python make_draft.py --note "what went wrong or what to improve"')
        return
    episodes = load_episodes(limit=1)
    target_id = episodes[-1].get("youtube_id") if episodes else None
    append_episode({
        "type": "feedback",
        "target_youtube_id": target_id,
        "feedback": clean,
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    distill_memory(force=True)
    log_step("FEEDBACK", f"Recorded note & updated learned_patterns.json: {clean}")


def pick_queued_videos(limit: int = MAX_BATCH_SIZE) -> tuple[list[str], int]:
    """Return oldest .mp4 files in BASE_DIR up to limit, plus total queued count."""
    all_mp4s = sorted(glob.glob(os.path.join(BASE_DIR, "*.mp4")), key=os.path.getmtime)
    return all_mp4s[:limit], len(all_mp4s)


def to_one_or_two_word_slug(raw_label: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", (raw_label or "").lower())
    stop_words = {"the", "a", "an", "and", "or", "video", "short", "shorts", "clip"}
    filtered = [w for w in words if w not in stop_words]
    if not filtered:
        filtered = words if words else ["twist", "clip"]
    return "_".join(filtered[:2])


def format_shorts_title(raw_title: str, max_len: int = 90) -> str:
    """Trim title at a word boundary within max_len while preserving #shorts at the end."""
    cleaned = re.sub(r"\s+", " ", (raw_title or "")).strip()
    if not cleaned:
        return "Desi Twist Comedy #shorts"

    without_shorts = re.sub(r"\s*#shorts\b", "", cleaned, flags=re.IGNORECASE).strip()
    if not without_shorts:
        without_shorts = "Desi Twist Comedy"

    suffix = " #shorts"
    budget = max_len - len(suffix)
    if budget <= 0:
        return "#shorts"[:max_len]

    if len(without_shorts) > budget:
        trimmed = without_shorts[:budget].rstrip()
        if " " in trimmed:
            trimmed = trimmed.rsplit(" ", 1)[0].rstrip()
        without_shorts = trimmed or without_shorts[:budget]

    return f"{without_shorts}{suffix}".strip()


def sanitize_tags(raw_tags) -> list[str]:
    seen = set()
    cleaned = []
    for t in raw_tags or []:
        tag = str(t).lstrip("#").strip()
        key = tag.lower()
        if tag and key not in seen:
            seen.add(key)
            cleaned.append(tag)
        if len(cleaned) >= 15:
            break
    return cleaned


def evaluate_shorts_rules(meta: dict) -> dict:
    """Check deterministic YouTube Shorts algorithm rules on title, description, tags, and slug."""
    issues = []
    title = (meta.get("title") or "").strip()
    desc = (meta.get("description") or "").strip()
    tags = meta.get("tags") or []
    slug = (meta.get("short_name") or "").strip()

    if len(title) > 90:
        issues.append(f"title length {len(title)} > 90")
    if not re.search(r"#shorts\b", title, flags=re.IGNORECASE):
        issues.append("title missing #shorts")

    hook_part = re.sub(r"\s*#shorts\b", "", title, flags=re.IGNORECASE).strip()
    if len(hook_part) < 15:
        issues.append("title hook too short (<15 chars)")
    if hook_part.startswith("#"):
        issues.append("title starts with hashtag instead of hook")

    hook_55 = hook_part[:55].strip()
    if len(hook_part) > 55:
        # Ensure strong hook content exists in the first 50-55 chars before mobile truncation
        words_55 = re.findall(r"\S+", hook_55)
        if len(words_55) < 3:
            issues.append("weak hook in first 55 chars before mobile truncation")

    hashtags = re.findall(r"#\w+", desc)
    if "#shorts" not in [h.lower() for h in hashtags]:
        issues.append("description missing #shorts")
    if len(hashtags) < 5:
        issues.append(f"description has {len(hashtags)} hashtags (need 5-8)")

    trigger_pattern = r"(\?|comment|batao|bataiye|share|tag\b|dost|kisko|kaun|kya\s+lagta|relatable|agree)"
    if not re.search(trigger_pattern, desc, flags=re.IGNORECASE):
        issues.append("description missing share/comment engagement trigger")

    if len(tags) < 10:
        issues.append(f"only {len(tags)} tags (need 10-15)")

    if not re.match(r"^[a-z0-9]+(?:_[a-z0-9]+)?$", slug):
        issues.append("short_name not 1-2 lowercase snake_case words")

    return {
        "passed": len(issues) == 0,
        "issues": issues,
        "hook_preview_55": hook_55,
        "title_len": len(title),
    }


def select_relevant_episodes(episodes: list[dict], hint_text: str, k: int = 3) -> list[dict]:
    video_eps = [e for e in episodes if e.get("type") != "feedback" and not is_fallback_episode(e)]
    if not video_eps:
        return []
    hint_tokens = set(re.findall(r"[a-z0-9]+", (hint_text or "").lower()))
    scored = []
    for idx, ep in enumerate(video_eps):
        blob = f"{ep.get('short_name', '')} {ep.get('title', '')} {ep.get('summary', '')}".lower()
        ep_tokens = set(re.findall(r"[a-z0-9]+", blob))
        overlap = len(hint_tokens & ep_tokens)
        recency = idx / max(1, len(video_eps))
        scored.append((overlap + recency, ep))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [ep for _, ep in scored[:k]]


def refine_metadata_loop(
    client: genai.Client,
    initial_meta: dict,
    analytics: dict,
    competitors: dict,
    patterns: dict,
    style: dict,
) -> dict:
    """Run up to 3 critique-and-refine passes scoring metadata against Shorts benchmarks."""
    current = dict(initial_meta)
    best_meta = dict(current)
    best_rank = (-1, -1.0)

    top_channel = analytics.get("top_performing_videos", [])[:5]
    comp_slice = {
        "winning_hook_patterns": competitors.get("winning_hook_patterns", [])[:6],
        "top_topics": competitors.get("top_topics", [])[:6],
        "title_structures": competitors.get("title_structures", [])[:6],
        "engagement_triggers": competitors.get("engagement_triggers", [])[:5],
    }

    for iteration in range(1, 4):
        rule_check = evaluate_shorts_rules(current)
        prompt = f"""
You are a strict YouTube Shorts Viral Growth Editor for @twisthub123.
Evaluate and refine the candidate metadata against Shorts algorithm rules and real benchmark data.

Video Plot Summary (DO NOT SPOIL THE ENDING TWIST in title or description):
{current.get("summary", "")}

Style Bible:
{json.dumps(style, indent=2, ensure_ascii=False)}

Channel Top Performers:
{json.dumps(top_channel, indent=2, ensure_ascii=False)}

Competitor Viral Intelligence:
{json.dumps(comp_slice, indent=2, ensure_ascii=False)}

Distilled Learned Rules:
{json.dumps(patterns.get("distilled_rules", []), indent=2, ensure_ascii=False)}

Deterministic Rule Check on Current Candidate:
{json.dumps(rule_check, indent=2, ensure_ascii=False)}

Current Candidate Metadata:
{json.dumps({
    "title": current.get("title"),
    "description": current.get("description"),
    "tags": current.get("tags"),
    "thumbnail_text": current.get("thumbnail_text", ""),
}, indent=2, ensure_ascii=False)}

Enforce ALL Shorts rules:
1. Hook MUST land inside the first 50-55 chars before mobile truncation (put #shorts ONLY at the end).
2. Use relatable desi conflict, "X vs Y", quoted dialogue, or curiosity-gap framing; ZERO ending spoiler.
3. Title trimmed cleanly under 90 chars total including #shorts.
4. Description: 4-5 concise Hinglish/Hindi lines + explicit share/comment engagement trigger + 5-8 hashtags ending with #shorts.
5. Tags: 10-15 specific Hindi/Hinglish/English tags matching characters & comedy situation.
6. Write "critique" in Latin English/Hinglish ONLY (no Devanagari).

Return ONLY valid JSON:
{{
  "hook_first_55_score": 1-10,
  "curiosity_no_spoiler_score": 1-10,
  "engagement_trigger_score": 1-10,
  "tags_seo_score": 1-10,
  "overall_score": 1-10,
  "passed": true/false,
  "critique": "short 1-line Latin English/Hinglish critique",
  "refined": {{
    "title": "improved title <= 90 chars ending with #shorts",
    "description": "improved description with share/comment CTA and 5-8 hashtags",
    "tags": ["10 to 15 tags"],
    "thumbnail_text": "0 to 3 bold words max for 9:16 thumbnail"
  }}
}}
"""
        try:
            res, _ = generate_json_with_retry(client, prompt)
        except Exception as e:
            log_step("WARN", f"Refinement pass {iteration}/3 skipped ({e}); keeping best metadata.")
            break

        score = float(res.get("overall_score", 0) or 0)
        critique = str(res.get("critique", "")).strip()
        passed_flag = bool(res.get("passed"))

        current_rank = (1 if rule_check["passed"] else 0, score)
        if current_rank > best_rank:
            best_rank = current_rank
            best_meta = dict(current)
            best_meta["refinement_score"] = round(score, 1)

        log_step(
            "REFINE",
            f"Iter {iteration}/3 | score={score:.1f}/10 | rules_ok={rule_check['passed']} | {critique}",
        )

        refined = res.get("refined") or {}
        next_candidate = dict(current)
        if refined.get("title"):
            next_candidate["title"] = format_shorts_title(refined["title"], max_len=90)
        if refined.get("description"):
            next_candidate["description"] = str(refined["description"]).strip()[:4900]
        if refined.get("tags"):
            next_candidate["tags"] = sanitize_tags(refined["tags"]) or current["tags"]
        if "thumbnail_text" in refined:
            words = str(refined.get("thumbnail_text") or "").strip().split()
            next_candidate["thumbnail_text"] = " ".join(words[:3])

        next_check = evaluate_shorts_rules(next_candidate)
        next_rank = (1 if next_check["passed"] else 0, score)
        if next_rank >= best_rank:
            best_rank = next_rank
            best_meta = dict(next_candidate)
            best_meta["refinement_score"] = round(score, 1)

        current = next_candidate
        if passed_flag and score >= 8.5 and next_check["passed"]:
            break

    best_meta.setdefault("refinement_score", round(max(best_rank[1], 0.0), 1))
    best_meta["thumbnail_prompt"] = build_thumbnail_prompt(best_meta)
    return best_meta


def build_thumbnail_prompt(meta: dict) -> str:
    """Build a detailed 9:16 Indian comedy thumbnail prompt for Nano Banana / Gemini Image."""
    slug = meta.get("short_name") or "short_clip"
    peak_moment = (meta.get("peak_moment") or meta.get("summary") or slug.replace("_", " ")).strip()
    hook_words = " ".join(str(meta.get("thumbnail_text") or "").strip().split()[:3])
    prompt = (
        f"Vertical 9:16 high-CTR YouTube Shorts thumbnail illustrating this peak Indian comedy scene: {peak_moment}. "
        "Exaggerated expressive facial emotion, tight close-up framing for mobile readability, "
        "vivid high-contrast studio rim lighting, clean uncluttered background, rich saturated colors."
    )
    if hook_words:
        prompt += f' Include giant bold high-contrast text "{hook_words}" (max 3 words, zero extra clutter).'
    else:
        prompt += " Zero text clutter; let the facial expressions and comedy props carry the curiosity hook."
    return prompt


def analyze_video_with_gemini(
    mp4_path: str,
    analytics: dict,
    competitors: dict,
    allow_fallback: bool = False,
) -> dict:
    style = load_style_bible()
    patterns = load_learned_patterns()
    all_episodes = load_episodes(limit=50)

    raw_base = os.path.splitext(os.path.basename(mp4_path))[0]
    fallback_slug = to_one_or_two_word_slug(raw_base)
    fallback_label = fallback_slug.replace("_", " ").title()
    fallback = {
        "short_name": fallback_slug,
        "summary": fallback_label,
        "title": format_shorts_title(fallback_label, max_len=90),
        "description": f"{fallback_label}\n\nKya aapko bhi aisa lagta hai? Comment mein batao aur dost ko share karo!\n\n#shorts #comedy #hindicomedy #relatable #twisthub",
        "tags": [
            "shorts",
            "comedy",
            "twisthub",
            "hindi comedy",
            "hinglish comedy",
            "relatable comedy",
            "desi comedy",
            "funny shorts",
            "viral shorts",
            fallback_slug.replace("_", " "),
        ],
        "peak_moment": f"Expressive Indian comedy reaction scene for {fallback_label}",
        "thumbnail_text": "",
        "thumbnail_prompt": "",
        "refinement_score": 0.0,
        "is_fallback": True,
    }
    fallback["thumbnail_prompt"] = build_thumbnail_prompt(fallback)

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        if allow_fallback:
            log_step("FALLBACK", "GEMINI_API_KEY missing; using filename metadata (--allow-fallback).")
            return fallback
        raise RuntimeError("GEMINI_API_KEY is missing/empty. Local video was NOT uploaded or moved.")

    relevant_eps = select_relevant_episodes(all_episodes, raw_base, k=3)
    recent_feedback = [e.get("feedback") for e in all_episodes if e.get("type") == "feedback"][-8:]
    top_videos = analytics.get("top_performing_videos", [])[:5]
    low_videos = analytics.get("lower_performing_videos", [])[:3]

    client = genai.Client(api_key=api_key)
    uploaded_file = None
    try:
        log_step("ANALYZE", f"Uploading {os.path.basename(mp4_path)} to Gemini...")
        uploaded_file = client.files.upload(file=mp4_path)
        poll_start = time.time()
        max_wait_sec = 120
        while True:
            state_str = str(getattr(uploaded_file, "state", "") or "").upper()
            if "FAILED" in state_str:
                raise RuntimeError(f"Gemini file processing failed (state: {state_str}).")
            if "PROCESSING" not in state_str:
                break
            if time.time() - poll_start > max_wait_sec:
                raise TimeoutError(f"Gemini file processing timed out after {max_wait_sec}s.")
            time.sleep(2)
            uploaded_file = client.files.get(name=uploaded_file.name)

        prompt = f"""
Watch this entire video from start to finish and understand the characters, dialogue, twist, punchline, and peak emotional/comedy frame.

Style Bible:
{json.dumps(style, indent=2, ensure_ascii=False)}

Real @twisthub123 Top-Performing Videos:
{json.dumps(top_videos, indent=2, ensure_ascii=False)}

Lower-Performing Videos (Avoid weak hooks):
{json.dumps(low_videos, indent=2, ensure_ascii=False)}

Competitor Viral Intelligence (Top Hindi/Hinglish Comedy Shorts):
{json.dumps({
    "winning_hook_patterns": competitors.get("winning_hook_patterns", [])[:6],
    "top_topics": competitors.get("top_topics", [])[:6],
    "title_structures": competitors.get("title_structures", [])[:6],
    "engagement_triggers": competitors.get("engagement_triggers", [])[:5],
}, indent=2, ensure_ascii=False)}

Distilled Rules From Past Runs:
{json.dumps(patterns.get("distilled_rules", []), indent=2, ensure_ascii=False)}

Recent Feedback / Corrections:
{json.dumps(recent_feedback, indent=2, ensure_ascii=False)}

Relevant Past Video Examples:
{json.dumps(relevant_eps, indent=2, ensure_ascii=False)}

Enforce YouTube Shorts algorithm rules:
- Put the core hook in the first 50-55 chars (relatable desi conflict / "X vs Y" / curiosity-gap framing), zero ending spoiler, clean trim < 90 chars ending with #shorts.
- Description: 4-5 concise lines + share/comment engagement trigger + 5-8 relevant hashtags ending with #shorts.
- Provide peak_moment in English describing the single most expressive visual comedy moment for a 9:16 thumbnail.

Return ONLY valid JSON:
{{
  "short_name": "1 or 2 English words max summarizing the core twist (snake_case)",
  "summary": "2 sentences in Latin English/Hinglish describing the full plot and ending twist",
  "title": "punchy Hindi/Hinglish Shorts title (< 90 chars) with hook in first 50-55 chars and #shorts at end",
  "description": "4-5 line engaging description with share/comment CTA and 5-8 hashtags including #shorts",
  "tags": ["10 to 15 specific Hindi/Hinglish and English tags"],
  "peak_moment": "vivid English visual description of the peak emotional/comedy moment (characters, face expression, pose, setting, props)",
  "thumbnail_text": "0 to 3 bold uppercase Hinglish/English words max (or empty string)",
  "thumbnail_prompt": "detailed 9:16 vertical thumbnail prompt describing peak facial expression, Indian comedy scene, high-contrast lighting, clean framing, and max 2-3 bold hook words"
}}
"""
        data, used_model = generate_json_with_retry(client, [uploaded_file, prompt])

        slug = to_one_or_two_word_slug(data.get("short_name") or "")
        tags = sanitize_tags(data.get("tags")) or fallback["tags"]
        thumb_words = str(data.get("thumbnail_text") or "").strip().split()
        initial_meta = {
            "short_name": slug,
            "summary": (data.get("summary") or fallback["summary"]).strip(),
            "title": format_shorts_title(data.get("title") or fallback["title"], max_len=90),
            "description": (data.get("description") or fallback["description"]).strip()[:4900],
            "tags": tags,
            "peak_moment": (data.get("peak_moment") or fallback["peak_moment"]).strip(),
            "thumbnail_text": " ".join(thumb_words[:3]),
            "is_fallback": False,
        }
        initial_meta["thumbnail_prompt"] = (
            str(data.get("thumbnail_prompt") or "").strip() or build_thumbnail_prompt(initial_meta)
        )
        log_step("ANALYZE", f"Watched video via {used_model}; slug={slug}")

        refined_meta = refine_metadata_loop(client, initial_meta, analytics, competitors, patterns, style)
        if data.get("thumbnail_prompt") and not refined_meta.get("thumbnail_text"):
            refined_meta["thumbnail_prompt"] = str(data["thumbnail_prompt"]).strip()
        return refined_meta
    except Exception as e:
        if allow_fallback:
            log_step("FALLBACK", f"Gemini failed ({e}); using filename metadata (--allow-fallback).")
            return fallback
        raise RuntimeError(f"Gemini video analysis failed ({e}). Local video was NOT uploaded or moved.") from e
    finally:
        if uploaded_file and getattr(uploaded_file, "name", None):
            try:
                client.files.delete(name=uploaded_file.name)
            except Exception:
                pass


def is_verified_png(path: str) -> tuple[bool, str]:
    """Verify that path exists, is a valid PNG file, and fits YouTube's 2 MB thumbnail limit."""
    if not os.path.exists(path):
        return False, "file missing"
    size_bytes = os.path.getsize(path)
    if size_bytes <= 0:
        return False, "empty file"
    if size_bytes > MAX_THUMBNAIL_BYTES:
        return False, f"exceeds 2 MB limit ({round(size_bytes / 1024, 1)} KB)"
    with open(path, "rb") as f:
        header = f.read(8)
    if header != b"\x89PNG\r\n\x1a\n":
        return False, "not a valid PNG image"
    return True, "ok"


def find_local_thumbnail(slug: str) -> dict | None:
    """Return verified local AI thumbnail metadata if thumbnails/<slug>_thumb.png exists and is valid."""
    if not slug:
        return None
    candidate = os.path.join(THUMBNAILS_DIR, f"{slug}_thumb.png")
    ok, reason = is_verified_png(candidate)
    if not ok:
        if os.path.exists(candidate):
            log_step("WARN", f"Local thumbnail {os.path.basename(candidate)} rejected ({reason}).")
        return None
    size_bytes = os.path.getsize(candidate)
    return {
        "path": candidate,
        "score": None,
        "attempts": 0,
        "critique": "local verified AI thumbnail",
        "mime_type": "image/png",
        "size_bytes": size_bytes,
        "size_kb": round(size_bytes / 1024, 1),
        "source": "local",
    }


def load_pending_batch() -> list[dict]:
    data = load_json_file(PENDING_BATCH_FILE)
    items = data.get("items")
    return items if isinstance(items, list) else []


def save_pending_batch(items: list[dict]):
    save_json_file(
        PENDING_BATCH_FILE,
        {
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "count": len(items),
            "items": items,
        },
    )


def find_cached_pending_entry(pending_items: list[dict], mp4_path: str) -> dict | None:
    """Match a queued .mp4 to pending_batch.json by filename and file size."""
    fname = os.path.basename(mp4_path)
    fsize = os.path.getsize(mp4_path)
    for item in pending_items:
        if item.get("original_file") != fname:
            continue
        cached_size = item.get("file_size")
        if cached_size is None or int(cached_size) == fsize:
            return item
    return None


def remove_pending_entry(original_file: str, file_size: int | None = None):
    items = load_pending_batch()
    remaining = [
        item
        for item in items
        if not (
            item.get("original_file") == original_file
            and (file_size is None or item.get("file_size") is None or int(item.get("file_size")) == file_size)
        )
    ]
    if len(remaining) != len(items):
        save_pending_batch(remaining)


def generate_and_critique_thumbnail(meta: dict) -> dict | None:
    """Use verified local AI thumbnail if present, else generate 9:16 AI PNG with gemini-2.5-flash-image."""
    slug = meta.get("short_name") or "short_clip"
    local_thumb = find_local_thumbnail(slug)
    if local_thumb:
        log_step(
            "THUMB",
            f"Using verified AI thumbnail {os.path.basename(local_thumb['path'])} ({local_thumb['size_kb']} KB).",
        )
        return local_thumb

    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        log_step("ERR", "GEMINI_API_KEY missing; cannot generate AI thumbnail.")
        return None

    client = genai.Client(api_key=api_key)
    peak_moment = meta.get("peak_moment") or meta.get("summary") or slug.replace("_", " ")
    base_visual = (meta.get("thumbnail_prompt") or "").strip() or build_thumbnail_prompt(meta)

    adjustment = ""
    best = None  # (score, img_bytes, mime_type, critique, attempts_used)

    for attempt in range(1, 4):
        prompt = base_visual if not adjustment else f"{base_visual} Visual adjustments: {adjustment}"
        try:
            img_resp = client.models.generate_content(
                model=IMAGE_MODEL,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_modalities=["IMAGE"],
                    image_config=types.ImageConfig(aspect_ratio="9:16"),
                ),
            )
        except Exception as e:
            err_upper = str(e).upper()
            if "LIMIT: 0" in err_upper or ("429" in err_upper and "FREE_TIER" in err_upper):
                log_step("THUMB", "Image model quota unavailable (Free Tier limit: 0); skipping thumbnail.")
                return None
            log_step("WARN", f"Thumbnail generation attempt {attempt}/3 failed: {e}")
            continue

        img_parts = [
            p for cand in (getattr(img_resp, "candidates", None) or [])
            for p in (getattr(getattr(cand, "content", None), "parts", None) or [])
            if getattr(p, "inline_data", None) and getattr(p.inline_data, "data", None)
        ]
        if not img_parts:
            log_step("WARN", f"Thumbnail attempt {attempt}/3 returned no image bytes.")
            continue

        inline = img_parts[0].inline_data
        img_bytes = inline.data
        mime_type = getattr(inline, "mime_type", None) or "image/png"
        if not img_bytes.startswith(b"\x89PNG\r\n\x1a\n") or len(img_bytes) > MAX_THUMBNAIL_BYTES:
            log_step(
                "WARN",
                f"Thumbnail attempt {attempt}/3 rejected (mime={mime_type}, bytes={len(img_bytes)}; must be PNG <= 2 MB).",
            )
            continue

        vision_prompt = f"""
Inspect this generated 9:16 YouTube Shorts thumbnail for the video:
Title: {meta.get("title", "")}
Peak Moment: {peak_moment}

Score it strictly (1-10) on:
1. mobile_readability (clear subject & zero small clutter at phone-screen size)
2. curiosity_hook (stops scrolling instantly without spoiling punchline)
3. visual_contrast (vivid colors, expressive faces, separation from background)

Write critique and adjustment_prompt in Latin English/Hinglish ONLY (no Devanagari).
Return ONLY valid JSON:
{{
  "mobile_readability": 1-10,
  "curiosity_hook": 1-10,
  "visual_contrast": 1-10,
  "overall_score": 1-10,
  "critique": "concise 1-line evaluation",
  "adjustment_prompt": "concrete visual parameters to improve if score < 8"
}}
"""
        try:
            image_part = types.Part.from_bytes(data=img_bytes, mime_type=mime_type)
            eval_data, _ = generate_json_with_retry(client, [image_part, vision_prompt])
            score = float(eval_data.get("overall_score", 0) or 0)
            critique = str(eval_data.get("critique", "")).strip()
            adjustment = str(eval_data.get("adjustment_prompt", "")).strip()
        except Exception as e:
            score = 7.0
            critique = f"vision check fallback ({e})"
            adjustment = "Tighter facial close-up, higher saturation contrast, cleaner background."

        log_step("THUMB", f"Attempt {attempt}/3 | score={score:.1f}/10 | {critique}")

        if best is None or score > best[0]:
            best = (score, img_bytes, mime_type, critique, attempt)

        if score >= 8.0:
            break

    if best is None:
        return None

    best_score, best_bytes, best_mime, best_critique, best_attempt = best
    os.makedirs(THUMBNAILS_DIR, exist_ok=True)
    thumb_path = os.path.join(THUMBNAILS_DIR, f"{slug}_thumb.png")
    with open(thumb_path, "wb") as f:
        f.write(best_bytes)

    ok, reason = is_verified_png(thumb_path)
    if not ok:
        log_step("ERR", f"Generated thumbnail {os.path.basename(thumb_path)} failed verification ({reason}).")
        return None

    size_kb = round(len(best_bytes) / 1024, 1)
    log_step("THUMB", f"Selected {os.path.basename(thumb_path)} ({size_kb} KB, score={best_score:.1f}/10).")
    return {
        "path": thumb_path,
        "score": round(best_score, 1),
        "attempts": best_attempt,
        "critique": best_critique,
        "mime_type": "image/png",
        "size_bytes": len(best_bytes),
        "size_kb": size_kb,
        "source": "gemini-2.5-flash-image",
    }


def get_unique_dest_path(dest_dir: str, filename: str) -> str:
    stem, ext = os.path.splitext(filename)
    candidate = os.path.join(dest_dir, filename)
    counter = 2
    while os.path.exists(candidate):
        candidate = os.path.join(dest_dir, f"{stem}_{counter}{ext}")
        counter += 1
    return candidate


def rename_to_unique_slug(mp4_path: str, slug: str) -> str:
    candidate = os.path.join(BASE_DIR, f"{slug}.mp4")
    if os.path.abspath(candidate) == os.path.abspath(mp4_path):
        return mp4_path
    dest = get_unique_dest_path(BASE_DIR, f"{slug}.mp4")
    os.rename(mp4_path, dest)
    return dest


def move_to_uploaded(mp4_path: str) -> str:
    os.makedirs(UPLOADED_DIR, exist_ok=True)
    dest = get_unique_dest_path(UPLOADED_DIR, os.path.basename(mp4_path))
    shutil.move(mp4_path, dest)
    return dest


def upload_private_draft(yt, mp4_path: str, meta: dict) -> str:
    body = {
        "snippet": {
            "title": meta["title"],
            "description": meta["description"],
            "tags": meta["tags"],
            "categoryId": "23",
        },
        "status": {
            "privacyStatus": "private",
            "selfDeclaredMadeForKids": False,
        },
    }
    media = MediaFileUpload(mp4_path, chunksize=-1, resumable=True, mimetype="video/mp4")
    res = yt.videos().insert(part="snippet,status", body=body, media_body=media).execute()
    vid_id = res.get("id")
    if not vid_id:
        raise RuntimeError("Upload completed without a YouTube video ID.")
    return vid_id


def wait_for_video_processing(yt, video_id: str, timeout_sec: int = 180, poll_interval: int = 5) -> str:
    """Poll videos.list(part='processingDetails') until processingStatus == 'succeeded'."""
    start = time.time()
    last_status = None
    while True:
        res = yt.videos().list(part="processingDetails", id=video_id).execute()
        items = res.get("items") or []
        proc = items[0].get("processingDetails", {}) if items else {}
        status = str(proc.get("processingStatus") or "unknown").lower()

        if status != last_status:
            log_step("PROCESS", f"Video {video_id} processingStatus={status}")
            last_status = status

        if status == "succeeded":
            return status
        if status in ("failed", "terminated"):
            raise RuntimeError(f"YouTube processing {status} for {video_id}.")
        if time.time() - start >= timeout_sec:
            raise TimeoutError(f"Timed out waiting for processingDetails on {video_id} (last={status}).")
        time.sleep(poll_interval)


def attach_thumbnail(yt, video_id: str, thumb_info: dict) -> bool:
    thumb_path = thumb_info.get("path", "")
    ok, reason = is_verified_png(thumb_path)
    if not ok:
        raise RuntimeError(f"Thumbnail {os.path.basename(thumb_path) or '<missing>'} invalid ({reason}).")

    media = MediaFileUpload(thumb_path, mimetype="image/png", resumable=False)
    yt.thumbnails().set(videoId=video_id, media_body=media).execute()
    log_step("THUMB", f"Attached {os.path.basename(thumb_path)} to {video_id} ({thumb_info['size_kb']} KB).")
    return True


def parse_args():
    parser = argparse.ArgumentParser(
        description="Weekly Shorts batch processor: competitor intel, metadata refinement, 9:16 thumbnail, private draft upload."
    )
    parser.add_argument("--note", nargs="+", help="Record feedback so future runs learn from it")
    parser.add_argument("--sync", action="store_true", help="Force refresh channel_analytics.json and learned_patterns.json")
    parser.add_argument("--sync-competitors", action="store_true", help="Force refresh competitor_trends.json from YouTube Data API")
    parser.add_argument("--dry-run", action="store_true", help="Analyze, refine metadata, and preview thumbnails without renaming/uploading/moving")
    parser.add_argument("--keep", action="store_true", help="Keep renamed local .mp4 in TwistHub_Local instead of moving to uploaded/")
    parser.add_argument("--allow-fallback", action="store_true", help="Allow filename fallback upload if Gemini analysis fails")
    return parser.parse_args()


def process_single_video(
    mp4_path: str,
    idx: int,
    total_in_batch: int,
    analytics: dict,
    competitors: dict,
    yt_service,
    args,
    pending_items: list[dict],
) -> tuple[bool, dict | None]:
    original_name = os.path.basename(mp4_path)
    original_size = os.path.getsize(mp4_path)
    log_step("VIDEO", f"[{idx}/{total_in_batch}] Processing {original_name}")

    cached_entry = None if args.dry_run else find_cached_pending_entry(pending_items, mp4_path)
    if cached_entry:
        meta = dict(cached_entry)
        log_step(
            "CACHE",
            f"Reusing pending_batch.json metadata for {original_name} (slug={meta.get('short_name')}).",
        )
    else:
        try:
            meta = analyze_video_with_gemini(
                mp4_path,
                analytics,
                competitors,
                allow_fallback=args.allow_fallback,
            )
        except RuntimeError as err:
            log_step("ERR", str(err))
            return False, None

    if args.dry_run:
        staged_entry = {
            "original_file": original_name,
            "file_size": original_size,
            "short_name": meta["short_name"],
            "summary": meta["summary"],
            "title": meta["title"],
            "description": meta["description"],
            "tags": meta["tags"],
            "peak_moment": meta.get("peak_moment", ""),
            "thumbnail_text": meta.get("thumbnail_text", ""),
            "thumbnail_prompt": meta.get("thumbnail_prompt") or build_thumbnail_prompt(meta),
            "refinement_score": meta.get("refinement_score", 0.0),
            "is_fallback": meta.get("is_fallback", False),
            "staged_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        local_thumb = find_local_thumbnail(meta["short_name"])
        log_step(
            "DRY-RUN",
            f"Original={original_name} -> Slug={meta['short_name']}.mp4 | Refine={meta.get('refinement_score', 0)}/10",
        )
        log_step("DRY-RUN", f"Title ({len(meta['title'])}c): {meta['title']}")
        log_step("DRY-RUN", f"Desc: {meta['description'].replace(chr(10), ' | ')}")
        log_step("DRY-RUN", f"Tags ({len(meta['tags'])}): {', '.join(meta['tags'])}")
        if local_thumb:
            log_step("DRY-RUN", f"Thumbnail: local {os.path.basename(local_thumb['path'])} ({local_thumb['size_kb']} KB)")
        else:
            log_step("DRY-RUN", f"Thumbnail prompt staged for Nano Banana: thumbnails/{meta['short_name']}_thumb.png")
        return True, staged_entry

    thumb_info = generate_and_critique_thumbnail(meta)
    expected_thumb = f"thumbnails/{meta['short_name']}_thumb.png"
    if not thumb_info or not is_verified_png(thumb_info.get("path", ""))[0]:
        log_step(
            "ERR",
            f"Missing verified AI thumbnail at {expected_thumb} (<= 2 MB); aborting upload for {original_name}. Run the 4-Variant AI Thumbnail Lab first.",
        )
        return False, None

    renamed_video = rename_to_unique_slug(mp4_path, meta["short_name"])
    renamed_name = os.path.basename(renamed_video)
    log_step("UPLOAD", f"Uploading {renamed_name} as PRIVATE DRAFT | Title ({len(meta['title'])}c): {meta['title']}")

    try:
        vid_id = upload_private_draft(yt_service, renamed_video, meta)
    except HttpError as err:
        if os.path.abspath(renamed_video) != os.path.abspath(mp4_path) and not os.path.exists(mp4_path):
            os.rename(renamed_video, mp4_path)
        if is_youtube_quota_error(err):
            raise YouTubeQuotaError(f"YouTube quota/upload limit hit ({err}).") from err
        log_step("ERR", f"Upload failed for {original_name}: {err}")
        return False, None

    log_step("UPLOAD", f"Draft uploaded (ID: {vid_id}). Waiting for YouTube processing...")

    thumb_attached = False
    try:
        wait_for_video_processing(yt_service, vid_id)
        thumb_attached = attach_thumbnail(yt_service, vid_id, thumb_info)
    except (HttpError, Exception) as e:
        if is_youtube_quota_error(e):
            log_step("WARN", f"Thumbnail quota hit for {vid_id}; draft uploaded without thumbnail.")
        else:
            log_step("WARN", f"Thumbnail attachment skipped for {vid_id}: {e}")

    if args.keep:
        final_location = renamed_video
        action_msg = f"kept {renamed_name}"
    else:
        final_location = move_to_uploaded(renamed_video)
        action_msg = f"moved to uploaded/{os.path.basename(final_location)}"

    remove_pending_entry(original_name, original_size)

    append_episode({
        "type": "video_draft",
        "original_file": original_name,
        "renamed_file": renamed_name,
        "short_name": meta["short_name"],
        "summary": meta["summary"],
        "title": meta["title"],
        "tags": meta["tags"],
        "refinement_score": meta.get("refinement_score"),
        "thumbnail_path": os.path.relpath(thumb_info["path"], BASE_DIR) if thumb_info else None,
        "thumbnail_score": thumb_info["score"] if thumb_info else None,
        "thumbnail_attached": thumb_attached,
        "moved_to": os.path.relpath(final_location, BASE_DIR),
        "is_fallback": meta["is_fallback"],
        "youtube_id": vid_id,
        "privacy": "private",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
    })

    log_step("DONE", f"ID={vid_id} | {action_msg} | thumb_attached={thumb_attached}")
    return True, None


if __name__ == "__main__":
    ensure_memory_files()
    args = parse_args()

    if args.note is not None:
        record_feedback(" ".join(args.note))
        sys.exit(0)

    if args.sync:
        analytics = sync_channel_analytics(force=True)
        distill_memory(force=True)
        sys.exit(0)

    if args.sync_competitors:
        analytics = load_json_file(ANALYTICS_CACHE_FILE)
        sync_competitor_trends(
            force=True,
            queued_count=0,
            own_channel_id=analytics.get("channel_id", ""),
        )
        distill_memory(force=True)
        sys.exit(0)

    batch_videos, total_queued = pick_queued_videos(limit=MAX_BATCH_SIZE)
    analytics = sync_channel_analytics(force=False)
    competitors = sync_competitor_trends(
        force=False,
        queued_count=total_queued,
        own_channel_id=analytics.get("channel_id", ""),
    )

    if not batch_videos:
        log_step("QUEUE", f"No .mp4 files found in TwistHub_Local. Drop up to {MAX_BATCH_SIZE} videos and run again.")
        sys.exit(0)

    if total_queued > MAX_BATCH_SIZE:
        log_step(
            "BATCH",
            f"Found {total_queued} .mp4 files; capping batch at {len(batch_videos)} (MAX_BATCH_SIZE={MAX_BATCH_SIZE}).",
        )
    else:
        log_step("BATCH", f"Queued {len(batch_videos)} .mp4 file(s) for {'DRY-RUN' if args.dry_run else 'UPLOAD'}.")

    yt_service = None
    pending_items = []
    if not args.dry_run:
        yt_service = build("youtube", "v3", credentials=get_youtube_credentials())
        pending_items = load_pending_batch()

    succeeded = 0
    failed = 0
    staged_items = []
    quota_stopped = False

    for idx, mp4_path in enumerate(batch_videos, start=1):
        try:
            ok, staged = process_single_video(
                mp4_path=mp4_path,
                idx=idx,
                total_in_batch=len(batch_videos),
                analytics=analytics,
                competitors=competitors,
                yt_service=yt_service,
                args=args,
                pending_items=pending_items,
            )
        except YouTubeQuotaError as qerr:
            log_step("QUOTA", f"{qerr} Stopping remaining uploads; leftover .mp4 files untouched.")
            quota_stopped = True
            break

        if ok:
            succeeded += 1
            if staged is not None:
                staged_items.append(staged)
        else:
            failed += 1

    if args.dry_run and staged_items:
        save_pending_batch(staged_items)
        log_step("STAGED", f"Saved {len(staged_items)} item(s) with thumbnail prompts into pending_batch.json.")

    if not args.dry_run and succeeded > 0:
        distill_memory(force=False)

    log_step(
        "SUMMARY",
        f"Processed {succeeded}/{len(batch_videos)} video(s) cleanly (failed={failed}, quota_stopped={quota_stopped}).",
    )
    if failed > 0 or quota_stopped:
        sys.exit(1)
