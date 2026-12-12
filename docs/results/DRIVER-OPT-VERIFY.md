# Driver 优化验证轮（2026-12-12）

对「两轮人工 review 反馈 → driver 优化」（温度默认不传、`--quality-cmd`、产出量破平手、
`failure_brief` 裁剪、质量早停）的真机验证。判据：Mario 场景，真浏览器门禁 + 丰富度质量分。

## 一、Mario 验证轮（Qwen4-35B-A3B，0.7.2 引擎，512k 配置）

参数：`n=4 / rounds=1 / repair-top=0 / effort=high / max-tokens=128000 /
concurrency=2 / early-stop=2 / repair-always / 温度【不传】 / quality-cmd=丰富度外挂`

```
候选     分数      质量分   结果    产出tok    思考占比
r0c2   1001.000   125     PASS    13821      84%
r0c0   1001.000    99     PASS     7857      69%
r0c1   1001.000    94     PASS    13096      80%
```

- 3 份全过门禁；早停在 r0c2 后 r0c3 未生成（省一份，~44k token）。
- 质量分排序生效：r0c2（丰富度 125）被选为最佳。
- 丰富度中位 99，与历史 driver 轮（温度 0.8，中位 109）差异很小。

## 二、丰富度六组对比（统一渲染后指标）

| 组 | 温度 | effort | 丰富度中位 | 最大 |
|---|---|---|---|---|
| A 新 driver 轮（Qwen4） | 服务端 1.0 | high | 99 | 125 |
| B Qwen4 历史 driver 轮 | 0.8 | high | 109 | 191 |
| C FN 历史 driver 轮 | 0.8 | high | 92 | 92 |
| D 历史 qwen4 直出 | 服务端 1.0 | **max** | 86 | 86 |
| E 历史 nvfp4 直出 | 服务端 1.0 | **max** | 196 | 196 |
| F FN 六场景 S4 直出 | 服务端 1.0 | **max** | 148 | 148 |

**温度假设被推翻**：A（不传）vs B（0.8）只差 10 分，不是主因。
effort 档位也不是干净因果：历史 max 档 86–196，本轮 high 档打出 99–186，区间重叠。
**结论：样本方差大，别过度归因。之前 README 写的「主因是温度」已更正。**

## 三、FN 验证轮（fn-nvfp4-512k，DQ6_K 包，0.7.2 引擎）

```
候选     分数      质量分   结果    产出tok    思考占比
r0c0   -0.001    186     FAIL    19853      74%
r0c1   -0.001    113     FAIL    18363      75%
r0c2   -0.001    100     FAIL    20093      72%
r0c3   -0.001     99     FAIL    19205      80%
```

- 丰富度 99–186，中位 ~106，**明显高于 FN 历史 driver 轮（中位 92，最大 92）**；
  最好那份（186）接近历史「画面更好」的直出版（196）。
- 4 份全挂门禁——**当时归因为判据盲区，2026-12-12 补验证后结论要修正**：
  静态盲区属实且已修（关卡数组名清单太窄，见第七节），修完 4 份静态都是 10/10；
  但**完整门禁仍然挂**，挂在机制判据那一步，逐份归因不同：
  - r0c0：三条用例全挂且各带 4 个 page error，状态一直卡在 `title` → **疑似产物真缺陷**（待抓报错原文）
  - r0c1：探针报 `no enemy list found` / `no coin list found (counter only)` / `no goal found`，
    但游戏确实在跑（`survive` 通过、state `playing`）→ **疑似探针发现逻辑的盲区**
  - r0c2：`mech.json` 里是 `"aborted": "instrumentation"`，用例根本没跑 → **插桩失败**，不是产物问题
  - r0c3：踩踏、金币都过；终点判 FAIL，但明细里状态已经 `playing → levelClear`、`level 0 → 1`
    → **疑似终点判据只认分数变化**（这题没要求过关加分）
  所以「这轮门禁结果不能当作新 driver 更差的证据」这句仍然成立，但理由从「全是盲区」
  改成「静态盲区已修；机制判据这一层还有 3 类问题没归因完，另外 r0c0 疑似产物真缺陷」。
- 质量分排序按设计工作：门禁全挂（分数同为 -0.001）时，质量分最高的 r0c0 排第一。

## 四、验证中抓到的两个问题（已修）

