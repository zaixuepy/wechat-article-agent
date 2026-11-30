---
name: wechat-article-agent
description: 运营微信公众号的「选题 → 写稿 → 审核迭代」全流程 Agent，自带一个本地控制台应用。当用户要做以下任何一件事时使用：定时或手动检索 GitHub / arXiv 最新项目与论文来选题、去重筛选选题池；按指定公众号（默认「罗博脉动」）的文风把某个项目/论文写成完整公众号文章并保留来源链接；提交审核意见让 Agent 自动读取并改稿、多轮迭代。触发语包括"公众号选题""检索 arXiv/GitHub 最新论文""找XX相关论文""按需检索""这篇论文加进选题池""PDF 解析""按 XX 的文风写一篇""帮我改稿/按审核意见修改文章""每天早上自动给我选题"。
---

# 公众号写作 Agent

把公众号的日常运营拆成三段，每一段都能自动跑、也能手动接管：

```
① 选题雷达   定时扫描 + 手动扫描 + 按需检索/手动投递（agent 投 drop 文件到 inbox，自动合并）
② 写作台     选中选题 → Agent 先核实来源再成稿 → AI 一审 → 人工可直接在页面编辑（写作/审核同一页）
③ 审核迭代   人工或 AI 意见 → Agent 读取原文与意见 → 改出下一版 → 可多轮迭代
```

交付形态是一个**本地 Web 控制台**（零依赖，Python 标准库），写作引擎复用本机 DSH Agent。

## 快速开始

```bash
bash scripts/launch.sh
```

打开 `http://127.0.0.1:8787/` 就是控制台。它会：

- 用 `~/.wechat-article-agent` 作为数据目录（可用 `WAA_DATA_DIR` 改）；
- 自动探测本机的 DSH Agent 通道（`dsh --profile headless`），复用你已登录的模型账号，**不需要额外配置 API Key**；
- 右上角显示写作引擎状态；不可用时点「重探引擎」看原因。

> 如果用户是在 DSH 会话里提需求、并且希望**现在**就看到效果，直接启动上面的命令，
> 然后把 URL 告诉用户，并说明：点「立即检索」→ 在选题卡片上点「选用」→「开始写稿」→
> 在同一页的写作台查看 AI 一审意见、直接编辑正文，或在底部写审核意见让 Agent 改下一版。
> 不要用 `dsh web` 再起一个服务；这个应用和 DSH GUI 是两件事。

## 三条 Workflow 怎么落地

### ① 选题雷达（定时 + 手动 + 按需投递）

- **手动**：控制台「选题雷达」→「立即检索」。也可以直接跑 `python3 app/topic_radar.py` 看命令行结果。
- **定时**：控制台「选题雷达」→ 右上角「自动检索」下拉框（30 分钟 ~ 每天）。服务在后台轮询，
  到点自动扫一次，无需保持浏览器打开。
- **按需检索 / 手动加选题**：harness agent 按 `references/按需检索手册.md` 自己构造 arXiv/GitHub
  查询、自己解析，把结果写成 drop 文件投到 `~/.wechat-article-agent/inbox/`；控制台几秒内自动合并
  （校验 schema、补 id、去重、打分），新条目标记「按需投递」。**agent 不允许直接编辑 topics.json。**
- **数据源**：GitHub Search API（近 N 天新建的高星仓库）、arXiv API（cs.RO / cs.AI / cs.LG 最新投稿）、
  HuggingFace Daily Papers（又快又稳，作为 arXiv 的兜底）。三个源互相独立，一个挂了不影响其它。
- **去重**：URL 指纹 + 标题归一化后的模糊匹配（`difflib` 相似度 ≥ 0.92 视为同一选题），
  历史已出现过的选题不会重复入库。
- **打分**：时效（3 天内 +30）、热度（stars 对数）、领域关键词命中、论文的 HF 点赞 / 期刊收录；
  对 `awesome-*` 清单仓库、无描述仓库、教程模板类做降权，避免选题池被灌水。
- **AI 精选**：「AI 精选排序」按钮让 Agent 用「罗博脉动」主编的眼光重排候选池，给出
  `aiScore / aiReason / aiAngle`。配置项 `auto_rerank_after_scan`（默认开）使每次扫描/合并后
  自动跑一轮 AI 精选，不用手点。

