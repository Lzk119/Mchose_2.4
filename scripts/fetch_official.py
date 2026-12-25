#!/usr/bin/env python3
"""抓取迈从官方驱动 CDN，提取设备名单并记录协议 JS 哈希（SPEC 9.4）。

只做数据抓取与正则提取，不执行官方 JS；不修改协议定义（定义只能人工维护）。
行为：
  1. 下载 index.html，提取 JS 引用；递归抓取懒加载 chunk（限并发/总超时）。
  2. 对含协议关键词的 JS 计算 SHA-256，与上一快照对比找出变化文件。
  3. 正则提取 VID/PID 邻近的设备条目，合并进 catalog/devices.json：
     只新增、不改已有条目、不删除；新增时 catalogVersion +1。
  4. 有变化才提交快照（snapshots/<日期>/manifest.json + 变化的协议 JS）。
输出（供 workflow 使用）：changed / new_devices / changed_files / fingerprint。
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG_PATH = os.path.join(ROOT, "catalog", "devices.json")
SNAPSHOTS_DIR = os.path.join(ROOT, "snapshots")
INDEX_URL = "https://cdn.mchose.com.cn/customPage/prod/index.html"
# 键盘 CZ 包（glw/qhw 协议坐在独立包里，主包只留壳）——findings §10.1
CZ_BASE = "https://cdn.mchose.com.cn/customPage/prod/cizhou/CZ_SHARED_DATA/"
CZ_ASSET_MANIFEST = CZ_BASE + "asset-manifest.json?v=1"
# 远程设备卡片表（CZ/BY/家族标记的权威来源）
CARD_LIST_URL = "https://cdn.mchose.com.cn/customPage/prod/custom/cardList.json"
# 鼠标 FRK 家族的 gmouse 子应用
GMOUSE_INDEX = "https://cdn.mchose.com.cn/customPage/prod/customPage/gmouse/index.html"
# 官方鼠标 diffConfig 字符串表的 XOR 混淆键（findings §11.2）
XOR_KEY = b"mchose_secret_2024"

MCHOSE_VIDS = {"3837", "291d", "0e6a"}
MAX_FILES = 200
TOTAL_TIMEOUT = 600  # 秒，整体抓取上限（放宽，给重试留余量）
CONCURRENCY = 8
REQUEST_TIMEOUT = 45  # 秒，普通 JS/JSON 单次请求超时（放宽：runner 连国内 CDN 易慢）
ENTRY_TIMEOUT = 90  # 秒，入口 HTML/manifest 单次请求超时（失败会中断整个抓取，给更长时间）
RETRIES = 3  # 网络错误/超时/5xx 的最多重试次数（共 RETRIES+1 次尝试）
BACKOFF = (2, 5, 10)  # 每次重试前的退避秒数
RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}  # 这些 HTTP 状态码才重试（404 等确定性错误不重试）
# 用浏览器 UA：部分 CDN/WAF 会拒绝非浏览器 UA 或直接掐连接（导致 timeout）
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
CST = timezone(timedelta(hours=8))

# 认定「含协议逻辑」的关键词（用于哈希对比，不用于解析字节规则）
PROTOCOL_KEYWORDS = (
    "0xff90", "0xff00", "0xff01", "0xff0b", "0xff70", "0xff31", "0xff21", "0xff22",
    "3837", "291d", "0e6a", "battery", "vendorid", "productid", "hiddevice", "sendreport",
)

KIND_VALUES = ("headset", "mouse", "keyboard", "speaker", "dock")

REF_PATTERNS = [
    re.compile(r"""import\s*\(\s*["']([^"']+)["']\s*\)"""),
    re.compile(r"""from\s*["']([^"']+)["']"""),
    re.compile(r"""(?:src|href)\s*=\s*["']([^"']+\.js[^"']*)["']"""),
    re.compile(r"""["'](\./[^"']+\.js)["']"""),
    re.compile(r"""["'](assets/[^"']+\.js)["']"""),
]

PAIR_PATTERNS = [
    # (正则, VID 在捕获组中的下标)：第二组为 1 表示「pid 在前、vid 在后」
    (
        re.compile(
            r"""(?:vendorId|vid)\s*[:=]\s*["']?(0x[0-9a-fA-F]{4})["']?[^}]{0,160}?(?:productId|pid)\s*[:=]\s*["']?(0x[0-9a-fA-F]{4})["']?"""
        ),
        1,
    ),
    (
        re.compile(
            r"""(?:productId|pid)\s*[:=]\s*["']?(0x[0-9a-fA-F]{4})["']?[^}]{0,160}?(?:vendorId|vid)\s*[:=]\s*["']?(0x[0-9a-fA-F]{4})["']?"""
        ),
        2,
    ),
]
MODEL_RE = re.compile(r"""(?:model|productName|deviceName)\s*[:=]\s*["']([^"']{2,48})["']""")
# 官方驱动实际写法：'MCHOSE V9 TURBO+$$$14391$$$24586'（型号$$$VID十进制$$$PID十进制）
TRIPLE_RE = re.compile(r"""["']([^"'$]{2,48})\$\$\$(\d{1,6})\$\$\$(\d{1,6})["']""")

