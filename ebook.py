import streamlit as st
import os
import re
import json
import time
import threading
import base64
import requests
import chardet
from opencc import OpenCC

# --- PAGE CONFIGURATION ---
st.set_page_config(
    page_title="Hongguo Reader | 紅果私人書屋",
    page_icon="📖",
    layout="wide",
    initial_sidebar_state="expanded"
)

# --- DIRECTORY & FILE SETUP ---
BOOKS_DIR = "books"
PROGRESS_FILE = "progress.json"
os.makedirs(BOOKS_DIR, exist_ok=True)

THEME_OPTIONS = [
    "夜間深黑 (Dark)",
    "日間純白 (Day)",
    "紅果護眼綠 (Green)",
    "溫潤羊皮紙 (Sepia)"
]

# --- GITHUB CLOUD SYNC HELPERS ---
def get_github_config():
    """Retrieve GitHub credentials from Streamlit Secrets if configured."""
    try:
        token = st.secrets.get("GITHUB_TOKEN", "")
        repo = st.secrets.get("GITHUB_REPO", "")
        branch = st.secrets.get("GITHUB_BRANCH", "main")
        if token and repo:
            return {"token": token, "repo": repo, "branch": branch}
    except Exception:
        pass
    return None

def github_push_file_with_cfg(cfg, file_path, content_bytes, commit_message):
    """Push a file to GitHub using a pre-fetched config dict (thread-safe)."""
    if not cfg:
        return False, "Local Mode"

    url = f"https://api.github.com/repos/{cfg['repo']}/contents/{file_path}"
    headers = {
        "Authorization": f"token {cfg['token']}",
        "Accept": "application/vnd.github.v3+json"
    }

    try:
        r = requests.get(url, headers=headers, params={"ref": cfg["branch"]}, timeout=10)
        sha = r.json().get("sha") if r.status_code == 200 else None

        encoded_content = base64.b64encode(content_bytes).decode("utf-8")
        payload = {
            "message": commit_message,
            "content": encoded_content,
            "branch": cfg["branch"]
        }
        if sha:
            payload["sha"] = sha

        put_resp = requests.put(url, headers=headers, json=payload, timeout=10)
        if put_resp.status_code in (200, 201):
            return True, "Synced"
        return False, f"Sync error: {put_resp.status_code}"
    except Exception as exc:
        return False, f"Sync error: {exc}"

def github_push_file(file_path, content_bytes, commit_message):
    """Push a local file (book or progress.json) directly to GitHub repo."""
    return github_push_file_with_cfg(get_github_config(), file_path, content_bytes, commit_message)

def github_pull_progress():
    """Fetch the latest progress.json from GitHub on initial session boot."""
    cfg = get_github_config()
    if not cfg:
        return None
    url = f"https://api.github.com/repos/{cfg['repo']}/contents/{PROGRESS_FILE}"
    headers = {
        "Authorization": f"token {cfg['token']}",
        "Accept": "application/vnd.github.v3+json"
    }
    r = requests.get(url, headers=headers, params={"ref": cfg["branch"]})
    if r.status_code == 200:
        try:
            content = base64.b64decode(r.json()["content"]).decode("utf-8")
            data = json.loads(content)
            with open(PROGRESS_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            return data
        except Exception:
            pass
    return None

def github_sync_books_list():
    """Download any books stored in the GitHub repo's books/ folder that aren't local yet."""
    cfg = get_github_config()
    if not cfg:
        return
    url = f"https://api.github.com/repos/{cfg['repo']}/contents/{BOOKS_DIR}"
    headers = {
        "Authorization": f"token {cfg['token']}",
        "Accept": "application/vnd.github.v3+json"
    }
    r = requests.get(url, headers=headers, params={"ref": cfg["branch"]})
    if r.status_code == 200 and isinstance(r.json(), list):
        for item in r.json():
            fname = item.get("name", "")
            if fname.endswith(".txt"):
                local_path = os.path.join(BOOKS_DIR, fname)
                if not os.path.exists(local_path):
                    dl_url = item.get("download_url")
                    if dl_url:
                        book_resp = requests.get(dl_url)
                        if book_resp.status_code == 200:
                            with open(local_path, "wb") as f:
                                f.write(book_resp.content)

# --- PROGRESS & BOOKMARK MANAGEMENT ---
def load_progress():
    if "cloud_pulled" not in st.session_state:
        st.session_state.cloud_pulled = True
        github_sync_books_list()
        cloud_data = github_pull_progress()
        if cloud_data:
            return cloud_data

    if os.path.exists(PROGRESS_FILE):
        try:
            with open(PROGRESS_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}

def ensure_book_entry(db, book_name):
    entry = db.get(book_name)
    if not isinstance(entry, dict):
        entry = {"chapter_idx": 0, "scroll_pct": 0.0, "bookmarks": []}
        db[book_name] = entry
    entry.setdefault("chapter_idx", 0)
    entry.setdefault("scroll_pct", 0.0)
    if not isinstance(entry.get("bookmarks"), list):
        entry["bookmarks"] = []
    return entry

def save_progress(progress_data, sync_cloud=True, background=False):
    raw_bytes = json.dumps(progress_data, ensure_ascii=False, indent=2).encode("utf-8")
    with open(PROGRESS_FILE, "wb") as f:
        f.write(raw_bytes)
    if sync_cloud:
        cfg = get_github_config()
        if background and cfg:
            threading.Thread(
                target=github_push_file_with_cfg,
                args=(cfg, PROGRESS_FILE, raw_bytes, "Auto-sync reading progress"),
                daemon=True,
            ).start()
            return True, "Syncing"
        return github_push_file_with_cfg(cfg, PROGRESS_FILE, raw_bytes, "Auto-sync reading progress")
    return True, "Saved locally"

# --- TEXT DECODING & CHAPTER PARSING ---
def decode_txt_bytes(raw_bytes):
    """Automatically detect UTF-8, GB18030/GBK, Big5, or UTF-16 encodings."""
    for enc in ["utf-8", "utf-8-sig", "gb18030", "big5", "utf-16"]:
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    detected = chardet.detect(raw_bytes)
    encoding = detected.get("encoding") or "utf-8"
    return raw_bytes.decode(encoding, errors="replace")

@st.cache_data(show_spinner=False)
def parse_novel_chapters(book_name, convert_to_trad=False):
    path = os.path.join(BOOKS_DIR, book_name)
    if not os.path.exists(path):
        return [("Empty", "Book file not found.")]

    with open(path, "rb") as f:
        raw_bytes = f.read()

    text = decode_txt_bytes(raw_bytes)
    if convert_to_trad:
        cc = OpenCC("s2hk")
        text = cc.convert(text)

    pattern = re.compile(
        r"(?m)^[ \t　]*(?:第[0-9零一二三四五六七八九十百千万萬千兩]+[章節回卷集部篇]|Chapter\s+\d+|CHAPTER\s+\d+|【第.+?章】).*$"
    )
    matches = list(pattern.finditer(text))

    chapters = []
    if not matches:
        chunk_size = 4500
        for idx, i in enumerate(range(0, len(text), chunk_size)):
            chapters.append((f"Part {idx + 1}", text[i:i + chunk_size]))
        return chapters

    if matches[0].start() > 100:
        prologue = text[:matches[0].start()].strip()
        if prologue:
            chapters.append(("序章 / Prologue", prologue))

    for i, m in enumerate(matches):
        title = m.group(0).strip()
        start_pos = m.end()
        end_pos = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start_pos:end_pos].strip()
        chapters.append((title, body))

    return chapters

