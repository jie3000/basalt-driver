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
  用它代替「正则里数 passed/failed」，见下文第 6 条。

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

1. **每路采样独立请求**，不共享对话历史 —— 同一会话里追问会锚定，模型倾向于在已有答案上修饰而不是推翻重来。
2. **测试是唯一裁判**：先按通过率排序，不看模型自己的信心。质量外挂只能**打破同分平局**，不能改判分。
3. **修复轮开新请求**：只喂「题目 + 当前代码 + 失败摘要」，不喂之前的对话；repo 模式还会带上仓库上下文。
4. **每路不同 seed**：保证候选之间有真多样性，否则投票没意义。修复轮的 seed 落在独立区间，不会和下一轮采样撞车。
   温度默认**不传**（沿用服务端默认）—— 实测显式给值与不传的丰富度差异很小（中位 109 vs 99），见下面「两轮 review 反馈」一节。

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

## 本机实测逼出来的运行期能力

这一节每一条都对应一次真机翻车，不是预防性设计。

### 1. 每路一回来就落盘 + `--resume` 断点续跑

Flash-Next NVFP4（98.8 GB 包跑在 24 GB 卡上，专家走 PCIe，单槽只有 ~50 t/s）那一轮，
一份采样要 20~40 分钟，整轮超过 1 小时。旧版 driver 等 4 路**全回来**才写任何文件，
中途被后台任务的 90 分钟上限杀掉，`candidates/` 是空的，烧掉的 token 一行都没留下。

现在：每路在**工作线程里**一返回就写 `raw/<标签>.json`（内容、思考、usage、finish_reason），
主流程任何时刻被杀都能续。`--resume` 会按「题面 + 指令 + 参数 + seed + 修复轮父候选」的指纹
匹配旧记录，指纹对不上就自动重跑，不会串口径。

### 2. 心跳 + ETA

同一轮里 driver 20~40 分钟**一行输出都没有**，只能去翻引擎日志确认它还活着。
现在固定间隔打印「已完成 k/n | 已用 x 分钟 | ETA」，并且在 Basalt 上顺带把 `/api/logs`
最后一行 live 进度（`s1 tg=13812/128000 53.0t/s`）带上——纯 GET，不占推理槽。

### 3. `--concurrency`：别让请求在服务端排队

引擎 `max-running: 2` 而 `--n 4` 时，4 路全发过去会在服务端排队；一旦 driver 被杀，
在飞的请求还占着槽，新进程只能干等。`--concurrency 2` 让 driver 自己按槽位发。

### 4. `--max-total-tokens` / `--time-budget`

Qwen4 那轮 Mario：10 次生成共 628,359 completion token，真正采用的优胜候选只用 17k / 27k。
预算超了之后**不再发起**新采样（已经在跑的让它跑完，不做半路掐断），修复轮也不会再进。

### 5. `--rejudge`：判分逻辑改了不用重新生成

判分逻辑修好之后（`0 failed` 被当成失败那个 bug），已生成的 10 个候选全部要重判。
现在内置：`python best_of_n.py --task <任务> --out <运行目录> --rejudge`，
产出 `rejudge.json` / `rejudge.md`，不发任何生成请求。

### 6. `pass_regex` / `fail_regex`：门禁判定不再靠猜

任务 JSON 里可以声明权威标记（`fail` 优先）：

```json
{ "test_cmd": "mario_test.cmd", "pass_regex": "ALL CHECKS PASSED", "fail_regex": "CHECKS FAILED" }
```

命中就按标记判，不再去正则里数 `passed` / `failed`。

### 7. `--early-stop`：就地评分 + 早停

Flash-Next 那轮实测：4 份里 3 份首轮就通过，但 driver 坚持把第 4 份也采完——
那份烧了 58,075 token 之后挂在静态清单上。Qwen4 那轮更极端：628k token 只换 2 个可用版本。