FAMILY_HINTS = [
    ("V9_TURBO", ("v9 turbo", "v9turbo", "v9_turbo")),
    ("BLK", (" blk", "blk_", '"blk"')),
    ("MOUSE", ("mouse", "dpi", "sensor")),
    ("KEYBOARD", ("keyboard", "nkro")),
    ("OY", ("speaker", "lighting")),
]


def log(message):
    print(message, flush=True)


def fetch(url, timeout=REQUEST_TIMEOUT, retries=RETRIES):
    """返回 (bytes, final_url)；失败抛异常。

    网络错误/超时/5xx 按 BACKOFF 退避重试 RETRIES 次，每次尝试都打印 HTTP 状态码，
    便于从 Actions 日志直接看出是「连不上」「超时」还是「被拦（4xx）」。
    """
    headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/javascript,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    last_error = None
    for attempt in range(retries + 1):
        try:
            request = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read()
                log(
                    f"[HTTP] {response.status} {url}（{len(body)} 字节，尝试 {attempt + 1}/{retries + 1}，"
                    f"超时上限 {timeout}s）"
                )
                return body, response.geturl()
        except urllib.error.HTTPError as error:
            last_error = error
            log(f"[HTTP] {error.code} {url}（尝试 {attempt + 1}/{retries + 1}）")
            if error.code not in RETRY_STATUS:
                # 404/403 等确定性错误立即抛出：上层 fetch_js 有 assets/ 兜底逻辑
                raise
        except Exception as error:  # noqa: BLE001 - 超时/DNS/连接重置等统一重试
            last_error = error
            log(f"[HTTP] 无响应 {url}（尝试 {attempt + 1}/{retries + 1}）：{type(error).__name__}: {error}")
        if attempt < retries:
            delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            log(f"[重试] {delay}s 后重试（第 {attempt + 1} 次）：{url}")
            time.sleep(delay)
    raise last_error


def fetch_js(url):
    """抓 JS；相对 chunk 404 时补 assets/ 前缀重试一次（SPEC 9.4 第 1 步）。"""
    try:
        return fetch(url)
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
        parsed = urlparse(url)
        path = parsed.path
        if "/assets/" in path:
            raise
        index = path.rfind("/")
        retry_path = path[:index] + "/assets/" + path[index + 1 :]
        retry_url = parsed._replace(path=retry_path).geturl()
        log(f"[重试] 404 → 补 assets/ 前缀：{retry_url}")
        return fetch(retry_url)


def fetch_json(url, timeout=REQUEST_TIMEOUT):
    body, _ = fetch(url, timeout=timeout)
    return json.loads(body.decode("utf-8", "ignore"))


def extract_refs(base_url, text):
    refs = set()
    for pattern in REF_PATTERNS:
        for match in pattern.finditer(text):
            candidate = match.group(1)
            if not candidate or candidate.startswith("data:"):
                continue
            absolute = urljoin(base_url, candidate)
            parsed = urlparse(absolute)
            if parsed.scheme not in ("http", "https"):
                continue
            if parsed.netloc != urlparse(INDEX_URL).netloc:
                continue
            if ".js" not in parsed.path:
                continue
            refs.add(absolute)
    return refs


def crawl():
    """返回 {url: {sha256, text, size}}，只保留成功抓取的 JS。"""
    deadline = time.time() + TOTAL_TIMEOUT
    html, index_final = fetch(INDEX_URL, timeout=ENTRY_TIMEOUT)
    index_text = html.decode("utf-8", "ignore")
    queue = sorted(extract_refs(index_final, index_text))
    log(f"[抓取] index.html {len(html)} 字节，发现 {len(queue)} 个初始 JS 引用")

    visited = set()
    files = {}
    while queue and len(visited) < MAX_FILES and time.time() < deadline:
        batch = [url for url in queue if url not in visited][:CONCURRENCY]
        if not batch:
            break
        for url in batch:
            visited.add(url)

        def load(url):
            try:
                return url, fetch_js(url)
            except Exception as error:  # noqa: BLE001 - 单个文件失败不影响整体
                return url, error

        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            results = list(pool.map(load, batch))

        for url, result in results:
            if isinstance(result, Exception):
                log(f"[跳过] {url}：{result}")
                continue
            body, final_url = result
            text = body.decode("utf-8", "ignore")
            files[final_url] = {
                "sha256": hashlib.sha256(body).hexdigest(),
                "text": text,
                "size": len(body),
            }
            queue.extend(sorted(extract_refs(final_url, text)))

    log(f"[抓取] 完成：{len(files)} 个 JS，用时 {int(TOTAL_TIMEOUT - max(0, deadline - time.time()))} 秒")
    return files


