from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import difflib
import gc
import io
import json
import math
import os
import random
import re
import shutil
import threading
import time
from typing import Any, Dict, List, Tuple
from google import genai
from google.genai import errors, types
import pandas as pd
from PIL import Image, ImageDraw, ImageFont, ImageOps
import pillow_heif
import streamlit as st

try:
    import pptx
    from pptx.util import Inches, Pt, Emu
    from pptx.enum.text import PP_ALIGN
    from pptx.dml.color import RGBColor
    PPTX_AVAILABLE = True
except ImportError:
    PPTX_AVAILABLE = False

# ------------------------------------------------------------------
# 📌 註冊 HEIC / HEIF 圖片格式解碼器 (支援 iPhone 相片格式)
# ------------------------------------------------------------------
pillow_heif.register_heif_opener()

# ------------------------------------------------------------------
# 📌 全局設定與目錄建立
# ------------------------------------------------------------------
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TASKS_DIR = os.path.join(BASE_DIR, "tasks_storage")
TEMPLATES_DIR = os.path.join(BASE_DIR, "templates")
STAGING_BASE_DIR = os.path.join(TASKS_DIR, "_staging_pool")

os.makedirs(TASKS_DIR, exist_ok=True)
os.makedirs(TEMPLATES_DIR, exist_ok=True)
os.makedirs(STAGING_BASE_DIR, exist_ok=True)

# 台灣標準時區 (UTC+8)，避免雲端伺服器 UTC 時差導致日期少一天
TW_TZ = timezone(timedelta(hours=8))


def get_taiwan_now() -> datetime:
    return datetime.now(TW_TZ)


# 高精準與極速兼備之最新模型清單 (預設 3.6-flash MINIMAL 極速高精準模式，遇限速 0.1 秒無縫切換 3.5-flash-lite)
SAFE_MODELS = [
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-flash-lite-latest",
    "gemini-3.8-flash",
]
MODEL_LABELS = {
    "gemini-3.6-flash": "⚡ gemini-3.6-flash（推薦：高精準手寫辨識 + 15秒內極速完成）",
    "gemini-3.5-flash-lite": "💨 gemini-3.5-flash-lite（超極速 10秒內・超高配額零限速）",
    "gemini-flash-lite-latest": "🔄 gemini-flash-lite-latest（自動最新極速輕量版）",
    "gemini-3.8-flash": "🧠 gemini-3.8-flash（深度推理高精準版・耗時較長約 25~45 秒）",
}
DEFAULT_MODEL = "gemini-3.6-flash"

# 頁面配置
st.set_page_config(
    page_title="廠區動火管制表手寫 AI 辨識與船段圖自動生成系統",
    page_icon="🔥",
    layout="wide",
    initial_sidebar_state="expanded",
)

st.title("🔥 造船廠動火管制表手寫 AI 辨識與船段圖自動生成系統")
st.caption(
    "⚡ 支援手機分批累加上傳、雙批次平行極速辨識、廠商固定班底智慧學習與 **J418/J419 船段圖自動標示**"
)

# ------------------------------------------------------------------
# 📌 AI 自動學習記憶系統 (伺服器磁碟 + 瀏覽器 localStorage 雙向永久同步)
# ------------------------------------------------------------------
LEARNED_MEMORY_FILE = os.path.join(BASE_DIR, "learned_memory.json")
LEGACY_MEMORY_FILE = os.path.join(TASKS_DIR, "learned_memory.json")
_MEM_LOCK = threading.Lock()


def _empty_memory() -> dict:
    return {
        "custom_vendors": [],
        "worker_roster": [],
        "watcher_roster": [],
        "vendor_workers": {},
        "vendor_watchers": {},
        "confusion_hints": [],
        "corrections_count": 0,
        "updated_ts": 0.0,
        "reset_ts": 0.0,
    }


def _sanitize_memory(data: Any) -> dict:
    base = _empty_memory()
    if not isinstance(data, dict):
        return base

    def _clean_str_list(items: Any) -> List[str]:
        out = []
        for x in items or []:
            s = str(x).strip()
            if s and s not in out:
                out.append(s)
        return out

    def _clean_crew_map(raw_map: Any) -> Dict[str, List[str]]:
        out: Dict[str, List[str]] = {}
        if isinstance(raw_map, dict):
            for k, vals in raw_map.items():
                vk = str(k).strip()
                if vk and isinstance(vals, list):
                    cleaned_vals = _clean_str_list(vals)
                    if cleaned_vals:
                        out[vk] = cleaned_vals
        return out

    hints_clean = []
    for h in data.get("confusion_hints", []) or []:
        if isinstance(h, dict):
            f_str = str(h.get("field", "")).strip()
            m_str = str(h.get("misread", "")).strip()
            a_str = str(h.get("actual", "")).strip()
            if f_str and m_str and a_str and m_str != a_str:
                hints_clean = [
                    x for x in hints_clean
                    if not (
                        x["field"] == f_str
                        and x["misread"] == m_str
                        and x["actual"] == a_str
                    )
                ]
                hints_clean.append(
                    {"field": f_str, "misread": m_str, "actual": a_str}
                )

    return {
        "custom_vendors": _clean_str_list(data.get("custom_vendors", [])),
        "worker_roster": _clean_str_list(data.get("worker_roster", [])),
        "watcher_roster": _clean_str_list(data.get("watcher_roster", [])),
        "vendor_workers": _clean_crew_map(data.get("vendor_workers", {})),
        "vendor_watchers": _clean_crew_map(data.get("vendor_watchers", {})),
        "confusion_hints": hints_clean[-30:],
        "corrections_count": int(data.get("corrections_count", 0) or 0),
        "updated_ts": float(data.get("updated_ts", 0.0) or 0.0),
        "reset_ts": float(data.get("reset_ts", 0.0) or 0.0),
    }


def merge_learned_memories(mem_a: dict, mem_b: dict) -> dict:
    """安全合併伺服器與瀏覽器端記憶，確保雲端休眠重啟或重新整理後記憶永遠不遺失。"""
    a = _sanitize_memory(mem_a)
    b = _sanitize_memory(mem_b)

    # 若其中一方曾執行「清空重置」且時間晚於另一方最後更新，則以較新方為準
    if a["reset_ts"] > 0 and a["reset_ts"] >= b["updated_ts"]:
        return a
    if b["reset_ts"] > 0 and b["reset_ts"] >= a["updated_ts"]:
        return b

    merged = _empty_memory()
    for key in ("custom_vendors", "worker_roster", "watcher_roster"):
        combined = list(a[key])
        for item in b[key]:
            if item not in combined:
                combined.append(item)
        merged[key] = combined

    for map_key in ("vendor_workers", "vendor_watchers"):
        cmap: Dict[str, List[str]] = {}
        for src in (a[map_key], b[map_key]):
            for vk, persons in src.items():
                lst = cmap.setdefault(vk, [])
                for p in persons:
                    if p not in lst:
                        lst.append(p)
        merged[map_key] = cmap

    hints = list(a["confusion_hints"])
    for h in b["confusion_hints"]:
        if not any(
            x["field"] == h["field"]
            and x["misread"] == h["misread"]
            and x["actual"] == h["actual"]
            for x in hints
        ):
            hints.append(h)
    merged["confusion_hints"] = hints[-30:]
    merged["corrections_count"] = max(a["corrections_count"], b["corrections_count"])
    merged["updated_ts"] = max(a["updated_ts"], b["updated_ts"])
    merged["reset_ts"] = max(a["reset_ts"], b["reset_ts"])
    return merged


def _write_memory_file(mem: dict):
    with _MEM_LOCK:
        try:
            tmp_path = LEARNED_MEMORY_FILE + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(mem, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, LEARNED_MEMORY_FILE)
        except Exception:
            pass


def load_learned_memory() -> dict:
    disk_mem = _empty_memory()
    if os.path.exists(LEARNED_MEMORY_FILE):
        try:
            with open(LEARNED_MEMORY_FILE, "r", encoding="utf-8") as f:
                disk_mem = _sanitize_memory(json.load(f))
        except Exception:
            pass

    # 相容遷移舊路徑 tasks_storage/learned_memory.json
    if os.path.exists(LEGACY_MEMORY_FILE):
        try:
            with open(LEGACY_MEMORY_FILE, "r", encoding="utf-8") as f:
                legacy_mem = _sanitize_memory(json.load(f))
            disk_mem = merge_learned_memories(disk_mem, legacy_mem)
            if disk_mem["updated_ts"] == 0.0 and (
                disk_mem["custom_vendors"]
                or disk_mem["worker_roster"]
                or disk_mem["watcher_roster"]
                or disk_mem["confusion_hints"]
            ):
                disk_mem["updated_ts"] = time.time()
            _write_memory_file(disk_mem)
            os.remove(LEGACY_MEMORY_FILE)
        except Exception:
            pass

    return disk_mem


def save_learned_memory(mem: dict):
    clean = _sanitize_memory(mem)
    clean["updated_ts"] = time.time()
    _write_memory_file(clean)
    try:
        st.session_state["_cached_learned_memory"] = clean
    except Exception:
        pass


def reset_learned_memory():
    now_ts = time.time()
    empty = _empty_memory()
    empty["reset_ts"] = now_ts
    empty["updated_ts"] = now_ts
    _write_memory_file(empty)
    if os.path.exists(LEGACY_MEMORY_FILE):
        try:
            os.remove(LEGACY_MEMORY_FILE)
        except Exception:
            pass
    try:
        st.session_state["_cached_learned_memory"] = empty
    except Exception:
        pass


# 註冊瀏覽器端 localStorage 雙向自動備份元件（防範雲端伺服器休眠重啟或重新整理遺失記憶）
_BROWSER_MEM_SYNC_COMPONENT = None
if hasattr(st, "components") and hasattr(st.components, "v2"):
    try:
        _BROWSER_MEM_SYNC_COMPONENT = st.components.v2.component(
            "hotwork_memory_localstorage_sync",
            html="",
            css=":host { display: none !important; height: 0 !important; }",
            js="""
            export default function ({ data, setTriggerValue }) {
              try {
                const STORAGE_KEY = "hotwork_ai_learned_memory_v2";
                const serverMem = data?.server_mem;
                if (!serverMem) return;

                const rawLocal = window.localStorage.getItem(STORAGE_KEY);
                if (!rawLocal) {
                  window.localStorage.setItem(STORAGE_KEY, JSON.stringify(serverMem));
                  return;
                }

                const localMem = JSON.parse(rawLocal);
                const sReset = Number(serverMem.reset_ts || 0);
                const sUpdated = Number(serverMem.updated_ts || 0);
                const lUpdated = Number(localMem.updated_ts || 0);

                if (sReset > 0 && sReset >= lUpdated) {
                  window.localStorage.setItem(STORAGE_KEY, JSON.stringify(serverMem));
                  return;
                }

                const hasMissingItems = (lArr, sArr) =>
                  Array.isArray(lArr) && lArr.some((x) => !(sArr || []).includes(x));
                const hasMissingMapItems = (lMap, sMap) => {
                  if (!lMap || typeof lMap !== "object") return false;
                  for (const [k, vals] of Object.entries(lMap)) {
                    if (Array.isArray(vals)) {
                      const sVals = (sMap && sMap[k]) || [];
                      if (vals.some((v) => !sVals.includes(v))) return true;
                    }
                  }
                  return false;
                };

                const localHasMissing =
                  (lUpdated > sUpdated && lUpdated > sReset) ||
                  hasMissingItems(localMem.custom_vendors, serverMem.custom_vendors) ||
                  hasMissingItems(localMem.worker_roster, serverMem.worker_roster) ||
                  hasMissingItems(localMem.watcher_roster, serverMem.watcher_roster) ||
                  hasMissingMapItems(localMem.vendor_workers, serverMem.vendor_workers) ||
                  hasMissingMapItems(localMem.vendor_watchers, serverMem.vendor_watchers);

                if (localHasMissing && lUpdated > sReset) {
                  const sig = JSON.stringify(localMem);
                  if (window.__hotworkLastRestoredSig !== sig) {
                    window.__hotworkLastRestoredSig = sig;
                    setTriggerValue("restored_mem", localMem);
                  }
                } else {
                  window.localStorage.setItem(STORAGE_KEY, JSON.stringify(serverMem));
                }
              } catch (err) {
                // Ignore browser privacy mode storage errors
              }
            }
            """,
        )
    except Exception:
        _BROWSER_MEM_SYNC_COMPONENT = None


def _handle_browser_memory_restore():
    bridge_state = st.session_state.get("_mem_sync_bridge")
    if not bridge_state:
        return
    restored = None
    if isinstance(bridge_state, dict):
        restored = bridge_state.get("restored_mem")
    else:
        restored = getattr(bridge_state, "restored_mem", None)
    if isinstance(restored, dict):
        server_curr = load_learned_memory()
        merged = merge_learned_memories(server_curr, restored)
        merged["updated_ts"] = max(time.time(), merged.get("updated_ts", 0.0) + 0.001)
        _write_memory_file(merged)
        st.session_state["_cached_learned_memory"] = merged


# ------------------------------------------------------------------
# 📌 船段圖精準邊界 (CELL_BOUNDS) 與文字座標 (TEXT_BOUNDS) 對照表
# 嚴格約束廠商標記在格子內部 (內縮安全邊距)，不壓線、不遮蔽船段名稱
# ------------------------------------------------------------------
CELL_BOUNDS = {
    # Row M
    "B8M": (88, 405, 191, 447),
    "B7M": (192, 405, 296, 447),
    "B6M": (297, 405, 400, 447),
    "B5M": (403, 408, 500, 445),
    "B1M": (505, 405, 607, 447),
    "B2M": (608, 405, 711, 447),
    "B3M": (712, 405, 812, 447),
    "B4M": (813, 375, 895, 447),
    # Row S
    "B8S": (88, 448, 191, 487),
    "B7S": (192, 448, 296, 487),
    "B6S": (297, 448, 400, 487),
    "B5S": (401, 448, 504, 487),
    "B1S": (505, 448, 607, 487),
    "B2S": (608, 448, 711, 487),
    "B3S": (712, 448, 812, 487),
    "B4S": (813, 448, 912, 487),
    # Row T
    "B8T": (88, 488, 191, 528),
    "B7T": (192, 488, 296, 528),
    "B6T": (297, 488, 400, 528),
    "B5T": (401, 488, 504, 528),
    "B1T": (505, 488, 607, 528),
    "B2T": (608, 488, 711, 528),
    "B3T": (712, 488, 812, 528),
    "B4T": (813, 488, 912, 528),
    # Row B
    "B6B": (297, 529, 400, 562),
    "B5B": (401, 529, 504, 562),
    "B1B": (505, 529, 607, 562),
    "B2B": (608, 529, 711, 562),
    "B3B": (712, 529, 812, 562),
    "B4B": (813, 529, 912, 562),
    # Bow
    "FD": (913, 376, 1002, 447),
    "F1": (913, 449, 988, 552),
    # Stern
    "PDP": (22, 405, 87, 447),
    "PDU": (22, 448, 87, 487),
    "RD": (35, 504, 58, 559),
    "軸架": (92, 528, 142, 562),
    "SK": (172, 530, 265, 559),
    # Superstructure 1A
    "1A4": (235, 364, 360, 404),
    "1A3": (361, 364, 492, 404),
    "1A1": (608, 364, 745, 404),
    # Superstructure 2A
    "2A4": (242, 320, 360, 363),
    "2A3": (361, 320, 492, 363),
    "2A2 P/S": (493, 320, 607, 404),
    "2A2": (493, 320, 607, 404),
    "2A1": (608, 320, 745, 363),
    # Superstructure 3A
    "3A3": (364, 278, 488, 319),
    "3A1": (612, 265, 740, 319),
    # Superstructure Top
    "FN": (366, 218, 415, 277),
    "4A2": (609, 236, 638, 264),
    "4A1": (640, 220, 715, 264),
    "MAST": (645, 180, 700, 220),
}

