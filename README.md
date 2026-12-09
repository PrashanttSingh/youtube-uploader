# YouTube Uploader & Jarvis Shorts Assistant

An automated Python CLI and AI assistant workspace for batch-processing vertical YouTube Shorts (`.mp4`), generating 9:16 AI thumbnails, refining Shorts metadata with channel analytics & competitor intelligence, and uploading **Private** drafts via the YouTube Data API v3.

Optionally pairs with **VS Code + Antigravity CLI (`agy`)** for a voice-driven Jarvis assistant with persistent cross-day local memory (`sync_memory.py`).

---

## How It Works

```mermaid
flowchart LR
    A["1. Drop .mp4 clips\n(up to 10/batch)"] --> B["2. Analyze & Stage\nmake_draft.py --dry-run\n(3x Gemini metadata loop)"]
    B --> C["3. 9:16 AI Thumbnail\nthumbnails/&lt;slug&gt;_thumb.png\n(&lt;= 2 MB PNG)"]
    C --> D["4. Upload Private Draft\nmake_draft.py\n(videos.insert)"]
    D --> E["5. Poll Processing &\nAttach Thumbnail\n(thumbnails.set)"]
    E --> F["6. Archive locally\nMove .mp4 to uploaded/\nLog to video_memory.jsonl"]
```

### Key Capabilities
- **AI Video Analysis & 3x Metadata Refinement:** Uses `gemini-2.5-flash` (with `channel_analytics.json`, `competitor_trends.json`, and `learned_patterns.json`) to generate Shorts-optimized titles (`<= 90` chars with `#shorts`), descriptions, tags, and `snake_case` slugs.
- **Verified 9:16 Thumbnail Pipeline:** Uses a pre-generated PNG at `thumbnails/<slug>_thumb.png` (or falls back to `gemini-2.5-flash-image` with Gemini Vision self-critique—zero frame extraction), polls `processingDetails`, and attaches via `thumbnails.set`.
- **Safe Private Draft Uploads & Quota Protection:** Uploads as `privacyStatus: "private"` (`categoryId: "23"`, `selfDeclaredMadeForKids: False`), stops cleanly on YouTube quota limits, and moves finished `.mp4` files to `uploaded/`.
- **Optional Jarvis Voice & Memory Setup:** Includes `.vscode/tasks.json`, `.vscode/start_agy.ps1`, `sync_memory.py`, and `GEMINI.TEMPLATE.md` so anyone forking the repo can run their own local AI assistant.

---

## Prerequisites & Subscription Disclaimer

