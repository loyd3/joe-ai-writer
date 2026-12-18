# 章节上下文统一与写作规则修复（P0-1 / P0-2 / P0-4 的一部分）

> 分支：`story-context-p0`。日期：2026-12-18。
> 目标：按《AI 写作优化方案》先修最影响章节质量的四件事：上下文不一致、文风智能体缺失、上一章衔接、章节写作规则。

## 改了什么

### 1. 新增统一章节上下文构造器

新增 `backend/app/services/story_context_service.py`（`StoryContextService.build_chapter_context`）：

- 只组装**当前章节**需要的内容：当前章描述、可选章卡字段、上一章结尾、文风智能体、相关角色、故事线、关键情节点、世界观、备注；
- 记忆字段按条目裁剪，不再 `json.dumps` 后硬切 700 字；
- 默认上限 8000 字符（原 `_chapter_memory_context` 4200）；
- 角色按“是否在本章文本中出现 / 是否主角或反派”优先，而不是只保留数组前面的；
- 可选读取 outline item 上的章卡字段：`goal` / `obstacle` / `turn` / `payoff` / `cost` / `hook` / `pov` / `threads` / `forbidden` / `target_words`；
- 自动查找上一章文档并附上其**真正结尾**（最后 600 字），而不是开头。

### 2. 直接写作与小墨批量写作共用同一构造器

- `AIWritingService.batch_generate`（前端 `AIAutoWrite` / `/api/ai/batch-generate/stream`）：
  不再使用整份 `AIMemoryService.build_memory_context`，改为逐章调用 `StoryContextService.build_chapter_context`。
- `project_agent_tools._chapter_memory_context`：改为薄包装，直接委托同一 service；保留 `staged_memory`，智能体在同一 run 内暂存的设定修改仍然生效。
- 小墨路径此前写死 `style_agent_id=None`，且上下文是自己拼的压缩文本——现在该路径会通过统一 builder 注入**用户默认文风智能体**；有智能体时不再重复注入 legacy `AIMemory.writing_style`。
  - 说明：小墨工具目前没有“选择非默认文风智能体”的参数；本次先修复默认智能体的注入。非默认选择属于后续工作。

### 3. 修复“上一章摘要”的语义错误

- 删除了 `_project_rules_for_chapter` 里的“上一章结尾”注入（它之前接收的是 `text[:400]`，实际为上一章开头）。
- 下一章上下文现在由 `StoryContextService.previous_chapter_tail` 自动查找上一章文档，取**末尾** 600 字。
- 对于 `generate_one_document` 单章生成、`generate_documents_from_settings` 批量生成、以及前端一次传一个节点的 `batch_generate` 路径都生效（因为都在同一 builder 中读取）。

### 4. 章节写作规则

- `AIWritingService` 新增 `CHAPTER_CRAFT_RULES`，并注入 `_build_system_prompt`（仅 batch 章节写作，不影响 assist/chat/rewrite）：
  - 只写当前章，不提前解决后文悬念；
  - 目标 → 阻力 → 行动 → 转折 → 结果/代价 → 新问题；
  - 用行为/语言/神态/身体反应/他人反应/具体物件呈现，不直接贴标签；
  - 开头直接进场景，不写前情回顾和世界观说明；
  - 对话推动剧情/暴露人物；
  - 五感细节两三处即可；
  - 章末停在动作/台词/新问题上，禁止总结、升华、抒情收尾；
  - 允许主角失败/误判/付出代价，反派不降智。
- `HUMANIZE_PROMPT` 增加“必须保留章末悬念、未解决问题、未完成动作；不得改成总结、点题或封闭式收束”。

### 5. 测试与依赖

- 新增 `backend/tests/test_story_context.py`（7 个用例）：
  - 小墨路径注入默认文风智能体；
  - 上一章结尾取尾部而不是开头；
  - 大角色表里能选中本章相关角色；
  - 系统提示词包含章节写作规则，润色提示词保护章末钩子；
  - 直接 `batch_generate` 路径也使用统一上下文；
  - 自定章节标题不在大纲中时，不误定位成第 1 章；
  - 可选章卡字段会渲染到上下文。
- `backend/tests/test_api.py`：补上注册/登录、Authorization header，修正 `//api/projects` 双斜杠。此前该文件因认证改造已过期，且被 httpx 版本问题遮住。
- `backend/requirements.txt`、`requirements.docker.txt`：`httpx` 从 `>=0.28.1,<1` 调整为 `>=0.27,<0.28`，以匹配 FastAPI 0.109.2 / Starlette 0.36.3 的 TestClient。

## 验证结果

```text
python -m pytest -q --disable-warnings
175 passed, 28 warnings in 30.11s
```

此前基线：排除 `test_api.py` 为 160 passed；全量因 httpx/Starlette 不兼容与 test_api 过期断言无法通过。现在全量 175 passed。

## 还没做的（下一批）

1. **章节状态账本**（PR-3）：新表 `chapter_states`，每章完成后的摘要/人物状态/未解决伏笔抽取；目前只有原始上一章结尾，没有持久摘要。
2. **章卡编辑/生成**（PR-4）：后端已经会读 optional card fields；还缺编辑器字段与小墨工具。
3. **评审服务/界面**（PR-5）：读者模拟/责编 rubric/连续性审计。
4. **角色卡扩字段**（past/flaw/voice 等）。
5. 小墨路径的“非默认文风智能体选择”。

## 已知边界

- 默认上下文上限 8000 字符（`DEFAULT_CONTEXT_CHARS`），仍可能截断极长设定；优先保留当前章描述、章卡、上一章结尾、文风、角色等。
- 上一章按 `Document.title == 上一条 outline.title` 查找；如果用户改名/删掉上一章文档，会自动退化为无上一章结尾，不报错。
- `CHAPTER_CRAFT_RULES` 是提示词约束，不是硬性校验；真正的质量门（评审）还没做。
