# 公众号写作 Agent（wechat-article-agent）

> 📌 **产品视角**：这个 Agent 的演进过程（用户反馈归因 → 迭代 → Human-in-the-loop 设计）见 **[迭代记录.md](./迭代记录.md)**；第一次上手先看 **[新手引导.html](./新手引导.html)**。

运营一个公众号（默认「罗博脉动」，机器人 / 具身智能 / AI 前沿方向）的
**选题 → 写稿 → 审核迭代** 全流程工具，交付形态是一个**零依赖的本地 Web 控制台**。

你只需在浏览器里点几下，它就能：自动去 GitHub / arXiv 拉选题、按你账号的文风写成完整稿子、
自己先审一遍、按你的意见改稿，最后导出成 Word / HTML。

---

## 一、这是什么

```
① 选题雷达   定时 / 手动 / 按需投递，自动去重打分，AI 精选排序
② 写作台     选中选题 → 核实来源 → 成稿 → AI 一审 → 页面直接编辑（写作审核同一页）
③ 审核迭代   人工或 AI 意见 → 自动读原文核实 → 改出下一版 → 多轮
```

核心一句话：**主引擎是本机的 DSH Agent（harness），写不了的时候用火山方舟 Ark 兜底。**

---

## 二、环境要求

| 项 | 要求 | 说明 |
|---|---|---|
| Python | **3.8+** | 只用标准库，**不需要 pip install 任何东西**（无 requirements.txt） |
| 主引擎（可选） | DSH Agent（`dsh` 命令） | 复用你已登录的 DSH 账号，**不需要额外 API Key** |
| 兜底引擎（可选） | 火山方舟 Ark API Key | harness 不可用时兜底写稿，可留空 |

> 没有 DSH、也没有方舟 Key，也能启动看选题、读文章、导出，只是不能自动写稿。

---

## 三、快速开始

```bash
cd wechat-article-agent
bash scripts/launch.sh
```

启动后浏览器会自动打开 `http://127.0.0.1:8787/`。就绪标志：右上角显示「写作引擎就绪」。

> 第一次接手、只想先搞懂「这玩意能干嘛 + 怎么跑起来」，直接打开同目录下的
> **`新手引导.html`**（双击用浏览器看即可），五分钟上手。下面是完整的技术细节。

可选环境变量：

```bash
WAA_PORT=9000 bash scripts/launch.sh      # 换端口
WAA_DATA_DIR=~/my-topics bash scripts/launch.sh   # 换数据目录
WAA_NO_OPEN=1 bash scripts/launch.sh       # 不自动开浏览器
```

端口被占用时会自动往后找空闲端口（8787→8788→…，以终端打印的 URL 为准）。

---

## 四、主引擎：harness 怎么配

harness 是「能上网检索、能读文件、能写文件」的 Agent，用来写稿和改稿。
控制台通过这条命令调用它：

```
dsh --profile headless --patch <patch.yml> --json <prompt>
```

### 4.1 dsh 命令在哪

程序会自动按顺序探测这些路径，找到任意一个即可：

```
~/.local/bin/dsh
/usr/local/bin/dsh
/opt/homebrew/bin/dsh
~/.dsh/bin/dsh
/Applications/Deepseek Harness Desktop.app/Contents/Resources/bin/dsh
```

如果 `which dsh` 能找到（在 PATH 里），也会直接用。
**如果你的 dsh 不在上面任何一个位置**，两条路任选：

1. 把 dsh 所在目录加进 PATH（或软链到 `~/.local/bin/dsh`）；
2. 直接改 `app/agent_bridge.py` 顶部的 `CANDIDATE_DSH_PATHS` 列表，加上你的真实路径。

### 4.2 用什么模型（profile / provider / key）

程序会读 `~/.dsh/profiles/tauri/cordis.patch.yml` 里的 `provider` 和 `model`，
**复用你 DSH 里已经登录的模型账号**，所以 harness 这边**不需要单独配 API Key**。

默认值是 `provider: deepseek-account`、`model: deepseek-flash`。想换模型，改 patch 文件里的这两行即可，
不用改代码：

```yaml
- id: agent-default-model
  name: "@deepseek-ai/dsh-agent-default-model"
  config:
    provider: deepseek-account
    model: deepseek-flash        # ← 改成你账号里有的模型
```

改完在控制台右上角点「重探引擎」即可生效。

> 注意：harness 需要在 DSH 已登录的环境里跑。如果右上角显示「写作引擎不可用」，
> 点「重探引擎」看具体报错，多半是 dsh 不在 PATH 或没登录。

---

## 五、兜底引擎：方舟 Ark（可选）

harness 不可用时，控制台会自动改用方舟兜底（需先配 Key）。

- 打开控制台 → 「设置」页 → 「写作引擎」区：
  - **引擎模式**：`自动（harness 优先，方舟兜底）` 默认即可
  - **方舟 API Key**：填你的 Ark Key
  - **方舟模型**：下拉选一个（Kimi-K3 / DeepSeek-V4-Pro / GLM-5.3 等）
- Key 也可以直接写进 `~/.wechat-article-agent/config.json` 的 `ark_api_key` 字段。

⚠️ **方舟是纯 LLM 补全，没有「上网核实」的能力**。它兜底写稿时只基于选题档案里已有的信息写、
查不到的数字不写，**不会打开链接核实事实**——这是它和 harness 的本质差距，所以只能当兜底，
写重要稿件仍建议优先让 harness 可用。

---