1. **续跑提示撒谎（代码 bug）**：提示只比对 `params` 就说「可以复用」，但复用取决于
   完整指纹（题面+指令+参数+seed）。FN 轮续跑正是 params 一致、instruction 不同，
   实际全部重新生成，白烧一轮（~170k token）。已改成用 `load_record` 真实判定，
   逐条列出复用/重生成；守卫回归补了用例。
2. **操作错误**：`task_mario_fn_verify.json` 的 extra_instruction 手打串了与
   `examples/task_mario_rich.json` 的原文 => 指纹对不上 => 续跑全部重生成。
   已改回逐字一致。

## 五、参数集建议（基于两轮验证）

- **温度**：默认不传保留（消除口径不一致；实测差异小）。
- **effort**：本轮数据不支持「high→max 一定更丰富」——high 轮也打出 186。
  若追求最丰富产物，max 档的历史证据更强（86–196 全覆盖），但成本高（max 档
  思考预算 96k vs high 档更少）。**建议保持任务级可选，不改默认**。
- **质量分外挂**：验证有效（排序信号真实工作），Mario/年报都该带。
- **早停**：验证生效（Qwen4 轮省一份；FN 轮因门禁盲区全部挂掉，早停计数
  仍按质量分工作——注意门禁盲区会放大「全挂」表象）。

## 六、未验证

- 「温度不传」对年报类任务的影响（只验了 Mario）—— 2026-12-12 用户选择留到下次，仍未验。
- effort 档位与丰富度的因果（样本小、方差大，本轮不能下结论）。
- 修复轮（`failure_brief` 裁剪）本轮 `--repair-top 0` 未触发，未真实验证；
  0.7.3 那轮 3 份全过门禁、同样没有失败候选可修，**仍未触发**（用户选择留到下次）。
- 0.7.3 只在 Qwen4 + Mario 上验过一轮；年报与 FN 都没在 0.7.3 上跑。
- FN 验证轮 4 份的机制判据失败只做了初步归因（见第三节与第七节）：r0c0 的 page error 原文没抓，
  r0c1 / r0c3 是不是探针盲区没改判据去证实，r0c2 的插桩失败也没查为什么。
- `docs/RUNTIME-CAPABILITIES.md` 第 11 条相关系数表的 **Mario 那列没能复现**（见 7.4）。

## 七、2026-12-12 补验证（Basalt 0.7.3）

### 7.1 more-samplers 反馈：属实，与升级无关

工作副本 `E:\basalt\basalt-driver\examples\basalt_config.json` 里 `server.more-samplers` 写的是布尔 `true`。
`--more-samplers` 是**带值选项**（合法值 `on` / `off`），所以 0.7.2 与 0.7.3 都在解析配置阶段就拒绝启动，
报错原文两版逐字相同、退出码都是 2：

```
[server] error: --config: server.more-samplers: expected a string or number, not True
```

（`serve/config.py` 对非开关选项显式拒绝 bool。）改成 `"on"` 后正常启动，而且 flag 真的生效：
带 `typical` / `dynatemp_range` 的请求返回 200；把配置改成 `"off"` 重启后，同一个请求变成
400 `typical: start the server with --more-samplers on`，不带这些键的请求照常 200。

**对 driver 的影响**：`best_of_n.py` 不发 `dynatemp / typical / top_a / xtc / tfs / smoothing_factor`
里任何一个键（已 grep 确认），所以这个开关只决定**引擎能不能起来**，不影响 driver 的采样行为。
仓库的 `examples/basalt_config.json` 没有这个键、不受影响；出问题的是工作副本，已改成 `"on"`，
它那份 README 里「`more-samplers: true`」的说明也一并改了。

### 7.2 0.7.3 上的 driver 验证轮（Qwen4-35B-A3B）

参数与第一节那轮完全一致（n=4 / rounds=1 / repair-top=0 / effort=high / max-tokens=128000 /
concurrency=2 / early-stop=2 / repair-always / 温度不传 / quality-cmd=丰富度外挂），只把引擎换成 0.7.3：

```
候选     分数      质量分   结果    产出tok    思考占比
r0c2   1001.000   125     PASS    13821      84%
r0c0   1001.000    99     PASS     7857      69%
r0c1   1001.000    94     PASS    13096      80%
```