`--early-stop K` 改成**每路一回来就跑门禁**，累计通过数到 K 就不再发起新请求（已在飞的跑完）。
默认 0 = 关闭，保持「采满 n 份再判」的旧口径，方便做同口径对比。

**它管不到修复轮**：早停只停本轮内还没发出去的采样。修复轮是否继续由「本轮已有通过」+
`--repair-always` 决定（修复轮只修**失败**候选，`--repair-top` 是上限）。
所以 `--early-stop` 能省的上限是「本轮剩余还没发出的那几份」——`--concurrency 2`、`--n 4` 时最多 2 份，
而且要求累计达标时确实还有没发出去的请求；否则省 0 份。

两个实现细节（都是测试抓出来的）：

- 就地评分必须放在**工作线程**里做并加锁。放主线程会有滞后——滞后就等于「已经达标了还是多发了一路」，
  早停测试第一次跑就抓到了这个（4 路全发了）。加锁保证同一时刻只有一个门禁在跑。
- 门禁会和生成**并发抢资源**。浏览器类门禁（真 Chrome + 机器人试玩）在引擎满载时可能假失败，
  跑之前先掂量一下。

### 8. 任务级 `extra_instruction`：把被格式约束压抑的要求补回去

同一题面、同一模型，Driver 产出的 Mario 是 29~32 KB / 画布 63~202 色，
而单次直出的版本是 68.7 KB / 423 色（还有标题页、关卡选择、问号砖、移动平台）。
driver 的输出格式约束（单个代码块、代码块外不重复贴）很可能压抑了内容丰富度。

任务 JSON 里加一条即可，只作用于**采样轮**（修复轮只该盯着失败原因改）：

```json
{ "extra_instruction": "在满足上面硬性要求之外，尽量把画面和玩法做丰富：标题页、关卡选择、多种敌人与砖块。" }
```

### 9. `--repair-always`：有通过也把失败候选修完

Flash-Next 首轮 3 过 1 挂，driver 按默认逻辑直接停了，那 1 份没被修。
加 `--repair-always` 后，即使首轮已有通过，也继续进修复轮把失败候选修一遍（提高通过数）。

### 10. `--quality-cmd`：给 best-of-n 一个「好不好」的信号

**问题**：门禁只测「对不对」。销售年报那轮 10 份产物门禁全过，分数**完全相同**，
best-of-n 于是没有任何排序信号 ——「哪份更好」这件事 driver 自己答不了。
人工 review 的结论是 r0c3 明显更好（图表更多、栏目更多、页面更厚），
但 driver 把它和别的候选放在同一个分数上，排名靠运气。

**做法**：外挂一个质量命令，在**候选目录**里跑，输出一个分数：

```bash
python best_of_n.py --task examples/task_sales_report.json ... \
  --quality-cmd "python E:/path/richness.py {target}"
```

- 命令在候选目录里执行，所以它能直接看到这一份候选的产物；
- 输出 `QUALITY <数字>` 优先；没有就取**最后一行**的最后一个数字
  （只扫最后一行，不扫全文 —— 门禁输出里到处是「13 行表格」「3 个 canvas」这类数字）；
- 占位符：`{dir}` = 候选目录、`{target}` = 目标文件名、`{python}` = 当前解释器；
- 命令超时 / 退出码非 0 / 解析不出数字 → **只是没有质量分**，不会改判分。

**排序键**统一是三层：**门禁分 → 质量分 → 产出 token**。
门禁分优先（对不对），质量分次之（好不好），产出量只做**破平手**。
没有质量分的候选排在有质量分的后面；`--no-rank-by-output` 可以关掉产出量这一层。
排行榜、`report.json`、`rejudge.json` 全部按这个键排，**最佳候选也是同一个键**
（表格说 A 第一，选的就是 A）。

用新 driver 的 `--rejudge` 对年报那 10 份产物重判（不重新请求模型），结果：

