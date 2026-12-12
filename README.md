# basalt-driver — Basalt 本地模型的「并发采样 → 跑测试 → 排序 → 拿失败回灌修」

[![tests](https://github.com/jie3000/basalt-driver/actions/workflows/tests.yml/badge.svg)](https://github.com/jie3000/basalt-driver/actions/workflows/tests.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![python](https://img.shields.io/badge/python-3.9%2B-blue.svg)

配套的方案：Basalt 还没有 loop 适配器时，用**外部工具当 gate**——
测试当客观裁判、独立采样投票、拿失败输出回灌生成修复补丁。

一句话：**同一个题面并发采 N 份 → 用测试当裁判排序 → 把失败输出喂回去让它自己修**，
全程不共享对话历史，避免模型在自己上一版答案上打转。

---
零依赖：只用 Python 标准库（3.9+）。Windows / Linux / macOS 都行。
---

## 来源：把 loop 里的 gate 搬到引擎外面

「同一个题面多采几份 → 用测试判对错 → 把失败喂回去让它自己修」这套 gate，原本是 agent loop 内部的能力。
Basalt 侧还没有 loop 适配器时，模型答错就停在答错：没有人替它判对错，也没有人把失败输出送回去让它重修。

这个 driver 就是补在引擎外面的那一层 loop，边界划得很清楚：

- **不改引擎、不碰内部接口**：只走 OpenAI 兼容的 `POST /v1/chat/completions`，
  另加两个只读 GET（`/v1/models` 列模型、`/api/logs` 取心跳进度行）。
- **零依赖**：只用 Python 标准库（3.9+），不需要 `pip install`。
- **裁判是外挂的**：`test_cmd` 与质量命令都在候选目录里跑，所以换题、换判据、换模型都不用改 driver；
  判据改了用 `--rejudge` 重判已落盘候选，不重新生成。

初版之后的改动几乎都来自真机翻车（早停、附加要求、继续修复、质量分、失败摘要裁剪、温度默认不传……），
每一条的经过都留在 [`docs/RUNTIME-CAPABILITIES.md`](docs/RUNTIME-CAPABILITIES.md)。

## 设计理念

1. **独立采样，不共享对话历史** —— 同一会话里追问会锚定，模型倾向于在上一版答案上修饰而不是推翻重来。
2. **测试是唯一裁判，不看模型自己的信心** —— 先按通过率排序；质量外挂只能打破同分平局，不能改判分。
3. **修复轮也开新请求** —— 只喂「题目 + 当前代码 + 失败摘要」，不喂之前的对话，避免它整段去逆向判据正则。
4. **「对不对」和「好不好」分层** —— 门禁只管对不对，质量分只管好不好，永远不参与 PASS/FAIL。
5. **口径一致优先于好看的结果** —— 温度 / top_p 默认不传，不引入额外口径；判据每改一版就全批次重判，
   旧结果留档、不偷换口径。
6. **可中断、可续、可重判** —— 每路一回来就落盘，主流程任何时刻被杀都能续。
7. **诚实优先** —— 哪项赢、哪项没赢分开写；没验证的照实写「未验证」；判据盲区与模型真 bug 分开列。

具体机制见下文「设计要点」「常用参数」，实测结果与边界见「本机实测：结果与收益」。

## 支持的 Basalt 版本与模型

driver 对接的是 Basalt 的 OpenAI 兼容接口：`POST /v1/chat/completions` 发请求，
`GET /v1/models` 列模型，`GET /api/logs` 取心跳里的 live 进度行（Basalt 专有，纯 GET 不占推理槽）。
下面只写**真的用 driver 跑过**的组合。

### 实测过的版本

| Basalt 版本 | 用 driver 跑过什么 | 状态 |
|---|---|---|
| 0.7.2 | Qwen4 与 Flash-Next 的 driver2 同口径两轮；driver 优化验证轮（Qwen4 + FN） | 全链路实测 |
| 0.7.3 | 只跑了 Qwen4 + Mario 一轮（参数与 0.7.2 那轮逐字相同）：3 份全过门禁，质量分与产出 token 与 0.7.2 逐项相同 | 仅 Qwen4 + Mario |
| 更早的版本 | — | **没有用 driver 验过** |

版本取自各轮 serve 日志里的引擎路径（`E:\basalt\logs\serve-*.log`）；各轮报告正文里没记引擎版本。

### 实测过的模型

| `--model`（= 配置里的 alias） | 包 | 跑过什么 |
|---|---|---|
| `qwen4-35b-a3b` | Qwen4-35B-A3B NVFP4 | Mario（0.7.2 与 0.7.3）、销售年报 10 份 |
| `fn-nvfp4-512k` | Flash-Next NVFP4（DQ6_K 包，98.8 GB 跑在 24 GB 卡上，专家走 PCIe，单槽 ~50 t/s） | Mario（只在 0.7.2 上） |

**没有用 driver 跑过的**：deepseek / inkling2 等其它模型的产物只被本机判据重判过，
不代表 driver 在它们上面验证过。销售年报那一轮同样是 0.7.2（`serve-sales-qwen4.log`）。

### 服务端形状

| 形状 | 特点 | 结果 |
|---|---|---|
| basalt | `content` 与 `reasoning_content` 分离 | 真机实测正常 |
| lmstudio | 思考写进 `content` 的 `<think>` 里，不返回 `reasoning_content` | 只在 mock 上验过形状 |
| strict | 只认 OpenAI 基础字段，未知字段直接 400 | 只在 mock 上验过；400/422 时自动摘 `reasoning_effort` / `seed` 重试 |

### 两个和版本绑定的坑

- `max-running` **0.7.2 起默认值就是 1**，必须显式写；driver 侧用 `--concurrency` 对齐，
  否则请求会在服务端排队，被杀时还会留下占槽的孤儿请求。
- `server.more-samplers` 只能写字符串 `"on"` / `"off"`。写成布尔 `true` 时 0.7.2 与 0.7.3
  都在解析配置阶段拒绝启动（退出码 2，报错 `expected a string or number, not True`）。
  driver 不发任何 sampler 键，所以它只决定引擎能不能起来；仓库的 `examples/basalt_config.json` 没这个键。

## 本机实测：结果与收益

同一道 Mario 题（`examples/task_mario_rich.json`）在两个模型上的同口径结果，加上优化后 driver 的验证轮。
逐份数据在 `docs/results/`。

| 轮次 | 模型 / 引擎 | 候选 | 门禁通过 | completion token | 墙钟 | 详见 |
|---|---|---|---|---|---|---|
| driver2（FN） | `fn-nvfp4-512k` / 0.7.2 | 6（第 1 轮 4 + 修复 2；修复轮出了通过就没再采第 2 轮） | v5 严格口径 3/6；只看世界完整性 5/6 | 376,521 | 4084 s | [`FN-DRIVER2.md`](docs/results/FN-DRIVER2.md) |
| driver2（Qwen4） | `qwen4-35b-a3b` / 0.7.2 | 10（第 1 轮 4 + 修复 2 + 第 2 轮 4） | v5 严格口径 6/10；只看世界完整性 6/10 | 480,895 | 1286 s | [`QWEN4-DRIVER2.md`](docs/results/QWEN4-DRIVER2.md) |
| 优化验证轮 | `qwen4-35b-a3b` / 0.7.2 | 3 | 3/3（质量分 125 / 99 / 94） | 早停省一份 ≈ 44k | — | [`DRIVER-OPT-VERIFY.md`](docs/results/DRIVER-OPT-VERIFY.md) |
| 优化验证轮 | `fn-nvfp4-512k` / 0.7.2 | 4 | 0/4（静态盲区已修、机制判据仍挂，见下） | — | — | 同上 |
| 0.7.3 补验证 | `qwen4-35b-a3b` / 0.7.3 | 3 | 3/3 | 与 0.7.2 逐项相同 | — | 同上 |
| 销售年报 | `qwen4-35b-a3b` | 10 | 10/10，但门禁分完全相同 | — | — | `runs/sales-qwen4`（本机） |

跑批当时（判据 v1）的门禁结果是 FN 1/6、Qwen4 0/10 —— 这两个数**不能拿来判断模型好坏**：
判据从 v1 改到 v5，19 个坑里有 18 个是「模型没问题、判据判失败」。上表用的是全批次重判后的 v5 口径。

另有一轮 Qwen4 **effort=max** 的旧参数轮（`runs/mario-driver2`，同为 0.7.2 引擎）：
10 份烧掉 **628,359** completion token，静态 10/10 但机制 0/3。
它和表里 driver2（Qwen4）那轮的 **480,895** 不是同一轮 —— 差在 `reasoning_effort`（max vs high），
逐份数字与口径见 [`docs/RUNTIME-CAPABILITIES.md`](docs/RUNTIME-CAPABILITIES.md) 第 4 条。

### 实测拿到的收益

- **能挑出好的那份**：Qwen4 driver2 那轮 10 份里有 4 份是真 bug（3 份整关没有地面、1 份页面加载即抛异常）。
  单次直出只会拿到其中一份；采 10 份、门禁排序之后，严格口径可用的有 6 份。
- **门禁全过时也能排序**：年报那 10 份门禁全过、分数完全相同，旧 driver 的排名等于随机；
  挂上质量分后，人工 review 认定最好的 r0c3（203，第二名 171）被排到第一。
- **早停确实省过钱**：0.7.2 那轮省一份（≈ 44k token）；0.7.3 那轮同样早停生效、省一份（token 数报告没记）。
- **判据改版不用重新生成**：`--rejudge` 只重判已落盘候选、不发任何生成请求（年报那 10 份就是这么重判的）。
- **长轮次不再丢结果**：每路一回来就落盘 + `--resume`；FN 那轮单份要 20~40 分钟，被杀后能续。
- **失败信息裁剪**：868 字符的 pytest 输出压到 417 字符，修复轮不再整段去逆向判据正则。
- **验证轮还抓到 driver 自己的 bug**：续跑提示原来只比对 params 就声称「可以复用」，
  实际整轮重新生成（白烧 ≈ 170k token）；现在按完整指纹逐条判定复用 / 重生成。

### 必须一起说的边界

- **早停在两轮 driver2 里都没触发**（跑批时门禁是 v1，首轮全判 FAIL），那两轮不能用来证明早停省 token；
  它也管不到修复轮。
- **FN 验证轮 4 份全挂门禁不是「新 driver 更差」**：静态盲区已修（4 份静态都是 10/10），
  但机制判据这一层还有三类没归因完，另有 1 份疑似产物真缺陷。
- **「产出量能预测效果」只有年报那半边复算过**：Mario 那半边的相关系数没能复现
  （按首轮产物算是 −0.692，与表里的 +0.664 符号相反）。产出量在排序里仍然只做破平手。
- **修复轮的 `failure_brief` 裁剪还没被真机触发过**：两轮验证都没有失败候选可修。
- **FN 那几轮开着 `route-tail-skip=7` / `mtp-max-t=16`**（serve 日志的启动横幅），
  而 Basalt 文档把这类开关标为 "Changes output" —— FN 内部各轮口径一致，
  但**FN 与 Qwen4 的跨模型对比在这条上不干净**。

## 为什么用 Driver：好处与代价

### 好处

每条后面跟的是本机实测数字（每轮只有 3~10 份样本，只当趋势看，别当统计结论）。

1. **同一题面独立采 N 份，不共享对话历史** —— 同一会话里追问会锚定，模型倾向于在上一版答案上修饰而不是推翻重来。
   实测：Qwen4 driver2 首轮 4 份只有 2 份过门禁；两轮共 10 份里 **4 份是真 bug**（3 份整关没有地面、
   1 份页面加载即抛异常），靠多采 + 排序才挑出严格口径可用的 6 份。
2. **测试是唯一裁判，不看模型自己的信心** —— 先按通过率排序；质量分只能打破同分平局，不能改判分。
   实测：v5 判据下 Qwen4 那 4 个真 bug **全部被判 FAIL（4/4 拦下）**；FN 严格口径掉的 3 份里，
   2 份是「出生点被巡逻敌人反复撞死」（世界本身是好的）、1 份是静态 9/10。
3. **门禁全过时仍有排序信号** —— `--quality-cmd`（量渲染后的东西）+ 产出 token 破平手。
   实测：年报 10 份门禁分**完全相同**（都是 1001.000），质量分拉开 114~203，
   人工认定最好的 r0c3（203，第二名 171）被排到第一；Mario 验证轮 3 份全过门禁时，质量分 125 / 99 / 94 选出 r0c2。
4. **失败输出回灌成修复轮，且只喂「哪几条没过」** —— 修复轮开新请求、不喂之前的对话，避免它在判据正则上打转。
   实测（v5 口径）：通过数 Qwen4 从第 1 轮 2/4 提到 **6/10**、FN 从 1/4 提到 **3/6**；
   其中修复轮本身 FN 2/2 过、Qwen4 1/2 过（r1f2 是同一个 bug 没修好）。
   FN 那轮修复轮出了 1 份通过就停了第 2 轮采样，Qwen4 两份修复都没过才继续采第 2 轮 4 份。
   喂给模型的失败摘要从 868 字符压到 417（**−52%**）。
5. **长轮次可中断、可续、可重判** —— 落盘 + `--resume` + `--rejudge` + token / 墙钟预算 + 早停，都是真机翻车逼出来的（见下表）。
   实测：FN 那轮单份 20~40 分钟、整轮超过 1 小时，靠落盘 + `--resume` 才没白烧；
   0.7.2 验证轮早停省下一份（**≈ 44k token**）；`--rejudge` 重判年报 10 份**零生成请求**。
6. **零依赖** —— 只用 Python 标准库，Windows / Linux / macOS 都能跑；没有模型也能用 `mock_server.py` 先验一遍。
   实测：**0 个第三方依赖**；CI 在 Windows 上跑的三条测试共 **38 组 / 77 项断言**，不需要模型和显卡。

### 代价

1. **token 成本高**：Qwen4 driver2 那轮 10 份烧了 480,895 completion token、墙钟 1286 s，
   才换来 6 份严格口径可用；年报那轮 10 份里只有 1 份明显更好。
2. **判据是单点风险**：19 个判据坑里 18 个是假失败，一次假失败就能让早停与修复轮整轮落空；
   判据每改一版都必须全批次重判 —— 改判据的代价比改 driver 高。
3. **质量脚本自己也有盲区**：必须量渲染后的 DOM 而不是静态源码（实测静态计数把最好的那份排到第 2）；
   本机 Mario 那个丰富度脚本没验证过区分能力，不能当质量门禁用。
4. **早停不是稳赚**：只在「累计达标时还有没发出去的请求」时省钱，两轮 driver2 都没触发。
5. **跑一轮要独占 GPU**：引擎和真浏览器判据同时抢资源时，浏览器判据可能假失败。
6. **跑测试 = 在你本机执行模型写的代码**：driver 有超时和独立工作目录，但不做沙箱隔离。
7. **口径会被默认值改动作废**：温度 / top_p 改成「默认不传」之后，旧运行目录的 `--resume`
   会因为指纹对不上而重新生成那些候选。

### 每一条运行期能力对应的那次翻车

| 能力 | 逼出它的那次实测 |
|---|---|
| 落盘 + `--resume` | FN 单份 20~40 分钟，旧版等 4 路全回来才写文件，被 90 分钟上限杀掉后一行不剩 |
| 心跳 + ETA | 同一轮 20~40 分钟没有任何输出，只能去翻引擎日志 |
| `--concurrency` | 引擎 `max-running: 2` 而 `--n 4`，4 路全发过去在服务端排队 |
| `--max-total-tokens` / `--time-budget` | Qwen4 effort=max 那一轮 10 次生成烧掉 628,359 token，而分数最高的两份候选只用了 17k / 27k |
| `--rejudge` | 判分逻辑修好之后，10 个已生成候选全部要重判 |
| `pass_regex` / `fail_regex` | 门禁输出不是 pytest 风格，只能靠正则里数 passed/failed 猜 |
| `--early-stop` | 4 份里 3 份首轮就过，driver 仍把第 4 份采完（烧 58,075 token 后挂在静态清单上） |
| `extra_instruction` | driver 的输出格式约束压抑了丰富度（29~32 KB / 63~202 色，直出版 68.7 KB / 423 色） |
| `--repair-always` | 首轮 3 过 1 挂，driver 按默认逻辑直接停了，那 1 份没被修 |
| `--quality-cmd` | 年报 10 份门禁全过、分数全同，best-of-n 没有任何排序信号 |
| 产出 token / 思考占比 | 「想得多 → 做得多 → 效果好」这条链在数据上不成立 |

细节见 [`docs/RUNTIME-CAPABILITIES.md`](docs/RUNTIME-CAPABILITIES.md)（上表第 1~11 条）、
[`docs/REVIEW-FEEDBACK.md`](docs/REVIEW-FEEDBACK.md)（两轮人工 review 的归因）、
[`docs/JUDGE-PITFALLS.md`](docs/JUDGE-PITFALLS.md)（自己写判据时的 19 个坑）。

---

## 目录结构

```
basalt-driver/
├── best_of_n.py          # 主程序：采样 → 测试 → 排序 → 修复轮 → 报告
├── rejudge.py            # 只重判已落盘候选（薄封装，等价于 --rejudge）
├── mock_server.py        # 假 OpenAI 兼容服务端（没模型也能验证 driver）
├── test_guards.py        # 守卫回归（不需要模型/显卡）
├── test_repo_mode.py     # repo 模式端到端
├── compare_mario.py      # 用同一套判据给多个 Mario 产物打分
├── shot_mario.py / .js   # 给产物截图，肉眼比质量
├── examples/             # 任务 JSON 与一份 Basalt 启动配置
├── docs/                 # 拆出去的实测细节：运行期能力 / review 归因 / 判据坑
│   └── results/          # 逐轮实测报告（FN / Qwen4 / driver 优化验证）
├── demo-repo/ demo-repo2/# repo 模式的两个最小演示仓库（故意带 bug）
└── .github/workflows/    # CI：跑两个不依赖模型的测试
```

## 快速开始

### 1. 起 Basalt

```json
{
  "version": 2,
  "models": [{
    "alias": "qwen4-35b-a3b",
    "model": "models/Qwen4-35B-A3B-NVFP4.basalt",
    "max-context": 524288,
    "max-running": 4,
    "kv": "int8",
    "vision": "dynamic",
    "prefill": "auto:32768",
    "short-read": 0,
    "temperature": 1.0,
    "top-p": 0.95,
    "top-k": 20,
    "spec": 8
  }],
  "engine": {
    "resident-experts": true,
    "vram-reserve-mib": 256,
    "ram-reserve-mib": 4096,
    "ple-io": "ram",
    "adapt-every": 1,
    "adapt-swaps": 256,
    "prompt-cache": 6,
    "conversation-cache-disk-mib": 32768,
    "fit-max-tokens": true
  },
  "server": { "host": "127.0.0.1", "port": 8080 }
}
```

这份就是本仓库实测用的配置（Qwen4-35B-A3B NVFP4，Basalt 0.7.2，`examples/basalt_config.json`）。
换成别的模型只需要改 `model` / `alias`；`--model` 要和 `alias` 对上。

关键项：
- `max-running` —— 并行采样的地基。默认 1 = 一次只跑一个请求；0.7.2 起默认值就是 1，**必须显式写**。
  driver 侧对应 `--concurrency`，两边对齐就不会有请求在服务端排队。
- `kv: int8` + 大 `max-context` —— 24GB 卡上跑长上下文的组合。
- `fit-max-tokens: true` —— 让服务端按输出上限自动留 answer-room；
  这样 driver **不用传 `--max-tokens`**（传了必须 ≥ 思考预算 + answer-room，否则思考会被静默砍掉）。
- `spec` / `ple-io` / `resident-experts` —— 吞吐相关。做评测/投票时注意 `relaxed-drafting` /
  `route-tail-skip` / `route-prior` 这类标注 "Changes output" 的开关会破坏候选可比性。

### 2. 写一个任务文件

```json
{
  "prompt": "实现函数 solve(n)：返回 1 到 n 的和，n <= 0 返回 0。",
  "target": "solution.py",
  "files": {
    "solution.py": "",
    "test_solution.py": "from solution import solve\nassert solve(5) == 15\n..."
  },
  "test_cmd": "{python} test_solution.py",
  "timeout": 120
}
```

- `prompt` —— 题目（会原样发给模型）。
- `files` —— 每个候选都会在独立目录里落盘这一整套文件。
- `target` —— 模型要写的主文件；抽取代码时优先找语言标记里带这个文件名的代码块。
- `test_cmd` —— 在候选目录里执行的命令；exit 0 = 通过。pytest 也认（能解析 passed/failed 数）。
  `{python}` 会展开成当前解释器的绝对路径（macOS 没有 `python`、Windows cmd 常常只有 `py -3`）；
  如果它已经被引号包住，driver 不会再加一层引号。
- `timeout` —— 测试超时秒数。
- `mode` —— `"code"`（默认）/ `"reason"`（纯问答，不跑测试改用多数投票）/ `"repo"`（对着真实仓库改）。
- `instruction` / `system` —— 可选，覆盖默认的输出格式要求。
- `extra_instruction` —— 可选，**只加在采样轮**的附加要求（修复轮只盯着失败原因改）。
  实测：Driver 的输出格式约束会压抑内容丰富度，用它把要求补回去。
- `pass_regex` / `fail_regex` —— 可选，门禁判定标记（`fail` 优先）。判据输出不是 pytest 风格时，
  用它代替「正则里数 passed/failed」，见 [`docs/RUNTIME-CAPABILITIES.md`](docs/RUNTIME-CAPABILITIES.md) 第 6 条。

### 3. 跑

```bash
# 先自检（不需要模型、不需要服务器）
python best_of_n.py --selftest

# 正式跑（代码题：跑测试 → 排序 → 回灌修复）
python best_of_n.py --task examples/task_add.json --n 8 --rounds 3 --repair-top 2

# 纯问答（多数投票）
python best_of_n.py --task examples/task_math.json --n 12 --rounds 2

# 本仓库实测用的那条：Qwen4-35B-A3B + Mario 单文件题 + 新参数
# （--model 要和 basalt_config.json 里的 alias 对上）
python best_of_n.py --task examples/task_mario_rich.json \
  --base-url http://127.0.0.1:8080 --model qwen4-35b-a3b \
  --n 4 --rounds 2 --repair-top 2 \
  --reasoning-effort high --max-tokens 128000 \
  --concurrency 2 --early-stop 2 --repair-always \
  --out runs/mario-qwen4
```

## 输出

```
runs/20261211-213000/
├── report.md          # 排行榜（人看）
├── report.json        # 每个候选的分数/耗时/token/失败输出尾部/是否被截断
├── raw/               # 每路生成结果**一回来就落盘**（断点续跑靠它）
│   ├── r0c0.json
│   └── r1f0.json
├── backup/            # 只有 --apply-to-repo 写回时才有：被覆盖的原文件
└── candidates/
    ├── r0c0/          # 采样轮候选：solution.py + 测试文件
    ├── r0c1/
    └── r1f0/          # 修复轮候选（f = fix，与采样轮的 c 区分）
```

## 设计要点

理念见开头「设计理念」，这里只补实现上容易忽略的三条：

1. **每路不同 seed**：保证候选之间有真多样性，否则投票没意义；修复轮的 seed 落在独立区间，不会和下一轮采样撞车。
2. **修复轮只喂「题目 + 当前代码 + 失败摘要」**：repo 模式会额外带上仓库上下文（按「题面提到的 > 测试命令提到的 > 新近度」挑文件）。
3. **温度 / top_p 默认不传**（沿用服务端默认）—— 实测显式给值与不传的丰富度差异很小（中位 109 vs 99），见 [`docs/REVIEW-FEEDBACK.md`](docs/REVIEW-FEEDBACK.md)。

## 常用参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `--n` | 8 | 每轮并发采样数 |
| `--rounds` | 2 | 采样轮数（每轮独立重采 + 修复） |
| `--repair-top` | 2 | 每轮拿去修复的失败候选数 |
| `--temperature` | 不传 | 采样温度。**默认不传**，沿用服务端默认；显式给值会改变产出风格（实测 0.8 与服务端默认的丰富度中位 109 vs 99，差异很小） |
| `--top-p` | 不传 | 同上，默认不传 |
| `--quality-cmd` | 空 | 质量分外挂命令，在**候选目录**里跑；输出 `QUALITY <数字>`（或最后一行的数字）。**不参与 PASS/FAIL**，只作次级排序键 |
| `--quality-timeout` | 180 | 质量命令超时秒数 |
| `--early-stop-quality` | 空 | 质量分 ≥ 该值也算一次早停达标（需配合 `--quality-cmd`） |
| `--no-rank-by-output` | 关 | 同分时不用「产出 token 数」破平手（默认用） |
| `--max-tokens` | 不传 | 单次生成上限。**默认不传**，由服务端决定；传了必须 ≥ 思考预算 + answer-room，否则思考会被静默砍掉 |
| `--reasoning-effort` | 服务端默认 | 覆盖 per-request：none/low/medium/high/xhigh/max |
| `--seed-base` | 1000 | seed 基数 |
| `--base-url` | http://127.0.0.1:8080 | Basalt 地址 |
| `--model` | 服务端默认 | 模型名 |
| `--api-key` | 无 | 服务端设了 api-key 时用 |
| `--out` | runs/<时间戳> | 输出目录 |
| `--repo` | 无 | repo 模式：仓库根目录 |
| `--repo-max-files` | 40 | repo 模式：最多塞多少个文件进上下文 |
| `--repo-copy-skip` | 空 | repo 模式复制副本时额外跳过的目录（逗号分隔） |
| `--keep-candidates` | 3 | repo 模式保留前 N 个候选目录，其余删掉（0 = 全留） |
| `--apply-to-repo` | 关 | 把通过的候选写回真实仓库（默认只留副本） |
| `--allow-untested` | 关 | repo 模式没有 `test_cmd` 时也允许写回（默认直接拒绝） |
| `--no-backup` | 关 | 写回仓库前不备份原文件 |
| `--concurrency` | 0（全并发） | 同时在飞的请求数上限；引擎 `max-running` 小于 `--n` 时设成一样 |
| `--resume` | 关 | 断点续跑：`raw/<标签>.json` 已有的生成结果直接复用，不重新请求 |
| `--rejudge` | 关 | 只重判 `--out` 里已落盘的候选（不重新生成），写 `rejudge.json` / `rejudge.md` |
| `--max-total-tokens` | 0（不限） | completion token 总预算，超了不再发起新采样 |
| `--time-budget` | 0（不限） | 墙钟预算（秒），超了不再发起新采样 |
| `--heartbeat` | 60 | 生成期间的心跳间隔（秒），0 = 关 |
| `--no-engine-probe` | 关 | 心跳里不读 Basalt 的 `/api/logs` 进度行 |
| `--early-stop` | 0（关） | 就地评分 + 早停：累计通过数达标就不再发起新采样 |
| `--repair-always` | 关 | 首轮已有通过也继续进修复轮修失败候选 |

退出码：code / repo 模式有候选真正通过测试 → 0；reason 模式投出了答案 → 0；否则 1（可以直接进 CI）。

## 三种模式

| mode | 场景 | 裁判 | 产物 |
|---|---|---|---|
| `code` | 单文件/多文件代码题 | 跑 `test_cmd` | 候选代码 + 排行榜 |
| `reason` | 纯问答（数学、概念） | 多数投票 | 投票答案 + 排行榜 |
| `repo` | 真实代码仓库 | 在**仓库副本**里跑测试 | 改过的文件 + diff |

---

## repo 模式：对着真实仓库改代码

任务 JSON 里加 `"mode": "repo"` 和 `"repo"`（或用 `--repo` 指定）：

```json
{
  "mode": "repo",
  "repo": "C:/work/myproject",
  "prompt": "src/calc.py 里的 add 函数把两个数相加却返回了差，请修好它。",
  "target": "src/calc.py",
  "test_cmd": "{python} -m pytest -q tests/",
  "timeout": 300
}
```

跑法：

```bash
python best_of_n.py --task examples/task_repo.json --n 6 --rounds 3 --apply-to-repo
```

它做的事：

1. **挑上下文**：扫仓库（跳过 `.git` / `node_modules` / `__pycache__` 等目录，跳过二进制和超大文件），
   按「题面提到的 > 测试命令提到的 > 新近度」排序，最多取 `--repo-max-files` 个文件。
2. **模型改文件**：要求模型对每个改动的文件输出一个**带仓库内相对路径的完整代码块**（语言标记后写路径，
   例如 `python src/calc.py`），driver 只接受白名单里的路径，防止模型凭空造文件。
3. **在副本里测**：把仓库复制到 `runs/<id>/candidates/rXcY/repo`，套用改动后在里面跑测试。
   **你的原仓库在这个阶段完全不被碰。** 副本只跳版本库和缓存目录（`build` / `out` / `vendor` 这类
   如果被测试命令依赖，跳掉会在副本里假失败）；要额外跳用 `--repo-copy-skip`。
4. **出 diff**：报告里给 unified diff；加 `--apply-to-repo` 才会把通过测试的改动写回原仓库，
   写之前把原文件备份到 `runs/<id>/backup/`。

安全边界：

- 跑测试 = 在你本机执行模型写的代码。只在信任的仓库里用。
- 默认不写回原仓库；写回也只写「模型实际改过且与原文不同」的文件。
- **没有 `test_cmd` 时拒绝写回**（要写回得显式加 `--allow-untested`）——否则等于把没跑过测试的改动直接落盘。
- 所有路径（任务里的 `target`、模型输出的文件路径）都会先规范化并断言落在仓库根内，
  `../` 之类的越界路径会被拒绝而不是写到仓库外。

仓库里带了两个最小演示仓库：`demo-repo`（两个函数都有 bug）和 `demo-repo2`（题面没写全、
必须靠测试反推，用来逼出修复轮），对应任务 `examples/task_real_repo.json` / `task_real_repo2.json`。

`examples/task_real_repo*.json` 里的 `repo` 是相对路径（`./demo-repo`），在仓库根目录下运行即可。

---

## 喂给修复轮的不是整段 stdout

修复轮拿到的失败信息分两层：

**第一层 `failure_brief()`（喂给模型）** —— 只说「哪几条没过」：

- 判据按 `[x]` / `[ ]` 约定输出时（`[ ]` = 没过），直接抽那些失败项的名字；
- pytest 抽 `FAILED` 行、unittest 抽 `FAIL:` / `ERROR:` 块；
- 认不出来才退回输出尾部；
- **末尾真正的失败原因仍然保留**：门禁常把原因放在最后（异常 / 断言 / 回溯），
  这些「像错误原因」的尾部行会收进 `[失败详情]` 段，判据的结构噪音
  （`---- MISSING REQUIREMENTS ----`、`CHECKS FAILED`）则丢掉；
- **不倒整段判据日志**。实测教训（Mario 轮）：把整段门禁 stdout 倒给模型，
  修复轮的思考会整段跑去逆向判据正则（「怎么让 findstr 判过」），产出反而更差。
  修复轮的提示里也明确写了「按需求本身修，不要为了通过检查写特例/硬编码」。

**第二层 `summarize_failures()`（留在 report.json 里给人看）** —— 压缩过的最小失败集：

- pytest：抓 `FAILED` 行 + 每个失败用例的断言片段
- unittest：抓 `FAIL:` / `ERROR:` 块
- 都认不出来才退回输出尾部
- **永远再附一段原始输出尾部（12 行）**：本机 Mario 门禁把真正的原因
  （`---- MISSING REQUIREMENTS ----` 那几行）放在输出最末尾，只抓 `FAILED` 行会把它整个吃掉，
  修复轮就会瞎修。

实测一段 868 字符的 pytest 输出压到 417 字符：留下 3 个失败用例的名字和断言原因，
去掉进度噪声和 summary 段。失败信息越准，回灌时模型越不容易改错地方。

---

## 平台与后端兼容

driver 只用 Python 标准库，没有编译依赖，x86_64 和 ARM 都能直接跑。
跑测试依赖的是 `test_cmd`，不是 driver 本身。

### 跨平台

- `test_cmd` 里用 `{python}` 占位符，driver 会展开成当前解释器的绝对路径（已加引号时不重复加）。
- 仓库副本复制后会自动把只读文件改成可写（CI 检出的仓库常见），符号链接跳过。
- 候选目录在复用 `--out` 时会先清空，避免上一轮的残留文件污染新候选的测试。

### 服务端形状

三种形状（basalt / lmstudio / strict）各自验到什么程度，见上文「支持的 Basalt 版本与模型」一节。

降级重试逻辑：遇到 400/422 时先摘 `reasoning_effort`，再摘 `seed`，然后重试。
另外 429 / 5xx / 连接失败会按指数退避重试最多 3 次，单次抖动不会再废掉一路候选。

**没验证的部分**：LM Studio / llama.cpp 这类后端只在 mock 上验过形状，没有在真机上端到端跑过。

---

## 注意事项

- **不要给 `--max-tokens` 随便设小值**：Basalt 会按输出上限给答案留房间（answer-room），
  思考预算 = 上限 − answer-room。旧默认值 8192 会把 24576 的思考预算砍到约 4090，`reasoning-effort: max` 名存实亡。
  现在默认不传，服务端自己决定（实测 Qwen4-35B-A3B 给了 393,037 token 思考预算）。
- **回复被截断会明确标记**：`finish_reason == "length"` 的候选在报告里 `truncated: true`，
  围栏没闭合时会退回「最后一个围栏之后的内容」而不是静默当成空代码。
- **并发别超 `max-running`**：driver 会并发发 `--n` 路，服务端排队的部分不会报错，只是变慢；
  用 `--concurrency` 把它对齐到引擎槽位，被杀时也不会留下占槽的孤儿请求。
- **做评测/投票时关掉改变输出的开关**：`relaxed-drafting` / `route-tail-skip` / `route-prior` 在 Basalt 文档里明确标注 "Changes output"，会破坏候选之间的可比性。
- **代码抽取依赖围栏**：默认要求模型输出一个带目标文件名的代码块；如果你的模型习惯裸贴代码，driver 会退化成「整段文本当代码」。
- **跑生成的代码 = 在你本机执行模型输出**：只在你信任的目录里跑。driver 已经带超时和独立工作目录，但不做沙箱隔离。
- **reason 模式的投票键**：优先取 `\boxed{}`，其次末尾数值/分数，最后才是整段归一化文本——
  整段文本做键会让「措辞不同但答案相同」的两条永远合并不了。

## 没有模型也能先验证一遍

仓库里带了一个假服务端（只用标准库），用来验证 driver 的网络层、解析、代码抽取和修复轮：

```bash
python mock_server.py 8199 &
python best_of_n.py --task examples/task_add.json --base-url http://127.0.0.1:8199 --n 3 --rounds 2 --out runs/mocktest
```

## 自测脚本

三个不依赖模型的验证：

```bash
python best_of_n.py --selftest   # 假模型 + 真测试，走完采样→修复全流程
python test_guards.py            # 守卫回归 38 组 / 77 项断言：越界、未测试写回、截断、token 计、退出码、
                                 # 零失败判定、失败摘要尾部、pass/fail 标记、续跑、预算、内置重判、
                                 # extra_instruction、早停、--repair-always、
                                 # 温度默认不传、质量分解析/不改判分/占位符、排序键、产出量破平手、
                                 # 失败摘要裁剪（含末尾原因不丢）、思考产出拆分、质量早停、续跑参数比对
python test_repo_mode.py         # repo 模式端到端：临时仓库 + 假服务端，验证写回/备份/原仓库不被污染
```

CI（`.github/workflows/tests.yml`）在 Windows 上跑的就是这三条，不需要模型和显卡。

---

## Mario 相关文件：判据脚本不随仓库分发

`examples/task_mario.json`、`examples/task_mario_rich.json`、`compare_mario.py`、`shot_mario.py/.js`
用到的四个判据脚本（`check_mario_html.py` / `mario-mechanics-generic.js` / `mario_botplay.js` /
`mario_restart_test.js`）属于本机 Basalt 部署的一部分，**不在这个仓库里**。用环境变量指过去即可：

```bat
set MARIO_JUDGE_DIR=<判据脚本所在目录>
set NODE_PATH=<全局 node_modules 目录>
python best_of_n.py --task examples/task_mario_rich.json --n 4 --rounds 2 --repair-top 2
python compare_mario.py runs/mario-compare "driver-r1f1=runs/.../r1f1/mario.html"
```

两个任务文件的题面与 10 条硬性要求**完全一致**，只差一条 `extra_instruction`：
`task_mario.json` 是旧基线（无附加要求），`task_mario_rich.json` 是新参数那一轮。
保留旧文件是为了让旧基线还能按原口径复现。

判据踩过的 19 个坑、两个已定位的静态盲区（2026-12-13 已修并全量重判）、四例还没归因完的观察，
以及「判据也会假通过」那一节，都拆到了 [`docs/JUDGE-PITFALLS.md`](docs/JUDGE-PITFALLS.md)。

---

## 许可证

[MIT](LICENSE) © Jim