3 份全过门禁，早停在 r0c1 后 r0c3 未生成。**质量分与产出 token 和 0.7.2 那轮逐项相同**
（125/99/94、13821/7857/13096）—— 同 seed 同参数下 0.7.3 的采样结果与 0.7.2 一致，
driver 的采样 → 门禁 → 质量分 → 排序 → 早停 → 报告全链路正常。
`--repair-always` 这轮没有失败候选可修，所以修复轮仍未被真机触发。

### 7.3 判据补盲区 + 全量静态复判

`check_mario_html.py` 的 `levels_count()` 原来只认 `levels/LEVELS/LEVEL_DEFS/LEVEL_LIST/WORLDS/STAGES/MAPS`，
关卡集合叫 `LEVEL_NAMES` / `LEVEL_SPECS` / `LEVEL_INFO` / `LEVEL_BUILDERS` 的一律数成 0 关。
现在改成一份受控的「关卡集合名词」清单（defs/built/list/names/titles/data/specs/info/configs/
layouts/maps/tables/builders/entries，复合名忽略大小写；故意不收 rows/tiles/blocks/platforms，
那是当前关卡的图块数组），并堵了一个**假通过**口子：原来 `.length` 与自增兜底会无条件把关卡数抬到 3，
现在只要数到了数组字面量就不再兜底（2 关不能被抬成 3）。

旧判据 vs 新判据对 **72 个产物**做全量静态复判（`E:\basalt\deploy\_scratch\sweep_levels_result.json`），
**8 个产物结论变化，没有一个被判得更差**：

| 产物 | levels | 静态通过 |
|---|---|---|
| mario-fn-verify r0c0–r0c3 | 0 → 3 | 9/10 → 10/10 |
| fixed-games deepseek mario | 0 → 3 | 9/10 → 10/10 |
| mario-compare deepseek max128k | 0 → 3 | 9/10 → 10/10 |
| inkling2 1m-spec0（2026-11-25） | 0 → 3 | 8/10 → 9/10 |
| mario-fn-driver2 r0c0 | 0 → 2 | 9/10 不变（**仍是假失败**，见下） |

其中 mario-fn-driver2 r0c0 要单独说：它被新判据数成 2 关，但读代码是 **3 关** ——
`buildLevel(n)` 按 n=0/1/2 分三种宽度、关卡名 `["Green Hills", "Crystal Caves", "Sky Castle"]` 三个、
推进条件是 `if(levelIndex < 2) loadLevel(levelIndex + 1)`（可以推进到 index 2）。
所以「`< N` 型计数器数成 N 关」是 off-by-one，再加上关卡名数组用了通用名 `names`（不在受控清单里），
**这一份这一轮没修好，仍是假失败**，下一轮要修。

对静态结论变了的 7 个产物重跑完整门禁（在临时目录里跑，没覆盖原目录的旧结果）：
**deepseek 两份现在完整通过**；inkling2 那份仍挂在第 7 条（真缺生命/结束/重开，不是盲区）；
FN 4 份静态过了但机制判据仍挂，逐份归因见第三节。

### 7.4 Mario 那列相关系数没能复现

年报那列用 `runs/sales-qwen4/rejudge.json` 逐条复算完全吻合（+0.989 / +0.110 / +0.735 / +0.017 / −0.077）。
Mario 那列（`docs/RUNTIME-CAPABILITIES.md` 第 11 条）**没能复现**：只有「产出量~产物大小 +1.000」对得上；
按首轮产物 +「静态通过数 + 机制通过数」算，产出量~效果是 **−0.692**（表里写 +0.664，符号相反）。
其它口径与细节见 `docs/RUNTIME-CAPABILITIES.md` 第 11 条的复算说明。**别单独拿 Mario 那半边当「产出量能预测效果」的依据**；
产出量在排序里仍然只做破平手，不受这一条影响。

## 八、2026-12-13 补修两处静态盲区 + 全量重判

第七节末尾记的两处「已定位、没改」的静态盲区，这一轮修了。判据脚本在本机
（`E:\basalt\deploy\check_mario_html.py`，不随仓库分发），改前先留档
`check_mario_html.py.pre-offbyone-20261212`。

### 8.1 改了什么