想改检索口径，改控制台「设置」里的关键词/时间窗，或直接改数据目录下的 `config.json`。

### ② 写作台（写稿 + AI 一审 + 人工直接编辑）

点选题卡片上的「开始写稿」。Agent 会：

1. 打开选题原始链接（GitHub 仓库页 / arXiv abs 页）**通读**；`web_fetch` 被 DNS 策略挡住时自动改用 `curl -sL`；
   需要读全文/PDF 时按 `references/事实核查.md` 第 7 节的获取链执行；
2. 再找 ≥2 个独立来源交叉验证（官方博客、论文页、权威媒体）；
3. 逐项确认易错点：做了什么、关键数字、团队机构、发布时间、开源/商业化状态；
4. 查不到出处的数字**宁可不写**；
5. 按 `references/罗博脉动-文风规范.md` 成稿：深读档 2500–6000 字 / 4–7 节（材料足够时默认），
   短评档 1500–2500 字 / 3–5 节；标题 20–48 字且必带数字；正文用 `[1][2]` 角标标注出处，
   文末「参考来源」逐条给出可点击的完整链接，并以 `- FIN -` + 签名收尾；
6. 落盘到 `~/.wechat-article-agent/articles/<id>/v1.md`；
7. **AI 一审**：初稿完成后自动跑一轮 AI 审核（路由 `/api/ai-review`），意见挂在当前版本旁边；
   配置项 `auto_ai_review`（默认开）控制这一行为，关掉就只写不审；
8. **人工直接编辑**：主编可以在写作台页面上直接改正文，保存走 `/api/article/edit`，
   每次保存都存为新版本 `v(N+1).md`，历史版本不覆盖、可随时回看。

写作与审核已合并为同一页（单页三栏），不用在「写作台 / 审核台」之间跳转。

想换文风：只改 `references/罗博脉动-文风规范.md`，不用动代码。
该规范中的结构、标题、篇幅、禁忌套话都来自对「罗博脉动」真实文章的逐字实测（见规范第 0 节说明）。

### ③ 审核迭代（人工 / AI 意见 → 改稿 → 多轮）

意见来源有两个：② 中 AI 一审自动产生的意见，和人工在底部输入的审核意见。提交后 Agent 会自动：

1. `read` 原文 `vN.md` 和审核意见；
2. 意见若涉及事实，先 `web_fetch` 核实再改（**不许顺着错误意见改错**）；
3. 没被告知要改的段落不动，避免"顺手重写"；
4. 完整全文写入 `v(N+1).md`，并在回复里列出 5–10 条「本轮改动」；
5. 「修订轨迹」记录每一轮的原文意见与 Agent 说明，可反复迭代。

历史改动记录会一并塞进下一轮提示词，防止多轮之间来回横跳。

## 按需检索与手动添加选题

规则只有两条：**不要直接改 `~/.wechat-article-agent/topics.json`**；按需检索和手动添加一律按
`references/按需检索手册.md` 执行，把结果写成 drop 文件投到 `~/.wechat-article-agent/inbox/`，
控制台自动校验、补 id、去重、打分并标记「按需投递」。

## 只想要"聊着写"，不想开应用？

也可以完全走会话路径，不开控制台：

1. **选题**：用 `web_search` + `web_fetch` 检索；可以读 `~/.wechat-article-agent/topics.json` 看现有池
   （**只读不写**），要新增选题就照上一节投 drop 文件到 inbox；
2. **写稿**：读 `references/罗博脉动-文风规范.md`，按 `app/prompts.py` 里 `generation_prompt` 的结构自己执行
   （核心是"先核实、再动笔、留链接"）；
3. **改稿**：读 `app/prompts.py` 的 `revision_prompt`，按同样的规则逐条落实审核意见。

### 定时任务（走 DSH 调度器时）

如果要让选题检索脱离本应用、直接用 DSH 的调度器跑，用 `scheduler_create` 建一个
"检索 GitHub/arXiv 机器人相关最新项目与论文，按按需检索手册投递 drop 文件到 inbox"的任务，
时间建议工作日 9:00。但**更推荐用控制台自带的自动检索**——它不消耗会话、不依赖 GUI 开着。

## 文件地图