### Required Tools & Accounts
- **Python 3.10+** (Windows PowerShell examples below; works cross-platform with minor path adjustments)
- **Google Account & YouTube Channel**
- **Google AI Studio Account** (for `GEMINI_API_KEY`)
- **Google Cloud Console Project** (for YouTube OAuth `client_secret_*.json`)
- **Optional (for Voice / Jarvis Assistant):** [Antigravity CLI (`agy`)](https://antigravity.google) and **Visual Studio Code**

> [!IMPORTANT]
> **Gemini Plan Disclaimer:** You can run this project and use the Antigravity assistant **without any paid subscription** on the free tier. However, the free tier has a tight weekly quota and hits limits quickly during repeated video analysis, AI image generation, or long assistant sessions. A **Gemini Pro (Google AI Pro)** subscription is **recommended** for higher limits, 5-hour rolling quota refreshes, and reliable built-in thumbnail generation.

---

## Step-by-Step Setup

### 1. Fork, Clone & Install Dependencies

1. **Fork** this repository on GitHub (optional) and clone it locally:
   ```powershell
   git clone https://github.com/PrashanttSingh/youtube-uploader.git
   cd youtube-uploader
   ```
2. Create and activate a Python virtual environment, then install the required packages:
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   pip install google-genai google-api-python-client google-auth-oauthlib
   ```

---

### 2. Get Your Gemini API Key (`GEMINI_API_KEY`)

`make_draft.py` requires `GEMINI_API_KEY` to analyze `.mp4` clips, run the 3x metadata refinement loop, and distill `learned_patterns.json`.

1. Go to [Google AI Studio](https://aistudio.google.com/) and generate an API key.
2. Set it in your PowerShell session (or permanently in Windows Environment Variables):
   ```powershell
   $env:GEMINI_API_KEY = "your_gemini_api_key_here"
   ```

---

### 3. Configure Google Cloud Console & YouTube API (`client_secret_*.json`)

1. Open [Google Cloud Console](https://console.cloud.google.com/) and create a new project.
2. Go to **APIs & Services -> Library** and enable both:
   - **YouTube Data API v3**
   - **YouTube Analytics API**
3. Go to **APIs & Services -> OAuth consent screen**, choose **External**, fill in basic app info, and add your YouTube Google account under **Test users**.
4. Go to **APIs & Services -> Credentials -> Create Credentials -> OAuth client ID**, select **Desktop app**, download the JSON file, and place it in the project root (keep the `client_secret_*.json` or `client_secret.json` name—it is already gitignored).

![Google Cloud Console: YouTube OAuth Setup](docs/images/gcloud-oauth-setup.jpg)

---

### 4. Personalize Local Rules & Channel Style

1. Copy the blank template [GEMINI.TEMPLATE.md](GEMINI.TEMPLATE.md) to `GEMINI.md` (already in `.gitignore` so your private rules never push to GitHub):
   ```powershell
   Copy-Item GEMINI.TEMPLATE.md GEMINI.md
   ```
2. Add your own assistant instructions, workflow rules, or persona notes inside `GEMINI.md`.
3. Open [style_bible.json](style_bible.json) and update `channel`, `format`, `tone`, and naming/title rules for your own YouTube channel.

---

### 5. Authorize YouTube OAuth (First-Run Token)

Run a sync pass to authorize your channel once and generate `yt_token.json` (gitignored):

```powershell
.\.venv\Scripts\python.exe make_draft.py --sync
```

1. Copy/Ctrl+Click the Google OAuth URL printed in the terminal.
2. Sign in with your Test User account and approve the requested scopes (`youtube.upload`, `youtube.readonly`, `yt-analytics.readonly`).
3. Your browser will redirect to `http://localhost/?code=...` (an empty localhost page is normal). Copy the **entire URL** from the browser address bar and paste it back into the terminal prompt.

![First-Run YouTube Authorization Flow](docs/images/oauth-redirect-flow.jpg)

---

## Usage

### Option A: Standard Shorts Batch Workflow (`make_draft.py`)

Drop up to **10** `.mp4` files into the project root folder, then run:

| Goal | Command |
| :--- | :--- |
| **Analyze & stage metadata** (`pending_batch.json`, no upload) | `.\.venv\Scripts\python.exe make_draft.py --dry-run` |
| **Upload queued `.mp4` drafts + attach thumbnails** | `.\.venv\Scripts\python.exe make_draft.py` |
| **Keep `.mp4` files in root** instead of moving to `uploaded/` | `.\.venv\Scripts\python.exe make_draft.py --keep` |
| **Refresh channel analytics & distilled rules** | `.\.venv\Scripts\python.exe make_draft.py --sync` |
| **Refresh competitor viral trends** | `.\.venv\Scripts\python.exe make_draft.py --sync-competitors` |
| **Allow filename fallback** if Gemini video analysis fails | `.\.venv\Scripts\python.exe make_draft.py --allow-fallback` |
| **Log feedback** for future runs to learn from | `.\.venv\Scripts\python.exe make_draft.py --note "<feedback>"` |

> [!TIP]
> If you pre-generate your own 9:16 PNG thumbnail (`<= 2 MB`) at `thumbnails/<slug>_thumb.png` before running `make_draft.py`, the script automatically verifies and uploads it without calling `gemini-2.5-flash-image`.

### Option B: VS Code + Antigravity Voice & Memory Launcher

If you open this project folder in **VS Code**, [`.vscode/tasks.json`](.vscode/tasks.json) triggers [`.vscode/start_agy.ps1`](.vscode/start_agy.ps1) on `folderOpen`:
- Launches `agy` and activates `/voice live` with a time-of-day greeting.
- Prompts the assistant to read local `long_term_memory.md` and `conversation_log.md`.
- Automatically runs [`sync_memory.py`](sync_memory.py) on exit to archive session context locally (both memory files are gitignored).

---

## Project Structure

```text
youtube-uploader/
├── make_draft.py              # Core Shorts analyzer, metadata refiner, and YouTube uploader
├── style_bible.json           # Channel identity, tone, title, and naming rules
├── sync_memory.py             # Cross-day Antigravity CLI session logger
├── GEMINI.TEMPLATE.md         # Blank starter template (copy to local GEMINI.md)
├── PRIVACY.md                 # OAuth & local usage privacy policy
├── .vscode/
│   ├── tasks.json             # Auto-run launcher task on VS Code folder open
│   └── start_agy.ps1          # Launches agy + /voice live + sync_memory.py
├── docs/images/               # Visual setup diagrams for onboarding
└── .gitignore                 # Excludes secrets, tokens, .mp4s, thumbnails, and local logs
```

For API data handling details, see [PRIVACY.md](PRIVACY.md).

---

## Support the Project

Built by **Prashant Singh** ([@PrashanttSingh](https://github.com/PrashanttSingh)).

If this automation workflow or assistant setup helped you save time or build your own tool:
- **Star this repository** on GitHub so more developers can discover it.
- **Fork it** to customize your own YouTube workflow or AI assistant.
- **Follow [@PrashanttSingh](https://github.com/PrashanttSingh)** for future tools and updates.
