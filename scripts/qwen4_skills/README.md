# Qwen4 工作台聊天页的 Skill

在输入框的加号旁点击 **Skill**，选中一项后再发消息。选择 **普通对话** 可移除该项并保留原有系统消息。切回普通对话不会删除之前的聊天内容。如需完全清空上下文，请新建对话。

网页把 Markdown 原文作为当前对话的系统提示词。文件中写明的触发条件仍然适用。网页不执行文件里的命令、脚本，也不读取引用的其他文件。通过 **从本机选择 .md 文件** 导入时，文件内容只加入当前对话，随模型请求发送。聊天历史和已选提示词由浏览器保存，导出、分享对话时请注意其中的私人内容。

## 共享列表

将 UTF-8 编码的 Markdown 文件放入仓库根目录的 `.chat-skills/`，例如 `.chat-skills/translator.md`。文件名去掉扩展名后作为唯一标识，可用中英文、数字、点、连字符和下划线，最多 64 个字符。文件内首个一级标题用于显示名称。添加、修改或移除文件后，在仓库根目录运行以下命令。

```powershell
.\.venv-basalt\Scripts\python.exe -B .\scripts\qwen4_skills\install.py
```

重新点击 Skill 就能看到更新。已有聊天保留选择时的内容，要更新请重新选中列表里的新版。持有同一服务 Key 的人均可读取共享列表和全文。私有目录及其生成的 `catalog.json` 已加入 Git 忽略列表，不能放入网页静态目录。

## 维护与验证

此扩展适配工作台内置的 Llama Chat b13098。安装脚本生成独立的页面、Service Worker 和样式脚本，保留原始文件。Caddy 在 `/api/chat-skills` 复用 Basalt 的 `/v1/models` 鉴权。首次安装或修改 Caddy 配置后重新启动工作台网页服务。旧浏览器仍显示缓存页面时，打开同一域名下的 `/skills`。升级 Llama Chat 前请检查模块导出、输入框定位及系统消息保存方法。

若手机反复显示 `Update available`，关闭该站点的旧标签页，用原来的浏览器打开 `/skills` 一次。此地址绕开旧版 Service Worker 缓存的首页。新版固定从 `/chat-worker` 获取更新脚本，迁移完成后仅移除 `llama-ui-` 开头的页面缓存。浏览器的登录信息和对话数据库会保留。无需清除站点数据。

运行浏览器测试需要本机安装 Edge 和 Python Playwright。测试只从本机网页服务读取前端文件，使用模拟 Key 和模拟推理接口。

```powershell
.\.cache\chat-ui-test\Scripts\python.exe -B .\tests\qwen4_skills_browser.py
.\.cache\chat-ui-test\Scripts\python.exe -B .\tests\qwen4_worker_browser.py --url http://127.0.0.1:8081/
```