# --- CUSTOM V2 COMPONENTS (BIDIRECTIONAL, SINGLE-FILE) ---
SIDEBAR_ACTIONS_HTML = """
<div class="actions-wrap">
    <button id="sync-page-btn" type="button" class="action-btn primary">💾 儲存目前頁面並同步</button>
    <button id="add-bm-btn" type="button" class="action-btn secondary">🔖 加入書籤</button>
</div>
"""

SIDEBAR_ACTIONS_CSS = """
:host {
    display: block;
    width: 100%;
    font-family: var(--st-font, -apple-system, BlinkMacSystemFont, "PingFang HK", "Microsoft JhengHei", sans-serif);
}
.actions-wrap {
    display: flex;
    flex-direction: column;
    gap: 8px;
    width: 100%;
    padding: 2px 0;
}
.action-btn {
    width: 100%;
    min-height: 38px;
    padding: 0.45rem 0.75rem;
    border-radius: var(--st-base-radius, 0.5rem);
    font-family: inherit;
    font-size: 0.9rem;
    font-weight: 500;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    gap: 6px;
    transition: opacity 0.15s ease, transform 0.1s ease, border-color 0.15s ease, color 0.15s ease;
    box-sizing: border-box;
    user-select: none;
}
.action-btn:active {
    transform: scale(0.98);
}
.action-btn.primary {
    background-color: var(--st-primary-color, #ff4b4b);
    color: #ffffff;
    border: 1px solid var(--st-primary-color, #ff4b4b);
}
.action-btn.primary:hover {
    opacity: 0.9;
}
.action-btn.secondary {
    background-color: var(--st-secondary-background-color, rgba(128, 128, 128, 0.12));
    color: var(--st-text-color, inherit);
    border: 1px solid rgba(128, 128, 128, 0.35);
}
.action-btn.secondary:hover {
    border-color: var(--st-primary-color, #ff4b4b);
    color: var(--st-primary-color, #ff4b4b);
}
"""

SIDEBAR_ACTIONS_JS = """
export default function(component) {
    const { data, parentElement, setTriggerValue } = component;
    const syncBtn = parentElement.querySelector("#sync-page-btn");
    const bmBtn = parentElement.querySelector("#add-bm-btn");

    const buildPayload = (actionType) => {
        const fallback = (data && data.fallback) || {};
        const live = window.__hongguoReaderState;
        const useLive = live && live.book === fallback.book && live.chapter_idx === fallback.chapter_idx;
        const src = useLive ? live : fallback;
        return {
            type: actionType,
            book: fallback.book,
            chapter_idx: fallback.chapter_idx,
            chapter_title: src.chapter_title || fallback.chapter_title || "",
            scroll_pct: typeof src.scroll_pct === "number" ? Number(src.scroll_pct.toFixed(1)) : 0.0,
            speed: typeof src.speed === "number" ? src.speed : fallback.speed,
            font_size: typeof src.font_size === "number" ? src.font_size : fallback.font_size,
            brightness: typeof src.brightness === "number" ? src.brightness : fallback.brightness,
            theme_idx: typeof src.theme_idx === "number" ? src.theme_idx : fallback.theme_idx,
            snippet: src.snippet || "",
            ts: Date.now()
        };
    };

    const onSyncClick = () => {
        setTriggerValue("action", buildPayload("sync"));
    };

    const onBookmarkClick = () => {
        setTriggerValue("action", buildPayload("bookmark"));
    };

    syncBtn.addEventListener("click", onSyncClick);
    bmBtn.addEventListener("click", onBookmarkClick);

    return () => {
        syncBtn.removeEventListener("click", onSyncClick);
        bmBtn.removeEventListener("click", onBookmarkClick);
    };
}
"""

READER_HTML = """
<div id="reader-shell" class="theme-dark">
    <div id="brightness-overlay"></div>
    <div id="tap-toast">⏸ 已暫停滾動</div>

    <div id="top-bar">
        <div class="ctrl-group">
            <button id="scroll-toggle-btn" type="button" class="btn">▶️ 自動滾動</button>
            <div class="stepper-group" title="滾動速度">
                <span class="ctrl-icon">🚀</span>
                <button type="button" class="step-btn" id="speed-minus" aria-label="減慢滾動速度">−</button>
                <input type="range" id="speed-slider" min="1" max="100" value="28">
                <button type="button" class="step-btn" id="speed-plus" aria-label="加快滾動速度">+</button>
                <span id="speed-val" class="ctrl-val">28</span>
            </div>
        </div>

        <div class="ctrl-group">
            <div class="stepper-group" title="字體大小">
                <span class="ctrl-icon">🔠</span>
                <button type="button" class="step-btn" id="font-minus" aria-label="縮小字體">−</button>
                <input type="range" id="font-slider" min="16" max="42" value="24">
                <button type="button" class="step-btn" id="font-plus" aria-label="放大字體">+</button>
                <span id="font-val" class="ctrl-val">24px</span>
            </div>

            <div class="stepper-group" title="螢幕亮度">
                <span class="ctrl-icon">🔆</span>
                <button type="button" class="step-btn" id="bright-minus" aria-label="降低亮度">−</button>
                <input type="range" id="bright-slider" min="20" max="100" value="90">
                <button type="button" class="step-btn" id="bright-plus" aria-label="提高亮度">+</button>
                <span id="bright-val" class="ctrl-val">90%</span>
            </div>
        </div>

        <div class="ctrl-group">
            <button id="theme-btn" type="button" class="btn secondary">🎨 主題</button>
            <button id="tts-btn" type="button" class="btn secondary">🎧 朗讀</button>
        </div>
    </div>

    <div id="reader-viewport">
        <div id="chapter-title"></div>
        <div id="paragraphs-container"></div>
        <div id="chapter-end-note">— 本章完結 · 自動滾動將無縫續讀下一章 —</div>
    </div>

    <div id="bottom-ribbon">
        <span>💡 輕觸螢幕任意位置或按 Space 鍵即可「暫停 / 繼續」滾動</span>
        <span id="progress-indicator">本章進度: 0.0%</span>
    </div>
</div>
"""