```
候选        轮     分数        质量分      结果      通过/失败         耗时s      产出tok    思考占比
r0c3      0     1001.000  203.000   PASS    1/0           3.2      11187    67%
r1c3      1     1001.000  171.000   PASS    1/0           5.0      6262     77%
r1c1      1     1001.000  160.000   PASS    1/0           3.2      6130     66%
r1f1      1     1001.000  153.000   PASS    1/0           4.5      6142     19%
r0c1      0     1001.000  151.000   PASS    1/0           3.2      5159     68%
r1f0      1     1001.000  148.000   PASS    1/0           4.8      7696     19%
r0c2      0     1001.000  148.000   PASS    1/0           3.2      6333     81%
r1c0      1     1001.000  145.000   PASS    1/0           3.3      6512     81%
r0c0      0     1001.000  135.000   PASS    1/0           3.2      6037     82%
r1c2      1     1001.000  114.000   PASS    1/0           3.4      5852     76%
```

**r0c3 被排到第一名**（质量分 203，第二名 171）—— 和人工 review 的结论一致。
旧版 driver 这 10 份门禁分完全相同，排名等于随机。

「产出tok」那一列印证了第 11 节的结论：r0c3 产出 11,187，是其他份的 1.45~2.2 倍；
思考最多的 r0c0（27,163 思考 token，与 r0c2 的 27,161、r1c0 的 27,095 几乎并列）
产出只有 6,037，质量分 135 排倒数第二（最低是 r1c2 的 114）。

**⚠ 质量脚本必须量「渲染后」的东西，不能扫静态源码**。实测踩过的坑：
销售年报那轮 10 份产物，人工 review 认为 r0c3 明显最好（图表多、栏目全、页面厚）。
用**静态源码**计数打分，r0c3 排第 2、r1f0 排第 1 —— 因为 r0c3 的 12×4 明细表是
**JS 动态生成**的（静态源码只有 3 行 `<tr>`），r1f0 才是静态 14 行。
换成**真浏览器量渲染后的 DOM**（canvas 非空像素数、表格实际行数、section/标题数、
文字量），排名立刻回到和人工 review 一致：r0c3 = 203，第二名 171。

也就是说：质量脚本本身也会有盲区，**别信没验证过的指标**。
本机用的两个脚本（不随仓库分发）：
`E:\basalt\deploy\sales_richness_quality.py`（+ `_sales_richness_render.js`）和
`E:\basalt\deploy\mario_richness_quality.py`（+ `_mario_richness_render.js`）。
Mario 那个脚本的颜色计数在 600 处封顶，只能当粗略信号用，**没有验证过它能否
区分「好版本 / 差版本」**，所以别拿它当质量门禁用。

**注意这条的语义**：被质量分触发早停时，那一轮可能**一个通过门禁的候选都没有**
（driver 会打印提醒，退出码是 1）。它省的是「门禁太严、采满 n 份也没有过」的钱，
不是「保证拿到通过产物」。想确保有通过的产物，就别开这条，或者把门禁放宽。

**旧运行目录会被作废（仅指请求参数那部分）**：请求参数指纹里含温度/top_p，
而这两个默认值改成了「不传」。`--resume` 指向旧目录（如 `runs/sales-qwen4`）时，
旧记录的温度/top_p 与新默认对不上，**那些候选会重新生成**（而不是复用）。
但题面/指令一致的部分不会因此作废——续跑提示会**逐条列出**哪些记录会直接复用、
哪些会重新生成（指纹判定，不是只比 params：extra_instruction 变了也算不同）。
想复用旧产物，先用旧版 driver 跑完，或者接受重新生成的成本。

### 11. 思考/产出占比，以及「产出量」作为破平手

`report.json`、排行榜和 `report.md` 现在会显示每个候选的**产出 token**
（`completion_tokens - reasoning_tokens`）和**思考占比**
（`reasoning_tokens / completion_tokens`）。

