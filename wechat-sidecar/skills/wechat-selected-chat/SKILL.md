---
name: wechat-selected-chat
description: 读取本机微信消息前先让用户手动选会话：跨本机微信账号给出少量候选，用 ask_user_question 让用户点选并带上 account，只读选中的会话，避免把全部会话和消息塞进上下文。
whenToUse: 用户要查看或读取本机微信消息但没有明确指定具体会话（联系人或群聊），或者微信读取占用上下文过多时。
---

# 微信读取：先选会话，再读消息

## 核心规则

- 一次只读一个会话。不要自动遍历多个会话，也不要把全部会话列表贴进对话。
- 必须先让用户手动选定会话，再调用 `wechat_messages`；除非用户在消息里已经明确给出了会话名或 username。
- 用户选定后，只读该会话，不要顺带读取其他会话。
- 先用 `wechat_sessions` 拿少量候选，再用 `ask_user_question` 让用户单选；当前 agent 没有这个工具时，用文字编号列表提问。
- 本机可能有多个微信账号。`wechat_sessions` 默认跨全部账号，每条会话带 `account`；用户选定后，读消息时把这个 `account` 传给 `wechat_messages`。

## 流程

1. **用户已给出会话名或 username**：调用 `wechat_sessions`，带 `query=<名字>`、`limit=5`。唯一匹配就直接读；有多个匹配（包括跨账号同名）就把候选交给用户选。
2. **用户没有给出会话**：调用 `wechat_sessions`、`limit=8`（跨账号最近活跃的 8 个）。不要把返回的列表原样全部发出来；把最多 8 个候选转成 `ask_user_question` 的单选选项。
3. **选项格式**：标签用可读的会话名（同名时加 username 或 `account_label` 区分），描述里放群聊/单聊、账号、最后活跃时间和未读数。确保选中的标签能映射回 `account` 和 `username`。
4. **用户选定后**：调用 `wechat_messages`，`chat=<选中的 username>`、`account=<选中的 account>`，默认 `limit=20`，按时间正序显示。只呈现这个会话的消息。
5. **翻页**：更早的消息用 `before_id=<当前最旧消息 id>`，更新的消息用 `since_id=<当前最新消息 id>`。每次仍用较小 `limit`。
6. **搜索**：只有用户明确要求搜索时才用 `wechat_search`。默认跨全部账号；最好带 `account` 和 `chat` 限定会话，或把匹配结果给用户选定；默认 `limit=10`。
7. **会话不在默认账号**：如果 `wechat_messages` 没有带 `account` 并返回未知会话，不要直接放弃；先用 `wechat_sessions` 的 `query=<名字>` 找到对应账号，再用返回的 `account` 重试。
8. **转发聊天记录**：`wechat_messages` 里提示“转发聊天记录 N 条，可用 wechat_record 展开”时，不要自动展开；用户明确要看时再用 `wechat_record`，带上 `account`、`chat`、`message_id`，并用 `offset`/`limit` 控制每次展开的条数。
9. **图片**：普通图片消息或转发聊天记录里的图片用 `wechat_image` 解密，参数来自 `wechat_messages`/`wechat_record`；返回本地路径后再用 `read_image` 查看。转发聊天记录的图片项要带 `item=<记录项 #序号>`。不要主动把记录里的所有图片一次读进上下文。
10. **图片密钥**：如果 `wechat_image` 提示找不到图片密钥，请用户先在微信里点开一张图片（最好就是这条聊天记录中的图片），再重试；不要反复空洞重试。

## 展示

- 只展示用户选中的会话内容；不要向用户回放候选会话里的消息。
- 会话很多时，告诉用户可以再给具体名字筛选，而不是扩大 `limit`。
- 用户要读多个会话时，逐个确认、逐个读取，不要一次读全部。
- 选项里出现同名会话时，必须让用户看出是哪个账号（至少显示 `account_label`，需要时显示 account）。
- 转发聊天记录默认只返回前 20 条记录项；语音/视频只显示类型占位，图片可用 `wechat_image` 读取。
- 转发聊天记录里的图片目前读取的是微信本地缓存的预览图；没有缓存时先在微信里打开该图片再试。

## 上下文控制

- `wechat_status` 只刷新本地缓存，不把全部消息发给模型；它返回的计数不是聊天内容。
- `wechat_refresh` 只刷新本地缓存，不读消息正文。
- 默认 `wechat_sessions` 只返回 10 个会话，`wechat_search` 只返回 10 条匹配；不要把 `limit` 调大来“一次看全”。