READER_CSS = """
:host {
    display: block;
    width: 100%;
}
* {
    box-sizing: border-box;
    -webkit-tap-highlight-color: transparent;
}
#reader-shell {
    --bg-color: #121212;
    --text-color: #cfcfcf;
    --accent-color: #ff6b4a;
    --bar-bg: rgba(26, 26, 28, 0.96);
    --highlight-bg: rgba(255, 107, 74, 0.25);

    position: relative;
    width: 100%;
    height: calc(100vh - 3.2rem);
    min-height: 500px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    border-radius: 10px;
    background-color: var(--bg-color);
    color: var(--text-color);
    font-family: -apple-system, BlinkMacSystemFont, "PingFang HK", "Microsoft JhengHei", "Noto Sans TC", sans-serif;
    transition: background-color 0.25s ease, color 0.25s ease;
}
#reader-shell.theme-day {
    --bg-color: #f8f9fa;
    --text-color: #212529;
    --accent-color: #d9480f;
    --bar-bg: rgba(255, 255, 255, 0.96);
    --highlight-bg: rgba(255, 193, 7, 0.35);
}
#reader-shell.theme-green {
    --bg-color: #cce8cf;
    --text-color: #1b3320;
    --accent-color: #2b8a3e;
    --bar-bg: rgba(220, 242, 222, 0.96);
    --highlight-bg: rgba(43, 138, 62, 0.22);
}
#reader-shell.theme-sepia {
    --bg-color: #f4ecd8;
    --text-color: #3c2f2f;
    --accent-color: #b05b3b;
    --bar-bg: rgba(248, 241, 224, 0.96);
    --highlight-bg: rgba(176, 91, 59, 0.22);
}
#reader-shell.theme-dark {
    --bg-color: #121212;
    --text-color: #cfcfcf;
    --accent-color: #ff6b4a;
    --bar-bg: rgba(26, 26, 28, 0.96);
    --highlight-bg: rgba(255, 107, 74, 0.25);
}

#brightness-overlay {
    position: absolute;
    inset: 0;
    background: #000;
    opacity: 0.1;
    pointer-events: none;
    z-index: 900;
    transition: opacity 0.1s ease;
}

#top-bar {
    flex-shrink: 0;
    background: var(--bar-bg);
    backdrop-filter: blur(10px);
    padding: 10px 14px;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 8px 12px;
    border-bottom: 1px solid rgba(128, 128, 128, 0.22);
    z-index: 800;
    font-size: 13px;
}

.ctrl-group {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
}

.stepper-group {
    display: inline-flex;
    align-items: center;
    gap: 5px;
    background: rgba(128, 128, 128, 0.12);
    padding: 3px 8px;
    border-radius: 20px;
}

.ctrl-icon {
    font-size: 14px;
    line-height: 1;
}

.ctrl-val {
    min-width: 34px;
    text-align: right;
    font-size: 12px;
    font-weight: 600;
    font-variant-numeric: tabular-nums;
    opacity: 0.92;
}

.step-btn {
    width: 26px;
    height: 26px;
    padding: 0;
    border-radius: 50%;
    border: 1px solid rgba(128, 128, 128, 0.35);
    background: rgba(128, 128, 128, 0.18);
    color: var(--text-color);
    font-size: 16px;
    font-weight: 700;
    line-height: 1;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    justify-content: center;
    user-select: none;
    transition: background-color 0.15s ease, color 0.15s ease, transform 0.1s ease;
}
.step-btn:hover {
    background: var(--accent-color);
    color: #fff;
    border-color: var(--accent-color);
}
.step-btn:active {
    transform: scale(0.9);
}

.btn {
    background: var(--accent-color);
    color: #fff;
    border: none;
    border-radius: 20px;
    padding: 6px 14px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
    display: inline-flex;
    align-items: center;
    gap: 5px;
    box-shadow: 0 2px 6px rgba(0, 0, 0, 0.18);
    user-select: none;
}
.btn.secondary {
    background: rgba(128, 128, 128, 0.22);
    color: var(--text-color);
    box-shadow: none;
}
.btn:active {
    transform: scale(0.96);
}

input[type=range] {
    width: 72px;
    accent-color: var(--accent-color);
    cursor: pointer;
    margin: 0;
}

#reader-viewport {
    flex: 1;
    min-height: 0;
    overflow-y: auto;
    padding: 28px 12% 160px 12%;
    scroll-behavior: auto;
    cursor: pointer;
    user-select: none;
}

@media (max-width: 768px) {
    #reader-viewport {
        padding: 22px 6% 160px 6%;
    }
    input[type=range] {
        width: 58px;
    }
}

#chapter-title {
    font-size: 1.45em;
    font-weight: 700;
    margin-bottom: 1.2em;
    color: var(--accent-color);
    border-bottom: 1px solid rgba(128, 128, 128, 0.2);
    padding-bottom: 0.5em;
}

p.novel-para {
    font-size: 24px;
    line-height: 1.85;
    margin: 0 0 1.15em 0;
    text-indent: 2em;
    letter-spacing: 0.03em;
    border-radius: 6px;
    padding: 2px 4px;
    transition: background-color 0.2s;
}

p.novel-para.speaking-active {
    background-color: var(--highlight-bg);
}

#chapter-end-note {
    text-align: center;
    padding: 40px 0;
    opacity: 0.72;
    font-size: 14px;
    cursor: pointer;
}
#chapter-end-note:hover {
    opacity: 1;
    color: var(--accent-color);
}

#tap-toast {
    position: absolute;
    top: 50%;
    left: 50%;
    transform: translate(-50%, -50%);
    background: rgba(0, 0, 0, 0.78);
    color: #fff;
    padding: 14px 26px;
    border-radius: 30px;
    font-size: 16px;
    font-weight: 600;
    pointer-events: none;
    opacity: 0;
    transition: opacity 0.25s ease;
    z-index: 950;
}

#bottom-ribbon {
    flex-shrink: 0;
    background: var(--bar-bg);
    padding: 6px 18px;
    font-size: 12px;
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 10px;
    border-top: 1px solid rgba(128, 128, 128, 0.18);
    z-index: 800;
    opacity: 0.92;
}
"""

