# 客厅 5070 Ti 模式控制

## 日常操作

在桌面 commands 文件夹打开“本地模型启动台”。“停止并待机”和原有“关闭模型服务”快捷方式都请求 `idle`，保留一个入口即可。关闭窗口不会停止后台控制器或已接收的操作。

顶部高亮当前模式。点击其他模式即可请求切换。修改模型、上下文、思考预算或温度后，点“应用推理设置”。如果正在使用其他模式，点“应用并切到 AI”会同时切换到推理模式。

中间的显卡和处理器面板每约 2 秒采样一次，曲线显示最近 60 秒的全机利用率。两张图的纵轴分别随负载调整，左上角标出当前量程。下方的进度条分别表示显存与系统内存占用。显卡可用显存由驱动报告，扣除了驱动保留空间。个别读数缺失时显示“—”或隐藏，显存用量可回退到控制器最近的有效读数。曲线只保存在窗口内存中，关闭窗口即停止采样。

| 模式 | 操作与表现 |
| --- | --- |
| AI 推理 | 沿用 Basalt 的本地模型选择、128K 默认上下文、INT8 KV、DFlash2、单槽和图文能力。可调整模型、上下文、思考预算和温度。网页使用 127.0.0.1:8081。 |
| H3 图像 | 切到 Imagen 专用的本地 ComfyUI，监听 127.0.0.1:8189。点击“打开 Imagen”，在工作台中选择“本地 H3”。生成和取图结束后手动切换。 |
| H3 视频 | 启动 127.0.0.1:8192 的受管 ComfyUI。手动生成与控制器视频队列任务结束后都保持视频模式，下一次需要别的模式再切换。 |
| 音乐生成 | 复用同级 AI-Music 工程，点击“打开音乐工作台”管理任务。运行中、排队中或队列状态不明时禁止切走。 |
| 游戏 | 正常关闭受管模型并检查显存。不会启动或结束游戏，不会自动加载模型。结束游戏后主动选择 AI 推理。 |
| 待机 | 模型停止，管理服务保留。已启动的 Caddy 和 FRP 继续运行，未加载模型时无法推理。 |

退出或重载推理时，控制器先通过统一入口验证书房能否生成短文本。若书房可用，客厅暂停新请求，控制器等网关识别客厅下线，验证自动请求命中书房，等本机请求结束后复核书房。切到 H3 图像或视频时，若书房离线或上游返回 HTTP 502、503、504，则记录 `warning` 后继续。此时公网推理可能中断，直到书房上线或客厅再次启用推理。鉴权失败、应答节点错误等仍需核实。退出到游戏、待机以及重载推理保留原接管要求。

无论书房是否可用，客厅都要停止接收新请求，等在途任务结束后才允许正常关闭模型。暂停接单后等待在途任务的时限为 120 秒，超时尝试恢复原接单状态，不强停模型。

只控制本程序启动的实例。遇到旧脚本启动的 ComfyUI、Basalt 或其他未受管服务时，先用其原入口正常结束，避免直接混用旧批处理和控制台。切换会检查 8082 和 8189–8192 的监听、实例身份、心跳、正常退出回执和显存。加载前至少保留 12 GiB 空闲显存，已占用最多 4 GiB。出现异常时，先查控制台的最近错误，解决依赖问题后重新选择目标模式。恢复 AI 前会做本机真实生成。启用隧道时还要验证统一入口的自动路由回到客厅。

图像和视频使用不同的 ComfyUI 实例。生图沿用相邻 `imagen` 工程的 W4A8 模型、素材、登录方式、输出目录与温控设置。控制台只在本地请求成功并勾选打开网页时调用 `scripts/open_imagen.py`。远程切换不弹出窗口，也不会自动生成图片。控制器在线时，Imagen 网页的启动操作只能从待机进入图像模式，停止操作只针对空闲的受管图像实例。图像模式下拒绝视频队列自动切入。若正在生成或取回图片，等整批结束再切换。

支持 Windows PowerShell 5.1。命令行通过同一个后台服务执行。在项目根目录运行以下命令可查状态。

~~~powershell
.\model_launcher.ps1 -Action Status
~~~

可把 Status 换成 Qwen4、Image、Video、Music、Game 或 Stop。Qwen4 可额外指定 -Variant Original 或 -Variant Uncensored，使用 -ContextSize 131072 指定窗口。加 -NoBrowser 保持浏览器关闭。

