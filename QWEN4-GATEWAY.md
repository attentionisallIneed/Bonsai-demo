# Qwen4 统一入口

打开 [llm.fate-gpt.com](https://llm.fate-gpt.com/)，使用原来 `llm` 的 API 密钥登录。在输入框上方选择「自动选择」「RTX 5070 Ti」或「RTX 3060」。选择会保存在当前浏览器，从下一次请求起生效。网页原生模型名仍为 `qwen4-auto`，节点菜单显示在线状态、最近响应来自哪台机器以及该节点最近一次报告的生成速度。刚重启后没有速度数据时会留空。

网页和 Skills 目录由公网服务器提供，聊天记录仍由原浏览器保存在同一域名下。两台推理机都关机时仍可打开页面、查看本机历史和登录后的 Skills，发送请求会返回 HTTP 503。不同设备之间不自动同步聊天记录。

## API 客户端

将 Base URL 设为 `https://llm.fate-gpt.com/v1`，API Key 填原 `llm` 密钥。只需切换客户端里的模型名。

| 模型名 | 路由 | 输入 |
| --- | --- | --- |
| `qwen4-auto` | 默认优先 5070 Ti，离线时选 3060 | 降级到 3060 后仅支持 4096 token 的文本上下文 |
| `qwen4-5070ti` | 固定 5070 Ti，离线返回 503 | 131072 token，支持图片 |
| `qwen4-3060` | 固定 3060，离线返回 503 | 4096 token，仅文本 |

原模型名 `qwen4-35b-a3b` 兼容自动模式，`qwen4-35b-a3b-uncensored` 固定 3060。请求头 `X-Qwen-Route` 可覆盖请求体中的 `model`。响应头 `X-Qwen-Node` 给出实际节点，流式正文和 `timings` 保留推理引擎原始内容。下面的示例从环境变量读取密钥。

```python
import os
from openai import OpenAI

client = OpenAI(base_url="https://llm.fate-gpt.com/v1",
                api_key=os.environ["QWEN_API_KEY"], max_retries=0)
response = client.chat.completions.with_raw_response.create(
    model="qwen4-auto", stream=True,
    messages=[{"role": "user", "content": "用一句话介绍杭州。"}],
)
print(response.headers["X-Qwen-Node"])
for chunk in response.parse():
    if chunk.choices:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
```

网关并行检查两台机器的 `/health` 和带密钥的 `/v1/models`，结果最多缓存 3 秒。自动模式遇到连接错误、上游 5xx 或后端鉴权失败时可改走另一台。开始向客户端回传响应后不会重放请求。固定模式不会改用其他节点。图片请求不会发送给 3060，超过窗口的长对话应指定 5070 Ti。不同引擎支持的参数及输出可能不同。

无需密钥即可查看 [节点状态](https://llm.fate-gpt.com/gateway/status) 和 [整体健康状态](https://llm.fate-gpt.com/health)。速度来自引擎的解码统计，受输出内容和长度影响。模型列表、推理和 Skills 目录均要求鉴权。原有 `https://llm2.fate-gpt.com/v1` 仍直连 3060，使用它自己的 `api.key`。

## 运行与维护

3060 无需安装网关或增加隧道，沿用 [3060 部署流程](QWEN4-3060.md)。重启后在 3060 专用仓库目录运行原命令即可。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\qwen4_3060\start.ps1 -Publish
```

两条 FRP 分别映射到宿主机网桥的 18080 和 18081。统一网关仅绑定 `172.17.0.1:18882`，由 Docker 中的 Caddy 终止 HTTPS。两个域名均为 DNS only。保留 `llm2` 的现有站点和 18081 访问限制。以下是 `llm` 站点配置，更新前应备份并验证 Caddyfile，保留其他站点。Caddyfile 若为单文件绑定挂载，应写回原文件后在容器内执行 reload。

```caddyfile
llm.fate-gpt.com {
    @static path / /index.html /skills /_app/* /gateway-ui/* /skill-picker.* /chat-worker /service-worker.js
    encode @static zstd gzip
    header {
        Strict-Transport-Security "max-age=31536000"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "strict-origin-when-cross-origin"
    }
    reverse_proxy 172.17.0.1:18882 {
        flush_interval -1
    }
}
```

### 从管理机更新

部署脚本针对现有 Debian 服务器、Python 3.13、pip、systemd、Docker 网桥及已核验主机指纹的管理员 SSH 连接。它通过 SSH 标准输入发送程序及私有文件。首次部署或更新网页时加 `--include-web`。仅同步选择器、程序、密钥或 Skills 时省略该参数。更新会重启网关，应避开正在输出的请求。

管理机需具备以下本地文件，仓库不存储这些文件。

- `.bonsai-server.local.json` 的 `ApiKey` 用作统一入口密钥及 5070 Ti 上游密钥。
- `%LOCALAPPDATA%\Qwen4-3060\api.key` 为 3060 上游密钥的私有副本。轮换后先更新此副本。
- `.chat-skills/catalog.json` 为私有 Skills 目录。
- `bin/qwen4-chat-ui/` 为现有 Llama Chat 静态构建，包括 `skills-chat.html`、`skills-worker.js` 和 `skill-picker.js/css`。首次部署需要这份公共网页构建，切勿在此目录存放私有配置。

```powershell
python -B scripts/qwen4_gateway/deploy.py root@FRP_SERVER --identity "$env:USERPROFILE\.ssh\id_ed25519_llm3060" --include-web
Invoke-RestMethod https://llm.fate-gpt.com/gateway/status
```

用实际 SSH 主机替换 `root@FRP_SERVER`。脚本只部署网关，DNS 和 Caddy 保持独立管理。服务目录是 `/opt/qwen-gateway`，私有配置位于 `/etc/qwen-gateway`，systemd 以动态用户和 `LoadCredential` 读取。可用 `systemctl status qwen-gateway` 和 `journalctl -u qwen-gateway` 排查。若需要回退，先将 Caddy 中 `llm` 的上游恢复为 `172.17.0.1:18080` 并验证 5070 Ti 可用，再停用网关。回退后网页依赖 5070 Ti 开机。

### 回归测试

单元测试需要 aiohttp。浏览器测试另外需要 Playwright、Edge 和管理机上的网页构建。两组测试都使用模拟节点。

```powershell
python -B -m unittest discover -s tests -p test_qwen4_gateway.py -v
python -B tests/qwen4_gateway_browser.py
```