**实测：产出量比思考量更能预测「东西全不全」**。年报 10 份 + Mario 8 个模型，
两组数据分别算相关系数：

| 相关性 | 年报 10 份 | Mario 8 个模型 |
|---|---|---|
| 产出量 ~ 产物大小 | **+0.989** | **+1.000** |
| 思考量 ~ 产物大小 | +0.111 | +0.179 |
| 产出量 ~ 效果（质量分 / 机制分） | **+0.735** | **+0.664** |
| 思考量 ~ 效果 | +0.017 | +0.370 |
| 思考占比 ~ 效果 | −0.077 | −0.222 |

结论：**「想得多 → 做得多 → 效果好」这条链在数据上不成立**；
真正跟着效果走的是**产出量**（代码/正文写了多少）。
年报那轮人工认出来的 r0c3 正是产出最多的一份（11,187 token，是其他份的 1.45~2.2 倍）；
反过来，思考最多的 r0c0（27,163）产出只有 6,037，质量分 135 排倒数第二。

所以排序键定成三层：**门禁分 → 质量分 → 产出 token**。
产出量只做**破平手**（门禁不过的候选不会因为产出多就上位），
`--no-rank-by-output` 可以关掉这一层。

**未验证**：Mario 那边「效果」用的是静态通过数 + 机制通过数（8 个模型、样本小），
年报那边用的是丰富度质量分（10 份、同一模型同一题）。
相关系数只说明趋势，不能当成因果。

**2026-12-12 静态复算**：年报那列用 `runs/sales-qwen4/rejudge.json` 逐条重算，完全吻合
（+0.989 / +0.110 / +0.735 / +0.017 / −0.077）。**Mario 那列没能复现** —— 原始输入没落盘，
按能定位到的数据重算（`mario-compare/runs/*-max128k-*.stats.json` 的 8 个模型：产出/思考用字符、
产物用首轮 html 字节、效果用「静态通过数 + 机制通过数」），只有「产出量~产物大小 +1.000」完全对得上；
换成 S4 网页游戏那批 + grade 口径，「思考量~产物大小 +0.182」「思考占比~效果 −0.220」与表中
+0.179 / −0.222 接近，但**「产出量~效果」「思考量~效果」在任何能构造的口径下都对不上**
（我算到的范围分别是 −0.69 ~ +0.47 与 −0.27 ~ +0.44，表中写的是 +0.664 / +0.370；
按 Mario 首轮产物算，产出量~效果是 **−0.692**，符号相反）。
**结论：这张表的 Mario 半边目前无法证实，别单独拿它当「产出量能预测效果」的依据**；
年报半边是复算过的。产出量在排序里仍然只做破平手，不受这一条影响。

---

## 两轮人工 review 反馈 → driver 优化（2026-12-12）

两轮人工 review 后回查 driver，结论和对应改动：

| 人工反馈 | 查出来的原因 | driver 改动 |
|---|---|---|
| Mario 画面细节和动效不如之前修好的产物 | 提示词逐字相同。温度假设（0.8 vs 服务端 1.0）**已被验证推翻**：同为 high 档，Qwen4 验证轮（不传温度）丰富度中位 99，旧 driver 轮（0.8）中位 109，差异很小。**effort 档位最可疑，但本轮数据不支持下因果结论**：历史直出版用 `max`（丰富度 86~196），driver 轮用 `high`（92~191），区间重叠、样本方差大 | 温度/top_p **默认不传**（保留这一改动——它消除了一处口径不一致，两个值实测差异小）；若要继续追，effort=max 值得单独验一轮，但那是另一件事 |
| 同上（次因） | `extra_instruction` 摊薄了单条要求的权重 | 保持任务级可配；同时新增质量分挂钩，让「丰富度」能被量化而不是靠感觉 |
| 年报 r0c3 更好（图表更多、栏目更多） | 不是「思考角度更多」（它的思考只排第 4）。**是产出量**：r0c3 产出 11,187 token，是其他份的 1.45~2.2 倍；思考最多的 r0c0 产出只有 6,037（不是最多也不是最少） | 记录并展示**产出 token / 思考占比**（第 11 条）；产出量作为排序的破平手 |
| 年报 r0c3 更好，但 driver 挑不出它 | 门禁全过 → 分数全同 → best-of-n 没有排序信号 | 新增 `--quality-cmd`，排序键改成**门禁分 → 质量分 → 产出 token**（第 10、11 条） |
| 修复轮产出塌缩、整段在逆向判据正则 | 修复轮拿到的是**整段判据 stdout** | 修复轮改用 `failure_brief()`，只给「哪几条没过」（末尾真正的失败原因仍保留）；提示里明确禁止写特例/硬编码 |
| 早停只数「门禁通过」 | 门禁严的题上，早停等于「必须门禁也过」 | 新增 `--early-stop-quality`，质量达标也算一次早停计数 |

