# Chat Archive · 飞书 & 钉钉对话历史本地归档

基于本机已登录的 `lark-cli`（飞书）和 `dws`（钉钉），将你可见的**全部群聊与私聊历史消息**同步到本地 **SQLite（内置中文 FTS5 全文检索）**，支持**白名单/黑名单过滤**、**增量同步**、**按会话/按月导出 Markdown**，以及**本地 Web 浏览与全文检索界面**。

- 轻量依赖（Python 3.10+ + SQLite FTS5，仅需 `Pillow`、`msgpack`）
- 幂等去重：按 `(platform, message_id)` 去重，反复同步不会重复入库
- 中文全文检索：对中英文内容做 CJK 分词索引，1~2 字中文词也能精准命中

联系人页的「生成 AI 分析」和「重新分析」会将联系人姓名、会话名称、互动统计及最多 160 条聊天摘录发送到配置的 AI 服务（默认 OpenAI）。打开联系人页或查看已缓存的分析结果不会触发发送。

## 快速开始

```bash
cd /path/to/chat-archive

# 1. 初始化配置与数据库
./chat-archive init

# 2. 查看飞书/钉钉认证状态与本地统计
./chat-archive status

# 3. 首次同步（默认增量回看最近 7 天；可传 --since 指定更早日期）
./chat-archive sync

# 4. 启动本地 Web 浏览与全文检索界面
./chat-archive serve --port 8765
# 浏览器打开 http://127.0.0.1:8765
```

## 常用命令

```bash
# 仅同步飞书或钉钉
./chat-archive sync --platform feishu --since "2026-11-01"
./chat-archive sync --platform dingtalk --since "2026-11-01"

# 按会话全量回溯历史（backfill 模式）
./chat-archive sync --mode backfill --platform feishu --page-limit 50
./chat-archive sync --mode backfill --platform dingtalk --page-limit 50

# 仅试跑前 5 个会话
./chat-archive sync --max-chats 5 --page-limit 2

# 查看已归档会话列表
./chat-archive chats --non-empty

# CLI 全文检索（支持中英文、按发送人/平台/时间过滤）
./chat-archive search "采购订单"
./chat-archive search "审批" --platform feishu --since "2026-11-01"

# 导出 Markdown（支持按月拆分，方便直接放入 Obsidian）
./chat-archive export --output ./exports
./chat-archive export --output ./exports --by-month
```

## 白名单 / 黑名单配置

编辑项目根目录下的 `config.json`：

```json
{
  "sync": {
    "default_lookback_days": 7,
    "overlap_seconds": 120,
    "exclude_bots": false
  },
  "filters": {
    "feishu": {
      "allow_ids": [],
      "deny_ids": [],
      "allow_name_patterns": [],
      "deny_name_patterns": ["公告", "机器人"]
    },
    "dingtalk": {
      "allow_ids": [],
      "deny_ids": [],
      "allow_name_patterns": [],
      "deny_name_patterns": []
    }
  }
}
```

- `deny_ids` / `deny_name_patterns` 优先级最高（命中即跳过）
- 若配置了 `allow_ids` 或 `allow_name_patterns`，则只同步命中的会话；均为空时默认同步全部可见会话

## 定时增量同步（可选）

可以用 Linux `crontab` 每小时增量同步一次：

```cron
0 * * * * cd /path/to/chat-archive && ./chat-archive sync >> /path/to/chat-archive/data/sync.log 2>&1
```

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```
