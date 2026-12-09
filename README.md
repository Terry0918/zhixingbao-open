# 执行宝 zhixingbao-open

**把一家企业的公开工商与司法信息，变成执行案件可以直接用的财产线索清单和下一步动作。**

[English](README.en.md) | 许可证 MIT

执行案件最难的从来不是写申请书，是**找到能执行的钱在哪**。这套东西把找财产这件事拆成四轮递进、六维度穷尽、七类方法分层，每一轮都有明确产出、明确依据、明确的"这一步没做到什么"。

仓库里有两样东西：

1. **执行宝 H5**（`app/`）：FastAPI 后端 + 纯静态前端，不用构建。查询主体 → 出报告 → 出执行中心分析。
2. **背调 Skill**（`skills/zhixingbao-backcheck/`）：纯标准库脚本，任何 Agent 都能接。让用户自己把企查查 MCP 或鲸海 REST 的凭证接进来。

另有一份方法论还原文档（`docs/案件流程设计与MCP连接还原.md`），把整套设计写清楚了，包括踩过的坑。

---

## 这套方法怎么找财产

| 轮次 | 手段 | 成本 | 时间 | 成功率 |
|:--|:--|:--|:--|:--|
| 第 1 轮 | 全网公开线索查询 | 0 元 | 2 小时 | 60% |
| 第 2 轮 | 法院卷宗挖掘 | 调卷费 | 1-3 天 | 70% |
| 第 3 轮 | 律师调查令 | 0 元 | 2-4 周 | 85% |
| 第 4 轮 | 拒执罪刑事控告 | 0 元 | 1-2 月 | 50-80% |

第 1 轮覆盖 9 种公开渠道（裁判文书网、失信网、限高网、拍卖网、工商档案、元典 API、聚法 API、企查查 API、新闻搜索）；财产类型覆盖 6 大维度 48 项；调查方法覆盖 75 种（A 主动查 / B 被动等 / C 深挖 / D 公开信息 / E 部门联动 / F 线下 / G 创新）。

**仓库是脱敏版。** 所有当事人姓名、企业名称、案号、身份证、手机号都换成了占位符；方法论、结构、字段、接口参数一字未改。

---

## 快速开始

### 方式一 · 只用背调脚本（零依赖，先跑这个）

```bash
git clone https://github.com/Terry0918/zhixingbao-open.git
cd zhixingbao-open

# 用仓库里的合成演示缓存跑一遍，先看输出长什么样
python skills/zhixingbao-backcheck/scripts/backcheck.py \
    --name "示例印花材料有限公司" \
    --uscc 91440300MA5EXAMPL2 \
    --cache examples/sample_cache.json \
    --out ./out
```

打开 `out/backcheck_示例印花材料有限公司.md`。

Python 3.9+，不需要 `pip install` 任何东西。

### 方式二 · 起完整服务

```bash
cp .env.example .env      # 填自己的凭证（不填也能跑，只是没有外部数据）
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

打开 http://127.0.0.1:8000

或者用 Docker：

```bash
docker compose up -d
curl http://127.0.0.1:8000/health
```

### 方式三 · 接自己的数据源

编辑 `.env`：

```ini
# 鲸海 REST（工商 + 司法 + 失信 + 限高 + 抵押 + 股东 + 主要人员 + 开庭）
JINGXIAN_APP_ID=你的AppId
JINGXIAN_API_SECRET=你的ApiKey

# 企查查 MCP SSE（企业信息 + 主要人员）
QCC_TOKEN=你的BearerToken
```

```bash
python skills/zhixingbao-backcheck/scripts/backcheck.py \
    --name "某某科技有限公司" \
    --uscc 91440300MA5EXAMPL1 \
    --live \
    --out ./out \
    --ledger ./out/ledger.jsonl \
    --actor "你的名字" \
    --purpose "申请执行人代理人"