READER_JS = """
export default function(component) {
    const { data, parentElement, setTriggerValue } = component;
    const themes = ["theme-dark", "theme-day", "theme-green", "theme-sepia"];

    const shell = parentElement.querySelector("#reader-shell");
    if (!shell) return;

    if (!shell.__readerCtrl) {
        const viewport = shell.querySelector("#reader-viewport");
        const titleEl = shell.querySelector("#chapter-title");
        const container = shell.querySelector("#paragraphs-container");
        const endNoteEl = shell.querySelector("#chapter-end-note");
        const scrollBtn = shell.querySelector("#scroll-toggle-btn");
        const themeBtn = shell.querySelector("#theme-btn");
        const ttsBtn = shell.querySelector("#tts-btn");
        const toast = shell.querySelector("#tap-toast");
        const progLabel = shell.querySelector("#progress-indicator");
        const brightOverlay = shell.querySelector("#brightness-overlay");

        const speedSlider = shell.querySelector("#speed-slider");
        const speedVal = shell.querySelector("#speed-val");
        const fontSlider = shell.querySelector("#font-slider");
        const fontVal = shell.querySelector("#font-val");
        const brightSlider = shell.querySelector("#bright-slider");
        const brightVal = shell.querySelector("#bright-val");

        const ctrl = {
            book: "",
            chapterIdx: 0,
            chapterTitle: "",
            chapterKey: null,
            hasNextChapter: false,
            advancingChapterKey: null,
            chapterLoadedAt: performance.now(),
            jumpId: null,
            prefSig: null,
            paragraphs: [],
            scrollSpeed: 28,
            fontSize: 24,
            brightness: 90,
            themeIdx: 0,
            ttsRate: 1.1,
            scrollPct: 0.0,
            isScrolling: false,
            pixelAccumulator: 0,
            lastFrameTime: null,
            rafId: null,
            isSpeaking: false,
            toastTimer: null,
            touchStartY: 0,
            touchStartX: 0,
            isDraggingTouch: false,
            synth: window.speechSynthesis || null,
            setTriggerValue: null,
        };

        const publishLiveState = () => {
            const firstIdx = findFirstVisibleParagraph();
            const rawSnippet = ctrl.paragraphs[firstIdx] || "";
            const snippet = rawSnippet.slice(0, 28);
            window.__hongguoReaderState = {
                book: ctrl.book,
                chapter_idx: ctrl.chapterIdx,
                chapter_title: ctrl.chapterTitle,
                scroll_pct: ctrl.scrollPct,
                speed: ctrl.scrollSpeed,
                font_size: ctrl.fontSize,
                brightness: ctrl.brightness,
                theme_idx: ctrl.themeIdx,
                snippet: snippet,
            };
        };

        const showToast = (msg) => {
            toast.textContent = msg;
            toast.style.opacity = "1";
            clearTimeout(ctrl.toastTimer);
            ctrl.toastTimer = setTimeout(() => {
                toast.style.opacity = "0";
            }, 950);
        };

        const findFirstVisibleParagraph = () => {
            const viewTop = viewport.scrollTop + 40;
            for (let i = 0; i < ctrl.paragraphs.length; i++) {
                const el = container.children[i];
                if (el && (el.offsetTop + el.offsetHeight) > viewTop) {
                    return i;
                }
            }
            return 0;
        };

        const updateProgress = () => {
            const maxScroll = viewport.scrollHeight - viewport.clientHeight;
            if (maxScroll > 0) {
                const pct = Math.min(100, Math.max(0, (viewport.scrollTop / maxScroll) * 100));
                ctrl.scrollPct = Number(pct.toFixed(1));
            } else {
                ctrl.scrollPct = 0.0;
            }
            progLabel.textContent = "本章進度: " + ctrl.scrollPct.toFixed(1) + "%";
            publishLiveState();
        };

        const applySpeed = (val) => {
            const clamped = Math.min(100, Math.max(1, parseInt(val, 10) || 1));
            ctrl.scrollSpeed = clamped;
            speedSlider.value = String(clamped);
            speedVal.textContent = String(clamped);
            publishLiveState();
        };

        const applyFont = (val) => {
            const clamped = Math.min(42, Math.max(16, parseInt(val, 10) || 24));
            ctrl.fontSize = clamped;
            fontSlider.value = String(clamped);
            fontVal.textContent = clamped + "px";
            container.querySelectorAll("p.novel-para").forEach((p) => {
                p.style.fontSize = clamped + "px";
            });
            publishLiveState();
        };

        const applyBrightness = (val) => {
            const clamped = Math.min(100, Math.max(20, parseInt(val, 10) || 90));
            ctrl.brightness = clamped;
            brightSlider.value = String(clamped);
            brightVal.textContent = clamped + "%";
            brightOverlay.style.opacity = ((100 - clamped) / 100.0).toFixed(2);
            publishLiveState();
        };

        const applyTheme = (idx) => {
            const safeIdx = ((idx % themes.length) + themes.length) % themes.length;
            themes.forEach((t) => shell.classList.remove(t));
            ctrl.themeIdx = safeIdx;
            shell.classList.add(themes[safeIdx]);
            publishLiveState();
        };

        const triggerNextChapter = (keepScrolling, keepSpeaking = false) => {
            if (!ctrl.setTriggerValue || !ctrl.hasNextChapter) return;
            if (ctrl.advancingChapterKey === ctrl.chapterKey) return;
            ctrl.advancingChapterKey = ctrl.chapterKey;
            showToast("📖 自動進入下一章...");
            ctrl.setTriggerValue("reader_event", {
                type: "next_chapter",
                chapter_idx: ctrl.chapterIdx,
                keep_scrolling: Boolean(keepScrolling),
                keep_speaking: Boolean(keepSpeaking),
                speed: ctrl.scrollSpeed,
                font_size: ctrl.fontSize,
                brightness: ctrl.brightness,
                theme_idx: ctrl.themeIdx,
                ts: Date.now()
            });
        };

        const autoScrollStep = (timestamp) => {
            if (!ctrl.isScrolling) return;
            if (!ctrl.lastFrameTime) ctrl.lastFrameTime = timestamp;
            const deltaMs = timestamp - ctrl.lastFrameTime;
            ctrl.lastFrameTime = timestamp;

            const pxPerSec = 6 + Math.pow(ctrl.scrollSpeed, 1.35) * 0.42;
            ctrl.pixelAccumulator += (pxPerSec * deltaMs) / 1000.0;

            if (ctrl.pixelAccumulator >= 1.0) {
                const step = Math.floor(ctrl.pixelAccumulator);
                viewport.scrollTop += step;
                ctrl.pixelAccumulator -= step;
            }

            if (viewport.scrollTop + viewport.clientHeight >= viewport.scrollHeight - 2) {
                if (ctrl.hasNextChapter) {
                    if (performance.now() - ctrl.chapterLoadedAt < 1200) {
                        ctrl.rafId = requestAnimationFrame(autoScrollStep);
                        return;
                    }
                    triggerNextChapter(true, false);
                    return;
                }
                setScrollingState(false, "🎉 已到達全書結尾");
                return;
            }
            ctrl.rafId = requestAnimationFrame(autoScrollStep);
        };

        const setScrollingState = (active, customMsg = null, silent = false) => {
            ctrl.isScrolling = active;
            if (ctrl.rafId) {
                cancelAnimationFrame(ctrl.rafId);
                ctrl.rafId = null;
            }
            if (ctrl.isScrolling) {
                ctrl.lastFrameTime = null;
                scrollBtn.textContent = "⏸ 暫停滾動";
                if (!silent) showToast(customMsg || "▶️ 開始自動滾動");
                ctrl.rafId = requestAnimationFrame(autoScrollStep);
            } else {
                scrollBtn.textContent = "▶️ 自動滾動";
                if (!silent) showToast(customMsg || "⏸ 已暫停滾動");
            }
        };

        const stopTTS = () => {
            ctrl.isSpeaking = false;
            if (ctrl.synth) ctrl.synth.cancel();
            ttsBtn.textContent = "🎧 朗讀";
            container.querySelectorAll("p.novel-para").forEach((p) => p.classList.remove("speaking-active"));
        };

        const speakParagraph = (index) => {
            if (!ctrl.isSpeaking) {
                stopTTS();
                return;
            }
            if (index >= ctrl.paragraphs.length) {
                if (ctrl.hasNextChapter) {
                    triggerNextChapter(false, true);
                } else {
                    stopTTS();
                }
                return;
            }
            container.querySelectorAll("p.novel-para").forEach((p) => p.classList.remove("speaking-active"));
            const activeEl = container.children[index];
            if (activeEl) {
                activeEl.classList.add("speaking-active");
                activeEl.scrollIntoView({ behavior: "smooth", block: "center" });
            }

            const utter = new SpeechSynthesisUtterance(ctrl.paragraphs[index]);
            const hasChinese = /[\\u4e00-\\u9fa5]/.test(ctrl.paragraphs[index]);
            utter.lang = hasChinese ? "zh-HK" : "en-US";
            utter.rate = ctrl.ttsRate;

            utter.onend = () => {
                if (ctrl.isSpeaking) speakParagraph(index + 1);
            };
            utter.onerror = () => {
                stopTTS();
            };
            ctrl.synth.speak(utter);
        };

        // Press-and-hold helper for +/- buttons
        const bindStepper = (btn, getVal, delta, applyFn) => {
            let holdTimer = null;
            let repeatInterval = null;
            let didRepeat = false;

            const stopHold = () => {
                clearTimeout(holdTimer);
                clearInterval(repeatInterval);
                holdTimer = null;
                repeatInterval = null;
            };

            btn.addEventListener("pointerdown", (e) => {
                e.stopPropagation();
                didRepeat = false;
                holdTimer = setTimeout(() => {
                    didRepeat = true;
                    applyFn(getVal() + delta);
                    repeatInterval = setInterval(() => {
                        applyFn(getVal() + delta);
                    }, 85);
                }, 360);
            });

            btn.addEventListener("pointerup", (e) => {
                e.stopPropagation();
                stopHold();
            });
            btn.addEventListener("pointerleave", stopHold);
            btn.addEventListener("pointercancel", stopHold);

            btn.addEventListener("click", (e) => {
                e.stopPropagation();
                if (!didRepeat) {
                    applyFn(getVal() + delta);
                }
                didRepeat = false;
            });
        };

        bindStepper(shell.querySelector("#speed-minus"), () => ctrl.scrollSpeed, -1, applySpeed);
        bindStepper(shell.querySelector("#speed-plus"), () => ctrl.scrollSpeed, 1, applySpeed);
        bindStepper(shell.querySelector("#font-minus"), () => ctrl.fontSize, -1, applyFont);
        bindStepper(shell.querySelector("#font-plus"), () => ctrl.fontSize, 1, applyFont);
        bindStepper(shell.querySelector("#bright-minus"), () => ctrl.brightness, -5, applyBrightness);
        bindStepper(shell.querySelector("#bright-plus"), () => ctrl.brightness, 5, applyBrightness);

        speedSlider.addEventListener("input", (e) => {
            e.stopPropagation();
            applySpeed(e.target.value);
        });
        fontSlider.addEventListener("input", (e) => {
            e.stopPropagation();
            applyFont(e.target.value);
        });
        brightSlider.addEventListener("input", (e) => {
            e.stopPropagation();
            applyBrightness(e.target.value);
        });

        scrollBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            setScrollingState(!ctrl.isScrolling);
        });

        themeBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            applyTheme(ctrl.themeIdx + 1);
        });

        ttsBtn.addEventListener("click", (e) => {
            e.stopPropagation();
            if (!ctrl.synth) {
                alert("您的瀏覽器不支援內建語音朗讀功能");
                return;
            }
            if (ctrl.isSpeaking) {
                stopTTS();
                showToast("🔇 已停止語音朗讀");
            } else {
                if (ctrl.isScrolling) setScrollingState(false, null, true);
                ctrl.isSpeaking = true;
                ttsBtn.textContent = "⏹ 停止朗讀";
                const startIdx = findFirstVisibleParagraph();
                showToast("🎧 開始語音朗讀");
                ctrl.synth.cancel();
                speakParagraph(startIdx);
            }
        });

        viewport.addEventListener("touchstart", (e) => {
            ctrl.touchStartY = e.touches[0].clientY;
            ctrl.touchStartX = e.touches[0].clientX;
            ctrl.isDraggingTouch = false;
        }, { passive: true });

        viewport.addEventListener("touchmove", (e) => {
            const dy = Math.abs(e.touches[0].clientY - ctrl.touchStartY);
            const dx = Math.abs(e.touches[0].clientX - ctrl.touchStartX);
            if (dy > 10 || dx > 10) {
                ctrl.isDraggingTouch = true;
                if (ctrl.isScrolling) {
                    setScrollingState(false, "⏸ 手動滑動已暫停自動滾動");
                }
            }
        }, { passive: true });

        viewport.addEventListener("click", () => {
            if (ctrl.isDraggingTouch) return;
            setScrollingState(!ctrl.isScrolling);
        });

        viewport.addEventListener("scroll", updateProgress, { passive: true });

        endNoteEl.addEventListener("click", (e) => {
            e.stopPropagation();
            if (ctrl.hasNextChapter) {
                triggerNextChapter(ctrl.isScrolling, ctrl.isSpeaking);
            }
        });

        ctrl.syncFromData = (incoming) => {
            if (!incoming) return;
            ctrl.book = incoming.book || "";
            ctrl.chapterIdx = incoming.chapter_idx || 0;
            ctrl.chapterTitle = incoming.title || "";
            ctrl.hasNextChapter = Boolean(incoming.has_next);
            ctrl.ttsRate = Number(incoming.tts_rate) || 1.1;

            const chapterChanged = incoming.chapter_key !== ctrl.chapterKey;
            if (chapterChanged) {
                const resumeScroll = Boolean(incoming.auto_scroll);
                const resumeSpeak = Boolean(incoming.auto_speak);
                if (ctrl.isScrolling && !resumeScroll) setScrollingState(false, null, true);
                if (ctrl.isSpeaking && !resumeSpeak) stopTTS();
                ctrl.chapterKey = incoming.chapter_key;
                ctrl.advancingChapterKey = null;
                ctrl.chapterLoadedAt = performance.now();
                ctrl.paragraphs = Array.isArray(incoming.paragraphs) ? incoming.paragraphs : [];
                titleEl.textContent = ctrl.chapterTitle;
                container.textContent = "";
                const frag = document.createDocumentFragment();
                ctrl.paragraphs.forEach((txt, idx) => {
                    const p = document.createElement("p");
                    p.className = "novel-para";
                    p.id = "para-" + idx;
                    p.style.fontSize = ctrl.fontSize + "px";
                    p.textContent = txt;
                    frag.appendChild(p);
                });
                container.appendChild(frag);
            }

            endNoteEl.textContent = ctrl.hasNextChapter
                ? "— 本章完結 · 自動滾動將無縫續讀下一章 (點擊立即前往 ➡️) —"
                : "— 全書完結 —";

            if (incoming.pref_sig !== ctrl.prefSig) {
                ctrl.prefSig = incoming.pref_sig;
                applyTheme(incoming.theme_idx || 0);
                applySpeed(incoming.speed || 28);
                applyFont(incoming.font_size || 24);
                applyBrightness(incoming.brightness || 90);
            }

            if (incoming.jump_id !== ctrl.jumpId) {
                ctrl.jumpId = incoming.jump_id;
                const targetPct = Math.min(100, Math.max(0, Number(incoming.target_scroll_pct) || 0));
                const shouldResumeScroll = Boolean(incoming.auto_scroll);
                const shouldResumeSpeak = Boolean(incoming.auto_speak);
                requestAnimationFrame(() => {
                    requestAnimationFrame(() => {
                        const maxScroll = Math.max(0, viewport.scrollHeight - viewport.clientHeight);
                        viewport.scrollTop = (targetPct / 100.0) * maxScroll;
                        ctrl.pixelAccumulator = 0;
                        ctrl.lastFrameTime = null;
                        updateProgress();
                        if (shouldResumeScroll) {
                            setScrollingState(true, null, true);
                        } else if (shouldResumeSpeak && ctrl.synth && ctrl.paragraphs.length > 0) {
                            ctrl.isSpeaking = true;
                            ttsBtn.textContent = "⏹ 停止朗讀";
                            ctrl.synth.cancel();
                            speakParagraph(0);
                        }
                    });
                });
            } else {
                publishLiveState();
            }
        };

        ctrl.toggleSpaceScroll = () => {
            setScrollingState(!ctrl.isScrolling);
        };

        shell.__readerCtrl = ctrl;
    }

    const ctrl = shell.__readerCtrl;
    ctrl.setTriggerValue = setTriggerValue;
    ctrl.syncFromData(data);

    const onKeyDown = (e) => {
        if (e.code !== "Space") return;
        const target = e.target;
        const tag = target && target.tagName ? target.tagName.toUpperCase() : "";
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || tag === "BUTTON" || (target && target.isContentEditable)) {
            return;
        }
        e.preventDefault();
        ctrl.toggleSpaceScroll();
    };

    window.addEventListener("keydown", onKeyDown);

    return () => {
        window.removeEventListener("keydown", onKeyDown);
        if (!shell.isConnected && ctrl.rafId) {
            cancelAnimationFrame(ctrl.rafId);
            ctrl.rafId = null;
        }
    };
}
"""