def store_file(files, url, body, tag):
    """把抓到的响应登记进 files（同 URL 只记一次，保留首次内容）。"""
    if url in files:
        return False
    files[url] = {
        "sha256": hashlib.sha256(body).hexdigest(),
        "text": body.decode("utf-8", "ignore"),
        "size": len(body),
        "tag": tag,
    }
    return True


def crawl_extra(files, index_url, tag, limit=40, deadline_seconds=90):
    """抓子应用（gmouse 等）：index.html → 引用的 JS，逐个登记并参与哈希。"""
    deadline = time.time() + deadline_seconds
    try:
        html, final_index = fetch(index_url, timeout=ENTRY_TIMEOUT)
    except Exception as error:  # noqa: BLE001 - 子应用缺失不影响主流程
        log(f"[{tag}] 入口抓取失败（跳过）：{error}")
        return 0
    queue = sorted(extract_refs(final_index, html.decode("utf-8", "ignore")))
    visited = set()
    saved = 0
    while queue and len(visited) < limit and time.time() < deadline:
        batch = [url for url in queue if url not in visited][:CONCURRENCY]
        if not batch:
            break
        for url in batch:
            visited.add(url)

        def load(url):
            try:
                return url, fetch_js(url)
            except Exception as error:  # noqa: BLE001
                return url, error

        with ThreadPoolExecutor(max_workers=CONCURRENCY) as pool:
            results = list(pool.map(load, batch))
        for url, result in results:
            if isinstance(result, Exception):
                log(f"[{tag}][跳过] {url}：{result}")
                continue
            body, final_url = result
            if store_file(files, final_url, body, tag):
                saved += 1
            queue.extend(sorted(extract_refs(final_url, body.decode("utf-8", "ignore"))))
    log(f"[{tag}] 抓取完成：登记 {saved} 个文件")
    return saved


def flatten_assets(node):
    """把 entrypoints 里嵌套的 assets（dict/list/str）拍平成文件名列表。"""
    items = []
    if isinstance(node, str):
        items.append(node)
    elif isinstance(node, list):
        for child in node:
            items.extend(flatten_assets(child))
    elif isinstance(node, dict):
        for child in node.values():
            items.extend(flatten_assets(child))
    return items


def crawl_cz(files):
    """抓 CZ 包：asset-manifest（两种格式）→ 逐个下载并登记哈希（findings §10.1）。"""
    try:
        manifest = fetch_json(CZ_ASSET_MANIFEST, timeout=ENTRY_TIMEOUT)
    except Exception as error:  # noqa: BLE001
        log(f"[CZ] asset-manifest 抓取失败（跳过）：{error}")
        return 0
    assets = []
    if isinstance(manifest, dict) and "entrypoints" in manifest:
        # webpack 现代格式：{"entrypoints": {"main": {"assets": {"js": [...]}}}}
        for entry in (manifest.get("entrypoints") or {}).values():
            assets.extend(flatten_assets(entry))
    elif isinstance(manifest, dict):
        # webpack 风格：{ "main.js": "main.<hash>.js", "async-chunks.js": "...", ... }
        for key, value in manifest.items():
            if not isinstance(value, str) or not value.endswith(".js"):
                continue
            if key.endswith(".LICENSE.txt"):
                continue
            # 优先主入口与异步 chunks（协议逻辑所在），其余键盘配置表只取前若干
            if "main" in key or "async" in key or key.startswith("default-keys"):
                assets.append(value)
    assets = [name for name in dict.fromkeys(assets) if name.endswith(".js")][:120]
    log(f"[CZ] asset-manifest 列出 {len(assets)} 个 asset")
    saved = 0
    for name in assets:
        url = urljoin(CZ_BASE, name)
        if url in files:
            continue
        try:
            body, final_url = fetch_js(url)
        except Exception as error:  # noqa: BLE001
            log(f"[CZ][跳过] {url}：{error}")
            continue
        if store_file(files, final_url, body, "cz"):
            saved += 1
    log(f"[CZ] 抓取完成：登记 {saved} 个文件")
    return saved


