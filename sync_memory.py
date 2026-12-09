import hashlib
import json
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOG_FILE = ROOT / "conversation_log.md"
LTM_FILE = ROOT / "long_term_memory.md"
STATE_FILE = ROOT / ".memory_sync_state.json"
AGY_DIR = Path.home() / ".gemini" / "antigravity-cli"


def load_state():
  if STATE_FILE.exists():
    try:
      return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
      pass
  return {"synced_hashes": []}


def extract_messages(obj, out):
  if isinstance(obj, dict):
    role = obj.get("role") or obj.get("author") or obj.get("sender")
    text = obj.get("text") or obj.get("content") or obj.get("message")
    if isinstance(text, list):
      parts = [
          p.get("text", "")
          for p in text
          if isinstance(p, dict) and p.get("text")
      ]
      text = " ".join(parts).strip()
    if (
        role in ("user", "human", "model", "assistant", "agy")
        and isinstance(text, str)
        and text.strip()
    ):
      clean = " ".join(text.strip().split())
      if len(clean) > 1 and not clean.startswith("{"):
        label = "User" if role in ("user", "human") else "Jarvis"
        out.append((label, clean))
    for v in obj.values():
      extract_messages(v, out)
  elif isinstance(obj, list):
    for item in obj:
      extract_messages(item, out)


def sync():
  if not AGY_DIR.exists():
    return
  candidates = [
      p
      for p in AGY_DIR.rglob("*")
      if p.is_file()
      and p.suffix in (".json", ".jsonl")
      and p.name != "settings.json"
  ]
  if not candidates:
    return
  latest = max(candidates, key=lambda p: p.stat().st_mtime)
  raw = latest.read_text(encoding="utf-8", errors="ignore")
  messages = []
  if latest.suffix == ".jsonl":
    for line in raw.splitlines():
      if line.strip():
        try:
          extract_messages(json.loads(line), messages)
        except Exception:
          pass
  else:
    try:
      extract_messages(json.loads(raw), messages)
    except Exception:
      pass
  if not messages:
    return
  digest = hashlib.sha256(
      json.dumps(messages[-40:]).encode("utf-8")
  ).hexdigest()[:16]
  state = load_state()
  if digest in state["synced_hashes"]:
    return
  now = datetime.now()
  header = f"\n## {now.strftime('%Y-%m-%d')} | Session Ended {now.strftime('%I:%M %p')}\n"
  lines = [header]
  for speaker, msg in messages[-30:]:
    lines.append(f"- **{speaker}:** {msg[:600]}")
  lines.append("")
  with LOG_FILE.open("a", encoding="utf-8") as f:
    f.write("\n".join(lines))
  if not LTM_FILE.exists():
    LTM_FILE.write_text(
        "# Long-Term Memory (Cross-Day Index)\n\n", encoding="utf-8"
    )
  state["synced_hashes"] = (state["synced_hashes"] + [digest])[-100:]
  STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


if __name__ == "__main__":
  sync()