```

接入细节、请求头、字段含义、坑，全在 `skills/zhixingbao-backcheck/references/接入配置.md`。

---

## 目录

    app/                     执行宝 H5：FastAPI 后端 + 静态前端
      api_report.py          报告生成（背调 → 财产线索 → 执行中心分析）
      api_free.py            免费主体确认入口
      api_admin.py           律师后台
      billing_orchestrator.py 六道闸门
      external_api_ledger.py  不可变调取台账
      mcp_clients.py         企查查 MCP SSE + 鲸海 REST 客户端
      provider_gateway.py    供应商路由与预算
      report_html.py         报告 HTML 渲染
      report_pdf.py          报告 PDF 渲染
      static/                前端页面（无构建步骤）
      data/                  运行数据（仓库里只有合成 demo）
    config/
      API_COST_POLICY_v1.yaml  服务端强制策略，deny_by_default
      datasets.yaml            标准数据集与条件数据集白名单
    docs/
      案件流程设计与MCP连接还原.md
      执行中心分析说明.md
    skills/zhixingbao-backcheck/
      SKILL.md
      scripts/backcheck.py    纯标准库背调脚本
      references/             接入配置 / 财产线索方法库 / 报告模板
    scripts/pii_guard.py     公开前敏感信息扫描器（CI 跑）
    examples/sample_cache.json  合成演示缓存

---

## 六道闸门

策略文件 `config/API_COST_POLICY_v1.yaml` 是服务端强制的，不是提示词。

| 闸门 | 作用 |
|:--|:--|
| gate1_auth | 鉴权 |
| gate2_payment | 支付校验 |
| gate3_subject | 主体锁定（企业要全称 + 18 位 USCC，自然人要姓名 + 关联企业 + 该企业 USCC） |
| gate4_tier_allowlist | 套餐档位的数据集白名单 |
| gate5_cache_and_idempotency | 缓存优先，90 天内不重复付费 |
| gate6_budget | 每次用户动作最多 10 次真实调取 |

几个关键设计：

- `mode: deny_by_default`，策略文件缺失时**拒绝**，不是放行。
- `agent_direct_provider_access: false`、`h5_direct_provider_access: false`，Agent 和前端都不许直连供应商，必须过网关。
- `automatic_retry: 0`，不自动重试，避免重复烧钱。
- 台账 append-only，原始记录永不修改，纠错只能新增 `event_type=adjustment` 行。
- `subject_lock.forbid_fuzzy_paid_search: true`，**不允许用近似公司名绕过主体校验**。查不到就回去取准确 USCC。

---

## 报告说清楚边界

每份背调报告最后一节固定是"这次没做到什么"，示例：

- 本轮只覆盖公开渠道，不等于被执行人全部财产。
- 银行流水、不动产登记档案、车辆登记档案、保险保单、证券持仓需要律师调查令或律师函，脚本不覆盖。
- 失信 / 限高 / 抵押是登记口径，登记滞后与注销都会造成遗漏，每条要回原件核对。
- 股权结构来自公开登记，实控人判定规则是"董事长 + 持股比例最大"，有代持就不成立。
- 本工具出的是线索和动作，不是法律意见。

**把"没查到的"说成"没有"，是执行案件里最贵的错。** 所以这一节不允许删。

---

## 贡献

先读 [CONTRIBUTING.md](CONTRIBUTING.md) 和 [发布检查清单.md](发布检查清单.md)。

提交前跑：

```bash
python scripts/pii_guard.py .        # 必须 PII GUARD PASS
python -m compileall -q app
```

**当事人数据、凭证、缓存文件进仓库，PR 直接被拒。** 脱敏不是删字段，是把字段的值换成占位符——删字段下游代码会以为这字段不存在。

CI 会自动跑扫描，有命中就红。

---

## 声明

- 本仓库是**脱敏版**，不含任何真实当事人数据。真实数据留在作者本地。
- 外部数据源的可用性、价格、接口参数由各自供应商决定，本仓库不保证。
- 本工具输出的是线索和动作清单，不构成法律意见。
- 使用第三方数据源请遵守其服务条款与数据合规要求。

MIT 协议，版权归黄泰瑜 (Terry0918) 所有。