切换到音乐模式前，先确认视频队列空闲且 AI-Music 环境与模型已准备好。切换时若备用推理节点暂不可用，控制器会给出警告，仍须等本机在途请求结束。曲目、歌词、创作请求和基准测试报告只保存在本机。

Windows 可能把桌面程序标为 GPU 图形与计算混合进程。需要额外放行已核实的桌面程序时，在项目根目录创建本机专用的 `.music-gpu.local.json`，将可执行文件完整路径写入 `desktop_paths` 数组，例如 `{"desktop_paths":["C:/Example/Desktop.exe"]}`。只支持精确路径，纯计算进程仍会阻止启动。

显卡卡片右上角显示实时温度，底部显示近 60 秒采样到的最高温度。点击“温度”可查看温度曲线，点击“利用率”切回。切换视图不会清空历史、影响推理或调整温控设置。

## 给本机 AI 的快捷指令

在项目根目录运行以下 PowerShell 命令，或使用桌面右上角的“复制指令”菜单。菜单只复制命令。也可以让本机 Codex 使用 `$ai-mode`。每次只选需要的一条。

| 操作 | PowerShell 命令 |
| --- | --- |
| 查询状态 | `.\ai-mode.ps1 status` |
| 本地生图 | `.\ai-mode.ps1 image` |
| 本地视频 | `.\ai-mode.ps1 video` |
| 本地音乐 | `.\ai-mode.ps1 music` |
| 切回推理 | `.\ai-mode.ps1 llm` |
| 停止并待机 | `.\ai-mode.ps1 idle` |

命令不会打开浏览器，也不直接生成内容。已就绪的同模式会直接复用。推理默认沿用最近的配置，可用 `llm -Variant Original` 或 `llm -Variant Uncensored` 指定变体。切换模式或变体前等待当前任务空闲，默认最多等待 1800 秒。用 `-WaitSeconds 0` 可在忙碌时立即返回错误。游戏模式与归属未知的服务不会被抢占。

读取返回的 JSON。失败时 `ok=false` 并返回非零退出码，先查状态核实原因。准备生图或视频时先确认 `ok`、`actual_mode`、`can_submit`，再通过 Imagen 的本地模式或 AI-movie 的原工作流提交。即使控制器队列为空，`in_flight` 和 `video_slot` 仍可能表明有生成或取回任务。存在调度票据时会保守等待。遇到遗留票据先检查原工作流，不要直接删除。

整批成品取回后保留最新模式。后续需要其他模式时，直接调用对应命令。AI-movie 在进入启动锁和渲染队列之前请求 `video`，同模式任务由项目队列串行执行。Imagen 的本地授权启动命令请求 `image`，关闭工作台不停止受管服务。

## 控制中心接入

管理地址写在当前用户的 %LOCALAPPDATA%\QwenModeControl\endpoint.json。local 仅供本机使用，tailscale 只绑定本机 Tailscale IPv4，地址变化时最多约 30 秒刷新。端口为 TCP 17863，路径前缀 /control/v1。Tailscale 不在线时只使用回环地址。不要把管理接口添加到公网反向代理或 FRP。控制中心后端必须能经已授权的 Tailscale 连接访问客厅。

这是 v0.1 的客厅单用户接口，role 为 living-controller。使用同一凭据的桌面与控制中心代表同一所有者。控制中心后端需安全配置保存在客厅 %LOCALAPPDATA%\QwenModeControl\control.token 的专用凭据。将它与推理 API 密钥分开。不要放入浏览器、前端脚本、URL、工单或日志。后端请求使用 Authorization 请求头，值为 Bearer、一个空格和该凭据。拒绝带 Origin 的浏览器直连。控制中心自行汇总书房状态，不能把客厅的接单状态当成书房状态。

| 方法与相对路径 | 用途 |
| --- | --- |
| GET /status | 当前及目标模式、就绪、客厅推理接单、在途、步骤、最近错误、显存、参数和队列 |
| GET /nodes/qwen4-5070ti/status | 本机推理节点状态 |
| POST /transitions | 申请切换，返回 transition_id |
| GET /transitions/{id} | 查询切换状态、时间、显存前后值和探测回执 |
| POST /video-jobs | 按本地工作流和输入编号创建任务，返回 job_id |
| GET /video-jobs/{id} | 查询排队、运行、结果、失败原因及成品相对路径 |
| POST /video-jobs/{id}/cancel | 请求体为 {}，仅能取消尚未运行的任务 |

