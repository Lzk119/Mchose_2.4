#!/usr/bin/env python3
"""校验 catalog/devices.json 与 definitions/*.json（SPEC 9.4 validate.yml）。

只做结构校验：必填字段、枚举值、十六进制格式、版本单调性、区间合法性。
坏数据不许进主干，避免程序侧整批拒绝后才发现。
"""

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CATALOG_PATH = os.path.join(ROOT, "catalog", "devices.json")
DEFINITIONS_DIR = os.path.join(ROOT, "definitions")

HEX16 = re.compile(r"^0x[0-9A-Fa-f]{4}$")
# 定义里的 reportId 可能是 0x55 也可能写成 0x0B（1~4 位十六进制）
HEX_REPORT_ID = re.compile(r"^0x[0-9A-Fa-f]{1,4}$")
KINDS = {"headset", "mouse", "keyboard", "speaker", "dock"}
CONNECTIONS = {"2.4G", "有线", "USB"}
CHANNELS = {"output-report", "feature-report"}
# 协议族白名单：音频 5 套（BLK/MC/V9_TURBO + MC 分型号）、鼠标 2 套、键盘 3 套、底座/音箱只识别
FAMILIES = {
    "BLK",
    "MC",
    "MC_G9V2",
    "MC_K20GT",
    "V9_TURBO",
    "MOUSE",
    "MOUSE_RY",
    "MOUSE_NDK",
    "KEYBOARD",
    "CZ_GLW",
    "CZ_QHW",
    "BY_KEYBOARD",
    "PEDESTAL",
    "OY",
    "UNKNOWN",
}

errors = []


def fail(message):
    errors.append(message)


def validate_catalog():
    with open(CATALOG_PATH, encoding="utf-8") as handle:
        catalog = json.load(handle)
    if catalog.get("schemaVersion") != 1:
        fail(f"catalog.schemaVersion 必须为 1，实际 {catalog.get('schemaVersion')}")
    if not isinstance(catalog.get("catalogVersion"), int) or catalog["catalogVersion"] < 1:
        fail("catalog.catalogVersion 必须是 >=1 的整数")
    if not isinstance(catalog.get("generatedAt"), str):
        fail("catalog.generatedAt 必须存在")
    if catalog.get("source") not in ("factory", "github-actions"):
        fail(f"catalog.source 非法：{catalog.get('source')}")
    if not isinstance(catalog.get("officialJsChanged"), bool):
        fail("catalog.officialJsChanged 必须是布尔")

    devices = catalog.get("devices")
    if not isinstance(devices, list) or not devices:
        fail("catalog.devices 必须是非空数组")
        devices = []

    seen = set()
    for index, device in enumerate(devices):
        where = f"devices[{index}]"
        # family 为空 = 身份已知、协议未知（同一 VID/PID 多个型号时靠 productName 区分）
        unknown_profile = device.get("family") == "" and device.get("protocolProfile", "absent") is None
        required = ["vid", "pid", "model", "kind", "connection"] + ([] if unknown_profile else ["family"])
        for key in required:
            if not device.get(key):
                fail(f"{where}.{key} 缺失")
        if device.get("family") == "" and device.get("protocolProfile", "absent") != None:  # noqa: E711
            fail(f"{where}.family 为空时 protocolProfile 必须显式为 null")
        for key in ("vid", "pid", "model", "kind", "family", "connection"):
            if key in device and not isinstance(device[key], str):
                fail(f"{where}.{key} 必须是字符串")
        if "protocolProfile" in device and device["protocolProfile"] is not None and not isinstance(device["protocolProfile"], str):
            fail(f"{where}.protocolProfile 必须是字符串或 null")
        if "capabilities" in device:
            caps = device["capabilities"]
            if not isinstance(caps, list) or not all(isinstance(item, str) for item in caps):
                fail(f"{where}.capabilities 必须是字符串数组（如 [\"P1\",\"P8\"]）")
        if "officialName" in device and not isinstance(device["officialName"], str):
            fail(f"{where}.officialName 必须是字符串（官方原名，参考用）")
        if not HEX16.match(str(device.get("vid", ""))):
            fail(f"{where}.vid 必须是 0xXXXX 形式：{device.get('vid')}")
        if not HEX16.match(str(device.get("pid", ""))):
            fail(f"{where}.pid 必须是 0xXXXX 形式：{device.get('pid')}")
        if device.get("kind") not in KINDS:
            fail(f"{where}.kind 非法：{device.get('kind')}")
        if device.get("connection") not in CONNECTIONS:
            fail(f"{where}.connection 非法：{device.get('connection')}")
        if device.get("family") and device.get("family") not in FAMILIES:
            fail(f"{where}.family 未知：{device.get('family')}")
        # 同 VID/PID 允许多型号（靠 productName 区分），但型号名不能重复
        key = (
            str(device.get("vid", "")).lower(),
            str(device.get("pid", "")).lower(),
            str(device.get("model", "")),
        )
        if key in seen:
            fail(f"{where} 与其他条目重复（VID/PID + 型号）：{key}")
        seen.add(key)

    for index, rule in enumerate(catalog.get("rules", [])):
        where = f"rules[{index}]"
        if not HEX16.match(str(rule.get("vid", ""))):
            fail(f"{where}.vid 非法")
        pid_range = rule.get("pidRange") or []
        if len(pid_range) != 2 or not all(HEX16.match(str(value)) for value in pid_range):
            fail(f"{where}.pidRange 必须是两个 0xXXXX")
        elif int(pid_range[0], 16) > int(pid_range[1], 16):
            fail(f"{where}.pidRange 起点大于终点")
        if rule.get("kind") not in KINDS:
            fail(f"{where}.kind 非法")
        if rule.get("family") not in FAMILIES:
            fail(f"{where}.family 未知")
        for page in rule.get("usagePages", []):
            if not HEX16.match(str(page)):
                fail(f"{where}.usagePages 含非法值：{page}")

    print(f"[校验] catalog：{len(devices)} 台设备、{len(catalog.get('rules', []))} 条规则")


