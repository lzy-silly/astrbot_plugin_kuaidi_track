# 快递跟踪提醒（AstrBot 插件）

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.9.2-blue.svg)](https://docs.astrbot.app/dev/star/plugin-new.html)
[![Python](https://img.shields.io/badge/Python-3.10%2B-yellow.svg)](https://www.python.org/)

一个用于 [AstrBot](https://astrbot.app/) 的快递物流跟踪插件。

发送快递单号后，插件会立即查询一次物流轨迹，并按会话定时推送最新进度；快递签收后自动停止提醒。进度通过 AstrBot 主动消息发回原会话，不需要在服务器上弹 Windows 通知。

## ✨ 功能特性

- 🚚 基于快递100 stdio API 查询真实物流轨迹，兼容 JSON / Markdown 两种返回格式
- ⏱️ 插件内异步定时轮询，默认每 120 分钟检查一次，支持全局与会话级自定义间隔
- 🔒 按会话（`unified_msg_origin`）隔离跟踪任务，群聊与私聊互不干扰
- 🔕 轨迹无变化时保持静默；有更新或签收时才推送，避免刷屏
- 💾 状态持久化到 AstrBot 的 `data/plugin_data/`，插件更新不会丢失
- 🛡️ 内置额度耗尽、缺手机号、查无单号、网络异常等错误处理
- 🧩 零第三方 Python 依赖，网络请求使用标准库 `urllib.request` + `asyncio.to_thread`

## 📦 安装

### 方式一：AstrBot WebUI 从链接安装（推荐）

在 AstrBot WebUI 的插件页面选择「从链接安装」，填入本仓库地址，安装后重载插件：

```text
https://github.com/lzy-silly/astrbot_plugin_kuaidi_track
```

### 方式二：手动安装

将本仓库整个目录复制到：

```text
<AstrBot数据目录>/plugins/astrbot_plugin_kuaidi_track/
```

然后在 WebUI 插件页面点击「重载插件」。

插件元数据声明要求 AstrBot `>=4.9.2`，已在 AstrBot 4.29.3 上验证导入。

## 🔑 如何获取快递100 API Key

插件可以不配置 Key 直接使用快递100提供的免费额度；如果需要更高配额，请按下面步骤获取专属 API Key。

1. 打开 [百递云·API开放平台（快递100 API）](https://api.kuaidi100.com/) 注册账号。官方注册入口也可在[快递100 MCP 服务文档](https://api.kuaidi100.com/document/how-to-use-mcp-service/)中找到。
2. 按平台要求完成企业/开发者注册。
3. 登录后进入 [企业管理后台](https://api.kuaidi100.com/manager/v2/query/overview)。
4. 在后台找到「授权参数」，复制其中的授权 Key（即 API Key）。
5. 将 Key 填入本插件的 WebUI 配置 `api_key`，或设置环境变量 `KUAIDI100_API_KEY`。

> 不配置 Key 时也可免费使用，额度以快递100平台当前规则为准（官方示例曾提到免费 10 次/天）。额度耗尽时插件会停止当前会话的跟踪，并提示你配置 Key。

Key 只用于向 `api.kuaidi100.com` 发起查询请求。手机尾号/手机号仅在查询顺丰、顺丰快运、中通等要求手机号的快递时按用户提供的参数发送。

## ⚙️ 插件配置

在 WebUI 插件配置页可设置：

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `api_key` | 空 | 快递100 API Key。留空则使用免费额度或环境变量 `KUAIDI100_API_KEY` |
| `check_interval_minutes` | `120` | 默认检查间隔（分钟），可被会话级设置覆盖 |
| `request_timeout` | `15.0` | 单次查询超时（秒） |
| `notify_only_on_change` | `true` | 轨迹无变化时静默；关闭后每轮检查都推送 |

配置保存在 `data/config/astrbot_plugin_kuaidi_track_config.json`。

## 📖 使用指令

| 指令 | 说明 |
| --- | --- |
| `/快递跟踪 <单号> [手机号]` | 立即查询并开始跟踪；顺丰、顺丰快运、中通必须提供手机号 |
| `/快递查询 <单号> [手机号]` | 只查询一次，不建立跟踪 |
| `/快递列表` | 查看当前会话的跟踪任务和下次检查时间 |
| `/快递取消 <单号\|全部>` | 取消指定单号，或清空当前会话全部任务 |
| `/快递清理` | 清除当前会话已签收的记录 |
| `/快递间隔 [分钟]` | 查看或设置当前会话检查间隔，范围 1–10080 分钟 |
| `/快递帮助` | 显示用法 |

手机号参数可直接写号码，也可加“手机号”作为分隔词：

```text
/快递跟踪 SF1234567890 手机号 13800138000
/快递查询 ZT1234567890 13800138000
```

英文别名同样可用：`kdtrack`、`kdquery`、`kdlist`、`kdcancel`、`kdfinish`、`kdinterval`、`kdhelp`。

## 🗂️ 文件结构

```text
astrbot_plugin_kuaidi_track/
├── main.py              # 插件入口：指令、定时轮询、状态机
├── api.py               # 快递100接口调用与返回解析
├── store.py             # 按会话隔离的 JSON 状态存储
├── metadata.yaml        # 插件元数据
├── _conf_schema.json    # WebUI 配置表单定义
└── README.md            # 本文档
```

运行时的跟踪状态保存在：

```text
<AstrBot数据目录>/plugin_data/astrbot_plugin_kuaidi_track/tracks.json
```

状态不保存在插件目录内，避免更新插件时丢失。

## ⚠️ 错误行为

| 情况 | 插件行为 |
| --- | --- |
| 免费额度耗尽 | 推送提示后清空当前会话全部跟踪任务，并给出获取 Key 的指引 |
| 需要手机号 | 暂停该单号跟踪，提示用户带手机号重新执行 `/快递跟踪` |
| 查无单号 / 单号无效 | 推送错误并移除该单号 |
| 网络异常 / 未知错误 | 本轮静默跳过，下一轮自动重试；连续 3 次和 10 次时各提醒一次 |
| 主动消息发送失败 | 记录日志，不影响其他会话的定时跟踪 |

## 🧩 依赖

无第三方 Python 依赖。网络请求使用标准库 `urllib.request`，并通过 `asyncio.to_thread` 避免阻塞 AstrBot 事件循环。

## 🙏 致谢

本项目灵感来自 WorkBuddy 技能「快递跟踪提醒」，复用其快递100接口设计思路与错误分类逻辑，并移植为 AstrBot 插件。快递数据由 [快递100](https://www.kuaidi100.com/) 提供。

## 📄 License

可根据你的仓库设置补充开源协议。提交前请确保 `metadata.yaml` 中的 `author`、`repo` 等字段与你的 GitHub 仓库一致。