POST 使用 application/json 和 Idempotency-Key。每项用户操作生成一个 UUID。网络重试须复用原请求和编号，重复请求返回原有记录，同一编号换参数会返回 409。切换前重新读取 /status，复制 state_version 及 gateway_epoch。actual_mode 为 unknown 或状态超过 stale_after_ms 时先重新核实。可用值见 `supported_modes`，包括 inference、image、video、game、idle。只在选择 inference 时可传入完整 settings 对象，否则继承最近成功的设置。

接入图像按钮时先确认 `supported_modes` 包含 `image`。通过同一个切换接口提交 `desired_mode="image"`，确认切换成功、`actual_mode="image"`、`ready=true` 和 `image_accepting=true`。此时顶层 `accepting=false` 表示暂停 LLM 接单。生图内容仍通过本机 Imagen 提交。

~~~json
{
  "desired_mode": "inference",
  "state_version": 12,
  "gateway_epoch": "replace-with-value-from-status",
  "settings": {"variant":"Original","context":131072,"budget":-1,"temperature":1.0}
}
~~~

HTTP 202 表示已受理。持续查询该编号，直到 state 变为 succeeded 或 failed。409 时读取最新状态再决定是否重新下达，不要盲目生成新操作编号。状态中的 in_flight.count 在未知时为 null。last_error 为字符串或 null。探测记录中的 request_id 由本机生成，response_id 来自实际响应。现网未保证客户端编号全程透传。

以下请求会实际提交一条短视频，清空队列后仍处于视频模式。状态中的 `video_accepting` 表示视频服务允许提交，`video_job_auto_restore=false` 表示不会自动切回推理，`h3_requires_backup=false` 表示书房离线时也能切入 H3。游戏模式拒绝视频任务。控制器不接收远程任意脚本、文件路径或工作流。

~~~json
{"workflow_ref":"h3-t2v-short","inputs_ref":"demo"}
~~~

demo 是内置的小纸船测试场景。自定义提示词需先在本机 %LOCALAPPDATA%\QwenModeControl\h3-inputs 目录放置 UTF-8 JSON 文件，例如 river.json，仅含一个字符串字段 prompt。inputs_ref 填 river。输入编号限定英文、数字、下划线、连字符，共 1 至 64 字符。任务沿用现有 H3 调度器，当前预设为 1344×768、约两秒。成品路径相对于 C:\projects\AI-movie\output。没有可靠进度时 progress 为 null。执行结果不明时暂停后续任务，检查 h3-jobs 下对应编号的回执及成品，再决定是否重新提交。

## 启停、恢复和回退

后台使用当前 Windows 用户的登录启动项 QwenModeControl.lnk，启动不占用 GPU。关闭管理网页或桌面窗口不影响后台。注销、关机可能中断任务。重新启动后会核对受管进程和端口，未确定的运行结果不会自动重交。控制器不自动拉起意外退出的模型。

~~~powershell
.\scripts\start_mode_control.ps1 -InstallAtLogon
.\model_launcher.ps1 -Action Status
~~~

状态保存在 %LOCALAPPDATA%\QwenModeControl\state.sqlite。控制服务和模型的诊断日志位于同一私有目录。状态接口没有公开的任意命令或强制停止操作。控制器退出前应先在桌面切到待机并确认成功。回退时先停止提交新任务，确保书房已接管且本机模型都已正常退出，再运行下列命令。最后一行会覆盖新版启动器，请仅在确认回退时执行。

~~~powershell
.\scripts\start_mode_control.ps1 -RemoveAtLogon -StopController
if ($?) { Copy-Item -LiteralPath .\.cache\mode-backup\model_launcher.ps1 -Destination .\model_launcher.ps1 }
~~~

保留本机模型、状态库、回执、控制凭据和视频成品。旧启动器的手动启停不具备新模式切换保护。以上实现依赖本机已有的 Basalt Python 环境、run_qwen4_basalt.py、Caddy 配置、FRP、模型文件和相邻的 AI-movie H3 环境。

## 复测

使用 H3 的 Python 可以覆盖 aiohttp 模拟请求测试。单元测试使用临时端口、模拟模型或隔离状态，不启动 GPU 工作负载。

~~~powershell
& '..\AI-movie\h3-tensorfold-deploy\tensorfold-h3\.venv\Scripts\python.exe' -B -m unittest discover -s tests -p 'test_mode*.py'
~~~