def discover_extra(files):
    """在主包/CZ 包文本里找 cardList、gmouse 的真实路径并抓取（路径随版本变化，硬编码会 404）。"""
    candidates = set()
    for meta in files.values():
        for match in re.finditer(r"""["']([^"']{0,140}(?:cardList|gmouse)[^"']{0,80})["']""", meta["text"]):
            candidate = urljoin(INDEX_URL, match.group(1))
            if candidate.startswith("http") and (".json" in candidate or ".js" in candidate or candidate.endswith("/")):
                candidates.add(candidate)
    log(f"[发现] cardList/gmouse 候选路径 {len(candidates)} 个")
    saved = 0
    for url in sorted(candidates)[:20]:
        try:
            body, final_url = fetch(url)
        except Exception as error:  # noqa: BLE001
            log(f"[发现][跳过] {url}：{error}")
            continue
        if store_file(files, final_url, body, "cardlist" if ".json" in url else "gmouse"):
            saved += 1
    log(f"[发现] 登记 {saved} 个附加文件")
    return saved


def decode_diff_configs(files):
    """解主包里 XOR 混淆的 diffConfig 字符串表，提取 {name, vid, pids}（不执行官方 JS）。

    官方两张鼠标 diffConfig 用 mchose_secret_2024 逐字节 XOR 后 base64；这里只做解码+正则，
    解码失败或结构变化时安静跳过（不阻断抓取）。
    """
    entries = []
    for url, meta in files.items():
        for match in re.finditer(r"""["']([A-Za-z0-9+/]{40,}={0,2})["']""", meta["text"]):
            raw = match.group(1)
            try:
                blob = base64.b64decode(raw)
            except Exception:  # noqa: BLE001
                continue
            decoded = bytes(byte ^ XOR_KEY[index % len(XOR_KEY)] for index, byte in enumerate(blob))
            try:
                snippet = decoded.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if "pid" not in snippet:
                continue
            vid_match = re.search(r'"(?:vid|vendorId)"\s*:\s*"?0x([0-9a-fA-F]{4})', snippet)
            vid_hex = (vid_match.group(1).lower() if vid_match else "3837")
            if vid_hex not in MCHOSE_VIDS:
                continue
            for pid_group in re.finditer(r'"(?:pids?)"\s*:\s*\[([0-9,\s]+)\]', snippet):
                pids = [int(value) for value in re.findall(r"\d+", pid_group.group(1))]
                name_match = re.search(r'"(?:name|productName|model)"\s*:\s*"([^"]{2,48})"', snippet)
                entries.append(
                    {
                        "vid": vid_hex,
                        "pids": pids,
                        "name": name_match.group(1) if name_match else None,
                        "source": url.rsplit("/", 1)[-1],
                    }
                )
    log(f"[diffConfig] 解码出 {len(entries)} 组型号/pid")
    return entries


def fetch_card_list(files=None):
    """解析 cardList：优先用发现到的 JSON 文件，其次试固定路径。返回 ([{vid,pid,name,familyHint}], sha)。"""
    data = None
    if files:
        for url, meta in files.items():
            if meta.get("tag") != "cardlist":
                continue
            try:
                data = json.loads(meta["text"])
                log(f"[cardList] 使用发现到的 {url.rsplit('/', 1)[-1]}")
                break
            except Exception:  # noqa: BLE001
                continue
    if data is None:
        try:
            data = fetch_json(CARD_LIST_URL, timeout=ENTRY_TIMEOUT)
        except Exception as error:  # noqa: BLE001
            log(f"[cardList] 抓取失败（跳过）：{error}")
            return [], None
    results = []

    def walk(node, hint=None):
        if isinstance(node, dict):
            local_hint = hint or " ".join(
                str(node.get(key, "")) for key in ("family", "series", "protocol", "productKey", "manufacturer")
            )
            vid = node.get("vid") or node.get("vendorId")
            pid = node.get("pid") or node.get("productId")
            name = node.get("name") or node.get("model") or node.get("productName") or node.get("cardName")
            if vid and pid and name:
                results.append({"vid": vid, "pid": pid, "name": str(name), "familyHint": local_hint})
            for value in node.values():
                walk(value, local_hint)
        elif isinstance(node, list):
            for item in node:
                walk(item, hint)

    walk(data)
    sha = hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    log(f"[cardList] 解析到 {len(results)} 条卡片")
    return results, sha