**没有归因到 driver 的部分**（也一并记下来，免得下次重复查）：
思考强度、提示词措辞、Plan/结构化输出，都不是 Mario 变差的原因；
年报 r0c3 更好也不是因为「思考角度更多」。

**「想得多 → 做得多 → 效果好」这条链，数据上不成立**（第 11 节有相关系数）：
产出量与产物大小的相关性年报 +0.989 / Mario +1.000，
思考量却只有 +0.111 / +0.179；与效果的相关性，产出量（+0.735 / +0.664）
也明显高于思考量（+0.017 / +0.370）。所以 driver 拿**产出量**而不是思考量当破平手。

改动都带回归用例（`test_guards.py` 新增 12 组用例：温度默认不传、质量分解析、
质量分不改判分、质量命令占位符、排序键、产出量破平手、失败摘要裁剪、
失败摘要保留末尾原因（中英文）、思考产出拆分、质量早停、续跑参数比对 2 组；
`test_repo_mode.py` 新增 repo 模式质量分目录），
`--selftest`、`test_guards.py`、`test_repo_mode.py` 全部照旧通过（38 组 / 77 项断言）。

**真机验证已做**（2026-12-12，详见
[`docs/results/DRIVER-OPT-VERIFY.md`](docs/results/DRIVER-OPT-VERIFY.md)）：
Qwen4 与 FN 各跑一轮新 driver，温度默认不传 + 质量分外挂。
Qwen4 轮 3 候选全过门禁；FN 轮丰富度 99–186（历史 FN driver 轮中位 92），
但 4 份全挂门禁——查下来是**判据盲区**（`LEVEL_NAMES` 命名不被静态判据的
关卡正则认出来，假失败），不是模型缺陷。温度假设被六组对比推翻，
effort 档位也不是干净因果（样本方差大）。

跑新一轮需要独占 GPU（引擎 + 真浏览器判据同时占资源）。

---

## 实测结果

- [`docs/results/FN-DRIVER2.md`](docs/results/FN-DRIVER2.md) —— Flash-Next 新参数那一轮
  （`--early-stop 2` + `extra_instruction` + `--repair-always`）的同口径对比。
  判据这轮改了两版（v1→v2→v3），报告里三张表都留着，没有偷换口径；
  早停那轮**没有触发**，报告里写明了为什么、也写清了它管不到修复轮。
- [`docs/results/QWEN4-DRIVER2.md`](docs/results/QWEN4-DRIVER2.md) —— 同一任务、同一组新参数换成
  **Qwen4-35B-A3B** 再跑一轮，与 Flash-Next 同口径对比（判据 v5，24 份产物全部重跑）。
  结论分两层说：严格口径（静态 10 + 机制 4/4 + 可玩）Qwen4 **6/10**、Flash-Next **3/6**；
  但 Flash-Next 掉的 2 份是「出生点被巡逻敌人反复撞死」（世界本身是好的），
  只看世界完整性则是 **5/6 vs 6/10**。Qwen4 掉的 4 份里，3 份是**整关没有地面**
  （`rects` 被丢弃 / `row()` 把数字当空格拼），1 份页面加载即抛异常。
  早停这轮同样**没有触发**。
