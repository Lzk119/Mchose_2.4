# Mchose_2.4

迈从（MCHOSE）2.4G 外设电量协议资料库，配套本地应用 `MchoseBattery` 使用。
本仓库只存放**只读**的协议描述与 CDN 快照，不含可执行代码；本地应用不会执行仓库里的任何内容。

## 目录结构

```
mirror/<整包指纹>/       官方网页驱动 CDN 快照（index.html + 全部 JS/CSS + manifest.json）
versions.json           版本索引：指纹、抓取时间、last_checked、文件清单、changes
scripts/fetch_protocol.py  抓取脚本（只用 Python 标准库）
devices/<品牌>/<型号>.json 设备协议描述（本地应用消费的规则）
worker/                 只读规则代理（Cloudflare Worker），客户端不保存 GitHub 凭证
.github/workflows/cdn-snapshot.yml 定时/手动/被 Worker 触发的抓取 Action
```

## CDN 快照

- 入口：`https://cdn.mchose.com.cn/customPage/prod/index.html`
- 资源文件名形如 `main-CtqaE2OZ.js`，每次发版都会变，脚本**不写死任何文件名**：
  从 index.html 的 `script src` / `link href` 解析，再递归抓 JS 内部懒加载的 chunk。
- 指纹算法：文件按名字排序后，把 `文件名:内容SHA-256` 逐行拼接，再算一次 SHA-256。
  整包任一文件变化都会得到新指纹。
- 指纹与最近一次相同：只更新 `versions.json` 的 `last_checked`，不新建目录。
- 指纹变化：新建 `mirror/<指纹>/`，并在 `versions.json` 里记录
  `changes.added / changed / removed` 与每个文件的 `size`、完整 `sha256`、`keywords`。

手动抓一次：

```bash
python scripts/fetch_protocol.py
```

可选环境变量 `MCHOSE_CDN_BASE` 覆盖 CDN 根地址（默认即官方 prod 目录）。

## GitHub Actions

- 触发：每天一次定时（UTC 19:17，对应北京时间 03:17）+ 手动 `workflow_dispatch`
  + Worker 的 `POST /dispatch`（`repository_dispatch`，`event_type=cdn-changed`）。
- 流程：跑 `scripts/fetch_protocol.py`，脚本通过 `GITHUB_OUTPUT` 输出 `changed` 与 `fingerprint`；
  **只有 `changed=true` 才提交**，提交信息 `chore: cdn snapshot <指纹前 12 位>`。
- `concurrency.group = cdn-snapshot` 避免多次运行重叠。
- 手动触发：仓库 → Actions → `CDN Snapshot` → `Run workflow`。

## 设备协议描述（devices/）

新增机型：在 `devices/<品牌>/` 下加一个 JSON，并在 `index.json` 里登记路径与文件 SHA-256
（可让本地应用“诊断 → 导出规则仓库”一键生成整份目录，再推上来）。

字段说明：

| 字段 | 含义 |
| --- | --- |
| `id` | 唯一标识，建议 `品牌/型号` |
| `model` | 展示名 |
| `reader` | 执行引擎：`v9turbo` / `blk` / `mc` / `mouse` / `keyboard` |
| `revision` | 版本号，远端高于内置才覆盖 |
| `match` | 匹配特征：`vid`、`pid`（或 `pidFrom`/`pidTo` 号段）、`outputLength`、`featureLength` |
| `query.transport` | `output`（报告通道）或 `feature`（feature report） |
| `query.frames` | 只读查询帧（十六进制）。**白名单外的帧（写配置/固件类）会被本地应用整条拒绝** |
| `query.waitMs` | 等回包超时 |
| `parse.prefix` | 回包锚点，如 `55 65` |
| `parse.invert` | 回包是否按位取反（鼠标协议为 true） |
| `parse.percentOffset/Mask/Shift` | 电量字节位置与掩码 |
| `parse.chargingOffset/Mask` | 充电位 |
| `parse.statusOffset/statusMap` | 状态码映射：`discharging` / `charging` / `full` / `asleep` / `unknown` |
| `parse.asleepOffset/asleepValue` | 休眠判定（如 MC 协议 body[0]==0） |
| `parse.connectOffset/connectMask` | 在线位（鼠标休眠时不置位） |

安全约束（本地应用侧强制）：

1. `query.frames` 必须命中已知只读查询帧白名单，否则整条拒绝并记事件；
2. 远端条目 SHA-256 必须与 `index.json` 一致，字段非法同样整条丢弃；
3. 新版本先在影子模式与旧版本并行解析真实回包，读数偏差超过 ±5、状态矛盾、
   只有单边有值或覆盖设备变少，都会自动退回旧版本并在诊断页写明原因。

示例：`devices/mchose/k99-v3.json`（K99 V3，键盘 CZ 协议）。

## 本地应用如何消费

- 仓库保持**私库**。客户端不保存任何 GitHub 凭证，统一通过 Cloudflare Worker 只读代理读取：
  `https://mhub.78088692.xyz`（部署方法见 `worker/README.md`）。
- 客户端加载顺序：内置表 → `%APPDATA%\MchoseBattery\rules-cache.json`（12 小时有效）→ Worker。
  远端不可达、401/403/404、SHA-256 不符都静默回退内置表，只在客户端日志页记一条。
- 远端新版本仍先影子试跑（每台设备 3 次样本或 30 秒），通过才启用。
- 客户端里需要填的常量只有一个：`Devices\RuleRepository.cs` 的 `WorkerBaseUrl`
  （当前值 `https://mhub.78088692.xyz`；留空则完全离线，只用内置表）。
- 官方 CDN 出现“协议相关变化”（变化文件命中 battery/reportId/sendReport 等关键词，或候选提取出现新模板）时，
  客户端会 `POST /dispatch` 请求本仓库立刻抓一次快照；同一指纹只触发一次，失败最多重试一次。
  触发密钥放在本机文件 `%APPDATA%\MchoseBattery\dispatch-key.txt`，无界面编辑。
- 官方 CDN 只做“版本监视 + 快照镜像”，不会自动改动生效规则；是否有新协议由你判断。