## 六、数据都存哪

默认 `~/.wechat-article-agent/`（可用 `WAA_DATA_DIR` 或 `--data-dir` 改）：

```
topics.json        选题池（含分数、状态、AI 评分）
config.json        所有设置（引擎、闸门、文风、篇幅档）
articles/          每篇文章一个目录：v1.md / v2.md…（历史版本）+ meta.json + reviews.json
jobs/              任务运行记录（写稿 / 改稿 / 一审 / 检索的日志）
inbox/             给 harness 按需投递选题用的投递口（见下）
```

想从头开始：`rm -rf ~/.wechat-article-agent` 再重启。

---

## 七、功能一览

- **选题雷达**：GitHub / arXiv / HuggingFace 三源检索，自动去重、打分、AI 精选排序。
  支持「按需检索」：让 harness 会话按 `references/按需检索手册.md` 自己检索、写 drop 文件投到
  `inbox/`，控制台几秒内自动合并入库（**不要直接改 topics.json**）。
- **写作台**：选选题 → 写稿 → AI 一审 → 页面直接编辑（保存为新版本，历史不覆盖）。
- **审核迭代**：底部写审核意见 → 自动读原文核实 → 改下一版，可多轮。
- **导出**：MD / HTML / Word 三种格式，HTML/Word 用同一套预设风格（排版一致）。
- **设置**：引擎与模型、入池闸门（最低分/加分词/排除词）、文风文件、篇幅默认档。

---

## 八、配置项速查（都在 `config.json`）

| 键 | 默认 | 含义 |
|---|---|---|
| `engine_mode` | `auto` | 用哪个引擎：`auto`=harness 优先、方舟兜底；`harness`/`ark`=强制 |
| `ark_api_key` / `ark_model` | 空 / `DeepSeek-V4-Pro` | 方舟兜底密钥与模型 |
| `min_score` | `0` | 低于此分的选题不入库 |
| `boost_keywords` / `exclude_keywords` | `[]` | 加分词（命中 +5）/ 排除词（命中直接淘汰） |
| `style_guide_file` | 空 | 指定 `references/` 下的文风文件（空 = 自动选第一个） |
| `default_length` | `auto` | 篇幅档：`auto`/`deep`/`short` |
| `github_keywords` / `github_days` | — | GitHub 检索口径 |
| `arxiv_categories` / `arxiv_days` | `cs.RO/cs.AI/cs.LG` / `14` | arXiv 检索口径 |
| `auto_scan_minutes` | `1440` | 自动检索间隔（分钟，`0`=关闭） |
| `auto_ai_review` / `auto_rerank_after_scan` | `true` / `true` | 初稿后自动 AI 一审 / 检索后自动 AI 精选 |

> 说明：定时检索由**控制台进程内置的调度器**驱动，控制台开着才会定时跑；关掉控制台就不会自动检索。

---

## 九、控制台 API（给 harness 会话联动用）

任意一个 DSH / Claude 会话都能用 `curl` 驱动控制台，做到「对话即操控」：

| 方法 | 路径 | 作用 |
|---|---|---|
| GET | `/api/state` | 一次拿全：选题池、文章、配置、引擎状态、任务 |
| GET | `/api/article?id=<文章id>&rev=<版本>` | 读某篇文章某版本全文 |
| GET | `/api/export?id=<文章id>&fmt=md\|html\|doc` | 导出 |
| POST | `/api/scan` | 立即检索选题 |
| POST | `/api/generate` `{topicId}` | 用某选题写初稿 |
| POST | `/api/review` `{articleId, comment}` | 按意见改稿 |
| POST | `/api/ai-review` `{articleId}` | 跑一轮 AI 一审 |
| POST | `/api/rerank` | AI 精选排序 |
| POST | `/api/config` `{config:{...}}` | 改配置 |

按需加选题：投 drop 文件到 `~/.wechat-article-agent/inbox/`（格式见 `references/按需检索手册.md`）。

---

## 十、排错

| 现象 | 原因与处理 |
|---|---|
| 右上角「写作引擎不可用」 | 没找到 `dsh` 或没登录。点「重探引擎」看报错；核对 4.1 的路径。 |
| 检索 0 条 + warning | arXiv/GitHub 限流（429/503）。稍后重试，HuggingFace 会自动兜底。 |
| 改稿没变化 | 审核意见太笼统（「再润色一下」）。写具体一点：改哪里、怎么改。 |
| 端口变成 8788/8789 | 旧进程残留。`pkill -9 -f "app/server.py"` 后重启。 |
| `web_fetch` 报 non-public IP | 本机 DNS 把 arxiv.org 解析到了保留地址，是环境限制。写稿会自动改用 `curl -sL`。 |

---

## 项目结构

```
app/server.py          本地控制台：HTTP API + 任务队列 + 定时器 + inbox 合并（入口）
app/topic_radar.py     三个数据源的抓取、去重、打分
app/agent_bridge.py    把 dsh --profile headless 包成写作引擎
app/ark_engine.py      方舟 Ark 兜底引擎（纯补全、无工具）
app/prompts.py         写稿 / 改稿 / AI 精选 / 一审的提示词
app/md_render.py       导出渲染：markdown → 预设风格 HTML
app/static/            前端单页（原生 JS，无构建、无 CDN）
scripts/launch.sh      一条命令启动
references/            文风规范、选题标准、事实核查、按需检索手册
SKILL.md               面向 Agent 的技能说明书（给 Claude/DSH 会话读）
```