- [`docs/results/DRIVER-OPT-VERIFY.md`](docs/results/DRIVER-OPT-VERIFY.md) —— 优化后的 driver
  真机验证轮（2026-12-12）：Qwen4 轮 3 候选全过门禁（质量分 94/99/125，早停生效）；
  FN 轮丰富度 99–186（历史 FN driver 轮中位 92）但 4 份全挂门禁——**判据盲区**
  （`LEVEL_NAMES` 命名不被静态关卡正则认出来）导致的假失败，不是模型缺陷。
  温度假设被六组丰富度对比推翻；验证中还抓到并修了续跑提示只比 params 就声称
  「可以复用」的 bug。

---

## 平台与后端兼容

driver 只用 Python 标准库，没有编译依赖，x86_64 和 ARM 都能直接跑。
跑测试依赖的是 `test_cmd`，不是 driver 本身。

### 跨平台

- `test_cmd` 里用 `{python}` 占位符，driver 会展开成当前解释器的绝对路径（已加引号时不重复加）。
- 仓库副本复制后会自动把只读文件改成可写（CI 检出的仓库常见），符号链接跳过。
- 候选目录在复用 `--out` 时会先清空，避免上一轮的残留文件污染新候选的测试。

### 服务端形状

| 形状 | 特点 | 结果 |
|---|---|---|
| basalt | `content` 与 `reasoning_content` 分离 | 真机实测正常 |
| lmstudio | 思考写进 `content` 的 `<think>` 里，不返回 `reasoning_content` | mock 验证正常 |
| strict | 只认 OpenAI 基础字段，未知字段直接 400 | 自动摘掉 `reasoning_effort` / `seed` 重试后正常 |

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

### 自己写判据时踩过的坑（实测 19 个）

每一次假失败都会直接让早停与修复轮整轮落空，所以判据每改一版都必须**全批次重判**。
前 3 个是 Flash-Next 那轮暴露的，后 14 个是 Qwen4-35B 那轮逐份核查出来的，
最后 2 个是 2026-12-12 补验证时抓到的。其中 18 个是「模型没问题、判据判失败」，
第 19 个方向相反，是判据**误放行**（假通过）。

1. **标题/选关状态名单漏词**：产物开机停在 `LEVEL_SELECT` / `SELECT`，判据以为已经在游戏里，
   不按开始键 → 机制全判 0/3。
2. **菜单只认数字键或鼠标**：Enter/Space 无效（屏幕自己写着「按 1/2/3 开始」），探针进不去。
3. **金币存在字符瓦片网格里**（`grid[y][x] === 'o'`，没有金币数组也没有数值常量），按数组找金币的判据
   永远报「找不到金币」。
4. **终点命名不固定**：`levelDef.goal` / `cur.goal` / 顶层 `flag` / `level.flagCol`，固定名单点不中。
5. **终点形状不固定**：像素对象、瓦片对象、`{c,r}` 瓦片列/行键、纯数字列，还有**只有 x 没有 y**
   （判定用一根贯穿的旗杆）。
6. **像素 vs 瓦片歧义**：同一形状两种解释在实测里都出现过，猜错就是假失败 → 两种都要试。
7. **金币列表是顶层裸变量**，而且 `coins` 可能是计数器、列表叫 `coinsArr`（r1c3）——
   只能按「数组 + 坐标形状」判定，不能按名字。
8. **金币坐标是中心点 `cx/cy`，或者是瓦片单位**（拾取判定写的是 `c.x*T+3`）。
9. **敌人列表的兜底逻辑选中了关卡的出生表**（`{t:'walk',x:20,y:13}`，没有 w/h），
   于是给出生表打标记、把玩家传送到瓦片坐标 → 踩踏永远不发生。
