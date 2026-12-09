---
name: zhixingbao-backcheck
title: 执行宝背调
description: 企业与被执行人背调 + 执行中心分析。当用户说"背调这家公司""查一下这家企业的司法风险""被执行人有什么财产线索""做执行案件线索筛查""帮我查这家公司的股东和失信记录""zhixingbao backcheck"时使用。支持从本地缓存离线跑，也支持接入企查查 MCP SSE 与鲸海 REST 做真实调取，输出结构化背调报告与下一步动作清单。
version: 1.0.0
license: MIT
---

# 执行宝背调（zhixingbao-backcheck）

一句话：**把一家企业的公开工商与司法信息，变成执行案件可以直接用的财产线索清单和下一步动作。**

## 什么时候用

- 接执行案件前，先判断这个案子值不值得做（2 小时接案评估里的"线上查"那一步）。
- 已经有判决和卷宗，需要把公开渠道的失信、限高、抵押、股权线索一次性捞齐。
- 需要把背调结果变成下一步动作（先查什么、先调哪张调查令、够不够控告拒执罪）。

## 五步流程

### 第 1 步 · 锁定主体

企业主体必须给到 **全称 + 18 位统一社会信用代码**。脚本会做校验，不满足直接拒绝：

```
企业：全称 ≥ 8 字符 + 含公司/集团/有限等关键词 + 18 位 USCC
自然人：姓名 + 关联企业全称 + 关联企业 USCC
```

**不要用简称，不要用近似公司名绕过。** 主体错了，后面所有线索都错。

### 第 2 步 · 接上你的数据源

三种接法，按手上有什么选：

| 接法 | 条件 | 用途 |
|:--|:--|:--|
| 本地缓存 | 有鲸海或企查查的缓存 JSON | 离线跑，零费用（先做这一步） |
| 鲸海 REST | `.env` 里有 `JINGXIAN_APP_ID` + `JINGXIAN_API_SECRET` | 工商 + 司法 + 失信 + 限高 + 抵押 |
| 企查查 MCP SSE | `.env` 里有 `QCC_TOKEN` | 企业信息 + 主要人员 |

凭证只放 `.env`，**不进代码、不进聊天、不进文档、不进 git**。脚本读不到就退��缓存模式，不会报错退出。

### 第 3 步 · 跑背调

```bash
# 离线读缓存（推荐先跑，不花钱）
python scripts/backcheck.py --name "某某科技有限公司" --cache ./cache.json --out ./out

# 真调鲸海（需要凭证）
python scripts/backcheck.py --name "某某科技有限公司" --uscc 91440300MA5EXAMPL1 --live --out ./out

# 加企查查
python scripts/backcheck.py --name "某某科技有限公司" --uscc 91440300MA5EXAMPL1 --live --qcc --out ./out

# 只看会调什么，不真调
python scripts/backcheck.py --name "某某科技有限公司" --uscc 91440300MA5EXAMPL1 --live --dry-run

# 写台账
python scripts/backcheck.py --name "某某科技有限公司" --cache ./cache.json \
    --out ./out --ledger ./out/ledger.jsonl --actor "张三" --purpose "申请执行人代理人"
```

### 第 4 步 · 读报告

输出两份：

- `backcheck_<主体>.json` —— 结构化，给下游用
- `backcheck_<主体>.md` —— 人读，六节：企业基本信息 / 司法与执行 / 信用惩戒 / 财产线索 / 下一步动作 / 闸门轨迹 / 这次没做到什么

每条线索都带信源标识（`company_detail`、`jh_10035_dishonest_list` 等），方便回源核对。

### 第 5 步 · 转成执行动作

脚本给的下一步动作已经按方法论的调查轮次排好序：

1. 第 1 轮 公开渠道 —— 失信、限高、被执行、终本、立案
2. 第 2 轮 卷宗挖掘 —— 终本裁定、财产查询反馈表、财产申报表、送达地址确认书、判决书
3. 第 3 轮 律师调查令 —— 银行流水、不动产登记档案、车辆登记档案、保险、证券
4. 第 4 轮 拒执罪 —— 有履行能力而拒不履行 + 违反财产报告制度 + 财产转移痕迹

详细方法论见 `references/财产线索方法库.md`。

## 六道闸门（不要绕过）

脚本内建，和执行宝策略文件 `config/API_COST_POLICY_v1.yaml` 一致：

| 闸门 | 做什么 |
|:--|:--|
| gate1_auth | 检查凭证；没有就只允许读缓存 |
| gate2_payment | 付费调取必须先有支付确认（脚本层靠 `--live` 显式开启） |
| gate3_subject | 主体不锁定就不调 |
| gate4_dataset_allowlist | 只允许 subject_base / overview / list 三类，record_detail 禁止前端 |
| gate5_cache_and_idempotency | 缓存优先，90 天内不重复付费 |
| gate6_budget | 每次用户动作最多 10 次真实调取，默认 1 次 |

台账是 append-only JSONL，字段与策略文件 `ledger.required_dimensions` 对齐，原始记录永不修改，纠错只能新增 `event_type=adjustment` 行。

## 输出边界（写报告时要照抄，不要放大）

- 本轮只覆盖公开渠道，不等于被执行人全部财产。
- 银行流水、不动产登记档案、车辆登记档案、保险保单、证券持仓，脚本不覆盖，要靠律师调查令或律师函。
- 失信 / 限高 / 抵押是登记口径，登记滞后与注销都会造成遗漏，每条要回裁判文书网、法院或登记中心核对原件。
- 股权结构来自公开登记，实控人判定规则是"董事长 + 持股比例最大"，有代持就不成立。
- 本工具出的是线索和动作，不是法律意见。

## 参考

- `references/接入配置.md` —— 两种数据源的接法、字段、坑
- `references/财产线索方法库.md` —— 六维度 48 项、75 种方法、4 轮递进
- `references/报告模板.md` —— 背调 JSON 字段说明 + 执行中心分析输出格式

---

MIT 协议。凭证、缓存、当事人数据一律不进仓库。