sidebar_actions_component = st.components.v2.component(
    "hongguo_sidebar_actions",
    html=SIDEBAR_ACTIONS_HTML,
    css=SIDEBAR_ACTIONS_CSS,
    js=SIDEBAR_ACTIONS_JS,
)

reader_component = st.components.v2.component(
    "hongguo_reader",
    html=READER_HTML,
    css=READER_CSS,
    js=READER_JS,
)

# --- INITIALIZE DATA & SESSION STATE ---
progress_db = load_progress()
prefs = progress_db.get("_preferences", {})

# Apply any pending preference updates from top-bar Save & Sync before widgets mount
if "_pending_prefs" in st.session_state:
    p = st.session_state.pop("_pending_prefs")
    st.session_state.pref_theme = THEME_OPTIONS[int(p.get("theme_idx", 0)) % len(THEME_OPTIONS)]
    st.session_state.pref_speed = int(min(100, max(1, p.get("speed", 28))))
    st.session_state.pref_font = int(min(42, max(16, p.get("font_size", 24))))
    st.session_state.pref_bright = int(min(100, max(20, p.get("brightness", 90))))

if "_pending_toast" in st.session_state:
    st.toast(st.session_state.pop("_pending_toast"))

if "jump_id" not in st.session_state:
    st.session_state.jump_id = 0