def guess_family(context):
    lowered = context.lower()
    for family, hints in FAMILY_HINTS:
        if any(hint in lowered for hint in hints):
            return family
    return "UNKNOWN"


def guess_kind(url, context):
    lowered = (url + " " + context).lower()
    for kind in ("keyboard", "mouse", "dock", "speaker", "headset"):
        if kind in lowered:
            return kind
    if "麦克风" in context or "耳" in context:
        return "headset"
    return "headset"


def classify(model, pid_dec):
    """按型号关键字 + PID 段（SPEC 4.5 名单规则）判定 kind/family/连接方式。"""
    name = model.upper()
    # 底座（MagDock / V9 TURBO 底座）：只识别展示，无电量，必须先于鼠标 PID 段判定
    if "DOCK" in name:
        return "dock", "PEDESTAL", "有线"
    # 鼠标：无线 0x10xx / 有线 0x40xx（与出厂规则一致）；0x41xx 见于 K7 Ultra
    if 0x1000 <= pid_dec <= 0x10FF or 0x4000 <= pid_dec <= 0x41FF:
        return "mouse", "MOUSE", ("有线" if pid_dec >= 0x4000 else "2.4G")
    # 型号前缀兜底（A5/A7/K7 系列为鼠标）
    if name.startswith(("A5", "A7", "K7", "M7")):
        return "mouse", "MOUSE", ("有线" if pid_dec >= 0x4000 else "2.4G")
    # 键盘：0x30xx
    if 0x3000 <= pid_dec <= 0x30FF:
        return "keyboard", "KEYBOARD", "2.4G"
    if "WIRELESS" in name or name.startswith("G87") or "KEYBOARD" in name:
        return "keyboard", "KEYBOARD", "2.4G"
    if "DOCK" in name:
        return "dock", "UNKNOWN", "有线"
    if "MOUSE" in name:
        return "mouse", "MOUSE", "2.4G"
    family = family_of_model(name)
    if family in ("V9_TURBO", "BLK", "MC"):
        return "headset", family, ("有线" if "WIRED" in name else "2.4G")
    if family == "OY":
        return "speaker", "OY", "有线"
    # 无法判断协议族的新品：如实标 UNKNOWN，等人工按 SPEC 9.5 补定义
    return "headset", "UNKNOWN", "2.4G"


def family_of_model(model):
    """按型号名推断协议族（只用于新增条目的初判，已有条目永不被改写）。"""
    name = model.upper()
    if "TURBO" in name:
        return "V9_TURBO"
    if name in ("V9 PRO 2", "R9", "G9 V2", "K20 GT"):
        return "MC"
    if (
        name.startswith("S9")
        or "G9 PRO" in name
        or "G9 WIRED" in name
        or name in ("V9", "V9 PRO", "X9")
    ):
        return "BLK"
    if "G20" in name or "K20" in name:
        return "OY"
    return "UNKNOWN"


def kind_of_model(model):
    name = model.upper()
    if "DOCK" in name:
        return "dock"
    if "KEYBOARD" in name:
        return "keyboard"
    if "MOUSE" in name:
        return "mouse"
    if "SPEAKER" in name or "G20" in name or "K20" in name:
        return "speaker"
    return "headset"


def connection_of_model(model):
    return "有线" if "WIRED" in model.upper() else "2.4G"


NDK_KEYWORDS = ("A5 V3", "K7 V2", "A7 V3", "K5", "R7", "V7", "G3 V3")


def mouse_family_of(model):
    """鼠标两大家族：默认 RY（A7 系 feature 0x11），NDK 新家族走 reportId 0x4D。"""
    name = (model or "").upper()
    if any(word in name for word in NDK_KEYWORDS):
        return "MOUSE_NDK"
    return "MOUSE_RY"


def keyboard_family_of(model, hint=""):
    """键盘三大家族：CZ/glw（默认）、CZ/qhw（G87 V3/G98 V3/K87 V3）、BY（老款）。"""
    name = (model or "").upper()
    combined = f"{name} {hint}".upper()
    if "QHW" in combined or any(word in name for word in ("G87 V3", "G98 V3", "K87 V3")):
        return "CZ_QHW"
    if "GLW" in combined or "CZ" in combined:
        return "CZ_GLW"
    if any(word in name for word in ("G87", "K99", "G98", "X75", "Z75", "UT98", "KX75")):
        return "BY_KEYBOARD"
    return "CZ_GLW"