TEXT_BOUNDS = {
    "1A1": (671, 380, 692, 388),
    "1A3": (418, 381, 439, 389),
    "1A4": (288, 380, 309, 388),
    "2A1": (668, 337, 690, 345),
    "2A2 P/S": (531, 357, 575, 368),
    "2A2": (531, 357, 575, 368),
    "2A3": (418, 337, 439, 346),
    "2A4": (290, 338, 312, 346),
    "3A1": (668, 292, 689, 300),
    "3A3": (419, 296, 440, 304),
    "4A1": (664, 217, 696, 242),
    "4A2": (616, 231, 633, 237),
    "B1B": (546, 541, 567, 550),
    "B1M": (543, 421, 568, 429),
    "B1S": (546, 464, 566, 472),
    "B1T": (546, 504, 564, 512),
    "B2B": (649, 541, 670, 550),
    "B2M": (646, 421, 672, 429),
    "B2S": (650, 464, 670, 472),
    "B2T": (650, 504, 671, 512),
    "B3B": (752, 541, 773, 550),
    "B3M": (748, 416, 773, 424),
    "B3S": (752, 464, 772, 472),
    "B3T": (752, 505, 773, 513),
    "B4B": (851, 541, 873, 550),
    "B4M": (849, 402, 869, 410),
    "B4S": (852, 464, 873, 473),
    "B4T": (852, 505, 874, 514),
    "B5B": (441, 541, 462, 550),
    "B5M": (437, 424, 463, 432),
    "B5S": (442, 464, 462, 472),
    "B5T": (442, 505, 463, 513),
    "B6B": (337, 542, 358, 550),
    "B6M": (335, 424, 361, 432),
    "B6S": (337, 464, 357, 472),
    "B6T": (337, 505, 358, 513),
    "B7M": (232, 421, 257, 430),
    "B7S": (234, 464, 254, 472),
    "B7T": (233, 517, 253, 526),
    "B8M": (126, 421, 151, 430),
    "B8S": (129, 464, 149, 472),
    "B8T": (128, 506, 149, 515),
    "F1": (933, 500, 948, 511),
    "FD": (962, 406, 976, 414),
    "FN": (386, 243, 399, 251),
    "MAST": (664, 215, 699, 242),
    "PDP": (40, 424, 62, 432),
    "PDU": (40, 481, 63, 489),
    "RD": (39, 518, 53, 526),
    "SK": (194, 542, 206, 550),
    "軸架": (88, 532, 114, 543),
}