if "last_action_ts" not in st.session_state:
    st.session_state.last_action_ts = 0

# Ensure a sample welcome book exists on first launch
sample_path = os.path.join(BOOKS_DIR, "00_Welcome_Guide.txt")
if not os.path.exists(sample_path):
    sample_text = """第1章 歡迎使用紅果私人書屋 (Welcome Guide)
歡迎來到您的專屬雲端電子書閱讀器！

【核心操作指南】
1. 觸控與點擊暫停：在閱讀區域內，直接用手指輕觸螢幕（iPad 或觸控電腦）或點擊滑鼠，即可立即「開始 / 暫停」自動滾動。您也可以隨時按鍵盤空白鍵（Spacebar）控制。
2. 跨裝置雲端同步：點擊左側欄的「儲存目前頁面並同步」，即可一鍵將目前閱讀位置與設定同步至所有裝置。
3. 書籤重溫重點：點擊「加入書籤」即可記錄目前位置，隨時從書籤列表跳轉重溫。
4. 語音朗讀 (Read Aloud)：點擊上方控制列的「🎧 朗讀」按鈕，系統會調用裝置內建的自然語音逐句朗讀。

第2章 自動滾動與護眼模式測試
這是一段測試自動滾動與視覺舒適度的示範段落。

您可以透過上方控制列的滑桿與「− / +」按鈕，精細調整：
・滾動速度（1 至 100）
・字體大小（16px 至 42px）
・螢幕亮度調節（20% 至 100%）
・四大主題背景：日間純白（Day）、夜間深邃黑（Dark）、經典羊皮紙（Sepia）、紅果護眼綠（Eye-Care Green）。

當自動滾動到達本章底部時，您可以直接點擊「下一章」按鈕，繼續享受沉浸式閱讀體驗！"""
    with open(sample_path, "w", encoding="utf-8") as f:
        f.write(sample_text)