def extract_devices(files, diff_entries=None, card_entries=None):
    """从 JS 文本里提取设备名单（只提取，不推断字节协议）。"""
    found = {}
    for url, meta in files.items():
        text = meta["text"]
        # 主格式：型号$$$VID十进制$$$PID十进制（官方驱动现用写法）
        for match in TRIPLE_RE.finditer(text):
            model = match.group(1).replace("MCHOSE ", "").replace("2.4G Wireless-", "").strip()
            vid_dec, pid_dec = int(match.group(2)), int(match.group(3))
            vid_hex = f"{vid_dec:04x}"
            pid_hex = f"{pid_dec:04x}"
            if vid_hex not in MCHOSE_VIDS:
                continue
            key = (vid_hex, pid_hex)
            if key in found:
                continue
            kind, family, connection = classify(model, pid_dec)
            if family == "MOUSE":
                family = mouse_family_of(model)
            elif family == "KEYBOARD":
                family = keyboard_family_of(model)
            found[key] = {
                "vid": f"0x{vid_hex.upper()}",
                "pid": f"0x{pid_hex.upper()}",
                "model": model[:48],
                # 官方原名单独留存：出厂名单里已有的型号不会被覆盖，程序端按「出厂名优先」取名
                "officialName": model[:48],
                "kind": kind,
                "family": family,
                "connection": connection,
                "sourceFile": url.rsplit("/", 1)[-1],
            }

        # 备用格式：vid/productId 相邻的十六进制写法
        for pattern, vid_group in PAIR_PATTERNS:
            for match in pattern.finditer(text):
                vid = match.group(vid_group)
                pid = match.group(2 if vid_group == 1 else 1)
                vid_hex = vid.lower().replace("0x", "")
                pid_hex = pid.lower().replace("0x", "")
                if vid_hex not in MCHOSE_VIDS:
                    continue
                start, end = max(0, match.start() - 300), min(len(text), match.end() + 300)
                context = text[start:end]
                model_match = MODEL_RE.search(context)
                model = model_match.group(1).strip() if model_match else f"MCHOSE {vid_hex.upper()}:{pid_hex.upper()}"
                key = (vid_hex, pid_hex)
                if key in found:
                    continue
                found[key] = {
                    "vid": f"0x{vid_hex.upper()}",
                    "pid": f"0x{pid_hex.upper()}",
                    "model": model[:48],
                    "officialName": model[:48],
                    "kind": guess_kind(url, context),
                    "family": guess_family(context),
                    "connection": "2.4G",
                    "sourceFile": url.rsplit("/", 1)[-1],
                }
                # 旧族名映射到新族名（鼠标 RY/NDK、键盘 CZ/BY）
                if found[key]["family"] == "MOUSE":
                    found[key]["family"] = mouse_family_of(model)
                elif found[key]["family"] == "KEYBOARD":
                    found[key]["family"] = keyboard_family_of(model)

    # 来源二：主包两张鼠标 diffConfig（XOR 混淆表解码）
    for entry in diff_entries or []:
        name = entry.get("name")
        if not name:
            continue
        for pid_dec in entry.get("pids", []):
            key = (entry["vid"], f"{pid_dec:04x}")
            if key in found:
                continue
            kind, family, connection = classify(name, pid_dec)
            if family == "MOUSE":
                family = mouse_family_of(name)
            elif family == "KEYBOARD":
                family = keyboard_family_of(name)
            found[key] = {
                "vid": f"0x{entry['vid'].upper()}",
                "pid": f"0x{key[1].upper()}",
                "model": name[:48],
                "officialName": name[:48],
                "kind": kind,
                "family": family,
                "connection": connection,
                "sourceFile": entry.get("source", "diffConfig"),
            }

    # 来源三：远程 custom/cardList.json（家族标记的权威来源）
    for entry in card_entries or []:
        vid_hex = normalize_hex(entry.get("vid"))
        pid_hex = normalize_hex(entry.get("pid"))
        if not vid_hex or not pid_hex or vid_hex not in MCHOSE_VIDS:
            continue
        key = (vid_hex, pid_hex)
        if key in found:
            continue
        name = str(entry.get("name") or "").strip() or f"MCHOSE {vid_hex.upper()}:{pid_hex.upper()}"
        pid_dec = int(pid_hex, 16)
        hint = entry.get("familyHint") or ""
        kind, family, connection = classify(name, pid_dec)
        if kind == "keyboard":
            family = keyboard_family_of(name, hint)
        elif kind == "mouse":
            family = mouse_family_of(name)
        found[key] = {
            "vid": f"0x{vid_hex.upper()}",
            "pid": f"0x{pid_hex.upper()}",
            "model": name[:48],
            "officialName": name[:48],
            "kind": kind,
            "family": family,
            "connection": connection,
            "sourceFile": "cardList",
        }

    # 协议未知统一写空族名（校验与程序端都用 protocolProfile: null 表示「身份已知、协议未知」）
    for item in found.values():
        if item.get("family") == "UNKNOWN":
            item["family"] = ""
            item["protocolProfile"] = None

    return found