def validate_definitions():
    if not os.path.isdir(DEFINITIONS_DIR):
        fail("definitions/ 目录不存在")
        return
    names = sorted(name for name in os.listdir(DEFINITIONS_DIR) if name.endswith(".json") and name != "manifest.json")
    if not names:
        fail("definitions/ 下没有 JSON 定义")
    for name in names:
        path = os.path.join(DEFINITIONS_DIR, name)
        with open(path, encoding="utf-8") as handle:
            definition = json.load(handle)
        where = f"definitions/{name}"
        if definition.get("schemaVersion") != 1:
            fail(f"{where}.schemaVersion 必须为 1")
        version = definition.get("definitionVersion")
        if not isinstance(version, int) or version < 1:
            fail(f"{where}.definitionVersion 必须是 >=1 的整数")
        if not definition.get("family"):
            fail(f"{where}.family 缺失")
        if definition.get("kind") not in KINDS:
            fail(f"{where}.kind 非法：{definition.get('kind')}")
        channel = definition.get("channel")
        if channel not in CHANNELS:
            fail(f"{where}.channel 非法：{channel}")
        report_id = definition.get("reportId")
        if isinstance(report_id, int):
            if not 0 <= report_id <= 255:
                fail(f"{where}.reportId 越界：{report_id}")
        elif not HEX_REPORT_ID.match(str(report_id)):
            fail(f"{where}.reportId 必须是 0~255 的整数或 0xXX / 0xXXXX")
        if "reportIdPrefix" in definition and not isinstance(definition["reportIdPrefix"], bool):
            fail(f"{where}.reportIdPrefix 必须是布尔")
        interface = definition.get("interface") or {}
        for page in interface.get("preferredUsagePages", []) + interface.get("skipUsagePages", []):
            if not HEX16.match(str(page)):
                fail(f"{where}.interface 含非法 usagePage：{page}")
        query = (definition.get("commands") or {}).get("batteryQuery")
        if query is not None:
            if not isinstance(query, dict):
                fail(f"{where}.commands.batteryQuery 必须是对象")
            else:
                caps = query.get("requiresCapabilities", [])
                if not isinstance(caps, list) or not all(isinstance(item, str) for item in caps):
                    fail(f"{where}.commands.batteryQuery.requiresCapabilities 必须是字符串数组")
                attempts = query.get("responseAttempts")
                if attempts is not None and (not isinstance(attempts, int) or not 1 <= attempts <= 10):
                    fail(f"{where}.commands.batteryQuery.responseAttempts 必须是 1~10 的整数")
        length = definition.get("payloadLength")
        if not isinstance(length, int) or not (1 <= length <= 1024):
            fail(f"{where}.payloadLength 越界：{length}")
        reports = definition.get("reports")
        if reports is None:
            reports = []
        if not isinstance(reports, list):
            fail(f"{where}.reports 必须是数组（只识别类定义可为空）")
            reports = []
        for index, report in enumerate(reports):
            if not report.get("name"):
                fail(f"{where}.reports[{index}].name 缺失")
            match = report.get("match") or {}
            # 匹配条件可以是 reportId，也可以是 payloadN 扁平条件（键盘靠 payload 匹配）
            has_payload_key = any(str(key).startswith("payload") for key in match)
            if not match.get("reportId") and not has_payload_key:
                fail(f"{where}.reports[{index}].match 需要 reportId 或 payloadN 条件")
            if report.get("status"):
                mode = report["status"].get("mode")
                if mode not in ("statusMap", "flags"):
                    fail(f"{where}.reports[{index}].status.mode 非法：{mode}")
    manifest_path = os.path.join(DEFINITIONS_DIR, "manifest.json")
    families = set()
    max_version = 0
    for name in names:
        with open(os.path.join(DEFINITIONS_DIR, name), encoding="utf-8") as handle:
            definition = json.load(handle)
        if definition.get("family"):
            families.add(definition["family"])
        max_version = max(max_version, int(definition.get("definitionVersion") or 0))
    if os.path.isfile(manifest_path):
        with open(manifest_path, encoding="utf-8") as handle:
            manifest = json.load(handle)
        if not isinstance(manifest.get("definitionsVersion"), int) or manifest["definitionsVersion"] < 1:
            fail("definitions/manifest.json.definitionsVersion 必须是 >=1 的整数")
        elif manifest["definitionsVersion"] < max_version:
            fail(
                f"manifest.definitionsVersion({manifest['definitionsVersion']}) 小于定义里的最大 definitionVersion({max_version})，请递增 manifest"
            )
    else:
        fail("definitions/manifest.json 缺失（Worker /v1/meta 需要）")

    # 名单引用的协议族必须有对应定义，避免程序拉到大喊「协议未知」
    if os.path.isfile(CATALOG_PATH):
        with open(CATALOG_PATH, encoding="utf-8") as handle:
            catalog = json.load(handle)
        used = {device.get("family") for device in catalog.get("devices", []) if device.get("family")}
        used |= {rule.get("family") for rule in catalog.get("rules", []) if rule.get("family")}
        for family in sorted(used):
            if family not in ("UNKNOWN",) and family not in families:
                fail(f"名单引用的协议族 {family} 没有对应定义文件")
    print(f"[校验] definitions：{len(names)} 份定义 / {len(families)} 个协议族 + manifest")


def main():
    validate_catalog()
    validate_definitions()
    if errors:
        for message in errors:
            print(f"[错误] {message}")
        return 1
    print("[校验] 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