# --- SIDEBAR CONTROLS ---
with st.sidebar:
    st.markdown("### 📖 紅果私人書屋")

    # 1. Upload New Book
    with st.expander("➕ 上傳新書 (.txt)", expanded=False):
        uploaded_file = st.file_uploader("選擇或拖曳 TXT 檔案", type=["txt"])
        if uploaded_file is not None:
            file_sig = f"{uploaded_file.name}:{uploaded_file.size}"
            if st.session_state.get("_last_uploaded_sig") != file_sig:
                st.session_state._last_uploaded_sig = file_sig
                save_path = os.path.join(BOOKS_DIR, uploaded_file.name)
                file_bytes = uploaded_file.getvalue()
                with open(save_path, "wb") as f:
                    f.write(file_bytes)
                ok, msg = github_push_file(f"{BOOKS_DIR}/{uploaded_file.name}", file_bytes, f"Add book {uploaded_file.name}")
                progress_db["_last_book"] = uploaded_file.name
                ensure_book_entry(progress_db, uploaded_file.name)
                save_progress(progress_db, sync_cloud=True)
                st.session_state._pending_toast = f"✅ 已載入《{uploaded_file.name}》 ({msg})"
                st.rerun()

    # 2. Select Book from Library
    available_books = sorted([f for f in os.listdir(BOOKS_DIR) if f.endswith(".txt")])
    last_book = progress_db.get("_last_book", available_books[0] if available_books else None)
    default_book_idx = available_books.index(last_book) if last_book in available_books else 0

    selected_book = st.selectbox("📚 選擇書籍", available_books, index=default_book_idx)

    # 3. Language Conversion Toggle (Simplified <-> Traditional)
    trad_toggle = st.toggle("繁體中文顯示 (簡轉繁)", value=prefs.get("trad_chinese", True))

    # Parse Chapters
    chapters = parse_novel_chapters(selected_book, convert_to_trad=trad_toggle)
    chapter_titles = [c[0] for c in chapters]

    # Load saved chapter & scroll ratio for this specific book
    book_state = ensure_book_entry(progress_db, selected_book)
    saved_chap_idx = min(max(0, int(book_state.get("chapter_idx", 0))), len(chapters) - 1)

    if "current_book" not in st.session_state or st.session_state.current_book != selected_book:
        st.session_state.current_book = selected_book
        st.session_state.chapter_idx = saved_chap_idx
        st.session_state.scroll_pct = float(book_state.get("scroll_pct", 0.0))
        st.session_state.jump_id += 1
        st.session_state.chap_selector = saved_chap_idx

    # Apply pending chapter or bookmark jump before selectbox renders
    auto_resume_scroll = False
    auto_resume_speak = False
    if "_pending_jump" in st.session_state:
        jmp = st.session_state.pop("_pending_jump")
        st.session_state.chapter_idx = min(max(0, int(jmp["chapter_idx"])), len(chapters) - 1)
        st.session_state.scroll_pct = float(jmp["scroll_pct"])
        st.session_state.jump_id += 1
        st.session_state.chap_selector = st.session_state.chapter_idx
        auto_resume_scroll = bool(jmp.get("auto_scroll", False))
        auto_resume_speak = bool(jmp.get("auto_speak", False))

    # Clamp bounds only (do not clobber user's new dropdown selection)
    st.session_state.chapter_idx = min(max(0, int(st.session_state.chapter_idx)), len(chapters) - 1)
    if "chap_selector" not in st.session_state or not (0 <= int(st.session_state.chap_selector) < len(chapters)):
        st.session_state.chap_selector = st.session_state.chapter_idx

    selected_chap_idx = st.selectbox(
        "📑 章節跳轉",
        range(len(chapter_titles)),
        format_func=lambda i: chapter_titles[i],
        key="chap_selector"
    )
    if selected_chap_idx != st.session_state.chapter_idx:
        st.session_state.chapter_idx = selected_chap_idx
        st.session_state.scroll_pct = 0.0
        st.session_state.jump_id += 1
        entry = ensure_book_entry(progress_db, selected_book)
        entry["chapter_idx"] = selected_chap_idx
        entry["scroll_pct"] = 0.0
        progress_db["_last_book"] = selected_book
        save_progress(progress_db, sync_cloud=True)
        st.rerun()

    # Chapter Navigation Buttons
    col_prev, col_next = st.columns(2)
    with col_prev:
        if st.button("⬅️ 上一章", use_container_width=True, disabled=(st.session_state.chapter_idx <= 0)):
            target_chap = st.session_state.chapter_idx - 1
            entry = ensure_book_entry(progress_db, selected_book)
            entry["chapter_idx"] = target_chap
            entry["scroll_pct"] = 0.0
            progress_db["_last_book"] = selected_book
            save_progress(progress_db, sync_cloud=True)
            st.session_state._pending_jump = {"chapter_idx": target_chap, "scroll_pct": 0.0}
            st.rerun()
    with col_next:
        if st.button("下一章 ➡️", use_container_width=True, disabled=(st.session_state.chapter_idx >= len(chapters) - 1)):
            target_chap = st.session_state.chapter_idx + 1
            entry = ensure_book_entry(progress_db, selected_book)
            entry["chapter_idx"] = target_chap
            entry["scroll_pct"] = 0.0
            progress_db["_last_book"] = selected_book
            save_progress(progress_db, sync_cloud=True)
            st.session_state._pending_jump = {"chapter_idx": target_chap, "scroll_pct": 0.0}
            st.rerun()

    st.divider()

    # 4. One-Click Save Current Page & Sync + Add Bookmark (No descriptions)
    current_title = chapters[st.session_state.chapter_idx][0]

    # Initialize preference session keys if needed
    if "pref_theme" not in st.session_state:
        st.session_state.pref_theme = THEME_OPTIONS[int(prefs.get("theme_idx", 0)) % len(THEME_OPTIONS)]
    if "pref_speed" not in st.session_state:
        st.session_state.pref_speed = int(prefs.get("speed", 28))
    if "pref_font" not in st.session_state:
        st.session_state.pref_font = int(prefs.get("font_size", 24))
    if "pref_bright" not in st.session_state:
        st.session_state.pref_bright = int(prefs.get("brightness", 90))
    if "pref_tts_rate" not in st.session_state:
        st.session_state.pref_tts_rate = float(prefs.get("tts_rate", 1.1))

    action_res = sidebar_actions_component(
        key="sidebar_sync_actions",
        data={
            "fallback": {
                "book": selected_book,
                "chapter_idx": st.session_state.chapter_idx,
                "chapter_title": current_title,
                "scroll_pct": float(st.session_state.scroll_pct),
                "speed": int(st.session_state.pref_speed),
                "font_size": int(st.session_state.pref_font),
                "brightness": int(st.session_state.pref_bright),
                "theme_idx": THEME_OPTIONS.index(st.session_state.pref_theme),
                "snippet": "",
            }
        },
        on_action_change=lambda: None,
    )

    action_payload = action_res.action if action_res else None
    if isinstance(action_payload, dict):
        act_ts = int(action_payload.get("ts", 0))
        if act_ts > st.session_state.last_action_ts:
            st.session_state.last_action_ts = act_ts
            act_type = action_payload.get("type")
            live_pct = round(float(action_payload.get("scroll_pct", 0.0)), 1)
            live_chap = min(max(0, int(action_payload.get("chapter_idx", st.session_state.chapter_idx))), len(chapters) - 1)

            if act_type == "sync":
                live_speed = int(min(100, max(1, action_payload.get("speed", st.session_state.pref_speed))))
                live_font = int(min(42, max(16, action_payload.get("font_size", st.session_state.pref_font))))
                live_bright = int(min(100, max(20, action_payload.get("brightness", st.session_state.pref_bright))))
                live_theme_idx = int(action_payload.get("theme_idx", THEME_OPTIONS.index(st.session_state.pref_theme))) % len(THEME_OPTIONS)

                entry = ensure_book_entry(progress_db, selected_book)
                entry["chapter_idx"] = live_chap
                entry["scroll_pct"] = live_pct
                progress_db["_last_book"] = selected_book
                progress_db["_preferences"] = {
                    "trad_chinese": trad_toggle,
                    "theme_idx": live_theme_idx,
                    "speed": live_speed,
                    "font_size": live_font,
                    "brightness": live_bright,
                    "tts_rate": float(st.session_state.pref_tts_rate)
                }
                ok, msg = save_progress(progress_db, sync_cloud=True)
                st.session_state.scroll_pct = live_pct
                st.session_state._pending_prefs = {
                    "theme_idx": live_theme_idx,
                    "speed": live_speed,
                    "font_size": live_font,
                    "brightness": live_bright,
                }
                short_title = chapters[live_chap][0][:18]
                st.session_state._pending_toast = f"✅ 已同步：{short_title} ({live_pct:.1f}%) · {msg}"
                st.rerun()

            elif act_type == "bookmark":
                entry = ensure_book_entry(progress_db, selected_book)
                bm_title = chapters[live_chap][0]
                is_dup = any(
                    int(b.get("chapter_idx", -1)) == live_chap and abs(float(b.get("scroll_pct", -999)) - live_pct) < 0.2
                    for b in entry["bookmarks"]
                )
                if is_dup:
                    st.toast(f"🔖 此位置已有書籤 ({live_pct:.1f}%)")
                else:
                    bm_item = {
                        "id": str(int(time.time() * 1000)),
                        "chapter_idx": live_chap,
                        "chapter_title": bm_title,
                        "scroll_pct": live_pct,
                        "snippet": str(action_payload.get("snippet", "")).strip(),
                    }
                    entry["bookmarks"].insert(0, bm_item)
                    save_progress(progress_db, sync_cloud=True)
                    st.toast(f"🔖 已加入書籤：{bm_title[:18]} ({live_pct:.1f}%)")

    # 5. Saved Bookmarks List
    bookmarks = ensure_book_entry(progress_db, selected_book)["bookmarks"]
    with st.expander(f"🔖 書籤 ({len(bookmarks)})", expanded=len(bookmarks) > 0):
        if not bookmarks:
            st.caption("尚無書籤")
        else:
            for idx_bm, bm in enumerate(bookmarks):
                bm_id = bm.get("id", str(idx_bm))
                bm_chap = min(max(0, int(bm.get("chapter_idx", 0))), len(chapters) - 1)
                bm_pct = float(bm.get("scroll_pct", 0.0))
                bm_title = bm.get("chapter_title") or chapters[bm_chap][0]
                short_lbl = bm_title if len(bm_title) <= 16 else bm_title[:16] + "…"
                snippet = bm.get("snippet", "")
                tip = f"{bm_title} ({bm_pct:.1f}%)" + (f"\n「{snippet}…」" if snippet else "")

                col_bm, col_del = st.columns([5, 1])
                with col_bm:
                    if st.button(f"🔖 {short_lbl} · {bm_pct:.1f}%", key=f"bm_go_{bm_id}", help=tip, use_container_width=True):
                        st.session_state._pending_jump = {
                            "chapter_idx": bm_chap,
                            "scroll_pct": bm_pct,
                        }
                        st.rerun()
                with col_del:
                    if st.button("✕", key=f"bm_del_{bm_id}", help="刪除書籤", use_container_width=True):
                        entry = ensure_book_entry(progress_db, selected_book)
                        entry["bookmarks"] = [b for b in entry["bookmarks"] if b.get("id") != bm_id]
                        save_progress(progress_db, sync_cloud=True)
                        st.rerun()

    st.divider()
    st.markdown("#### ⚙️ 預設閱讀偏好")
    theme_choice = st.selectbox("🎨 背景主題", THEME_OPTIONS, key="pref_theme")
    default_speed = st.slider("🚀 預設滾動速度", 1, 100, key="pref_speed")
    default_font = st.slider("🔠 預設字體大小 (px)", 16, 42, key="pref_font")
    default_bright = st.slider("🔆 預設螢幕亮度 (%)", 20, 100, key="pref_bright")
    default_tts_rate = st.slider("🗣️ 語音朗讀語速", 0.5, 2.0, step=0.1, key="pref_tts_rate")

