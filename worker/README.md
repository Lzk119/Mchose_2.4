# MCHOSE 只读规则代理（Cloudflare Worker）

客户端（MchoseBattery.exe）通过 `https://mhub.78088692.xyz` 读取私库 `Lzk119/Mchose_2.4` 里的
`index.json`、`versions.json`、`devices/**`，并可在官方 CDN 出现协议相关变化时请求仓库立刻抓一次快照。
GitHub token 只存在于 Worker 的 Secret 里，客户端不保存任何 GitHub 凭证。

## 1. 允许的请求

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET / HEAD | `/index.json`、`/versions.json`、`/devices/**` | 只读返回私库文件，带 ETag / Last-Modified、`Cache-Control: max-age=300` |
| POST | `/dispatch` | 触发 `repository_dispatch`（`event_type=cdn-changed`），需 `X-Trigger-Key` |
| OPTIONS | 任意 | CORS 预检 |

其余方法返回 405，其余路径返回 404；路径中出现 `..`、反斜杠一律 404。

## 2. 部署步骤

前置：Node.js ≥ 18，有 Cloudflare 账号，`78088692.xyz` 的 DNS 已托管在 Cloudflare。

```powershell
# 1) 取代码
git clone git@github.com:Lzk119/Mchose_2.4.git
cd Mchose_2.4\worker

# 2) 登录（会打开浏览器；本仓库文档不代替你登录）
npx wrangler login
npx wrangler whoami

# 3) 部署（wrangler.toml 已声明自定义域 mhub.78088692.xyz）
npx wrangler deploy

# 4) 写 Secret（按提示粘贴，不要写进任何文件）
npx wrangler secret put GITHUB_TOKEN     # 只读 fine-grained PAT：仅本仓库 Contents: Read
npx wrangler secret put X_TRIGGER_KEY      # 随机字符串，例如 32 位十六进制
```

如果 `npx wrangler deploy` 报自定义域失败，说明域名还没接入当前账号：
先在 Cloudflare 控制台把 `78088692.xyz` 加为 Zone，等状态变成 Active；或在 `wrangler.toml`
里暂时删掉 `routes`，先用 `https://mchose-rules.<你的子域>.workers.dev` 验证，再补上自定义域。

## 3. 验证命令

```powershell
# 正常读取（期望 200，返回 index.json 原文）
curl.exe -i https://mhub.78088692.xyz/index.json

# 越界路径（期望 404）
curl.exe -i https://mhub.78088692.xyz/../wrangler.toml
curl.exe -i https://mhub.78088692.xyz/README.md

# 方法限制（期望 405）
curl.exe -i -X PUT https://mhub.78088692.xyz/index.json

# ETag / 304
$etag = (curl.exe -sI https://mhub.78088692.xyz/index.json | Select-String 'ETag').ToString().Split(':')[1].Trim()
curl.exe -i -H "If-None-Match: $etag" https://mhub.78088692.xyz/index.json   # 期望 304

# 触发抓取：不带 key 期望 401；错误 key 期望 401；正确 key 期望 202
curl.exe -i -X POST https://mhub.78088692.xyz/dispatch -H "Content-Type: application/json" -d "{\"fingerprint\":\"test\"}"
curl.exe -i -X POST https://mhub.78088692.xyz/dispatch -H "X-Trigger-Key: wrong" -d "{}"
curl.exe -i -X POST https://mhub.78088692.xyz/dispatch -H "X-Trigger-Key: <你的 X_TRIGGER_KEY>" -d "{\"fingerprint\":\"test\"}"
```

触发成功后可在仓库 Actions 里看到 `CDN Snapshot` 由 `repository_dispatch` 启动。

## 4. 回滚

```powershell
# 删除自定义域绑定（Worker 仍保留，可继续用 workers.dev 地址）
npx wrangler deployments list
npx wrangler rollback            # 回到上一个部署版本

# 彻底删除 Worker（同时移除 mhub.78088692.xyz 的路由）
npx wrangler delete
```

客户端侧回滚：把 `Devices\RuleRepository.cs` 里的 `WorkerBaseUrl` 改回空串后重新发布，
程序就只用内置表与本地缓存，不再请求 Worker。

## 5. 客户端需要填的常量

| 位置 | 常量 | 值 |
| --- | --- | --- |
| `Devices\RuleRepository.cs` | `RuleRepository.WorkerBaseUrl` | `https://mhub.78088692.xyz` |
| `Services\CdnMonitor.cs` | `CdnMonitor.TriggerKeyFileName` | 只读常量，指向本机密钥文件 `dispatch.key` |

`WorkerBaseUrl` 为空时程序不发起任何远端请求（只用内置表 + 本地缓存），日志里会写明“规则源未配置”。

## 6. Trigger Key 的两种存放方式

客户端从本机文件读取（无界面编辑）：

```
%APPDATA%\MchoseBattery\dispatch.key
```

文件内容就是 `X_TRIGGER_KEY` 的明文，仅当前用户可读；程序启动后按需读取，不会写回、不会出现在页面或快照里。

| 方式 | 做法 | 风险 |
| --- | --- | --- |
| A. 本机密钥文件（推荐） | 在 Worker 设 `X_TRIGGER_KEY`，把同样的值写进上面的文件 | 文件被同一用户下的其它程序读取后，别人也能触发抓取（影响仅是让 CI 跑一次抓取） |
| B. 空 key 部署 | Worker 不设 `X_TRIGGER_KEY` | Worker 会返回 503 `dispatch_disabled`，触发功能不可用；如果改成“允许空 key”，任何知道地址的人都能触发抓取，**不建议** |

客户端不使用、也永远不保存 GitHub token。

## 7. 限流

`/dispatch` 在 Worker 内存里做尽力而为的限流：每分钟最多 1 次、每小时最多 6 次，超限返回 429 与
`Retry-After`。Workers 每个 isolate 内存独立，限流不是全局强一致；真正的幂等由 Actions 的
`concurrency: cdn-snapshot` 与“指纹不变不提交”保证。
