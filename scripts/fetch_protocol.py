#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
抓取 MCHOSE HUB 官方网页驱动（CDN）的全部静态资源，按内容指纹归档成快照。

设计要点
--------
* 入口固定为 index.html，但资源文件名（main-XXXX.js 这类带哈希的名字）每次都从
  index.html 与已下载的 JS 里解析，不写死任何文件名。
* 快照按“整包指纹”分目录：mirror/<指纹>/…；指纹 = 排序后的“文件名:内容SHA-256”再汇总 SHA-256。
* 指纹与最近一次相同：只更新 versions.json 里的 last_checked，不新建目录。
* 指纹变化：新建版本目录，并记录 changes（新增 / 内容变化 / 消失）。
* 只用标准库，可直接运行，也可被 GitHub Actions 调用。

用法：python scripts/fetch_protocol.py
环境变量：MCHOSE_CDN_BASE 可覆盖 CDN 根地址（默认 https://cdn.mchose.com.cn/customPage/prod/）。
退出码：0 = 成功（不论是否有新版本）；1 = 抓取失败。
"""

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime

BASE = os.environ.get("MCHOSE_CDN_BASE", "https://cdn.mchose.com.cn/customPage/prod/")
INDEX_URL = urllib.parse.urljoin(BASE, "index.html")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MIRROR = os.path.join(ROOT, "mirror")
VERSIONS_PATH = os.path.join(ROOT, "versions.json")
MAX_FILES = 400

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Mchose-Protocol-Snapshot/1.0"

# 仅用于给文件打“含协议关键词”的标签，方便人工复核
KEYWORDS = [
    "battery", "reportId", "vendorId", "productId",
    "createReadBatteryCommand", "parseBatteryReport",
    "navigator.hid", "sendReport", "inputreport",
]

SCRIPT_RE = re.compile(r"<script[^>]+src\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
LINK_RE = re.compile(r"<link[^>]+href\s*=\s*[\"']([^\"']+)[\"']", re.IGNORECASE)
JS_REF_RE = re.compile(r"[\"']([^\"']+\.js)[\"']")


def log(message=""):
    print(message, flush=True)


def fetch(url, retries=3):
    """带重试与超时的 GET；404 这类确定性失败不再重试。"""
    last_error = None
    for attempt in range(retries):
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": UA, "Cache-Control": "no-cache"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            # 4xx 是确定性错误（旧 chunk 引用等），重试没有意义
            if 400 <= error.code < 500:
                raise
            last_error = error
            log(f"    重试 {attempt + 1}/{retries}：{url} 失败（{error}）")
            time.sleep(1.5 * (attempt + 1))
        except Exception as error:  # noqa: BLE001 - 需要把错误原样带给调用方
            last_error = error
            log(f"    重试 {attempt + 1}/{retries}：{url} 失败（{error}）")
            time.sleep(1.5 * (attempt + 1))
    raise last_error


def asset_name(url):
    """资源在快照里的相对路径：保留 CDN 上的路径结构，去掉查询串。"""
    path = urllib.parse.urlparse(url).path.lstrip("/")
    return path


def resource_urls(html, base_url):
    """从 HTML 里取全部 script/link 引用并规范成绝对 URL。"""
    refs = SCRIPT_RE.findall(html) + LINK_RE.findall(html)
    urls = []
    for ref in refs:
        absolute = urllib.parse.urljoin(base_url, ref)
        urls.append(urllib.parse.urldefrag(absolute)[0])
    return urls


def download_all(index_html):
    """广度优先抓取：index.html 引用的资源 + JS 内部懒加载的 chunk。"""
    base_host = urllib.parse.urlparse(INDEX_URL).netloc
    queue = [url for url in resource_urls(index_html, INDEX_URL) if url.lower().endswith((".js", ".mjs", ".css"))]
    seen = set()
    files = []
    failed = []

    while queue and len(files) < MAX_FILES:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            content = fetch(url)
        except Exception as error:  # noqa: BLE001 - 单个资源失败只记录
            failed.append({"url": url, "error": str(error)})
            log(f"  跳过 {url}：{error}")
            continue

        name = asset_name(url)
        text = content.decode("utf-8", "ignore") if url.lower().endswith((".js", ".mjs", ".css")) else ""
        hits = [keyword for keyword in KEYWORDS if keyword.lower() in text.lower()]
        files.append({
            "name": name,
            "url": url,
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "keywords": hits,
            "content": content,
        })
        log(f"  {name}: {len(content)} bytes" + (f"  含关键词 {hits}" if hits else ""))

        if url.lower().endswith((".js", ".mjs")):
            for ref in JS_REF_RE.findall(text):
                next_url = urllib.parse.urldefrag(urllib.parse.urljoin(url, ref))[0]
                if urllib.parse.urlparse(next_url).netloc == base_host and next_url not in seen:
                    queue.append(next_url)

    files.sort(key=lambda item: item["name"])
    return files, failed


def fingerprint_of(files):
    digest = hashlib.sha256()
    for file in files:
        digest.update(f"{file['name']}:{file['sha256']}\n".encode("utf-8"))
    return digest.hexdigest()


def load_versions():
    if not os.path.exists(VERSIONS_PATH):
        return {"versions": []}
    with open(VERSIONS_PATH, encoding="utf-8") as handle:
        try:
            data = json.load(handle)
        except json.JSONDecodeError:
            return {"versions": []}
    data.setdefault("versions", [])
    return data


def save_versions(data):
    with open(VERSIONS_PATH, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)


def diff_files(previous_files, files):
    previous = {item["name"]: item["sha256"] for item in previous_files}
    current = {item["name"]: item["sha256"] for item in files}
    added = [name for name in current if name not in previous]
    changed = [name for name in current if name in previous and previous[name] != current[name]]
    removed = [name for name in previous if name not in current]
    return {"added": added, "changed": changed, "removed": removed}


def write_snapshot(fingerprint, files, changes, total_bytes):
    target = os.path.join(MIRROR, fingerprint)
    os.makedirs(target, exist_ok=True)
    for file in files:
        path = os.path.join(target, file["name"].replace("/", os.sep))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(file["content"])
    manifest = {
        "fingerprint": fingerprint,
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "file_count": len(files),
        "total_bytes": total_bytes,
        "changes": changes,
        "files": [
            {"name": f["name"], "size": f["size"], "sha256": f["sha256"], "keywords": f["keywords"]}
            for f in files
        ],
    }
    with open(os.path.join(target, "manifest.json"), "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2)
    return target


def tree_top_level():
    if not os.path.isdir(MIRROR):
        return []
    lines = []
    for entry in sorted(os.listdir(MIRROR), reverse=True)[:5]:
        lines.append(f"mirror/{entry}/")
        version_dir = os.path.join(MIRROR, entry)
        if not os.path.isdir(version_dir):
            continue
        children = sorted(os.listdir(version_dir))
        for child in children[:6]:
            full = os.path.join(version_dir, child)
            if os.path.isdir(full):
                lines.append(f"  {child}/  ({len(os.listdir(full))} 项)")
            else:
                lines.append(f"  {child}  ({os.path.getsize(full)} bytes)")
    return lines


def emit_github_output(changed, fingerprint):
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"changed={'true' if changed else 'false'}\n")
        handle.write(f"fingerprint={fingerprint}\n")


def main():
    started = time.time()
    log(f"下载入口：{INDEX_URL}")
    try:
        index_html = fetch(INDEX_URL).decode("utf-8", "ignore")
    except Exception as error:  # noqa: BLE001 - 入口失败必须给出清晰错误
        log(f"抓取 index.html 失败：{error}")
        return 1
    log(f"index.html：{len(index_html)} bytes")

    files, failed = download_all(index_html)
    if not files:
        log("没有抓到任何资源，退出。")
        return 1

    fingerprint = fingerprint_of(files)
    total_bytes = sum(item["size"] for item in files)
    data = load_versions()
    latest = data["versions"][0] if data["versions"] else None

    log("")
    log(f"资源数：{len(files)}（失败 {len(failed)}）")
    log(f"总体积：{total_bytes} 字节（{total_bytes / 1024 / 1024:.2f} MiB）")
    log(f"整包指纹：{fingerprint}")

    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if latest and latest.get("fingerprint") == fingerprint:
        latest["last_checked"] = now
        save_versions(data)
        log("与最近一次快照指纹相同：只更新 versions.json 的 last_checked，不新建目录。")
        log(f"耗时：{time.time() - started:.1f}s")
        emit_github_output(False, fingerprint)
        return 0

    changes = diff_files(latest.get("files", []) if latest else [], files)
    snapshot_dir = write_snapshot(fingerprint, files, changes, total_bytes)
    data["versions"].insert(0, {
        "fingerprint": fingerprint,
        "at": now,
        "last_checked": now,
        "file_count": len(files),
        "total_bytes": total_bytes,
        "changes": changes,
        "files": [
            {"name": f["name"], "size": f["size"], "sha256": f["sha256"], "keywords": f["keywords"]}
            for f in files
        ],
        "failed": failed,
    })
    save_versions(data)

    log("")
    log(f"新版本已归档：{os.path.relpath(snapshot_dir, ROOT)}")
    if latest:
        log(f"上一版本指纹：{latest['fingerprint']}")
        log(f"新增 {len(changes['added'])}、变化 {len(changes['changed'])}、消失 {len(changes['removed'])}")
        if changes["changed"]:
            log("变化文件：" + "、".join(changes["changed"][:20]))
    log("目录（前两层）：")
    for line in tree_top_level():
        log("  " + line)
    log(f"耗时：{time.time() - started:.1f}s")
    emit_github_output(True, fingerprint)
    return 0


if __name__ == "__main__":
    sys.exit(main())