# --- PREPARE CHAPTER DATA ---
current_title, current_body = chapters[st.session_state.chapter_idx]
paragraphs = [p.strip() for p in current_body.splitlines() if p.strip()]
initial_theme_idx = THEME_OPTIONS.index(theme_choice)

# Trim Streamlit default padding while keeping sidebar expand button visible & clickable
st.markdown("""
<style>
    .block-container {
        padding-top: 2.4rem !important;
        padding-bottom: 0rem !important;
        max-width: 100% !important;
    }
    header[data-testid="stHeader"] {
        background: transparent !important;
    }
    [data-testid="stToolbarActions"],
    [data-testid="stMainMenu"],
    [data-testid="stStatusWidget"] {
        visibility: hidden !important;
    }
    [data-testid="stExpandSidebarButton"] {
        visibility: visible !important;
        opacity: 1 !important;
    }
</style>
""", unsafe_allow_html=True)

if "last_reader_event_ts" not in st.session_state:
    st.session_state.last_reader_event_ts = 0

reader_res = reader_component(
    key="main_reader",
    data={
        "book": selected_book,
        "chapter_idx": st.session_state.chapter_idx,
        "chapter_key": f"{selected_book}::{st.session_state.chapter_idx}::{int(trad_toggle)}",
        "title": current_title,
        "paragraphs": paragraphs,
        "has_next": st.session_state.chapter_idx < len(chapters) - 1,
        "jump_id": st.session_state.jump_id,
        "target_scroll_pct": float(st.session_state.scroll_pct),
        "auto_scroll": auto_resume_scroll,
        "auto_speak": auto_resume_speak,
        "pref_sig": f"{initial_theme_idx}:{default_speed}:{default_font}:{default_bright}",
        "theme_idx": initial_theme_idx,
        "speed": int(default_speed),
        "font_size": int(default_font),
        "brightness": int(default_bright),
        "tts_rate": float(default_tts_rate),
    },
    on_reader_event_change=lambda: None,
)

reader_evt = reader_res.reader_event if reader_res else None
if isinstance(reader_evt, dict):
    evt_ts = int(reader_evt.get("ts", 0))
    if evt_ts > st.session_state.last_reader_event_ts:
        st.session_state.last_reader_event_ts = evt_ts
        if reader_evt.get("type") == "next_chapter":
            next_chap = st.session_state.chapter_idx + 1
            if next_chap < len(chapters):
                live_speed = int(min(100, max(1, reader_evt.get("speed", default_speed))))
                live_font = int(min(42, max(16, reader_evt.get("font_size", default_font))))
                live_bright = int(min(100, max(20, reader_evt.get("brightness", default_bright))))
                live_theme_idx = int(reader_evt.get("theme_idx", initial_theme_idx)) % len(THEME_OPTIONS)

                entry = ensure_book_entry(progress_db, selected_book)
                entry["chapter_idx"] = next_chap
                entry["scroll_pct"] = 0.0
                progress_db["_last_book"] = selected_book
                save_progress(progress_db, sync_cloud=True, background=True)

                st.session_state._pending_prefs = {
                    "theme_idx": live_theme_idx,
                    "speed": live_speed,
                    "font_size": live_font,
                    "brightness": live_bright,
                }
                st.session_state._pending_jump = {
                    "chapter_idx": next_chap,
                    "scroll_pct": 0.0,
                    "auto_scroll": bool(reader_evt.get("keep_scrolling", False)),
                    "auto_speak": bool(reader_evt.get("keep_speaking", False)),
                }
                st.rerun()