| 盲区 | 修法 |
|---|---|
| `if (V < N)` 把「能推进到 index N」数成 N 关 | 分支里**真的去加载下一关**（`loadLevel(V+1)` / `startLevel(V+1)`）时，关卡编号能到 N → 实际 **N+1 关**；只有比较、没有推进动作的不动 |
| 关卡名数组叫通用名 `names`（不带 level 前缀，受控清单抓不到） | 通用名数组要同时满足三条才当关卡数：① 元素全是字符串字面量；② 元素像标题（多数以大写 / 数字开头，敌人名一般全小写）；③ 在关卡上下文里（函数体里有关卡计数器，或数组用关卡计数器索引）。受控清单本身**不收 `names`** |

先跑了 9 条正反例单元自检（`E:\basalt\deploy\_scratch\test_new_level_rules.py`）：
正例（推进下一关、`++` 写法、关卡名数组在关卡上下文里、顶层数组 + 关卡计数器索引、数字开头的关卡名）全部生效；
反例（只有比较没有推进、比较的是别的变量、通用名数组装的是全小写敌人名、通用名数组不在关卡上下文里）全部不生效。

### 8.2 全量静态重判（73 个产物，三版对照）

| 产物 | 补关卡集合名词之前 | 上一轮 | 本轮 |
|---|---|---|---|
| `runs/mario-fn-driver2/r0c0` | 9/10（levels 0） | 9/10（levels 2） | **10/10（levels 3）** |
| `runs/mario-fn-verify/r0c0–r0c3` | 9/10（levels 0） | 10/10（levels 3） | 10/10（levels 3） |
| `fixed-games-max128k/deepseek-v4.1-flash-mario.html` | 9/10（levels 0） | 10/10（levels 3） | 10/10（levels 3） |
| `mario-compare/…-deepseek-v4.1-flash.html` | 9/10（levels 0） | 10/10（levels 3） | 10/10（levels 3） |
| `mario-compare/…-inkling2-nvfp4-1m-spec0.html` | 8/10（levels 0） | 9/10（levels 3） | 9/10（levels 3） |

**本轮（上一轮 → 本轮）只有 1 个产物变化**：`mario-fn-driver2` 的 r0c0，levels 2 → 3、9/10 → 10/10。
**没有一个产物被判得更差**（0 个 levels 下降、0 个 passed 下降）。
这一轮的产物数是 73（上一轮 72 —— 多了 `mario-fn-driver2` 那份）。

读代码确认过 FN driver2 r0c0 确实是三关，不是判据抬上去的：
`buildLevel(n)` 里 `n === 0 ? 160 : n === 1 ? 180 : 200` 三种宽度、
关卡名数组 `["Green Hills","Crystal Caves","Sky Castle"]`、
推进条件 `if(levelIndex < 2) loadLevel(levelIndex + 1)`（编号 0/1/2）。

### 8.3 完整门禁重跑（静态结论变了的那一份）

在临时目录里跑，没覆盖原目录的旧结果（`E:\basalt\deploy\_scratch\rejudge-20261213\`）：

```
静态 10/10（levels 3）
STOMP   : PASS  enemy #0 (offset -6): dead, score 0 -> 300, alive enemies 8 -> 7   page errors 0
COIN    : PASS  score 0 -> 100, coins 0 -> 1, list 45 -> 45                        page errors 0
GOAL    : PASS  numtile offset(0,0): score 0 -> 2300, state 'playing' -> 'transition' page errors 0
SURVIVE : PASS  alive for 5s: state 'playing', lives 3 -> 3, y 225.35, canvas 256
MECHANICS: 4 passed, 0 failed
机器人：STARTED true / ADVANCED true（162 色、像素变化 100%）/ PLAYABLE true / 致命错 0
ALL CHECKS PASSED
```

**FN driver2 的 r0c0 这份现在是完整通过的**（静态 10 + 机制 4/4 + 可玩）——
它此前挂在「关卡数」这一条上，是判据问题，不是产物缺陷。

### 8.4 这次没做的

同一份产物里还有两个同向信号：`levelIndex = (levelIndex + 1) % 3`（取模 = 3 关）、
`buildLevel(n)` 的三个 `n ===` 分支。两条都比现在的规则更硬，但会影响到更多产物，
超出「修两处盲区」的范围，留到下一轮单独做（做了照样要全批次重判）。

**这一轮只改了静态判据**：机制 / 机器人 / 重开三段判据（`mario-mechanics-generic.js`、
`mario_botplay.js`、`mario_restart_test.js`）没动，所以其余产物的门禁结论沿用上一轮。
