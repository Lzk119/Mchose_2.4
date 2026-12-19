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

MCHOSE_VIDS = {"3837", "291d", "0e6a"}
MAX_FILES = 200
TOTAL_TIMEOUT = 240  # 秒，整体抓取上限
CONCURRENCY = 8
REQUEST_TIMEOUT = 20
UA = "MchoseMonitor-Crawler/1.0 (+https://github.com/Lzk119/Mchose_2.4)"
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


def fetch(url, timeout=REQUEST_TIMEOUT):
    """返回 (bytes, final_url)；失败抛异常。"""
    request = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read(), response.geturl()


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
    html, index_final = fetch(INDEX_URL)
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
    """按 PID 段（SPEC 4.5 名单规则）+ 型号关键字判定 kind/family/连接方式。"""
    name = model.upper()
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


def extract_devices(files):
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
    return found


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
    now = datetime.now(CST)
    day = now.strftime("%Y-%m-%d")
    target = os.path.join(SNAPSHOTS_DIR, day)
    os.makedirs(os.path.join(target, "files"), exist_ok=True)
    manifest = {
        "generatedAt": now.isoformat(timespec="seconds"),
        "source": INDEX_URL,
        "fileCount": len(files),
        "protocolFileCount": len(changed),
        "files": {url: meta["sha256"] for url, meta in sorted(files.items())},
    }
    with open(os.path.join(target, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
    saved = 0
    for url in changed:
        body = files.get(url, {}).get("text", "")
        if not body or len(body) > 2 * 1024 * 1024:
            continue
        name = url.rsplit("/", 1)[-1] or "chunk.js"
        with open(os.path.join(target, "files", name), "w", encoding="utf-8") as handle:
            handle.write(body)
        saved += 1
    log(f"[快照] {day}：清单 {len(files)} 个文件，落盘 {saved} 个变化文件")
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

    protocol_files = {
        url: meta for url, meta in files.items() if any(word in meta["text"].lower() for word in PROTOCOL_KEYWORDS)
    }
    log(f"[哈希] 含协议关键词的 JS：{len(protocol_files)} 个")

    previous_day, previous_files = previous_manifest()
    changed_files = sorted(
        url
        for url, meta in protocol_files.items()
        if previous_files.get(url) != meta["sha256"]
    )
    removed_files = sorted(set(previous_files) - set(protocol_files))
    if previous_day:
        log(f"[哈希] 对比上一快照 {previous_day}：变化 {len(changed_files)} 个，消失 {len(removed_files)} 个")
    else:
        log("[哈希] 无历史快照，本次全部视为基线")

    found = extract_devices(files)
    existing = {(item["vid"].lower().replace("0x", ""), item["pid"].lower().replace("0x", "")) for item in catalog["devices"]}
    new_devices = [item for key, item in found.items() if key not in existing]
    log(f"[名单] 提取到 {len(found)} 条迈从条目，新增 {len(new_devices)} 条")

    # 官方协议 JS 整体指纹：用于 officialJsChanged = 当前指纹 != 已确认指纹
    fingerprint = hashlib.sha256(
        "".join(sorted(f"{url}:{meta['sha256']}" for url, meta in protocol_files.items())).encode()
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

    wrote_catalog = False
    if new_devices:
        for item in sorted(new_devices, key=lambda value: (value["vid"], value["pid"])):
            catalog["devices"].append(
                {
                    key: item[key]
                    for key in ("vid", "pid", "model", "officialName", "kind", "family", "connection")
                }
            )
        catalog["catalogVersion"] = int(catalog.get("catalogVersion", 0)) + 1
        catalog["source"] = "github-actions"
        wrote_catalog = True
    if baseline or js_changed != previous_flag:
        wrote_catalog = True
    if wrote_catalog:
        # generatedAt 不参与变化判定，只在有实质变化时刷新
        catalog["generatedAt"] = now.isoformat(timespec="seconds")
        save_catalog(catalog)
    if changed_files or removed_files:
        write_snapshot(protocol_files, changed_files)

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
        log(f"[失败] 抓取官方 CDN 失败：{error}")
        sys.exit(1)