```
app/server.py           本地控制台：HTTP API + 任务队列 + 定时器 + inbox 自动合并（入口）
app/topic_radar.py      三个数据源的抓取、去重、打分（可单独 python3 运行自测）
app/agent_bridge.py     把 dsh --profile headless 包成可流式播报的写作引擎
app/prompts.py          写稿 / 改稿 / AI 精选的提示词模板
app/md_render.py        导出渲染：markdown → 预设风格 HTML（Word 复用同一页面，零依赖）
app/ark_engine.py       方舟 Ark 兜底引擎（纯 LLM 补全，无工具；harness 不可用时的兜底）
app/static/             前端单页三栏：选题雷达 / 写作台 / 审核迭代（原生 JS，无构建、无 CDN）
scripts/launch.sh       一条命令启动
references/罗博脉动-文风规范.md   文风提示词（改这个就换风格）
references/选题标准.md            什么选题值得写、什么该淘汰
references/事实核查.md            写稿前必须核实的清单（含 PDF 获取链、事实/判断分区）
references/按需检索手册.md        agent 按需检索与手动投递 drop 文件的操作手册
assets/article-template.md        文章骨架
evals/evals.json                 评测用例与断言
```

关键路由与配置键：

- `POST /api/article/edit`：人工在页面直接编辑正文，保存为新版本（`v(N+1).md`），不覆盖历史。
- `POST /api/ai-review`：对初稿跑一轮 AI 一审，意见挂在版本旁。
- `GET /api/export?id=<文章id>&rev=<版本>&fmt=md|html|doc`：导出当前版本。`html` 用预设风格
  内联 CSS（每次一致），`doc` 是同一页面的 Word 兼容格式（Word/WPS 直接打开），二者排版一致。
- `auto_ai_review`（`config.json`，默认开）：初稿生成后自动 AI 一审。
- `auto_rerank_after_scan`（`config.json`，默认开）：每次定时扫描 / inbox 合并后自动 AI 精选排序。
- `engine_mode`（默认 `auto`）：写稿/改稿/一审/精选用哪个引擎。`auto`=harness 优先、方舟兜底；
  `harness`/`ark`=强制只用一个。`ark_api_key`/`ark_model` 是方舟兜底的密钥与模型（空 = 不启用兜底）。
  注意：方舟是纯 LLM 补全、无 web_fetch 工具，兜底时不能打开链接核实，只在档案信息内写、不编造。
- `min_score` / `boost_keywords` / `exclude_keywords`（入池闸门）：低于 `min_score` 不入库；命中加分词 +5；
  命中排除词直接淘汰（score=-1）。
- `style_guide_file`（空 = 自动选第一个）：指定 `references/` 下的文风文件；`default_length`（`auto`/`deep`/`short`）设写稿篇幅默认档。

## 排错

| 现象 | 原因与处理 |
| --- | --- |
| 右上角「写作引擎不可用」 | 本机没有 `dsh`，或 profile 里没有可用模型。在 DSH 桌面端里跑本应用；点「重探引擎」看具体报错。 |
| arXiv 检索 0 条 + warning | arXiv 公开 API 限流（429/503）。HuggingFace 每日论文会自动兜底，稍后重试即可。 |
| GitHub 检索报 403/429 | 匿名接口限流 10 次/分钟。等一分钟再点「立即检索」。 |
| 端口被占用 | 服务会自动往后找一个空闲端口，以终端打印的 URL 为准。 |
| 改稿没变化 | 看「任务日志」里 Agent 的回复；审核意见太笼统（如"再润色一下"）时 Agent 会保守处理，写具体一点。 |
| 想从头开始 | 删掉数据目录 `rm -rf ~/.wechat-article-agent`，重新启动。 |
| `web_fetch` 报 `resolves to a non-public IP address` | 本机 DNS 把 arxiv.org 之类解析到了保留地址，**这是环境限制，不是技能问题**。改用 bash：`curl -sL "<url>"`（arXiv 必须带 `-L`，否则 301）。写稿和事实核查都支持这条退路。 |
| 改定时检索频率 | 控制台「设置」页的「自动检索间隔」，或 `curl -X POST http://127.0.0.1:8787/api/config -d '{"auto_scan_minutes":720}'`。默认 1440（每天一次），填 0 关闭。 |