10. **敌人死亡用字符串状态**（`e.state = 'squash' → 'dead'`），既没有布尔标记也不会从列表里移除，
    「踩死了没有」的判定两种都不认。
11. **菜单是两级**（标题页点 START GAME → 选关页再点「1 - GREEN PLAINS」），
    或者只有「第 1 关 · 草原」这种按钮、完全没有键盘开始键。
12. **开局有 2~3 秒关卡横幅，期间模拟是冻结的**（只倒计时，不更新玩家/敌人/金币）——
    点完「开始」立刻动手，踩踏、金币、终点全判失败。
13. **金币在二维数值网格里**（`level.grid[ty][tx] === T.COIN`），只认扁平 `tiles` 数组的发现逻辑看不见。
14. **插桩点选错**：脚本里第一个 `(function…){` 可能是 `setTimeout(function(f,i){` 这种回调，
    作用域逃逸被插进回调里、加载完根本不存在 → 探针把所有变量读成 undefined，
    三个用例全判「找不到」，而判据自己看不出是插桩失败。必须**多个候选 + 加载后实测能不能读到作用域**。
15. **重开测试点到了包着按钮的 `<div class="btns">`**（它没有 onclick，点了没反应）→ 重开被误判失败。
16. **静态判据按名字点名**：关卡数组叫 `LEVELDEFS`、敌人种类写在关卡的 `enemies:[...]` 里（不是全局常量表）、
    跳跃缓冲叫 `jbuf` —— 名字对不上就判「没做」，而产物其实做了。顺带：关卡数必须按**顶层逗号**数，
    原来数所有 `{` 会把嵌套结构算进去（虚高到 63）。
17. **一条用例里的多次尝试共用一张页**：终点的「瓦片 / 像素」两种解释轮流试时，猜错的那次会在
    3 秒轮询里把玩家反复放到错误位置（掉出世界 / 撞敌人），三条命耗尽后页面进 `gameover`，
    排在其后的正确解释读到 `before.state='gameover'` 就成了假失败（实测一份产物因此从 3/3 退到 2/1）。
    **每次尝试都要开新页。**
18. **关卡集合的数组名清单太窄**：只认 `levels / LEVELS / LEVEL_DEFS / LEVEL_LIST / WORLDS / STAGES / MAPS`，
    叫 `LEVEL_NAMES` / `LEVEL_SPECS` / `LEVEL_INFO` / `LEVEL_BUILDERS` 的一律数成 0 关
    （2026-12-12：FN 验证轮 4 份 + deepseek 2 份 + inkling2 1 份，共 7 份）。现在改成一份受控的「关卡集合名词」清单
    （defs/built/list/names/titles/data/specs/info/configs/layouts/maps/tables/builders/entries，
    复合名忽略大小写），**故意不收 rows/tiles/blocks/platforms** —— 那是当前关卡的图块数组，数了会虚高。
19. **兜底把已经数到的数组抬成 3 关**（这条是**假通过**，方向相反）：`.length` 与 `level++` 这类兜底
    原来无条件 `best = max(best, 3)`，一个只有 2 关的数组会被抬成 3 关直接放行。
    改成「数到数组字面量就不再兜底」——**兜底只该在没有任何可数证据时生效**。

**2026-12-12 已定位、但这一轮没改的两个静态盲区**（下一轮修，改完照样要全批次重判）：

- `<` 型计数器把「可以推进到 index N」数成 N 关：FN driver2 r0c0 用的是
  `if(levelIndex < 2) loadLevel(levelIndex + 1)`，实际有 0/1/2 三关（`buildLevel(n)` 按 n 分三种宽度、
  关卡名三个），被判成 2 关 → **仍是假失败**。
- 关卡名数组用通用名：同一份的关卡名是 `const names = ["Green Hills", "Crystal Caves", "Sky Castle"]`，
  不带 `level` 前缀，受控清单抓不到。