def normalize_hex(value):
    """把 0x3837 / 3837 / 14391 统一成 4 位小写十六进制。"""
    if isinstance(value, int):
        return f"{value:04x}"
    text = str(value or "").strip().lower().replace("0x", "")
    if re.fullmatch(r"[0-9a-f]{4}", text):
        return text
    if text.isdigit():
        return f"{int(text):04x}"
    return None


def previous_manifest():
    """读取最近一次快照的 manifest（按目录名倒序），没有则空。"""
    if not os.path.isdir(SNAPSHOTS_DIR):
        return None, {}
    snapshots = sorted(
        (name for name in os.listdir(SNAPSHOTS_DIR) if re.fullmatch(r"\d{4}-\d{2}-\d{2}", name)),
        reverse=True,
    )
    for name in snapshots:
        manifest_path = os.path.join(SNAPSHOTS_DIR, name, "manifest.json")
        if os.path.isfile(manifest_path):
            with open(manifest_path, encoding="utf-8") as handle:
                return name, json.load(handle).get("files", {})
    return None, {}


def write_snapshot(files, changed):
    """只写哈希清单（manifest.json），不落盘 JS 原文件：仓库体积可控，哈希对比/officialJsChanged 判定不变。"""
    now = datetime.now(CST)
    day = now.strftime("%Y-%m-%d")
    target = os.path.join(SNAPSHOTS_DIR, day)
    os.makedirs(target, exist_ok=True)
    manifest = {
        "generatedAt": now.isoformat(timespec="seconds"),
        "source": INDEX_URL,
        "fileCount": len(files),
        "protocolFileCount": len(changed),
        "notes": "只记录文件名与 SHA-256（不保存 JS 原文件）；变化判定与 officialJsChanged 指纹都用这里的哈希。",
        "files": {url: meta["sha256"] for url, meta in sorted(files.items())},
    }
    with open(os.path.join(target, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    log(f"[快照] {day}：清单 {len(files)} 个文件（仅哈希），变化 {len(changed)} 个")
    return manifest


def load_catalog():
    with open(CATALOG_PATH, encoding="utf-8") as handle:
        return json.load(handle)


def save_catalog(catalog):
    with open(CATALOG_PATH, "w", encoding="utf-8") as handle:
        json.dump(catalog, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def main():
    catalog = load_catalog()
    files = crawl()
    # 补充抓取：CZ 包（键盘 glw/qhw）、gmouse 子应用、远程 cardList
    crawl_cz(files)
    crawl_extra(files, GMOUSE_INDEX, "gmouse")
    discover_extra(files)
    diff_entries = decode_diff_configs(files)
    card_entries, card_sha = fetch_card_list(files)

    protocol_files = {
        url: meta for url, meta in files.items() if any(word in meta["text"].lower() for word in PROTOCOL_KEYWORDS)
    }
    # 哈希/变化判定范围：主包协议 JS + CZ 包 + gmouse 子应用（+ cardList 指纹）
    hash_scope = {
        url: meta
        for url, meta in files.items()
        if url in protocol_files or meta.get("tag") in ("cz", "gmouse", "cardlist")
    }
    log(
        f"[哈希] 纳入范围 {len(hash_scope)} 个文件（主包协议 {len(protocol_files)} 个，"
        f"CZ/gmouse 附加 {len(hash_scope) - len([u for u in hash_scope if u in protocol_files])} 个）"
    )

    previous_day, previous_files = previous_manifest()
    changed_files = sorted(
        url
        for url, meta in hash_scope.items()
        if previous_files.get(url) != meta["sha256"]
    )
    removed_files = sorted(set(previous_files) - set(hash_scope))
    if previous_day:
        log(f"[哈希] 对比上一快照 {previous_day}：变化 {len(changed_files)} 个，消失 {len(removed_files)} 个")
    else:
        log("[哈希] 无历史快照，本次全部视为基线")

    found = extract_devices(files, diff_entries, card_entries)
    existing = {
        (item["vid"].lower().replace("0x", ""), item["pid"].lower().replace("0x", ""), item.get("model", ""))
        for item in catalog["devices"]
    }
    existing_pairs = {
        (item["vid"].lower().replace("0x", ""), item["pid"].lower().replace("0x", "")) for item in catalog["devices"]
    }
    new_devices = []
    for key, item in found.items():
        pair = key
        same_pair = pair in existing_pairs
        # 同 VID/PID 允许多型号（productName 区分）；已有同名条目才算存在
        if (key[0], key[1], item["model"]) in existing or (same_pair and item["model"] in (d.get("model") for d in catalog["devices"])):
            continue
        new_devices.append(item)
    log(f"[名单] 提取到 {len(found)} 条迈从条目，新增 {len(new_devices)} 条")

    # 官方协议 JS 整体指纹（含 CZ 包 / gmouse / cardList）：用于 officialJsChanged = 当前指纹 != 已确认指纹
    fingerprint = hashlib.sha256(
        "".join(sorted(f"{url}:{meta['sha256']}" for url, meta in hash_scope.items())).encode()
        + (card_sha or "").encode()
    ).hexdigest()

    now = datetime.now(CST)
    confirmed_hash = catalog.get("confirmedJsHash") or ""
    baseline = not confirmed_hash
    if baseline:
        # 首次运行：当前指纹即「已确认」基线，避免一上线就误报「官方代码已变」
        log("[哈希] 无 confirmedJsHash，本次作为已确认基线")
        confirmed_hash = fingerprint
        catalog["confirmedJsHash"] = fingerprint
    js_changed = confirmed_hash != fingerprint
    previous_flag = bool(catalog.get("officialJsChanged"))
    catalog["officialJsChanged"] = js_changed
    # officialJsFingerprint 由脚本每次抓取刷新；confirmedJsHash 只在人工确认后改动，脚本绝不自动确认
    previous_fingerprint = catalog.get("officialJsFingerprint")
    catalog["officialJsFingerprint"] = fingerprint

    wrote_catalog = False
    if new_devices:
        for item in sorted(new_devices, key=lambda value: (value["vid"], value["pid"])):
            entry = {
                key: item[key]
                for key in ("vid", "pid", "model", "officialName", "kind", "family", "connection")
            }
            # 空族名必须显式带 protocolProfile: null（程序端据此走通用探测）
            if not entry.get("family"):
                entry["protocolProfile"] = None
            catalog["devices"].append(entry)
        catalog["catalogVersion"] = int(catalog.get("catalogVersion", 0)) + 1
        catalog["source"] = "github-actions"
        wrote_catalog = True
    # 指纹字段漂移也要落盘，否则连续两次未确认的变化后 officialJsFingerprint 会停在旧值
    if baseline or js_changed != previous_flag or previous_fingerprint != fingerprint:
        wrote_catalog = True
    if wrote_catalog:
        # generatedAt 不参与变化判定，只在有实质变化时刷新
        catalog["generatedAt"] = now.isoformat(timespec="seconds")
        save_catalog(catalog)
    if changed_files or removed_files:
        write_snapshot(hash_scope, changed_files)

    changed = wrote_catalog
    short_fingerprint = fingerprint[:12]

    summary_lines = [
        f"- 名单新增：{len(new_devices)} 条",
        f"- 协议 JS 变化：{len(changed_files)} 个（消失 {len(removed_files)} 个）",
        f"- 名单版本：{catalog['catalogVersion']}",
        f"- 官方代码已变：{'是' if catalog['officialJsChanged'] else '否'}",
        f"- 本次指纹：{short_fingerprint}",
    ]
    if new_devices:
        summary_lines.append("- 新增明细：")
        for item in new_devices:
            summary_lines.append(
                f"  - {item['vid']}:{item['pid']} {item['model']}（{item['family']} / {item['kind']}，来源 {item['sourceFile']}）"
            )
    if changed_files:
        summary_lines.append("- 变化文件：")
        for url in changed_files[:20]:
            summary_lines.append(f"  - {url.rsplit('/', 1)[-1]}")
    summary = "\n".join(summary_lines)
    log("[汇总]\n" + summary)

    output_path = os.environ.get("GITHUB_OUTPUT")
    if output_path:
        with open(output_path, "a", encoding="utf-8") as handle:
            handle.write(f"changed={'true' if changed else 'false'}\n")
            handle.write(f"new_devices={len(new_devices)}\n")
            handle.write(f"changed_files={len(changed_files) + len(removed_files)}\n")
            handle.write(f"fingerprint={short_fingerprint}\n")
            handle.write("summary<<EOF\n" + summary + "\nEOF\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # noqa: BLE001 - workflow 需要失败以开 Issue 告警
        # 行首 [失败] 会被 workflow 的告警步骤抓取进 Issue 正文，格式别随便改
        log(f"[失败] 步骤 fetch_official：抓取官方 CDN 失败（{type(error).__name__}: {error}）")
        sys.exit(1)