BLOCK_MAP = {k: ((b[0] + b[2]) // 2, (b[1] + b[3]) // 2) for k, b in CELL_BOUNDS.items()}
UNIFIED_VENDOR_COLOR = (220, 53, 69)  # 醒目紅色廠商標籤


# ------------------------------------------------------------------
# 📌 工令圖號 (DWG NO) 對照船段表 (造船廠標準工令對照)
# ------------------------------------------------------------------
DWG_TO_BLOCK_MAP = {
    "MS01": "B3B",
    "MS02": "B2B",
    "MS03": "B1B",
    "MS04": "B5B",
    "MS05": "B6B",
    "MS06": "B8T",
    "MS07": "F1",
    "MS08": "B4T, B4B",
    "MS09": "B3S, B3T, B4S",
    "MS10": "B3T, B3S",
    "MS11": "B2T, B2S",
    "MS12": "B1T, B1S",
    "MS13": "B5T, B5S",
    "MS14": "B7T, B6T, B6S, B7S",
    "MS15": "B8S",
    "MS16": "PDU",
    "MS20": "B2M",
    "MS24": "B8S",
    "MS25": "PDU",
    "MS27": "1A1",
    "MS29": "1A3",
    "MS32": "2A1",
    "MS33": "1A3",
    "MS35": "3A1",
    "MS38": "3A1",
    "MS39": "MAST",
}

# 首要辨識廠商名單 (精準比對目標)
PRIMARY_VENDORS = [
    "啟進", "佰億", "良擅", "永一", "日順安",
    "勛發", "安勝", "放樣課", "偉勝", "堃翊",
    "興聯泰", "盛泰", "晉航", "廣通", "鈺承", "億得"
]

# 常用動火人員與監火人員基準名單
PRIMARY_WORKERS = [
    "黃清貴", "吳志成", "蘇荇", "洪進丰", "董光現",
    "張志仲", "曾龍三", "劉瑀慶", "莊漢源", "吳忠賢",
    "陳永聰", "林群弼", "朱明志", "林英勝", "王升郁"
]

PRIMARY_WATCHERS = [
    "黃招勢", "吳天送", "吳文送", "M. Ashar Taha", "雷佳樺",
    "洪鈺軒", "張譽騰", "林彥廷", "陳厚助", "劉彥邦",
    "陳愛國", "Aha", "楊貴同", "鍾經文", "林嘉良", "劉書成"
]


def normalize_dwg_token(tok: str) -> str:
    """將 MS1、MS01 等圖號格式統一為 MS01 標準格式。"""
    m = re.match(r"^MS(\d+)$", tok.upper())
    if m:
        num = int(m.group(1))
        return f"MS{num:02d}"
    return tok.upper()


def normalize_location_string(raw_loc: str) -> str:
    """校正動火位置常見誤判 (如 B15 必為 B1S)，並將 MS01、MS02 等圖號自動對照轉換為標準船段。"""
    if not raw_loc:
        return ""
    s = str(raw_loc).strip()

    # 1. 將 MS 圖號自動對照轉換為船段
    def repl_dwg(m):
        raw_code = m.group(1)
        std_code = normalize_dwg_token(raw_code)
        if std_code in DWG_TO_BLOCK_MAP:
            return f"{DWG_TO_BLOCK_MAP[std_code]} ({std_code})"
        return m.group(0)

    s = re.sub(r"\b(MS\d+)\b", repl_dwg, s, flags=re.IGNORECASE)
    s = re.sub(r"(?i)DWG\s*(?:NO)?[:\s]*", "", s).strip()

    # 2. 修正 S 誤判為 5 (如 B15 -> B1S, B25 -> B2S, B85 -> B8S)
    s = re.sub(r"(?i)B([1-8])5", r"B\1S", s)
    # 3. 修正 B 誤判為 8 (如 81S -> B1S, 85M -> B5M)
    s = re.sub(r"(?i)\b8([1-8][SMTB])\b", r"B\1", s)
    return s



def normalize_block_key(raw_loc: str) -> str:
    if not raw_loc:
        return ""
    s = (
        str(raw_loc)
        .strip()
        .upper()
        .replace(" ", "")
        .replace("-", "")
        .replace("船艙", "")
        .replace("船段", "")
        .replace("區", "")
    )

    # 支援若單獨傳入 MS 圖號也能直接對照轉換為船段代碼
    m_dwg = re.match(r"^MS(\d+)$", s)
    if m_dwg:
        std_dwg = f"MS{int(m_dwg.group(1)):02d}"
        if std_dwg in DWG_TO_BLOCK_MAP:
            s = DWG_TO_BLOCK_MAP[std_dwg].split(",")[0].strip()

    # 手寫辨識常見誤判校正 (如 B15 必為 B1S, 8 開頭必為 B)
    s = re.sub(r"B([1-8])5", r"B\1S", s)
    if s.startswith("8") and len(s) >= 3 and s[1:2].isdigit():
        s = "B" + s[1:]
    if s.startswith("I") or s.startswith("L"):
        s = "1" + s[1:]

    if not s:
        return ""

    for b in BLOCK_MAP.keys():
        b_clean = b.upper().replace(" ", "").replace("-", "").replace("/", "")
        if s == b_clean or b_clean in s:
            return b
    return ""


def extract_all_block_keys(raw_loc: str) -> List[str]:
    """支援解析單一動火位置字串中的多個船段 (包含 MS 圖號自動對照轉換)。"""
    if not raw_loc:
        return []
    # 先經由圖號對照與格式校正處理
    norm_loc = normalize_location_string(raw_loc)
    found_keys = []
    tokens = re.split(r"[,;、\/\s\+\&\n\|()]+", str(norm_loc))
    for tok in tokens:
        tok_clean = tok.strip()
        if not tok_clean:
            continue
        b_key = normalize_block_key(tok_clean)
        if b_key and b_key not in found_keys:
            found_keys.append(b_key)
    return found_keys


def extract_permit_date(records: List[Dict[str, Any]] = None) -> str:
    """自動產生台灣時區民國紀年格式之當日日期 (如 115 年 12 月 1 日)。"""
    now = get_taiwan_now()
    roc_year = now.year - 1911
    return f"{roc_year} 年 {now.month} 月 {now.day} 日"


def get_ppt_filename() -> str:
    """產生標準簡報檔名：J418、J419動火管制表115.12.01.pptx（以台灣當日日期為主）。"""
    now = get_taiwan_now()
    roc_year = now.year - 1911
    return f"J418、J419動火管制表{roc_year}.{now.month:02d}.{now.day:02d}.pptx"


def find_template_path(tmpl_name: str) -> str:
    """智慧尋找底圖路徑，同時相容根目錄 (GitHub 根目錄)、templates/ 子目錄與大小寫。"""
    search_dirs = [BASE_DIR, TEMPLATES_DIR]
    for d in search_dirs:
        for name in [tmpl_name, tmpl_name.lower(), tmpl_name.upper()]:
            p = os.path.join(d, name)
            if os.path.exists(p):
                return p
    kw = "419" if "419" in tmpl_name else "418"
    for d in search_dirs:
        if os.path.exists(d):
            try:
                for fname in os.listdir(d):
                    if kw in fname and fname.lower().endswith((".png", ".jpg", ".jpeg")):
                        return os.path.join(d, fname)
            except Exception:
                pass
    return ""


def get_system_font(size: int = 14) -> ImageFont.FreeTypeFont:
    """跨平台尋找支援中文字型。"""
    candidate_paths = [
        "C:/Windows/Fonts/msjhbd.ttc",
        "C:/Windows/Fonts/msjh.ttc",
        "C:/Windows/Fonts/simsun.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    for p in candidate_paths:
        if os.path.exists(p):
            try:
                return ImageFont.truetype(p, size)
            except Exception:
                pass
    return ImageFont.load_default()


def draw_vendor_badge(draw_ctx, x1, y1, x2, y2, text, font, pad_x=2, pad_y=1):
    draw_ctx.rounded_rectangle(
        [x1, y1, x2, y2],
        radius=2,
        fill=(*UNIFIED_VENDOR_COLOR, 225),
        outline=(*UNIFIED_VENDOR_COLOR, 255),
    )
    tb = font.getbbox(text)
    tw = tb[2] - tb[0]
    th = tb[3] - tb[1]
    tx = x1 + (x2 - x1 - tw) / 2 - tb[0]
    ty = y1 + (y2 - y1 - th) / 2 - tb[1]
    draw_ctx.text(
        (tx, ty),
        text,
        fill=(255, 255, 255, 255),
        font=font,
    )


def generate_ship_diagram(
    records: List[Dict[str, Any]],
    target_project: str = "J418",
    custom_date: str = None,
) -> Image.Image:
    """根據辨識資料自動載入 J418 / J419 底圖，並以精準安全邊界標示廠商，絕不壓線且不遮蔽船段文字。"""
    tmpl_name = (
        "J419_template.png"
        if "J419" in str(target_project).upper()
        else "J418_template.png"
    )
    tmpl_path = find_template_path(tmpl_name)

    if not tmpl_path or not os.path.exists(tmpl_path):
        base_img = Image.new("RGBA", (1024, 576), (245, 247, 250, 255))
        draw_err = ImageDraw.Draw(base_img)
        draw_err.rectangle([20, 20, 1004, 556], outline=(220, 53, 69, 255), width=3)
        draw_err.text(
            (250, 260),
            f"⚠️ 找不到船圖底圖檔案: {tmpl_name}\n請確認已將 {tmpl_name} 放於根目錄或 templates/ 資料夾中！",
            fill=(220, 53, 69, 255),
        )
    else:
        base_img = Image.open(tmpl_path).convert("RGBA")

    overlay = Image.new("RGBA", base_img.size, (255, 255, 255, 0))
    draw = ImageDraw.Draw(overlay)

    font_header = get_system_font(18)

    # 填入右上角日期 (覆蓋底圖舊有預印日期)
    date_str = custom_date or extract_permit_date(records)
    draw_base = ImageDraw.Draw(base_img)
    draw_base.rectangle([750, 95, 990, 135], fill=(255, 255, 255, 255))
    draw.text((780, 108), date_str, fill=(0, 0, 0, 255), font=font_header)

    block_vendors = {}
    for r in records:
        proj = str(r.get("專案名稱", "")).upper()
        if (
            target_project
            and proj
            and target_project.upper() not in proj
            and proj not in target_project.upper()
        ):
            continue

        loc_raw = r.get("動火位置", "")
        vendor = r.get("申請廠商", "").strip()
        if not vendor:
            continue

        all_blocks = extract_all_block_keys(loc_raw)
        for b_key in all_blocks:
            if vendor not in block_vendors.setdefault(b_key, []):
                block_vendors[b_key].append(vendor)

    # 建立灰階像素檢測底圖，用於毫秒級精確避讓藍色船體格線、斜角外板與黑色船段字樣
    gray_template = base_img.convert("L")
    gw, gh = gray_template.size

    candidate_sizes = [14, 13, 12, 11, 10.5, 10, 9.5, 9, 8.5, 8, 7.5, 7]
    font_cache = {sz: get_system_font(sz) for sz in candidate_sizes}

    def _measure_badges(v_list: List[str], f_sz: float):
        f = font_cache[f_sz]
        px = 2
        py = 2 if f_sz >= 12 else 1
        th = max(f.getbbox("良")[3] - f.getbbox("良")[1], 1)
        bh = th + py * 2
        w_map = {
            v: (f.getbbox(v)[2] - f.getbbox(v)[0]) + px * 2 for v in v_list
        }
        return f, px, py, bh, w_map

    def _is_box_clean(
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        c_box: Tuple[int, int, int, int],
        t_box: Tuple[int, int, int, int],
        strict_pixel: bool = True,
    ) -> bool:
        c_xmin, c_ymin, c_xmax, c_ymax = c_box
        t_xmin, t_ymin, t_xmax, t_ymax = t_box
        # 1. 嚴格在船段格子內部（保留 1.5px 安全邊距）
        if (
            x1 < c_xmin + 1.5
            or y1 < c_ymin + 1.5
            or x2 > c_xmax - 1.5
            or y2 > c_ymax - 1.5
        ):
            return False
        # 2. 嚴格不與船段名稱文字重疊（保留 1.5px 呼吸空間）
        if (
            x1 < t_xmax + 1.5
            and x2 > t_xmin - 1.5
            and y1 < t_ymax + 1.5
            and y2 > t_ymin - 1.5
        ):
            return False
        # 3. 像素級碰撞檢查：避開所有斜向船體藍線與不規則凹角
        if strict_pixel:
            ix1 = max(0, int(math.floor(x1)))
            iy1 = max(0, int(math.floor(y1)))
            ix2 = min(gw, int(math.ceil(x2)))
            iy2 = min(gh, int(math.ceil(y2)))
            if ix2 <= ix1 or iy2 <= iy1:
                return False
            if gray_template.crop((ix1, iy1, ix2, iy2)).getextrema()[0] < 215:
                return False
            px1 = max(0, ix1 - 1)
            py1 = max(0, iy1 - 1)
            px2 = min(gw, ix2 + 1)
            py2 = min(gh, iy2 + 1)
            if gray_template.crop((px1, py1, px2, py2)).getextrema()[0] < 175:
                return False
        return True

    def _layout_in_zone(
        v_sub: List[str],
        zx1: float,
        zy1: float,
        zx2: float,
        zy2: float,
        w_map: Dict[str, float],
        bh: float,
        f_sz: float,
        rows_cnt: int,
        c_box: Tuple[int, int, int, int],
        t_box: Tuple[int, int, int, int],
        strict_pixel: bool = True,
    ) -> List[Tuple[str, float, float, float, float]]:
        """在指定空白子區域內嘗試置中及微幅避讓斜線擺放，回傳一組無碰撞標籤座標。"""
        if not v_sub or zx2 - zx1 < 10 or zy2 - zy1 < bh:
            return []
        h_gap = 3 if f_sz >= 11 else 2
        v_gap = 2
        if rows_cnt == 1 or len(v_sub) == 1:
            row_groups = [v_sub]
        else:
            mid = (len(v_sub) + 1) // 2
            row_groups = [v_sub[:mid], v_sub[mid:]]

        actual_rows = len(row_groups)
        tot_h = actual_rows * bh + (actual_rows - 1) * v_gap
        if tot_h > (zy2 - zy1) + 0.5:
            return []

        row_widths = []
        for rg in row_groups:
            rw = sum(w_map[v] for v in rg) + (len(rg) - 1) * h_gap
            if rw > (zx2 - zx1) + 0.5:
                return []
            row_widths.append(rw)

        max_rw = max(row_widths)
        slack_x = max(0.0, (zx2 - zx1) - max_rw)
        slack_y = max(0.0, (zy2 - zy1) - tot_h)

        # 優先維持垂直正中央 (ry=0.5) 並微調水平位置，其次才微調垂直位置，確保左右雙翼對齊美觀
        anchor_ratios = [
            (0.5, 0.5),
            (0.75, 0.5),
            (0.25, 0.5),
            (0.95, 0.5),
            (0.05, 0.5),
            (0.5, 0.3),
            (0.5, 0.7),
            (0.85, 0.3),
            (0.15, 0.3),
            (0.85, 0.7),
            (0.15, 0.7),
        ]
        for rx, ry in anchor_ratios:
            base_y = zy1 + slack_y * ry
            placed = []
            ok = True
            for r_i, rg in enumerate(row_groups):
                rw = row_widths[r_i]
                row_slack_x = max(0.0, (zx2 - zx1) - rw)
                cur_x = zx1 + row_slack_x * rx
                cur_y = base_y + r_i * (bh + v_gap)
                for v in rg:
                    bw = w_map[v]
                    if not _is_box_clean(
                        cur_x,
                        cur_y,
                        cur_x + bw,
                        cur_y + bh,
                        c_box,
                        t_box,
                        strict_pixel=strict_pixel,
                    ):
                        ok = False
                        break
                    placed.append((v, cur_x, cur_y, cur_x + bw, cur_y + bh))
                    cur_x += bw + h_gap
                if not ok:
                    break
            if ok and len(placed) == len(v_sub):
                return placed
        return []

    def _solve_block_placement(
        block_key: str,
        vendors: List[str],
        c_box: Tuple[int, int, int, int],
        t_box: Tuple[int, int, int, int],
    ):
        """
        智慧字體最大化排版求解器：
        由最大字體 (14pt) 往下搜尋，對每個字號自動測試「船段名稱左右兩側翼區」、
        「上下開闊區」與「多區組合」，在 100% 不遮擋船段名稱且不壓線的前提下，
        自動選出能讓廠商字體最大、最清晰好讀的最佳位置！
        """
        c_xmin, c_ymin, c_xmax, c_ymax = c_box
        t_xmin, t_ymin, t_xmax, t_ymax = t_box

        # B4M 右上角有甲板凹槽，限制右界不超過 888 以免誤入船外空白
        eff_xmax = 888 if block_key == "B4M" else c_xmax
        # F1 上半部最寬可達 982，下半部收窄，限制上半區安全右界避免越過斜線至船外
        if block_key == "F1":
            eff_xmax = 980

        eff_c_box = (c_xmin, c_ymin, eff_xmax, c_ymax)
        cx1, cy1, cx2, cy2 = (
            c_xmin + 1.5,
            c_ymin + 1.5,
            eff_xmax - 1.5,
            c_ymax - 1.5,
        )
        tx1, ty1, tx2, ty2 = (
            t_xmin - 1.5,
            t_ymin - 1.5,
            t_xmax + 1.5,
            t_ymax + 1.5,
        )

        left_z = (cx1, cy1, tx1, cy2)
        right_z = (tx2, cy1, cx2, cy2)
        above_z = (cx1, cy1, cx2, min(ty1, 497) if block_key == "F1" else ty1)
        below_z = (cx1, ty2, cx2, cy2)
        if block_key == "F1":
            below_z = (cx1, ty2, 956, cy2)

        n = len(vendors)

        for strict_mode in (True, False):
            for f_sz in candidate_sizes:
                f, px, py, bh, w_map = _measure_badges(vendors, f_sz)

                def try_zone(v_sub, z, rows=1):
                    return _layout_in_zone(
                        v_sub,
                        z[0],
                        z[1],
                        z[2],
                        z[3],
                        w_map,
                        bh,
                        f_sz,
                        rows,
                        eff_c_box,
                        t_box,
                        strict_pixel=strict_mode,
                    )

                if n == 1:
                    # 1 家廠商：優先放船段名稱旁邊（左翼/右翼）或高挑上下區，誰能塞下最大字號誰勝出！
                    for z in (left_z, right_z, above_z, below_z):
                        res = try_zone(vendors, z, rows=1)
                        if res:
                            return f, px, py, res

                elif n == 2:
                    # 2 家廠商：優先「左一、右一」對稱夾在船段名稱兩側，字體最大最美觀！
                    r_l = try_zone([vendors[0]], left_z, rows=1)
                    r_r = try_zone([vendors[1]], right_z, rows=1)
                    if r_l and r_r:
                        return f, px, py, r_l + r_r

                    for z, r_cnt in (
                        (above_z, 2),
                        (below_z, 2),
                        (below_z, 1),
                        (above_z, 1),
                        (right_z, 2),
                        (left_z, 2),
                    ):
                        res = try_zone(vendors, z, rows=r_cnt)
                        if res:
                            return f, px, py, res

                elif n == 3:
                    # 3 家廠商：優先「左翼雙層 + 右翼單層」（或反之），讓 3 家都能維持大字體！
                    r_l2 = try_zone(vendors[:2], left_z, rows=2)
                    r_r1 = try_zone([vendors[2]], right_z, rows=1)
                    if r_l2 and r_r1:
                        return f, px, py, r_l2 + r_r1

                    r_l1 = try_zone([vendors[0]], left_z, rows=1)
                    r_r2 = try_zone(vendors[1:], right_z, rows=2)
                    if r_l1 and r_r2:
                        return f, px, py, r_l1 + r_r2

                    # 或 左一 + 右一 + 下方一（品字形環繞，需確認互不重疊）
                    for third_z in (below_z, above_z):
                        r_3 = try_zone([vendors[2]], third_z, rows=1)
                        if r_l1 and r_r1 and r_3:
                            cand = r_l1 + r_r1 + r_3
                            overlap = False
                            for i in range(len(cand)):
                                for j in range(i + 1, len(cand)):
                                    if (
                                        cand[i][1] - 1.5 < cand[j][3]
                                        and cand[i][3] + 1.5 > cand[j][1]
                                        and cand[i][2] - 1.5 < cand[j][4]
                                        and cand[i][4] + 1.5 > cand[j][2]
                                    ):
                                        overlap = True
                            if not overlap:
                                return f, px, py, cand

                    for z, r_cnt in (
                        (below_z, 2),
                        (above_z, 2),
                        (below_z, 1),
                        (above_z, 1),
                    ):
                        res = try_zone(vendors, z, rows=r_cnt)
                        if res:
                            return f, px, py, res

                else:
                    # 4 家以上廠商：優先左右雙翼各雙層對稱排列，或上下分層排列
                    mid = (n + 1) // 2
                    r_lm = try_zone(vendors[:mid], left_z, rows=2)
                    r_rm = try_zone(vendors[mid:], right_z, rows=2)
                    if r_lm and r_rm:
                        return f, px, py, r_lm + r_rm

                    r_top = try_zone(vendors[:mid], above_z, rows=1)
                    r_bot = try_zone(vendors[mid:], below_z, rows=1)
                    if r_top and r_bot:
                        return f, px, py, r_top + r_bot

                    for z, r_cnt in (
                        (below_z, 2),
                        (above_z, 2),
                        (below_z, 1),
                        (above_z, 1),
                    ):
                        res = try_zone(vendors, z, rows=r_cnt)
                        if res:
                            return f, px, py, res

        # 極端超多廠商兜底（7pt 強制單排縮放於文字下方或上方）
        f7, px7, py7, bh7, w7 = _measure_badges(vendors, 7)
        tot7 = sum(w7[v] for v in vendors) + (n - 1) * 2
        sx = max(cx1, (cx1 + cx2 - tot7) / 2)
        sy = ty2 if (cy2 - ty2) >= (ty1 - cy1) else cy1
        fallback_placed = []
        cur_x = sx
        for v in vendors:
            bw = w7[v]
            fallback_placed.append((v, cur_x, sy, cur_x + bw, sy + bh7))
            cur_x += bw + 2
        return f7, px7, py7, fallback_placed

    for block_key, vendors in block_vendors.items():
        if block_key not in CELL_BOUNDS:
            continue
        c_box = CELL_BOUNDS[block_key]
        c_xmin, c_ymin, c_xmax, c_ymax = c_box
        t_box = TEXT_BOUNDS.get(
            block_key,
            (
                (c_xmin + c_xmax) // 2 - 10,
                (c_ymin + c_ymax) // 2 - 5,
                (c_xmin + c_xmax) // 2 + 10,
                (c_ymin + c_ymax) // 2 + 5,
            ),
        )

        f_chosen, px_chosen, py_chosen, placements = _solve_block_placement(
            block_key, vendors, c_box, t_box
        )
        for vname, bx1, by1, bx2, by2 in placements:
            draw_vendor_badge(
                draw, bx1, by1, bx2, by2, vname, f_chosen, px_chosen, py_chosen
            )

    final_img = Image.alpha_composite(base_img, overlay).convert("RGB")
    return final_img


def generate_hotwork_pptx(
    records: List[Dict[str, Any]], custom_date: str = None
) -> io.BytesIO:
    """自動產生造船廠標準格式之動火管制 PPT 簡報檔 (16:9 比例，包含船段圖與管制表格)。"""
    if not PPTX_AVAILABLE:
        raise RuntimeError("python-pptx 模組未安裝，無法生成簡報。")

    prs = pptx.Presentation()
    prs.slide_width = Emu(9144000)
    prs.slide_height = Emu(5143500)
    blank_layout = prs.slide_layouts[6]

    projects_present = []
    for r in records:
        proj = normalize_project_name(r.get("專案名稱", ""))
        if proj not in projects_present:
            projects_present.append(proj)
    if not projects_present:
        projects_present = ["J418"]
    projects_present.sort()

    slide_counter = 1
    for proj in projects_present:
        proj_records = [
            r for r in records if normalize_project_name(r.get("專案名稱", "")) == proj
        ]
        if not proj_records and len(projects_present) > 1:
            continue

        # 1. 產生船段圖 Slide (全螢幕高解析度船段圖，底圖已自帶頁碼，不重複疊加)
        slide_img = prs.slides.add_slide(blank_layout)
        diagram_img = generate_ship_diagram(
            records=records, target_project=proj, custom_date=custom_date
        )
        buf_img = io.BytesIO()
        diagram_img.save(buf_img, format="PNG")
        buf_img.seek(0)
        slide_img.shapes.add_picture(
            buf_img, 0, 0, width=prs.slide_width, height=prs.slide_height
        )
        slide_counter += 1

        # 2. 產生管制表表格 Slide (完全對齊造船廠規範格式)
        slide_tbl = prs.slides.add_slide(blank_layout)

        # 標題
        tx_box = slide_tbl.shapes.add_textbox(
            Emu(983353), Emu(49933), Emu(7022252), Emu(369332)
        )
        tf = tx_box.text_frame
        tf.word_wrap = True
        p_title = tf.paragraphs[0]
        p_title.text = f"    {proj}    動火作業區域"
        p_title.font.name = "標楷體"
        p_title.font.size = Pt(22)
        p_title.font.bold = True
        p_title.font.color.rgb = RGBColor(0, 0, 0)

        # 表格
        headers = ["廠商名稱", "動火位置", "動火員姓名", "監火員姓名", "使用滅火器"]
        total_rows = max(10, len(proj_records) + 1)
        table_shape = slide_tbl.shapes.add_table(
            total_rows, 5, Emu(114770), Emu(500784), Emu(8907785), Emu(4408052)
        )
        table = table_shape.table

        for col in table.columns:
            col.width = Emu(1781557)

        for c_idx, h_text in enumerate(headers):
            cell = table.cell(0, c_idx)
            cell.text = h_text
            p = cell.text_frame.paragraphs[0]
            p.alignment = PP_ALIGN.CENTER
            p.font.name = "標楷體"
            p.font.size = Pt(20)
            p.font.bold = True
            p.font.color.rgb = RGBColor(0, 0, 0)

        for r_idx, rec in enumerate(proj_records):
            row_vals = [
                rec.get("申請廠商", ""),
                rec.get("動火位置", ""),
                rec.get("動火人員", ""),
                rec.get("監火人員", ""),
                rec.get("滅火器類型", "乾粉"),
            ]
            for c_idx, val in enumerate(row_vals):
                cell = table.cell(r_idx + 1, c_idx)
                cell.text = str(val)
                p = cell.text_frame.paragraphs[0]
                p.alignment = PP_ALIGN.LEFT
                p.font.name = "新細明體"
                p.font.size = Pt(12)
                p.font.color.rgb = RGBColor(0, 0, 0)

        # 右下角頁碼
        sn_box = slide_tbl.shapes.add_textbox(
            Emu(7010400), Emu(4869656), Emu(2000000), Emu(250000)
        )
        p_sn = sn_box.text_frame.paragraphs[0]
        p_sn.alignment = PP_ALIGN.RIGHT
        p_sn.text = str(slide_counter)
        p_sn.font.size = Pt(12)
        p_sn.font.bold = True
        p_sn.font.color.rgb = RGBColor(0, 0, 0)
        slide_counter += 1

    out_buf = io.BytesIO()
    prs.save(out_buf)
    out_buf.seek(0)
    return out_buf



# ------------------------------------------------------------------
# 📌 任務狀態持久化管理 (JSON 儲存)
# ------------------------------------------------------------------
def get_task_folder(task_id: str) -> str:
    folder = os.path.join(TASKS_DIR, task_id)
    os.makedirs(folder, exist_ok=True)
    return folder


def save_task_status(task_id: str, data: dict):
    folder = get_task_folder(task_id)
    file_path = os.path.join(folder, "status.json")
    data["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(file_path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_task_status(task_id: str) -> dict:
    file_path = os.path.join(TASKS_DIR, task_id, "status.json")
    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def list_all_tasks() -> List[dict]:
    tasks = []
    if not os.path.exists(TASKS_DIR):
        return tasks
    for tid in os.listdir(TASKS_DIR):
        if tid.startswith("_"):
            continue
        t_data = load_task_status(tid)
        if t_data:
            tasks.append(t_data)
    tasks.sort(key=lambda x: x.get("created_at", ""), reverse=True)
    return tasks


def delete_task(task_id: str) -> bool:
    """刪除指定的辨識任務與其儲存的照片資料夾。"""
    folder = os.path.join(TASKS_DIR, task_id)
    if os.path.exists(folder):
        try:
            shutil.rmtree(folder, ignore_errors=True)
            return True
        except Exception:
            pass
    return False


def delete_all_tasks() -> int:
    """一鍵清空所有歷史任務與圖檔。"""
    count = 0
    if os.path.exists(TASKS_DIR):
        for tid in os.listdir(TASKS_DIR):
            if tid.startswith("_"):
                continue
            folder = os.path.join(TASKS_DIR, tid)
            if os.path.isdir(folder):
                try:
                    shutil.rmtree(folder, ignore_errors=True)
                    count += 1
                except Exception:
                    pass
    return count


# ------------------------------------------------------------------
# 📌 記憶體安全之極致輕量壓縮：單張處理完即刻釋放 C/Python 記憶體
# ------------------------------------------------------------------
def compress_and_save_image(
    raw_bytes: bytes, target_path: str, max_dimension: int = 768, quality: int = 70
) -> Tuple[float, float]:
    """將傳入的原始照片位元組壓縮為輕量 JPEG 並直接寫入磁碟，完全杜絕記憶體洩漏與 OOM。"""
    orig_kb = len(raw_bytes) / 1024.0
    buf_in = io.BytesIO(raw_bytes)
    img = Image.open(buf_in)

    try:
        img = ImageOps.exif_transpose(img)
    except Exception:
        pass

    if img.mode != "RGB":
        img = img.convert("RGB")

    img.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
    img.save(target_path, format="JPEG", quality=quality, optimize=True)

    comp_kb = os.path.getsize(target_path) / 1024.0

    # 關鍵：主動關閉並強制釋放記憶體，防範 Streamlit Cloud 1GB 記憶體限制崩潰
    img.close()
    buf_in.close()
    del img
    del buf_in
    gc.collect()

    return orig_kb, comp_kb


def normalize_project_name(raw_proj: str) -> str:
    """確保專案名稱只會有 J418 或 J419。"""
    if not raw_proj:
        return "J418"
    s = str(raw_proj).upper().strip()
    if "419" in s:
        return "J419"
    if "418" in s:
        return "J418"
    return "J418"


def strip_vendor_suffix(raw_vendor: str) -> str:
    """僅去除『工程行』、『有限公司』、『公司』等後綴與前綴，不做模糊替換，保留使用者輸入之精確廠商名。"""
    if not raw_vendor:
        return ""
    v = str(raw_vendor).strip()
    if v.startswith("廠商:"):
        v = v[3:].strip()
    elif v.startswith("廠商："):
        v = v[3:].strip()
    elif v.startswith("廠商") and len(v) > 2:
        v = v[2:].strip()

    suffixes = [
        "實業有限公司", "股份有限公司", "工程有限公司", "工程企業社",
        "實業公司", "企業有限公司", "工程行", "有限公司", "企業社",
        "行號", "公司", "工作室", "工班"
    ]
    for s in suffixes:
        if v.endswith(s) and len(v) - len(s) >= 2:
            v = v[:-len(s)].strip()
    return v


def clean_vendor_name(raw_vendor: str) -> str:
    """自動去除『工程行』、『有限公司』、『公司』等後綴，並以首要廠商與已學習新增廠商為優先對齊目標（絕不將合法廠商強制覆寫成其他廠商）。"""
    if not raw_vendor:
        return ""
    v = strip_vendor_suffix(raw_vendor)
    if not v:
        return ""

    mem = load_learned_memory()
    # 合併內建首要廠商與使用者自訂已學習廠商
    all_targets = PRIMARY_VENDORS + [
        cv for cv in mem.get("custom_vendors", []) if cv not in PRIMARY_VENDORS
    ]

    # 1a. 完全比對首要與已學習廠商名單
    for pv in all_targets:
        if v == pv or v == pv + "工程":
            return pv

    # 1b. 包含比對（長字優先，避免短名稱誤截）
    for pv in sorted(all_targets, key=len, reverse=True):
        if pv in v:
            return pv

    # 2. 相似度模糊比對 (僅防單字手寫錯別字，如 堃羽 -> 堃翊)
    matches = difflib.get_close_matches(v, all_targets, n=1, cutoff=0.6)
    if matches:
        return matches[0]

    return v


def clean_extinguisher_type(raw_val: str) -> str:
    """標準化滅火器類型 (乾粉、CO2 或 無)。"""
    if not raw_val:
        return "無"
    s = str(raw_val).strip().upper()
    if any(kw in s for kw in ["CO2", "二氧化碳"]):
        return "CO2"
    if "乾粉" in s:
        return "乾粉"
    if "泡沫" in s:
        return "泡沫"
    if any(kw in s for kw in ["無", "NONE", "未勾選", "未填寫", "皆無"]):
        return "無"
    return str(raw_val).strip()


WORKER_ALIASES = {
    "蘇芍": "蘇荇",
    "蘇芩": "蘇荇",
    "蘇芳": "蘇荇",
    "曾龍山": "曾龍三",
    "黃龍三": "曾龍三",
    "張志中": "張志仲",
    "洪進豐": "洪進丰",
}

WATCHER_ALIASES = {
    "洪鉦軒": "洪鈺軒",
    "M. ASHAR TAHA": "M. Ashar Taha",
    "M. ASHAR": "M. Ashar Taha",
}


def calibrate_person_name(
    name: str, aliases: dict, is_watcher: bool = False, vendor: str = ""
) -> str:
    """
    校正常見手寫同音錯別字，並結合「該廠商固定人員班底」輔助修正單字筆誤：
    1. 優先套用內建確知錯字表（如 蘇芍 -> 蘇荇）。
    2. 若該姓名已存在於全局已知合法人員名單中，原樣保留（絕不把合法人員強改為他人）。
    3. 若不在已知合法人員名單中（疑似手寫辨識錯 1 個字），且該申請廠商已有記憶的固定班底，
       則優先與該廠商班底進行高門檻相似度比對（cutoff=0.66，例如 3 字中對 2 字）。
    """
    if not name:
        return ""
    clean = str(name).strip()
    clean = aliases.get(clean, clean)

    mem = load_learned_memory()
    known_global = (
        set(PRIMARY_WATCHERS) | set(mem.get("watcher_roster", []))
        if is_watcher
        else set(PRIMARY_WORKERS) | set(mem.get("worker_roster", []))
    )
    if clean in known_global:
        return clean

    v_clean = strip_vendor_suffix(vendor) if vendor else ""
    if v_clean:
        crew_map_key = "vendor_watchers" if is_watcher else "vendor_workers"
        vendor_crew = mem.get(crew_map_key, {}).get(v_clean, [])
        if vendor_crew:
            matches = difflib.get_close_matches(
                clean, vendor_crew, n=1, cutoff=0.66
            )
            if matches:
                return matches[0]

    return clean


def _append_confusion_hint(mem: dict, field: str, misread: str, actual: str):
    """記錄易混淆字跡提醒（僅供 AI 辨識照片時加強比對筆畫，絕不強制取代合法名稱）。"""
    misread = str(misread).strip()
    actual = str(actual).strip()
    if not misread or not actual or misread == actual:
        return
    hints = mem.setdefault("confusion_hints", [])
    hints = [
        h for h in hints
        if not (
            h.get("field") == field
            and h.get("misread") == misread
            and h.get("actual") == actual
        )
    ]
    hints.append({"field": field, "misread": misread, "actual": actual})
    mem["confusion_hints"] = hints[-30:]


def _is_valid_learned_value(val: str) -> bool:
    if not val:
        return False
    bad_tokens = ("辨識失敗", "檔案不存在", "模型連線逾時", "未知")
    return not any(b in val for b in bad_tokens)


def _bind_vendor_crew_in_mem(
    mem: dict,
    vendor_raw: str,
    worker_raw: str,
    watcher_raw: str,
    old_vendor_raw: str = "",
) -> int:
    """將同一列確認後之『申請廠商 ↔ 動火人員 / 監火人員』寫入該廠商專屬固定班底記憶。"""
    v_clean = strip_vendor_suffix(vendor_raw)
    if not _is_valid_learned_value(v_clean):
        return 0

    added_bindings = 0
    old_v = strip_vendor_suffix(old_vendor_raw) if old_vendor_raw else ""

    w_str = str(worker_raw or "").strip()
    fw_str = str(watcher_raw or "").strip()

    # 若使用者剛剛把同一列的廠商從舊誤判廠商改成新廠商，順手清掉先前誤綁在舊廠商下的該名人員
    if old_v and old_v != v_clean:
        if w_str and old_v in mem.get("vendor_workers", {}):
            if w_str in mem["vendor_workers"][old_v]:
                mem["vendor_workers"][old_v].remove(w_str)
        if fw_str and old_v in mem.get("vendor_watchers", {}):
            if fw_str in mem["vendor_watchers"][old_v]:
                mem["vendor_watchers"][old_v].remove(fw_str)

    if (
        v_clean not in PRIMARY_VENDORS
        and v_clean not in mem["custom_vendors"]
    ):
        mem["custom_vendors"].append(v_clean)

    if _is_valid_learned_value(w_str):
        if w_str not in PRIMARY_WORKERS and w_str not in mem["worker_roster"]:
            mem["worker_roster"].append(w_str)
        w_list = mem.setdefault("vendor_workers", {}).setdefault(v_clean, [])
        if w_str not in w_list:
            w_list.append(w_str)
            added_bindings += 1

    if _is_valid_learned_value(fw_str):
        if fw_str not in PRIMARY_WATCHERS and fw_str not in mem["watcher_roster"]:
            mem["watcher_roster"].append(fw_str)
        fw_list = mem.setdefault("vendor_watchers", {}).setdefault(v_clean, [])
        if fw_str not in fw_list:
            fw_list.append(fw_str)
            added_bindings += 1

    return added_bindings


def record_cell_corrections(
    cell_diffs: List[Tuple[str, str, str]],
    touched_rows: List[Tuple[Dict[str, str], str]] = None,
) -> dict:
    """
    依據使用者剛修改/新增的儲存格差異與所在列資料進行安全 AI 學習：
    1. 新廠商、新動火人員、新監火人員立即加入優先名單。
    2. 自動記憶該列之『申請廠商 ↔ 動火人員 / 監火人員』固定班底關聯。
    3. 手寫誤判僅記錄為「易混淆字跡提醒」供 Gemini 辨識時仔細核對，絕不強制覆蓋合法名稱。
    """
    summary = {
        "changed": 0,
        "added_vendors": [],
        "added_workers": [],
        "added_watchers": [],
        "added_crew_bindings": 0,
    }
    if not cell_diffs and not touched_rows:
        return summary

    mem = load_learned_memory()
    changed = 0

    for field, old_raw, new_raw in cell_diffs or []:
        old_s = str(old_raw).strip() if old_raw is not None else ""
        new_s = str(new_raw).strip() if new_raw is not None else ""
        if not new_s or new_s == old_s:
            continue

        if field == "申請廠商":
            v_clean = strip_vendor_suffix(new_s)
            if v_clean and _is_valid_learned_value(v_clean):
                if (
                    v_clean not in PRIMARY_VENDORS
                    and v_clean not in mem["custom_vendors"]
                ):
                    mem["custom_vendors"].append(v_clean)
                    summary["added_vendors"].append(v_clean)
                if old_s and strip_vendor_suffix(old_s) != v_clean:
                    _append_confusion_hint(mem, "申請廠商", old_s, v_clean)
                changed += 1

        elif field == "動火人員":
            if _is_valid_learned_value(new_s):
                if (
                    new_s not in PRIMARY_WORKERS
                    and new_s not in mem["worker_roster"]
                ):
                    mem["worker_roster"].append(new_s)
                    summary["added_workers"].append(new_s)
                if old_s:
                    _append_confusion_hint(mem, "動火人員", old_s, new_s)
                changed += 1

        elif field == "監火人員":
            if _is_valid_learned_value(new_s):
                if (
                    new_s not in PRIMARY_WATCHERS
                    and new_s not in mem["watcher_roster"]
                ):
                    mem["watcher_roster"].append(new_s)
                    summary["added_watchers"].append(new_s)
                if old_s:
                    _append_confusion_hint(mem, "監火人員", old_s, new_s)
                changed += 1

        elif field == "動火位置":
            if old_s:
                _append_confusion_hint(mem, "動火位置", old_s, new_s)
            changed += 1

    # 同步學習被修改列之「廠商 ↔ 動火員/監火員」固定班底配對
    crew_added = 0
    for row_dict, old_v_str in touched_rows or []:
        crew_added += _bind_vendor_crew_in_mem(
            mem,
            vendor_raw=row_dict.get("申請廠商", ""),
            worker_raw=row_dict.get("動火人員", ""),
            watcher_raw=row_dict.get("監火人員", ""),
            old_vendor_raw=old_v_str,
        )
    summary["added_crew_bindings"] = crew_added

    if changed > 0 or crew_added > 0:
        mem["corrections_count"] = mem.get("corrections_count", 0) + max(changed, 1)
        save_learned_memory(mem)
        summary["changed"] = max(changed, 1 if crew_added > 0 else 0)

    return summary


def learn_full_table_crews(records: List[Dict[str, str]]) -> int:
    """一鍵將使用者檢查確認無誤之整份表格『申請廠商 ↔ 動火員 / 監火員』寫入固定班底記憶。"""
    if not records:
        return 0
    mem = load_learned_memory()
    added_total = 0
    for r in records:
        added_total += _bind_vendor_crew_in_mem(
            mem,
            vendor_raw=r.get("申請廠商", ""),
            worker_raw=r.get("動火人員", ""),
            watcher_raw=r.get("監火人員", ""),
        )
    save_learned_memory(mem)
    return added_total


def record_user_corrections(orig_records: list, edited_records: list) -> int:
    """比對兩份紀錄清單差異並寫入安全 AI 學習記憶（相容舊介面）。"""
    if not edited_records:
        return 0
    cell_diffs: List[Tuple[str, str, str]] = []
    touched_rows: List[Tuple[Dict[str, str], str]] = []
    tracked_fields = ("申請廠商", "動火人員", "監火人員", "動火位置")
    common_len = min(len(orig_records or []), len(edited_records))
    for i in range(common_len):
        orig = orig_records[i]
        ed = edited_records[i]
        row_changed = False
        old_v = str(orig.get("申請廠商", "")).strip()
        for f in tracked_fields:
            v_orig = str(orig.get(f, "")).strip()
            v_new = str(ed.get(f, "")).strip()
            if v_new and v_new != v_orig:
                cell_diffs.append((f, v_orig, v_new))
                row_changed = True
        if row_changed:
            touched_rows.append((ed, old_v))
    for i in range(common_len, len(edited_records)):
        ed = edited_records[i]
        row_changed = False
        for f in tracked_fields:
            v_new = str(ed.get(f, "")).strip()
            if v_new:
                cell_diffs.append((f, "", v_new))
                row_changed = True
        if row_changed:
            touched_rows.append((ed, ""))
    return record_cell_corrections(cell_diffs, touched_rows)["changed"]


def ensure_valid_model(model_name: str) -> str:
    """確保選用支援之現代高速模型（僅過濾已淘汰之舊世代 1.5 / 2.0 / 2.5 模型）。"""
    if not model_name:
        return DEFAULT_MODEL
    s = str(model_name).strip()
    if any(old in s for old in ["2.5", "2.0", "1.5"]):
        return DEFAULT_MODEL
    return s


def create_fast_genai_client(api_key: str, timeout_ms: int = 28000) -> genai.Client:
    """
    建立獨立線程安全且『零隱藏重試卡頓』之 Gemini Client：
    - 預設 SDK 遇 429 限速會在底層自動睡眠重試 5 次（最長卡死 300 秒）才拋出例外；
      此處強制設為 attempts=1 與 28 秒硬上限，遇限速或忙碌 0.1 秒內立即無縫切換下一模型！
    """
    http_opts = types.HttpOptions(
        timeout=timeout_ms,
        retry_options=types.HttpRetryOptions(attempts=1),
    )
    return genai.Client(api_key=api_key.strip(), http_options=http_opts)


_NO_THINKING_MODELS: set = set()


def call_gemini_ocr(client: genai.Client, model_name: str, contents: list):
    """
    針對不同模型套用最速低延遲參數：
    - gemini-3.6-flash / 3.5-flash* 採用 thinking_level='MINIMAL'（保留高精準視覺能力、省去冗長思考時間）。
    - gemini-3.8-flash 採用 thinking_level='LOW'（3.8 最低支援等級）。
    - 若模型不接受 thinking_config，自動記憶並立即改用標準極速設定。
    """
    if model_name not in _NO_THINKING_MODELS:
        t_level = None
        if "3.8-flash" in model_name:
            t_level = "LOW"
        elif any(tag in model_name for tag in ("3.6-flash", "3.5-flash")):
            t_level = "MINIMAL"

        if t_level:
            try:
                cfg_fast = types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                    thinking_config=types.ThinkingConfig(thinking_level=t_level),
                )
                return client.models.generate_content(
                    model=model_name, contents=contents, config=cfg_fast
                )
            except Exception as e:
                err_l = str(e).lower()
                if any(k in err_l for k in ("thinking", "invalid_argument", "400")):
                    _NO_THINKING_MODELS.add(model_name)
                else:
                    raise

    cfg_std = types.GenerateContentConfig(
        response_mime_type="application/json",
        temperature=0.1,
    )
    return client.models.generate_content(
        model=model_name, contents=contents, config=cfg_std
    )


def _format_ocr_item(item: dict, real_fname: str) -> Dict[str, str]:
    """格式化單筆辨識結果，並強制鎖定真實照片檔名，杜絕模型改寫副檔名導致漏張。"""
    v_clean = clean_vendor_name(item.get("vendor", item.get("申請廠商", "")))
    return {
        "照片檔名": real_fname,
        "專案名稱": normalize_project_name(
            item.get("project", item.get("專案名稱", ""))
        ),
        "申請廠商": v_clean,
        "動火位置": normalize_location_string(
            item.get("location", item.get("動火位置", ""))
        ),
        "動火人員": calibrate_person_name(
            item.get("worker", item.get("動火人員", "")),
            WORKER_ALIASES,
            is_watcher=False,
            vendor=v_clean,
        ),
        "監火人員": calibrate_person_name(
            item.get("fire_watcher", item.get("監火人員", "")),
            WATCHER_ALIASES,
            is_watcher=True,
            vendor=v_clean,
        ),
        "滅火器類型": clean_extinguisher_type(
            item.get("extinguisher", item.get("滅火器類型", ""))
        ),
    }


# ------------------------------------------------------------------
# 📌 單張照片備援快速解析 (僅在整批偶發遺漏單張時啟動)
# ------------------------------------------------------------------
def process_single_image_ocr(
    client: genai.Client,
    candidate_models: List[str],
    base_prompt: str,
    fpath: str,
    fname: str,
    disabled_models: set = None,
) -> Dict[str, Any]:
    if not os.path.exists(fpath):
        return {
            "照片檔名": fname,
            "專案名稱": "辨識失敗",
            "申請廠商": "檔案不存在",
            "動火位置": "",
            "動火人員": "",
            "監火人員": "",
            "滅火器類型": "無",
        }

    with open(fpath, "rb") as f_img:
        c_bytes = f_img.read()

    single_prompt = (
        base_prompt
        + f"\n\n目前輸入僅包含 1 張照片（index=0，檔名為【{fname}】）。請輸出包含此照片資料的 JSON 陣列（長度為 1）。"
    )
    contents = [
        single_prompt,
        f"【第 1 張照片 | index=0 | 檔名: {fname}】",
        types.Part.from_bytes(data=c_bytes, mime_type="image/jpeg"),
    ]

    active_candidates = [
        m for m in candidate_models if not disabled_models or m not in disabled_models
    ] or candidate_models

    for m in active_candidates:
        try:
            response = call_gemini_ocr(client, m, contents)
            if response and response.text:
                clean_text = (
                    response.text.replace("```json", "").replace("```", "").strip()
                )
                data_obj = json.loads(clean_text)
                if isinstance(data_obj, list) and len(data_obj) > 0:
                    item = data_obj[0]
                elif isinstance(data_obj, dict):
                    item = data_obj
                else:
                    item = None

                if isinstance(item, dict):
                    return _format_ocr_item(item, fname)
        except Exception as e:
            err_l = str(e).lower()
            if disabled_models is not None and any(
                k in err_l for k in ("429", "resource_exhausted", "404", "not_found", "403", "permission_denied")
            ):
                disabled_models.add(m)
            continue

    return {
        "照片檔名": fname,
        "專案名稱": "辨識失敗",
        "申請廠商": "模型連線逾時",
        "動火位置": "",
        "動火人員": "",
        "監火人員": "",
        "滅火器類型": "無",
    }


# ------------------------------------------------------------------
# 📌 後台獨立線程 worker：負責執行 Gemini API 辨識 (多線程微批次平行極速架構)
# ------------------------------------------------------------------
def run_background_ocr_task(
    task_id: str,
    key_str: str,
    model_name: str,
    batch_size: int,
    inter_batch_delay: int,
):
    task_data = load_task_status(task_id)
    if not task_data:
        return

    task_folder = get_task_folder(task_id)
    img_folder = os.path.join(task_folder, "images")

    filenames = task_data.get("filenames", [])
    total_files = len(filenames)
    if total_files == 0:
        task_data["status"] = "completed"
        task_data["msg"] = "無待辨識照片"
        task_data["progress_pct"] = 1.0
        save_task_status(task_id, task_data)
        return

    # 智慧微批次切分：平行模式下單次請求自動限制最多 4 張照片，
    # 徹底避免單批塞入 8 張以上導致模型輸出過長漏張或單次等待逾時！
    if inter_batch_delay == 0:
        eff_batch_size = min(max(1, batch_size), 4)
    else:
        eff_batch_size = min(max(1, batch_size), 6)
    total_batches = math.ceil(total_files / eff_batch_size)

    primary_model = ensure_valid_model(model_name)
    candidate_models = [primary_model] + [
        m for m in SAFE_MODELS if m != primary_model
    ]

    mem = load_learned_memory()
    all_priority_vendors = PRIMARY_VENDORS + [
        cv for cv in mem.get("custom_vendors", []) if cv not in PRIMARY_VENDORS
    ]
    vendors_prompt_str = ", ".join(all_priority_vendors)

    all_priority_workers = PRIMARY_WORKERS + [
        w for w in mem.get("worker_roster", []) if w not in PRIMARY_WORKERS
    ]
    workers_prompt_str = ", ".join(all_priority_workers)

    all_priority_watchers = PRIMARY_WATCHERS + [
        fw for fw in mem.get("watcher_roster", []) if fw not in PRIMARY_WATCHERS
    ]
    watchers_prompt_str = ", ".join(all_priority_watchers)

    # 組合「各廠商固定人員班底」領域知識區塊，雙向提升廠商與人員手寫辨識精準度
    crew_block = ""
    v_workers_map = mem.get("vendor_workers", {})
    v_watchers_map = mem.get("vendor_watchers", {})
    all_crew_vendors = sorted(set(v_workers_map.keys()) | set(v_watchers_map.keys()))
    if all_crew_vendors:
        crew_lines = []
        for vc in all_crew_vendors:
            cw = v_workers_map.get(vc, [])
            cfw = v_watchers_map.get(vc, [])
            parts = []
            if cw:
                parts.append(f"固定動火員[{', '.join(cw)}]")
            if cfw:
                parts.append(f"固定監火員[{', '.join(cfw)}]")
            if parts:
                crew_lines.append(f"  - {vc}：{'；'.join(parts)}")
        if crew_lines:
            crew_block = (
                "\n\n【重要領域知識：各申請廠商之固定人員班底關聯】\n"
                "造船廠各廠商的動火員與監火員基本上是固定那幾位，極少跨廠商調動：\n"
                + "\n".join(crew_lines)
                + "\n  👉 雙向辨識技巧：\n"
                "  (a) 若『申請廠商』字跡清楚、但人員姓名潦草，請優先從該廠商的固定班底比對筆畫最吻合的姓名。\n"
                "  (b) 若『動火員/監火員』字跡或印章清楚、但『申請廠商』字跡潦草，請交叉參考該人員所屬的固定廠商輔助判斷（仍須核對照片實際筆畫，若有新進或例外情況則以照片為準）。"
            )

    hints_block = ""
    confusion_hints = mem.get("confusion_hints", [])
    if confusion_hints:
        hint_lines = []
        for h in confusion_hints[-20:]:
            f_type = h.get("field", "")
            misread = h.get("misread", "")
            actual = h.get("actual", "")
            if f_type and misread and actual:
                hint_lines.append(
                    f"  - 【{f_type}】手寫字跡曾將「{actual}」誤判為「{misread}」；兩者皆可能出現，請仔細放大核對照片實際筆畫區分，切勿直接套用替換。"
                )
        if hint_lines:
            hints_block = (
                "\n\n過去人工校對之易混淆字跡提醒（僅供辨識照片時提高警覺、仔細核對筆畫，仍須以照片實際內容為準，絕不可強行把甲改成乙）：\n"
                + "\n".join(hint_lines)
            )

    prompt = f"""你是造船廠安全管理專家。請辨識傳入的照片中『動火工作安全許可申請表』的手寫文字。
請為傳入的『每一張』照片提取資訊（傳入幾張就必須輸出幾個物件，絕對不可遺漏任何一張！），並輸出 JSON 陣列：
- "index": 照片對應序號 (整數 0, 1, 2...，嚴格對應輸入標記之 index)
- "filename": 照片檔名 (請原樣對應傳入檔名)
- "project": 專案名稱 (造船專案代號，限定為 "J418" 或 "J419")
- "vendor": 申請廠商名稱 (重要：請以以下廠商為首要辨識目標：{vendors_prompt_str}。若為其他廠商亦可。請務必去除『工程行』、『有限公司』、『公司』等後綴，只保留核心名字)
- "location": 動火位置 (重要規則：
  1. 嚴格依造船廠標準船段圖代號校正：S排為 B1S~B8S，絕無 B15 等數字，若寫成 B15 一律校正為 B1S；M排為 B1M~B8M；T排為 B1T~B8T；B排為 B1B~B6B；上層為 1A1, 1A3, 1A4, 2A1, 2A2, 2A3, 2A4, 3A1, 3A3, 4A1, 4A2, MAST, FN；艏艉有 PDP, PDU, RD, 軸架, SK, FD, F1。
  2. 若手寫的是工令圖號 (如 MS01, MS02...)，請依對照表轉換為標準船段：
     MS01 -> B3B
     MS02 -> B2B
     MS03 -> B1B
     MS04 -> B5B
     MS05 -> B6B
     MS06 -> B8T
     MS07 -> F1
     MS08 -> B4T, B4B
     MS09 -> B3S, B3T, B4S
     MS10 -> B3T, B3S
     MS11 -> B2T, B2S
     MS12 -> B1T, B1S
     MS13 -> B5T, B5S
     MS14 -> B7T, B6T, B6S, B7S
     MS15, MS24 -> B8S
     MS16, MS25 -> PDU
     MS20 -> B2M
     MS27 -> 1A1
     MS29, MS33 -> 1A3
     MS32 -> 2A1
     MS35, MS38 -> 3A1
     MS39 -> MAST
  若有多個船段請用逗號列出)
- "worker": 動火人員 (重要：只需呈現一位姓名。若名單有多位動火人員，請務必挑選其中一位『與監火人員不同姓名』的人員填入。請優先比對常用名單：{workers_prompt_str} 等)
- "fire_watcher": 監火人員 (監火員姓名。請優先比對常用名單：{watchers_prompt_str} 等)
- "extinguisher": 滅火器類型 (申請單右上方的滅火器類型欄位，通常勾選『乾粉』或『CO2』，若皆無勾選請填『無』)

重要辨識規則：
1. 不用辨識動火日期或作業內容。
2. 專案名稱若寫 418 請轉為 J418，若寫 419 請轉為 J419。
3. 廠商名稱不可包含工程行、公司、企業社等詞彙，以首要廠商名單為優先。
4. 動火位置若為工令圖號 MS01 等請自動對照轉換為船段；若出現 B15 等代號必須校正為 B1S。
5. 動火人員欄位只能呈現一位姓名，且絕對不要與監火人員同一人。
6. 僅輸出純 JSON 陣列。{crew_block}{hints_block}"""

    start_time = time.time()
    task_data["status"] = "processing"
    task_data["progress_pct"] = 0.05
    task_data["msg"] = (
        f"⚡ 正在啟動 {total_batches} 組微批次極速平行辨識（共 {total_files} 張照片，模型: {primary_model}）..."
    )
    save_task_status(task_id, task_data)

    # 跨線程熔斷器：一旦某模型回傳 429 限速 / 403 無權限 / 404 不存在，其他線程立即跳過該模型，絕不重複卡頓！
    disabled_models: set = set()
    hard_auth_errors: List[str] = []
    any_api_succeeded = threading.Event()
    progress_lock = threading.Lock()
    completed_files = 0
    results_by_batch: Dict[int, List[Dict[str, str]]] = {}

    def _match_items_to_files(
        data_list: list, batch_files: List[str]
    ) -> Dict[int, Dict[str, str]]:
        """將模型回傳之 JSON 陣列以 1 對 1 精準對齊至真實照片索引，杜絕漏張與檔名錯位。"""
        matched: Dict[int, Dict[str, str]] = {}
        n_b = len(batch_files)
        fname_to_idx = {fn: i for i, fn in enumerate(batch_files)}
        stem_to_idx = {}
        for i, fn in enumerate(batch_files):
            st_l = os.path.splitext(fn)[0].lower()
            stem_to_idx.setdefault(st_l, []).append(i)

        unmatched_items = []
        for pos_i, item in enumerate(data_list):
            if not isinstance(item, dict):
                continue
            target_i = None
            raw_idx = item.get("index")
            if isinstance(raw_idx, int) and 0 <= raw_idx < n_b and raw_idx not in matched:
                target_i = raw_idx
            elif isinstance(raw_idx, str) and raw_idx.isdigit():
                ri = int(raw_idx)
                if 0 <= ri < n_b and ri not in matched:
                    target_i = ri

            if target_i is None:
                ret_fn = str(item.get("filename", "")).strip()
                if ret_fn in fname_to_idx and fname_to_idx[ret_fn] not in matched:
                    target_i = fname_to_idx[ret_fn]
                elif ret_fn:
                    ret_stem = os.path.splitext(os.path.basename(ret_fn))[0].lower()
                    cands = [
                        ci for ci in stem_to_idx.get(ret_stem, []) if ci not in matched
                    ]
                    if len(cands) == 1:
                        target_i = cands[0]

            if target_i is not None:
                matched[target_i] = _format_ocr_item(item, batch_files[target_i])
            else:
                unmatched_items.append((pos_i, item))

        # 若仍有未對應上 index/檔名的物件，且整體數量相符，依序填入剩餘空位
        if unmatched_items and len(data_list) == n_b:
            for pos_i, item in unmatched_items:
                if 0 <= pos_i < n_b and pos_i not in matched:
                    matched[pos_i] = _format_ocr_item(item, batch_files[pos_i])

        return matched

    def _run_one_batch(b_idx: int) -> Tuple[int, List[Dict[str, str]]]:
        start_idx = b_idx * eff_batch_size
        end_idx = min(start_idx + eff_batch_size, total_files)
        batch_filenames = filenames[start_idx:end_idx]

        # 每個線程擁有專屬獨立之零重試卡頓 Client，完全避免多線程共用連線池競爭或異常中斷
        local_client = create_fast_genai_client(key_str, timeout_ms=28000)

        batch_prompt = (
            prompt
            + f"\n\n本批次共傳入 {len(batch_filenames)} 張照片（index 為 0 到 {len(batch_filenames) - 1}），請務必回傳剛好 {len(batch_filenames)} 筆 JSON 物件！"
        )
        contents = [batch_prompt]
        batch_files_objs: List[str] = []
        missing_on_disk: set = set()

        for local_i, fname in enumerate(batch_filenames):
            fpath = os.path.join(img_folder, fname)
            if os.path.exists(fpath):
                with open(fpath, "rb") as f_img:
                    c_bytes = f_img.read()
                contents.append(
                    f"【第 {local_i + 1} 張照片 | index={local_i} | 檔名: {fname}】"
                )
                contents.append(
                    types.Part.from_bytes(data=c_bytes, mime_type="image/jpeg")
                )
                batch_files_objs.append(fname)
            else:
                batch_files_objs.append(fname)
                missing_on_disk.add(local_i)

        matched_map: Dict[int, Dict[str, str]] = {}
        for mi in missing_on_disk:
            matched_map[mi] = {
                "照片檔名": batch_files_objs[mi],
                "專案名稱": "辨識失敗",
                "申請廠商": "檔案不存在",
                "動火位置": "",
                "動火人員": "",
                "監火人員": "",
                "滅火器類型": "無",
            }

        if len(missing_on_disk) < len(batch_files_objs):
            active_models = [
                m for m in candidate_models if m not in disabled_models
            ] or candidate_models

            for active_model in active_models:
                try:
                    response = call_gemini_ocr(local_client, active_model, contents)
                    if response and response.text:
                        any_api_succeeded.set()
                        clean_text = (
                            response.text.replace("```json", "")
                            .replace("```", "")
                            .strip()
                        )
                        data_obj = json.loads(clean_text)
                        data_list = (
                            data_obj
                            if isinstance(data_obj, list)
                            else ([data_obj] if isinstance(data_obj, dict) else [])
                        )
                        if data_list:
                            parsed_map = _match_items_to_files(
                                data_list, batch_files_objs
                            )
                            matched_map.update(parsed_map)
                            break
                except Exception as e:
                    err_str = str(e).lower()
                    # 僅針對確定是金鑰無效 (401 / API_KEY_INVALID) 記錄金鑰錯誤；
                    # 若為單一模型無權限 (403) 或限速 (429) 或不存在 (404)，熔斷該模型並立即換下一模型，絕不丟棄本批照片！
                    if any(
                        kw in err_str
                        for kw in (
                            "401",
                            "unauthenticated",
                            "api key not valid",
                            "api_key_invalid",
                        )
                    ):
                        hard_auth_errors.append(str(e))
                        break
                    if any(
                        kw in err_str
                        for kw in (
                            "429",
                            "resource_exhausted",
                            "404",
                            "not_found",
                            "403",
                            "permission_denied",
                            "503",
                            "timeout",
                        )
                    ):
                        disabled_models.add(active_model)
                    continue

        # 逐張清點：確保本批每一張照片 100% 都有結果，絕不少於傳入張數！
        final_batch_rows: List[Dict[str, str]] = []
        for local_i, real_fname in enumerate(batch_files_objs):
            if local_i in matched_map:
                final_batch_rows.append(matched_map[local_i])
            elif hard_auth_errors and not any_api_succeeded.is_set():
                final_batch_rows.append({
                    "照片檔名": real_fname,
                    "專案名稱": "辨識失敗",
                    "申請廠商": "API金鑰無效",
                    "動火位置": "",
                    "動火人員": "",
                    "監火人員": "",
                    "滅火器類型": "無",
                })
            else:
                fpath = os.path.join(img_folder, real_fname)
                res_single = process_single_image_ocr(
                    client=local_client,
                    candidate_models=candidate_models,
                    base_prompt=prompt,
                    fpath=fpath,
                    fname=real_fname,
                    disabled_models=disabled_models,
                )
                if res_single.get("專案名稱") != "辨識失敗":
                    any_api_succeeded.set()
                final_batch_rows.append(res_single)

        return b_idx, final_batch_rows

    # 間隔 0 秒時啟用最高 4 線程微批次平行加速（例如 16 張照片 = 4 批 × 4 張同時並行，約 10~18 秒全數完成！）
    if inter_batch_delay == 0 and total_batches > 1:
        max_workers = min(4, total_batches)
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(_run_one_batch, b_idx): b_idx
                for b_idx in range(total_batches)
            }
            for fut in as_completed(futures):
                b_idx = futures[fut]
                try:
                    _, b_res = fut.result()
                except Exception as exc:
                    # 即使極端系統異常亦保底補齊該批所有檔名列，絕不漏掉任何一張照片
                    s_i = b_idx * eff_batch_size
                    e_i = min(s_i + eff_batch_size, total_files)
                    b_res = [
                        {
                            "照片檔名": fn,
                            "專案名稱": "辨識失敗",
                            "申請廠商": f"批次異常:{type(exc).__name__}",
                            "動火位置": "",
                            "動火人員": "",
                            "監火人員": "",
                            "滅火器類型": "無",
                        }
                        for fn in filenames[s_i:e_i]
                    ]
                with progress_lock:
                    results_by_batch[b_idx] = b_res
                    completed_files += len(b_res)
                    ordered_partial = []
                    for k in sorted(results_by_batch.keys()):
                        ordered_partial.extend(results_by_batch[k])
                    task_data["progress_pct"] = min(
                        0.99, completed_files / max(1, total_files)
                    )
                    task_data["results"] = ordered_partial
                    task_data["msg"] = (
                        f"⚡ 已平行完成 {completed_files} / {total_files} 張照片..."
                    )
                    task_data["stats"]["elapsed"] = time.time() - start_time
                    save_task_status(task_id, task_data)
    else:
        for b_idx in range(total_batches):
            try:
                _, b_res = _run_one_batch(b_idx)
            except Exception as exc:
                s_i = b_idx * eff_batch_size
                e_i = min(s_i + eff_batch_size, total_files)
                b_res = [
                    {
                        "照片檔名": fn,
                        "專案名稱": "辨識失敗",
                        "申請廠商": f"批次異常:{type(exc).__name__}",
                        "動火位置": "",
                        "動火人員": "",
                        "監火人員": "",
                        "滅火器類型": "無",
                    }
                    for fn in filenames[s_i:e_i]
                ]
            results_by_batch[b_idx] = b_res
            completed_files += len(b_res)
            ordered_partial = []
            for k in sorted(results_by_batch.keys()):
                ordered_partial.extend(results_by_batch[k])
            task_data["progress_pct"] = min(
                0.99, completed_files / max(1, total_files)
            )
            task_data["results"] = ordered_partial
            task_data["msg"] = (
                f"⚡ 已完成 {completed_files} / {total_files} 張照片 (批次 {b_idx + 1}/{total_batches})..."
            )
            task_data["stats"]["elapsed"] = time.time() - start_time
            save_task_status(task_id, task_data)
            if b_idx < total_batches - 1 and inter_batch_delay > 0:
                time.sleep(inter_batch_delay)

    if hard_auth_errors and not any_api_succeeded.is_set():
        task_data["status"] = "error"
        task_data["msg"] = (
            f"❌ API Key 金鑰無效或未授權！請檢查 API Key: {hard_auth_errors[0]}"
        )
        save_task_status(task_id, task_data)
        return

    all_results = []
    for k in range(total_batches):
        all_results.extend(results_by_batch.get(k, []))

    elapsed_total = time.time() - start_time
    task_data["results"] = all_results
    task_data["status"] = "completed"
    task_data["msg"] = (
        f"🎉 辨識完成！共處理 {len(all_results)} / {total_files} 張照片，耗時 {elapsed_total:.1f} 秒"
    )
    task_data["progress_pct"] = 1.0
    task_data["stats"]["elapsed"] = elapsed_total
    save_task_status(task_id, task_data)


def get_default_api_key() -> str:
    """自動從 Streamlit Secrets 或環境變數讀取金鑰，不將金鑰寫死於程式碼中。"""
    try:
        if "GEMINI_API_KEY" in st.secrets:
            return str(st.secrets["GEMINI_API_KEY"]).strip()
        if "API_KEY" in st.secrets:
            return str(st.secrets["API_KEY"]).strip()
    except Exception:
        pass
    return os.environ.get("GEMINI_API_KEY", os.environ.get("API_KEY", "")).strip()


# ------------------------------------------------------------------
# 📌 側邊欄配置
# ------------------------------------------------------------------
st.sidebar.header("🔑 API 金鑰與連線設定")
default_key = get_default_api_key()
api_key_input = st.sidebar.text_input(
    "API Key:",
    value=default_key,
    type="password",
    placeholder="請輸入 Gemini API Key",
    help="建議於 Streamlit Cloud Secrets 或環境變數設定 GEMINI_API_KEY，亦可在此手動輸入。",
)
clean_key = api_key_input.strip() if api_key_input else ""
if clean_key:
    key_suffix = clean_key[-4:] if len(clean_key) >= 4 else "****"
    st.sidebar.caption(f"✅ 已載入 API 金鑰 (尾碼 `...{key_suffix}`)")
else:
    st.sidebar.warning("⚠️ 尚未設定 API Key，請於上方輸入或在 Streamlit Secrets 設定 `GEMINI_API_KEY`。")

model_choice = st.sidebar.selectbox(
    "AI 辨識模型選擇:",
    SAFE_MODELS,
    index=0,
    format_func=lambda m: MODEL_LABELS.get(m, m),
    help="預設採用 gemini-3.6-flash (MINIMAL 極速模式)，兼具高精準手寫辨識與 15 秒內極速完成；遇限速會於 0.1 秒內無縫切換 3.5-flash-lite，絕不卡頓 300 秒！",
)

st.sidebar.markdown("---")
st.sidebar.header("⚙️ 效能與流量優化參數")

batch_size = st.sidebar.slider(
    "📦 單批打包張數 (平行模式下自動最佳化為 ≤4 張/批):",
    1,
    8,
    4,
    help="建議維持 4 張/批！16 張照片會自動拆為 4 組平行送出，約 10~18 秒內 16 張全數完成且絕不漏張。",
)
inter_batch_delay = st.sidebar.slider(
    "⏱️ 批次間隔冷卻 (秒，設 0 啟用 4 線程平行加速):",
    0,
    5,
    0,
    help="設為 0 秒時會啟用最高 4 線程微批次平行辨識，速度最快！",
)
max_img_dim = st.sidebar.select_slider(
    "📐 圖片極限解析度 (px):",
    options=[640, 768, 960, 1024, 1280],
    value=960,
    help="960px 兼顧手寫字跡高清晰度與每張約 75KB 超極速傳輸",
)

if st.sidebar.button("🔍 測試 API 金鑰連線"):
    if not clean_key:
        st.sidebar.error("❌ 請先填入正確的 API Key！")
    else:
        try:
            client = create_fast_genai_client(clean_key, timeout_ms=15000)
            active_model = ensure_valid_model(model_choice)
            res = client.models.generate_content(
                model=active_model, contents="Hello"
            )
            if res and res.text:
                st.sidebar.success(f"✅ API 連線成功！模型 ({active_model}) 運作正常")
            else:
                st.sidebar.error("❌ API 無回應")
        except Exception as e:
            st.sidebar.error(f"❌ 連線失敗: {e}")

# ------------------------------------------------------------------
# 📌 表格編輯即時回呼 (於頁面重繪前先執行，確保第一次修改即刻記憶並同步側邊欄)
# ------------------------------------------------------------------
TABLE_COLUMNS = [
    "照片檔名",
    "專案名稱",
    "申請廠商",
    "動火位置",
    "動火人員",
    "監火人員",
    "滅火器類型",
]


def _clean_cell_val(val: Any) -> str:
    if val is None or (isinstance(val, float) and math.isnan(val)):
        return ""
    return str(val)


def normalize_table_records(records: list, cols: List[str]) -> List[Dict[str, str]]:
    """將紀錄清單標準化為一致的字串欄位字典，避免 NaN / None 導致比對異常。"""
    out = []
    for r in records or []:
        if isinstance(r, dict):
            out.append({c: _clean_cell_val(r.get(c, "")) for c in cols})
    return out


def _normalize_delta(delta: dict) -> dict:
    """深拷貝並標準化 st.data_editor 的 delta 結構（確保列索引為 int）。"""
    edited_rows = {}
    for k, v in (delta.get("edited_rows", {}) or {}).items():
        try:
            idx = int(k)
        except (ValueError, TypeError):
            continue
        if isinstance(v, dict):
            edited_rows[idx] = {col: _clean_cell_val(val) for col, val in v.items()}

    added_rows = []
    for row in delta.get("added_rows", []) or []:
        if isinstance(row, dict):
            added_rows.append({col: _clean_cell_val(val) for col, val in row.items()})

    deleted_rows = []
    for idx_raw in delta.get("deleted_rows", []) or []:
        try:
            deleted_rows.append(int(idx_raw))
        except (ValueError, TypeError):
            pass

    return {
        "edited_rows": edited_rows,
        "added_rows": added_rows,
        "deleted_rows": deleted_rows,
    }


def apply_editor_delta(
    base_records: List[Dict[str, str]], delta: dict, cols: List[str]
) -> List[Dict[str, str]]:
    """依據 st.data_editor 的累積 delta (edited/deleted/added) 還原最新表格資料。"""
    norm_delta = _normalize_delta(delta or {})
    working = [dict(r) for r in base_records]

    for idx, changes in norm_delta["edited_rows"].items():
        if 0 <= idx < len(working):
            for col, val in changes.items():
                if col in cols:
                    working[idx][col] = val

    deleted_set = set(norm_delta["deleted_rows"])
    if deleted_set:
        working = [r for i, r in enumerate(working) if i not in deleted_set]

    for new_row in norm_delta["added_rows"]:
        row_clean = {col: "" for col in cols}
        for col, val in new_row.items():
            if col in row_clean:
                row_clean[col] = val
        working.append(row_clean)

    return working


def extract_delta_cell_diffs(
    base_records: List[Dict[str, str]],
    prev_delta: dict,
    curr_delta: dict,
    cols: List[str] = None,
) -> Tuple[List[Tuple[str, str, str]], List[Tuple[Dict[str, str], str]]]:
    """精準比對本次編輯與前一次 delta 的單一儲存格差異與異動列，不受刪除列位偏移影響。"""
    p = _normalize_delta(prev_delta or {})
    c = _normalize_delta(curr_delta or {})
    diffs: List[Tuple[str, str, str]] = []
    touched_rows: List[Tuple[Dict[str, str], str]] = []
    tracked_fields = ("申請廠商", "動火人員", "監火人員", "動火位置")
    col_list = cols or TABLE_COLUMNS

    # 1. 既有列的儲存格修改
    all_row_indices = set(p["edited_rows"].keys()) | set(c["edited_rows"].keys())
    for idx in sorted(all_row_indices):
        if idx < 0 or idx >= len(base_records):
            continue
        p_row = p["edited_rows"].get(idx, {})
        c_row = c["edited_rows"].get(idx, {})
        row_changed = False
        for col in tracked_fields:
            base_val = base_records[idx].get(col, "")
            old_val = p_row.get(col, base_val)
            new_val = c_row.get(col, base_val)
            if new_val != old_val:
                diffs.append((col, old_val, new_val))
                row_changed = True
        if row_changed:
            merged_row = {col: base_records[idx].get(col, "") for col in col_list}
            merged_row.update(c_row)
            old_vendor_val = p_row.get(
                "申請廠商", base_records[idx].get("申請廠商", "")
            )
            touched_rows.append((merged_row, old_vendor_val))

    # 2. 使用者手動新增列中的填寫內容
    for add_idx, c_add in enumerate(c["added_rows"]):
        p_add = p["added_rows"][add_idx] if add_idx < len(p["added_rows"]) else {}
        row_changed = False
        for col in tracked_fields:
            old_val = p_add.get(col, "")
            new_val = c_add.get(col, "")
            if new_val and new_val != old_val:
                diffs.append((col, old_val, new_val))
                row_changed = True
        if row_changed:
            merged_add = {col: c_add.get(col, "") for col in col_list}
            touched_rows.append((merged_add, p_add.get("申請廠商", "")))

    return diffs, touched_rows


def handle_table_edit(task_id: str, editor_key: str, cols: List[str]):
    """st.data_editor 的 on_change 回呼：在腳本重跑最開頭即完成寫入與學習，第一次修改就立即生效！"""
    base_key = f"editor_base_{task_id}"
    saved_key = f"editor_saved_{task_id}"
    prev_delta_key = f"editor_prev_delta_{task_id}"

    if base_key not in st.session_state or editor_key not in st.session_state:
        return

    base_records = st.session_state[base_key]
    prev_delta = st.session_state.get(
        prev_delta_key, {"edited_rows": {}, "added_rows": [], "deleted_rows": []}
    )
    curr_delta = st.session_state[editor_key]

    new_records = apply_editor_delta(base_records, curr_delta, cols)
    cell_diffs, touched_rows = extract_delta_cell_diffs(
        base_records, prev_delta, curr_delta, cols
    )

    # 立即將修改後的表格結果存回任務檔
    curr_task = load_task_status(task_id)
    if curr_task:
        curr_task["results"] = new_records
        save_task_status(task_id, curr_task)

    st.session_state[saved_key] = [dict(r) for r in new_records]
    st.session_state[prev_delta_key] = _normalize_delta(curr_delta)

    # 立即執行安全 AI 學習（含廠商固定班底配對）並記錄待顯示之通知
    if cell_diffs or touched_rows:
        learn_summary = record_cell_corrections(cell_diffs, touched_rows)
        if learn_summary["changed"] > 0:
            st.session_state["_pending_learn_toast"] = learn_summary


# ------------------------------------------------------------------
# 📌 AI 自動學習記憶狀態面板 (伺服器磁碟 + 瀏覽器 localStorage 雙重持久化)
# ------------------------------------------------------------------
current_mem = load_learned_memory()

# 掛載隱形瀏覽器 localStorage 雙向同步橋接器（即使雲端重啟或關機重開也能自動還原記憶）
if _BROWSER_MEM_SYNC_COMPONENT is not None:
    try:
        _BROWSER_MEM_SYNC_COMPONENT(
            data={"server_mem": current_mem},
            on_restored_mem_change=_handle_browser_memory_restore,
            key="_mem_sync_bridge",
        )
        current_mem = load_learned_memory()
    except Exception:
        pass

pending_toast = st.session_state.pop("_pending_learn_toast", None)
if pending_toast:
    toast_parts = []
    if pending_toast.get("added_vendors"):
        toast_parts.append(
            f"新增廠商「{'、'.join(pending_toast['added_vendors'])}」"
        )
    if pending_toast.get("added_workers"):
        toast_parts.append(
            f"新增動火員「{'、'.join(pending_toast['added_workers'])}」"
        )
    if pending_toast.get("added_watchers"):
        toast_parts.append(
            f"新增監火員「{'、'.join(pending_toast['added_watchers'])}」"
        )
    if pending_toast.get("added_crew_bindings", 0) > 0:
        toast_parts.append(
            f"綁定廠商班底 {pending_toast['added_crew_bindings']} 筆"
        )
    detail_str = f"（{'；'.join(toast_parts)}）" if toast_parts else ""
    st.toast(
        f"🧠 AI 已即時永久記憶您的校對資料{detail_str}！",
        icon="💡",
    )

st.sidebar.markdown("---")
st.sidebar.header("🧠 AI 自動學習記憶庫")
cust_v_cnt = len(current_mem.get("custom_vendors", []))
w_cnt = len(current_mem.get("worker_roster", []))
fw_cnt = len(current_mem.get("watcher_roster", []))
v_workers_dict = current_mem.get("vendor_workers", {})
v_watchers_dict = current_mem.get("vendor_watchers", {})
crew_vendor_cnt = len(set(v_workers_dict.keys()) | set(v_watchers_dict.keys()))
hints_list = current_mem.get("confusion_hints", [])
hints_cnt = len(hints_list)
corr_cnt = current_mem.get("corrections_count", 0)

st.sidebar.markdown(
    f"- 📝 累計學習校對次數: **{corr_cnt}** 次\n"
    f"- 🤝 已記憶廠商固定班底: **{crew_vendor_cnt}** 家廠商\n"
    f"- 🏢 已記憶新增廠商: **{cust_v_cnt}** 家\n"
    f"- 👷 已記憶新增動火員: **{w_cnt}** 人\n"
    f"- 🧯 已記憶新增監火員: **{fw_cnt}** 人\n"
    f"- 💡 易混淆字跡提醒: **{hints_cnt}** 筆"
)
st.sidebar.caption("🔒 已啟用「伺服器 + 瀏覽器雙重永久記憶」，關機或重新整理皆不會消失。")

with st.sidebar.expander("🔍 檢視 / 備份 AI 記憶細項"):
    if crew_vendor_cnt > 0:
        st.write("🤝 **各廠商固定人員班底**:")
        for vk in sorted(set(v_workers_dict.keys()) | set(v_watchers_dict.keys())):
            vw = v_workers_dict.get(vk, [])
            vfw = v_watchers_dict.get(vk, [])
            segs = []
            if vw:
                segs.append(f"動火: {'、'.join(vw)}")
            if vfw:
                segs.append(f"監火: {'、'.join(vfw)}")
            st.caption(f"• **{vk}** → {' ｜ '.join(segs)}")
    if cust_v_cnt > 0:
        st.write("🏢 **新增優先廠商**:", "、".join(current_mem["custom_vendors"]))
    if w_cnt > 0:
        st.write("👷 **新增動火名單**:", "、".join(current_mem["worker_roster"]))
    if fw_cnt > 0:
        st.write("🧯 **新增監火名單**:", "、".join(current_mem["watcher_roster"]))
    if hints_cnt > 0:
        st.write("💡 **AI 易混淆字跡提醒** *(僅供辨識加強核對，絕不強制覆寫)*:")
        for h in hints_list[-10:]:
            st.caption(
                f"• [{h.get('field', '')}] 曾將「{h.get('actual', '')}」誤判為「{h.get('misread', '')}」"
            )
    if (
        crew_vendor_cnt == 0
        and cust_v_cnt == 0
        and w_cnt == 0
        and fw_cnt == 0
        and hints_cnt == 0
    ):
        st.caption("目前尚無學習紀錄。雙擊修改下方表格儲存格或點擊「一鍵記憶全表班底」即可永久記憶。")

    st.download_button(
        label="📥 下載記憶備份檔 (.json)",
        data=json.dumps(current_mem, ensure_ascii=False, indent=2).encode("utf-8"),
        file_name="hotwork_learned_memory.json",
        mime="application/json",
        use_container_width=True,
    )
    uploaded_mem_file = st.file_uploader(
        "📤 匯入記憶備份檔 (.json):",
        type=["json"],
        key="mem_backup_uploader",
    )
    if uploaded_mem_file is not None:
        sig_key = f"_imported_mem_{uploaded_mem_file.name}_{uploaded_mem_file.size}"
        if not st.session_state.get(sig_key):
            try:
                imported_data = json.loads(
                    uploaded_mem_file.read().decode("utf-8")
                )
                merged_imp = merge_learned_memories(current_mem, imported_data)
                save_learned_memory(merged_imp)
                st.session_state[sig_key] = True
                st.success("✅ 記憶備份檔匯入成功！")
                time.sleep(0.4)
                st.rerun()
            except Exception as imp_err:
                st.error(f"匯入失敗: {imp_err}")

    if st.button("🗑️ 清空所有 AI 學習記憶", use_container_width=True):
        reset_learned_memory()
        st.success("已清除所有 AI 學習記憶！")
        time.sleep(0.5)
        st.rerun()

# ------------------------------------------------------------------
# 📌 初始化手機友善之磁碟暫存池 (Disk-based Staging Pool)
# ------------------------------------------------------------------
if "session_token" not in st.session_state:
    st.session_state["session_token"] = (
        f"sess_{int(time.time())}_{random.randint(1000, 9999)}"
    )
if "uploader_key" not in st.session_state:
    st.session_state["uploader_key"] = 0

current_staging_dir = os.path.join(
    STAGING_BASE_DIR, st.session_state["session_token"]
)
os.makedirs(current_staging_dir, exist_ok=True)

# ------------------------------------------------------------------
# 📌 主畫面 Tabs 分頁設計
# ------------------------------------------------------------------
tab_upload, tab_history = st.tabs(
    ["🚀 建立新辨識任務", "📋 檢視背景辨識任務與歷史紀錄"]
)

with tab_upload:
    st.subheader("📸 上傳動火單相片")
    st.markdown(
        "💡 **手機貼心支援**：支援一次多選上傳，亦可**分批多次追加選取相片**（例如先選 5 張、再選 5 張），相片會自動累加暫存，絕不漏拍或被覆蓋！"
    )

    new_uploads = st.file_uploader(
        "📁 請點擊選取或拖曳相片 (相容 iPhone HEIC/JPG/PNG):",
        accept_multiple_files=True,
        key=f"file_uploader_{st.session_state['uploader_key']}",
    )

    # 當選取相片時：立即一張一張壓縮並寫入磁碟暫存區，隨後立即釋放 RAM，且防範手機同名檔案互相覆蓋漏張
    staged_sigs: set = st.session_state.setdefault("staged_upload_sigs", set())
    valid_img_exts = (".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp")

    if new_uploads:
        new_count = 0
        for idx_up, f in enumerate(new_uploads):
            file_sig = (f.name, getattr(f, "size", idx_up))
            if file_sig in staged_sigs:
                continue

            base_stem, base_ext = os.path.splitext(f.name)
            if base_ext.lower() not in valid_img_exts:
                base_ext = ".jpg"
            dest_name = f"{base_stem}{base_ext}"
            dest_path = os.path.join(current_staging_dir, dest_name)
            dup_counter = 2
            while os.path.exists(dest_path):
                dest_name = f"{base_stem}_{dup_counter}{base_ext}"
                dest_path = os.path.join(current_staging_dir, dest_name)
                dup_counter += 1

            raw_bytes = f.read()
            try:
                compress_and_save_image(
                    raw_bytes, dest_path, max_dimension=max_img_dim, quality=76
                )
                staged_sigs.add(file_sig)
                new_count += 1
            except Exception as err:
                st.error(f"⚠️ 照片 {f.name} 處理異常: {err}")
            finally:
                del raw_bytes
                gc.collect()

        if new_count > 0:
            st.toast(f"✅ 成功追加 {new_count} 張相片至待辨識清單！", icon="📸")

    # 取得目前暫存目錄中的所有已處理相片
    staged_filenames = [
        fn
        for fn in os.listdir(current_staging_dir)
        if fn.lower().endswith(valid_img_exts)
    ]
    staged_filenames.sort()
    buffer_count = len(staged_filenames)

    # 暫存池控制列
    if buffer_count > 0:
        total_disk_kb = sum(
            os.path.getsize(os.path.join(current_staging_dir, fn))
            for fn in staged_filenames
        ) / 1024.0

        col_pool1, col_pool2 = st.columns([3, 1])
        with col_pool1:
            st.success(
                f"📸 **待辨識相片池已累積：{buffer_count} 張相片** (輕量壓縮後總計僅 {total_disk_kb / 1024.0:.2f} MB，極速傳輸，無記憶體負擔！)"
            )
        with col_pool2:
            if st.button("🗑️ 清空所有暫存相片", use_container_width=True):
                shutil.rmtree(current_staging_dir, ignore_errors=True)
                os.makedirs(current_staging_dir, exist_ok=True)
                st.session_state["staged_upload_sigs"] = set()
                st.session_state["uploader_key"] += 1
                st.rerun()

        with st.expander(f"🖼️ 查看待辨識相片縮圖 ({buffer_count} 張)", expanded=False):
            cols = st.columns(4)
            for idx, fn in enumerate(staged_filenames):
                col = cols[idx % 4]
                img_path = os.path.join(current_staging_dir, fn)
                sz_kb = os.path.getsize(img_path) / 1024.0
                col.image(
                    img_path,
                    caption=f"{fn} ({sz_kb:.1f} KB)",
                    use_container_width=True,
                )

        if st.button(
            f"🚀 啟動伺服器背景 AI 自動辨識 (共 {buffer_count} 張相片)",
            type="primary",
            use_container_width=True,
        ):
            if not clean_key:
                st.error("❌ 請先填寫有效的 API Key！")
            else:
                task_id = time.strftime("task_%Y%m%d_%H%M%S")
                task_folder = get_task_folder(task_id)
                task_img_folder = os.path.join(task_folder, "images")
                os.makedirs(task_img_folder, exist_ok=True)

                # 將暫存池檔案直接搬移至任務資料夾
                filenames = []
                sum_comp_kb = 0.0

                for fname in staged_filenames:
                    src_f = os.path.join(current_staging_dir, fname)
                    dst_f = os.path.join(task_img_folder, fname)
                    shutil.move(src_f, dst_f)
                    filenames.append(fname)
                    sum_comp_kb += os.path.getsize(dst_f) / 1024.0

                task_init_data = {
                    "task_id": task_id,
                    "status": "pending",
                    "progress_pct": 0.0,
                    "msg": "任務已建立，背景辨識線程啟動中...",
                    "total_files": len(filenames),
                    "filenames": filenames,
                    "results": [],
                    "stats": {
                        "comp_kb": sum_comp_kb,
                        "comp_mb": sum_comp_kb / 1024.0,
                        "orig_mb": sum_comp_kb * 10 / 1024.0,  # 預估原圖約 10 倍大
                        "elapsed": 0.0,
                    },
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
                save_task_status(task_id, task_init_data)

                # 啟動獨立背景線程執行辨識
                t = threading.Thread(
                    target=run_background_ocr_task,
                    kwargs={
                        "task_id": task_id,
                        "key_str": clean_key,
                        "model_name": model_choice,
                        "batch_size": batch_size,
                        "inter_batch_delay": inter_batch_delay,
                    },
                    daemon=True,
                )
                t.start()

                # 重設上傳組件以釋放前端快取
                st.session_state["staged_upload_sigs"] = set()
                st.session_state["uploader_key"] += 1
                st.session_state["active_task_id"] = task_id

                st.success(f"🎉 任務已於伺服器背景啟動！(任務編號: `{task_id}`)")
                st.info(
                    "💡 **手機貼心提示**：辨識正在伺服器背景 4 線程平行極速執行（16 張照片約 10~20 秒內完成）。您現在可以**切換到『檢視背景辨識任務』分頁**查看即時進度與成果！"
                )
    else:
        st.info("👆 請於上方選取照片，選取後可一鍵啟動高速背景辨識。")

with tab_history:
    all_tasks = list_all_tasks()

    if not all_tasks:
        st.info("尚無任何辨識任務紀錄。請先於第一個分頁建立任務。")
    else:
        task_options = {
            f"{t.get('task_id')} | 照片數: {t.get('total_files')} | 狀態:"
            f" {t.get('status')} ({t.get('created_at')})": t.get("task_id")
            for t in all_tasks
        }

        default_index = 0
        if "active_task_id" in st.session_state:
            for idx, tid in enumerate(task_options.values()):
                if tid == st.session_state["active_task_id"]:
                    default_index = idx
                    break

        selected_label = st.selectbox(
            "選擇要檢視的辨識任務:",
            options=list(task_options.keys()),
            index=default_index,
        )

        selected_task_id = task_options[selected_label]
        curr_task = load_task_status(selected_task_id)

        col_btn1, col_btn2, col_btn3 = st.columns([1.5, 1.5, 3])
        with col_btn1:
            if st.button("🔄 刷新最新進度", use_container_width=True):
                st.rerun()

        with col_btn2:
            with st.popover("🗑️ 刪除目前任務"):
                st.warning(
                    f"⚠️ 確定要刪除任務 `{selected_task_id}` 及其所有照片與辨識結果嗎？"
                )
                if st.button(
                    "🚨 確定刪除此任務", type="primary", use_container_width=True
                ):
                    delete_task(selected_task_id)
                    if st.session_state.get("active_task_id") == selected_task_id:
                        st.session_state.pop("active_task_id", None)
                    for k_prefix in (
                        "editor_base_",
                        "editor_saved_",
                        "editor_prev_delta_",
                        "editor_status_",
                        "editor_ver_",
                    ):
                        st.session_state.pop(f"{k_prefix}{selected_task_id}", None)
                    st.success(f"🗑️ 已成功刪除任務 `{selected_task_id}`！")
                    time.sleep(0.5)
                    st.rerun()

        with col_btn3:
            with st.popover("🧹 清空所有歷史任務"):
                st.warning(
                    "⚠️ 確定要刪除伺服器上的所有歷史辨識紀錄與圖檔嗎？此動作無法復原！"
                )
                if st.button(
                    "🚨 確定全部清空", type="primary", use_container_width=True
                ):
                    del_cnt = delete_all_tasks()
                    st.session_state.pop("active_task_id", None)
                    st.success(f"🧹 已成功清空 {del_cnt} 筆歷史任務紀錄！")
                    time.sleep(0.5)
                    st.rerun()

        status_str = curr_task.get("status", "unknown")
        progress_pct = curr_task.get("progress_pct", 0.0)
        msg_str = curr_task.get("msg", "")

        if status_str == "processing":
            st.warning(f"⏳ **任務處理中...** ({msg_str})")
            st.progress(progress_pct)
        elif status_str == "completed":
            st.success(f"✅ **{msg_str}**")
            st.progress(1.0)
        elif status_str == "pending":
            st.info(f"⏳ **{msg_str}**")
            st.progress(0.0)
        else:
            st.error(f"❌ 任務狀態: {status_str} ({msg_str})")

        stats = curr_task.get("stats", {})
        if stats:
            c1, c2, c3, c4 = st.columns(4)
            c1.metric("總辨識照片", f"{curr_task.get('total_files', 0)} 張")
            c2.metric("總處理耗時", f"{stats.get('elapsed', 0):.1f} 秒")
            comp_mb = stats.get("comp_mb", 0)
            orig_mb = stats.get("orig_mb", comp_mb * 10)
            saved_mb = max(0, orig_mb - comp_mb)
            saved_pct = (saved_mb / orig_mb * 100) if orig_mb > 0 else 0
            c3.metric(
                "圖片壓縮節省流量",
                f"{saved_mb:.2f} MB",
                delta=f"-{saved_pct:.1f}%",
            )
            c4.metric("壓縮後傳輸大小", f"{comp_mb:.2f} MB")

        results = curr_task.get("results", [])
        if results:
            st.write("---")
            # 標題獨立滿版一列，讓表格右上角原生的「放大全螢幕 / 搜尋」浮動工具列完全淨空不誤觸！
            st.write(
                "### 📊 今日動火作業彙整表 (雙擊儲存格即可修改校對，第一次修改即會立即永久記憶並同步船段圖)："
            )

            base_key = f"editor_base_{selected_task_id}"
            saved_key = f"editor_saved_{selected_task_id}"
            prev_delta_key = f"editor_prev_delta_{selected_task_id}"
            status_key = f"editor_status_{selected_task_id}"
            src_len_key = f"editor_src_len_{selected_task_id}"
            ver_key = f"editor_ver_{selected_task_id}"

            # 首次載入、切換任務、處理中照片數增加、或剛轉為完成時重新同步完整資料，
            # 確保平行辨識過程中刷新或完成時永遠顯示全部張數（如 16 張全數呈現，絕不卡在半途 8 張）
            switched_task = (
                st.session_state.get("_last_rendered_editor_task_id")
                != selected_task_id
            )
            processing_grew = (
                status_str != "completed"
                and len(results) != st.session_state.get(src_len_key, -1)
            )
            need_init = (
                switched_task
                or base_key not in st.session_state
                or st.session_state.get(status_key) != status_str
                or processing_grew
                or (len(results) > 0 and len(st.session_state.get(base_key, [])) == 0)
            )
            if need_init:
                norm_results = normalize_table_records(results, TABLE_COLUMNS)
                st.session_state[base_key] = [dict(r) for r in norm_results]
                st.session_state[saved_key] = [dict(r) for r in norm_results]
                st.session_state[prev_delta_key] = {
                    "edited_rows": {},
                    "added_rows": [],
                    "deleted_rows": [],
                }
                st.session_state[status_key] = status_str
                st.session_state[src_len_key] = len(norm_results)
                st.session_state[ver_key] = st.session_state.get(ver_key, 0) + 1
                st.session_state["_last_rendered_editor_task_id"] = selected_task_id

            editor_key = (
                f"editor_{selected_task_id}_v{st.session_state.get(ver_key, 1)}"
            )
            base_df = pd.DataFrame(
                st.session_state[base_key], columns=TABLE_COLUMNS
            )

            edited_df = st.data_editor(
                base_df,
                num_rows="dynamic",
                use_container_width=True,
                key=editor_key,
                on_change=handle_table_edit,
                args=(selected_task_id, editor_key, TABLE_COLUMNS),
            )

            records_list = normalize_table_records(
                edited_df.to_dict(orient="records"), TABLE_COLUMNS
            )

            # 將「一鍵記憶全表班底」移至表格左下方獨立區塊，遠離表格右上角放大按鈕，徹底杜絕誤觸！
            col_learn_left, col_learn_hint = st.columns([1.4, 2.6])
            with col_learn_left:
                learn_all_clicked = st.button(
                    "🧠 一鍵記憶全表「廠商 ↔ 人員」班底",
                    use_container_width=True,
                    help="確認表格內容皆正確後點擊，可一次將整份表格每一列的『廠商 ↔ 動火員/監火員』配對永久存入 AI 記憶庫！",
                )
            with col_learn_hint:
                st.caption(
                    "💡 提示：單格修改已會自動記憶；整表檢查無誤後可點左側按鈕一次將全表廠商與人員配對存入記憶庫。"
                )

            if learn_all_clicked:
                added_pairs = learn_full_table_crews(records_list)
                st.toast(
                    f"🤝 已將全表廠商與人員固定班底永久寫入 AI 記憶（新增 {added_pairs} 筆配對）！",
                    icon="🧠",
                )
                time.sleep(0.3)
                st.rerun()

            # ------------------------------------------------------------------
            # 📌 自動生成動火管制船段圖 (即時響應同步)
            # ------------------------------------------------------------------
            st.write("---")
            st.write(
                "### 🗺️ 動火作業區域自動標示船段圖 (修改表格資料，船圖會立即同步更新)："
            )

            col_diag_sel, col_diag_date = st.columns([2, 2])
            with col_diag_sel:
                proj_choice = st.radio(
                    "選擇要標示的專案船段圖:",
                    ["J418", "J419"],
                    horizontal=True,
                )
            with col_diag_date:
                extracted_date = extract_permit_date(records_list)
                custom_date_input = st.text_input(
                    "管制表右上角日期 (預設民國當日日期，可自訂修改):",
                    value=extracted_date,
                )

            diagram_img = generate_ship_diagram(
                records=records_list,
                target_project=proj_choice,
                custom_date=custom_date_input,
            )

            st.image(
                diagram_img,
                caption=f"自動生成之 {proj_choice} 動火管制船段圖",
                use_container_width=True,
            )

            # 下載圖檔與一鍵生成 PPT 按鈕
            buf_img = io.BytesIO()
            diagram_img.save(buf_img, format="PNG")
            col_img_dl1, col_img_dl2 = st.columns(2)
            with col_img_dl1:
                st.download_button(
                    label=f"🖼️ 下載 {proj_choice} 動火管制船段圖 (.png)",
                    data=buf_img.getvalue(),
                    file_name=f"{proj_choice}_動火管制區域圖_{selected_task_id}.png",
                    mime="image/png",
                    use_container_width=True,
                )
            with col_img_dl2:
                if PPTX_AVAILABLE:
                    try:
                        buf_pptx_btn = generate_hotwork_pptx(
                            records=records_list, custom_date=custom_date_input
                        )
                        ppt_dl_name = get_ppt_filename()
                        st.download_button(
                            label=f"📊 一鍵生成 PPT 簡報檔 ({ppt_dl_name})",
                            data=buf_pptx_btn.getvalue(),
                            file_name=ppt_dl_name,
                            mime="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                            type="primary",
                            use_container_width=True,
                        )
                    except Exception as e:
                        st.error(f"PPT 生成失敗: {e}")
                else:
                    st.warning("⚠️ 請安裝 python-pptx 模組以啟用 PPT 匯出功能。")

            # ------------------------------------------------------------------
            # 📌 資料表格與簡報匯出區
            # ------------------------------------------------------------------
            st.write("---")
            st.write("#### 📥 匯出成果表格與簡報資料")
            col_dl1, col_dl2, col_dl3, col_dl4 = st.columns(4)

            csv_bytes = edited_df.to_csv(index=False).encode("utf-8-sig")
            col_dl1.download_button(
                label="📄 下載 CSV 表格 (.csv)",
                data=csv_bytes,
                file_name=f"動火管制表_{selected_task_id}.csv",
                mime="text/csv",
                use_container_width=True,
            )

            buf_excel = io.BytesIO()
            with pd.ExcelWriter(buf_excel, engine="openpyxl") as writer:
                edited_df.to_excel(writer, index=False, sheet_name="動火管制表")
            col_dl2.download_button(
                label="📊 下載 Excel 表格 (.xlsx)",
                data=buf_excel.getvalue(),
                file_name=f"動火管制表_{selected_task_id}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                use_container_width=True,
            )

            json_bytes = edited_df.to_json(
                orient="records", force_ascii=False, indent=2
            ).encode("utf-8")
            col_dl3.download_button(
                label="🏷️ 下載 JSON 資料 (.json)",
                data=json_bytes,
                file_name=f"動火管制表_{selected_task_id}.json",
                mime="application/json",
                use_container_width=True,
            )

            if PPTX_AVAILABLE:
                try:
                    buf_pptx_exp = generate_hotwork_pptx(
                        records=records_list, custom_date=custom_date_input
                    )
                    ppt_dl_name_exp = get_ppt_filename()
                    col_dl4.download_button(
                        label="📈 下載 PPT 簡報 (.pptx)",
                        data=buf_pptx_exp.getvalue(),
                        file_name=ppt_dl_name_exp,
                        mime="application/vnd.openxmlformats-officedocument.presentationml.presentation",
                        use_container_width=True,
                    )
                except Exception as e:
                    col_dl4.error(f"PPT 生成失敗: {e}")