**2026-12-12 这轮新观察到、还没归因完的四例**（没改判据，先记着，下次要查清是盲区还是产物真缺陷）：

- 开局即报错：三条机制用例全挂且各带 4 个 page error，状态一直卡在 `title`
  （不碰输入的 `survive` 用例反而 0 报错）→ **疑似产物真缺陷**，得先抓报错原文（FN 验证轮 r0c0）。
- 终点判据只认分数变化：产物到达旗杆后状态已经 `playing → levelClear`、`level 0 → 1`，但没加分 → 判 FAIL
  （FN 验证轮 r0c3；这题本身没要求过关加分）。
- 探针找不到结构：报 `no enemy list found` / `no coin list found (counter only)` / `no goal found`，
  而游戏确实在跑（`survive` 通过、state `playing`）→ 更像发现逻辑的盲区（FN r0c1）。
- 插桩失败会被当成产物失败：`mech.json` 里只有 `"aborted": "instrumentation"`、用例一条都没跑
  （FN r0c2）。**判据输出必须把「插桩没跑起来」和「用例失败」分开报**，否则又是一整轮假失败。

另外三条工程教训：

- 浏览器判据的 `page.evaluate` / 键盘输入**默认没有超时**，游戏自己的死循环会把整批判据挂住。
  每个调用都要设上限，并配一个整份产物的看门狗。
- 「画面签名变了就算在玩」太松——菜单里一个闪烁光标就能骗过；改成量像素变化比例
  （实测卡菜单约 1.3%，真实游玩 2%–100%，阈值取 2% 时余量偏窄）。
- 「先等模拟跑起来再动手」听起来稳妥，实测**会把玩家等死**（开场横幅期间敌人照走，
  干等几秒主角就被撞死，原本能过的用例因此回归）。正确做法是**边重新放置边轮询效果**：
  冻结期间反复把玩家放到目标位置，模拟一解冻下一帧就会触发判定。

### 判据也会**假通过**（比假失败更危险）

上面 18 条是「模型没问题、判据判失败」（第 19 条已经是反方向的假通过）。实测还撞上了更隐蔽的一例：
一份 Qwen4 产物在判据下**三条机制用例全过、机器人也说可玩**，但它的关卡**一块地面都没有**——
关卡构造函数 `R(x,y,w,h,ch)` 返回的是逐格对象 `{x,y,ch}`（没有 `w/h`），而 `loadLevel` 按矩形遍历
（`r.y + r.h` → NaN），于是 `rects` 里的地面整块被丢掉，只剩 `tiles` 里的砖块和金币，
主角出生就掉出世界、反复死亡直到 game over。

**为什么判据没抓到**：踩踏 / 金币 / 终点三条用例都是「把玩家**传送**到目标位置」，
传送不依赖地面，所以没有地面的世界照样全过；机器人试玩只看画面在动，掉下去画面也在动。

**修法**：加一条不碰任何输入的用例（`survive`）——开局 5 秒内只要出现
「玩家掉到可见世界以下（y > 画布高）/ 状态进了 game over / 5 秒内连掉两条命 / 持续下坠 1.5 秒」
任一情况就判失败。注意**被敌人撞掉一条命不算**：实测有产物开局几秒就会被走过来的敌人撞一下，
但它有地面、世界是好的，这条必须放过，否则就换成新的假失败了。
教训是：**凡是靠「摆好玩家再验证」的用例，都必须配一条「什么都不做、只看它自己能不能活」的用例**；
另外判据的空值陷阱也要小心（`tileCoins` 是空数组时，`h.tileCoins || h.tileCoin` 会把空数组当成有候选）。

`examples/task_real_repo*.json` 里的 `repo` 是相对路径（`./demo-repo`），在仓库根目录下运行即可。

---

## 许可证

[MIT](LICENSE) © Jim
