# 执行宝 · 案件流程设计与 MCP 连接还原

> 版本 1.0 · 整理日期 2026-12-09
> 来源：本人电脑上的潘家案件卷宗、执行案件知识库读书笔记 v2.0、Wiki 执行知识库 v3.1、执行宝 H5 内测版源码与策略文件。
> 所有数字均标注出处文件，可逐条回源。

## 0. 一句话结论

做执行案件找财产，这套方法论的设计是 **四轮递进 + 六维度穷尽 + 七类方法分层 + 六道成本闸门**：

1. 先用公开渠道把被执行人画像做出来（0 成本，当天）。
2. 再从已有卷宗里把法院没查透的东西挖出来（1-3 天）。
3. 然后用律师调查令把银行流水、不动产档案、车辆档案、保险、证券一次性打穿（2-4 周）。
4. 最后用拒执罪刑事控告逼被执行人谈判（1-2 月）。

执行宝 H5 是这套方法的 **数据入口和报告出口**：外部接口负责把"公开线索"拉成结构化数据，报告模块负责把结构化数据翻译成"财产线索 + 执行中心分析"。执行宝在不在本地跑，不影响找财产的方法；影响的是取数自动化程度。

---

## 1. 案件流程设计全貌

### 1.1 顶层骨架

来源：`Wiki知识库/wiki/execution/pattern/财产深挖4轮递进法.md`

| 轮次 | 手段 | 成本 | 时间 | 成功率 | 适用 |
|:--|:--|:--|:--|:--:|:--|
| 第 1 轮 | 公开渠道 | 0 元 | 2 小时 | 60% | 所有案件 |
| 第 2 轮 | 法院卷宗挖掘 | 调卷费 | 1-3 天 | 70% | 有卷宗的案件 |
| 第 3 轮 | 律师调查令 | 0 元 | 2-4 周 | 85% | 有明确调查方向 |
| 第 4 轮 | 拒执罪刑事控告 | 0 元 | 1-2 月 | 50-80% | 有转移财产证据 |

这个 4 轮结构不是本轮设计，是 2026-07-10 就定下的（出处同上文件 `created: 2026-07-10`）。它解决的问题写得很直白：**法院网络查控只能查到以被执行人名义登记的财产；代持资产、已转移财产、现金、加密货币都不在法院查控范围内**。

### 1.2 第 1 轮 · 全网公开线索查询（D 类 9 种）

这是你问的"全网公开线索查询"那一块，出自 `20260710_执行案件知识库_读书笔记_v2.0.md` 第 01.2 节的 **D 类 · 辅助（公开信息）· 9 种**：

| # | 方法 | 工具 | 难度 |
|:--|:--|:--|:--|
| D1 | 中国裁判文书网 | 联网搜索 | 绿 |
| D2 | 失信被执行人网 | 联网 | 绿 |
| D3 | 限制消费令网 | 联网 | 绿 |
| D4 | 拍卖网（淘宝/京东/公拍） | 联网 | 绿 |
| D5 | 工商档案（企查查/天眼查/启信宝） | 联网 | 绿 |
| D6 | 元典 API（裁判文书+企业+信用） | API Token | 黄 |
| D7 | 聚法 API | API Token | 黄 |
| D8 | 企查查 API | API Token | 黄 |
| D9 | 新闻报道/搜索引擎 | 联网 | 绿 |

第 1 轮产出是 **被执行人画像**：职业、社会关系、消费能力、关联企业。

执行宝把这个第 1 轮做成了产品入口 —— `api_free.py`（免费公司确认入口）和 `mcp_clients.py` 的 QCC / 鲸海通道，做的就是 D5 + D8 那一格。免费档只允许 1 次真实调用（策略文件 `free_confirmation.exact_company_search_list.max_live_calls: 1`），就是这个理念的产品化：**先用一次准调用确认主体对不对，再谈付费报告**。

### 1.3 第 2 轮 · 卷宗挖掘

出处：`Wiki知识库/wiki/execution/pattern/卷宗读取SOP.md`

3 步 30 分钟：

1. **定位 5 样关键材料**（2 分钟）：终本裁定、财产查询反馈表、财产申报表、送达地址确认书、判决书。
2. **提取 5 类数据**（15 分钟）：银行信息（开户行 + 账号 + 余额 + 状态）、车辆信息（品牌型号 + 车牌 + 状态 + VIN）、不动产信息（地址 + 面积 + 权证号 + 抵押）、保险与证券（保单号 + 现金价值）、公司股权（名称 + 持股比例 + 注册资本 + 状态）。
3. **制作信息缺口清单**（10 分钟）：区分"已查到"和"需要律师做的"（银行流水、ETC 记录、保单详情、微信支付宝、配偶财产）。

产出品 3 件：财产线索全景图、下一步行动清单、需要起草的文书。

踩过的坑也写在里面：只看终本不看判决；余额 0 就放弃账户；恢复案号 = 原案号 + 执恢；不区分法院查控和律师调查；不查关联人。

### 1.4 第 3 轮 · 律师调查令

出处：`财产深挖4轮递进法.md` 第 3 轮表。

| 调查令 | 查什么 | 能看到的 |
|:--|:--|:--|
| 银行流水调查令 | 各银行支行 | 过去 5 年资金进出、看出转移路径 |
| 不动产登记调查令 | 不动产登记中心 | 完整登记、抵押 / 查封 / 变更历史 |
| 车辆登记调查令 | 车管所 | 品牌型号、抵押、违法、年检 |
| 保险调查令 | 保险公司 | 保单现金价值、投保人、受益人 |
| 证券调查令 | 中证登 | 证券账户持仓 |

配套还有 `pattern/律师调查令被拒后的执行路径.md`（2026-07-15，状态仍是 proposed，未取得三案所在地规则前不升为稳定铁律）。它的结论是：法官拒绝的首要动作不是套复议或执行异议，而是 **把申请和拒绝书面化、把调查事项具体化，并同时提出由法院依法调查的主位请求**。每案建一张"拒签证据卡"（案号、法院、法官、提交时间、调查对象、证据内容、证明目的、无法自行取得的客观原因、答复原文、是否书面、是否说明理由）。

### 1.5 第 4 轮 · 拒执罪刑事控告

适用条件（任一即可）：判决后有转移财产行为；有收入不申报或虚假申报；有能力履行而拒不履行；有高消费记录。

流程：搜集证据 → 刑事控告 → 公安立案 → 以打促谈。

法规依据：刑法第 313 条；《两高拒执罪解释》13 项情形（2024-12-01 生效版）；`pattern/20260725_潘家3案增量核查_拒执罪法释13号映射.md` 是把 13 项情形与三案证据逐条映射的底稿。

### 1.6 六维度 · 48 项财产类型

出处：`Wiki知识库/wiki/execution/pattern/6大维度财产线索_v3.1.md`（frontmatter 标签里就写着"48项清单"）

| 维度 | 子类（原文小节） | 本案适用 | 难度 | 价值 |
|:--|:--|:--|:--|:--|
| 资金 | 银行 / 微信 / 支付宝 / 数字人民币 / 保单 | 全部 | 绿 | 100% |
| 不动产 | 房产 / 土地 / 车位 / 集体土地 | A/B/C | 黄 | 30-70% |
| 动产 | 车辆 / 船舶 / 设备 / 库存 | A/C | 黄 | 50-80% |
| 股权 | 公司股权 / 合伙份额 / 股票 | B/C | 黄 | 50-90% |
| 收益 | 应收账款 / 到期债权 / 分红 | 全部 | 绿 | 100% |
| 其他 | 知识产权 / 数字资产 / 矿权 / 林权 | 视情况 | 红 | 视情况 |

**B.6 调查路径优先级**（按"成功率 × 价值 × 成本"排）：

1. 银行账户查询（律师调查令）—— 成功率最高、价值最大
2. 零钱通 / 余额宝（律师函）
3. 不动产登记查询（律师调查令）
4. 车辆登记 + 现场查扣
5. 工商档案 + 股东穿透
6. 应收账款 / 到期债权
7. 保险现金价值
8. 股权冻结 + 评估拍卖
9. 唯一住房 + 5-8 年租金保留
10. 数字人民币 / 信托 / 知识产权

各维度的分项表（财产类型 / 调查方法 / 法律依据 / 风险提示）在 v3.1 文件里逐项列全，本文不重复抄，链接见文末。

### 1.7 75+ 种方法 · A-G 七类

出处：读书笔记 v2.0 第 01.2 节（v1.0 是 55 种，v2.0 升级到 75 种）

| 类别 | 含义 | 数量 | 段 |
|:--|:--|--:|:--|
| A | 主动查（律师 + 法院） | 22 | 调查令、函件、查控 |
| B | 被动等（当事人 / 律师 / 第三人） | 9 | 自报、面谈、悬赏、法院告知 |
| C | 深挖（穿透） | 10 | 关联交易、抽逃出资、一人公司混同、离岸资产 |
| D | 辅助（公开信息） | 9 | 见 1.2 |
| E | 联动（部门协作） | 8 | 公安、工商、税务、海关、民政、人民银行、证监会 |
| F | 终极（线下） | 12 | 走访、悬赏、行踪调查、拘留罚款、限出境、媒体、拒执罪 |
| G | 特殊（创新） | 5 | 股权强制拍卖、应收账款转让、知识产权拍卖、数字资产、矿权林权 |
| **合计** | | **75** | |

### 1.8 14 大执行路径

出处：读书笔记 v2.0 第 02 节，每条含法律依据 + 步骤 + 本案重点。

1 银行账户深挖 / 2 不动产 + 抵押档案 / 3 车辆查找 / 4 保单调取 / 5 微信支付宝数字人民币 / 6 股权穿透 / 7 拒执罪控告 / 8 公安协助联控 / 9 参与分配 / 10 追加被执行人 / 11 悬赏执行 / 12 执转破 / 13 和解 + 恢复执行 / 14 行踪调查。

### 1.9 11 大类 AI 工作流

出处：读书笔记 v2.0 第 03 节，每条给了适用判断 + 工具 + 律师下一步。

1 OCR 流水线 / 2 财产线索精读 / 3 银行流水分析 / 4 抵押房分析 / 5 车辆查找 / 6 保单调取 / 7 拒执罪控告 / 8 公安协助联控 / 9 追加被执行人 / 10 参与分配 / 11 执转破。

知识来源是读书笔记第 04 节：**某讲师 32 个视频 → 9 大类索引**，其中 14 号（债权人如何查找财产线索）被标注为"9 大类 75+ 方法核心"，21 号（如何办理拒执罪）对应 6 条线索。

### 1.10 接案评估流程（2 小时）

出处：`pattern/接案评估流程.md`

- 30 分钟线上查：企查查 + 执行信息公开网 + 拍卖网 + 裁判文书网，产出被执行人画像。
- 30 分钟看材料：必须看到 5 样（判决书、终本裁定、财产申报表、财产查询反馈表、送达地址确认书）。
- 1 小时出结论。快速判断信号：

| 信号 | 判断 |
|:--|:--|
| 有不动产（哪怕已抵押） | 可接，优先受偿权后剩余价值 |
| 有公司 | 可接，追加未足额出资股东 |
| 判决后有转移 | 可接，撤销权之诉 / 拒执罪 |
| 有担保人 | 可接，多一个人追 |
| 个人 + 无资产 + 无配偶 + 无公司 | 不建议接 |
| 已超执行时效 + 对方没表示过同意 | 不建议接 |

### 1.11 被执行人角度 · 4 维度方法论

出处：`pattern/4维度方法论_被执行人角度_v3.1.md`。这一层容易被忽略，但它是律师判断"对方会怎么拖"的依据。

1 程序性中止 / 暂缓（执行和解 60%、执行担保 50%、延期履行）
2 执行异议 / 复议 / 异议之诉（行为异议 15 日 + 10 日复议；标的异议 15 日 + 15 日 + 9 个月一审二审）
3 实体性抗辩（唯一住房 5-8 年租金 70%、共有房产、申请再审）
4 程序救济（参与分配 50%、变更追加 30%、破产）

附广东高院 2023-2025 新立场 6 条速记，其中最实用的是"参与分配截止日 = 送达任一参与分配债权人之日（2022 粤执监 56 号）"。

### 1.12 法规清单 30+ 部

读书笔记 v2.0 第 00 节分 6 类列了 37 条：民诉法基础（6）、民诉法解释（5）、强制执行专项司法解释（5）、保全与执行实务（10）、拒执罪（5）、其他（6）。

### 1.13 知识飞轮

出处：`overview/知识飞轮_v3.1.md`。5 个迭代方向、7 个凭据源、5 个触发条件、5 条"飞轮不做的事"。

**凭据源清单（这 7 个就是要接的接口）**：元典 API（法条 + 案例校核）、企查查 API（企业背调 + 财产线索）、律师调查令（法院 + 银行 / 不动产 / 股权 / 车辆）、飞轮数据库（本地 sqlite）、人民法院案例库 pkulaw、中国裁判文书网、广东法院执行公开网。

**失效凭据要标注**：IMA 知识库 2026-07-17 实测失效，替代方案是 web_search + 元典双通道。

---

## 2. MCP 与数据源连接

### 2.1 两条通道并存

出处：`app/mcp_clients.py`（47 KB）。

| 通道 | 协议 | 用途 | 为什么这么选 |
|:--|:--|:--|:--|
| 企查查 QCC | **MCP SSE**（9 个 `/stream` 端点） | 企业与高管 | MCP 工具直接可用 |
| 鲸海（精线索） | **REST** | 工商 + 司法 + 失信 + 限高 + 抵押 + 立案 + 终本 | 2026-07-22 改向 REST，代码注释写明"接口价格 0.05 元/次，免费 1000 次额度" |
| 鲸海手机号反查 | **MCP SSE** | 手机号 → 主体 | REST 无此能力 |

### 2.2 QCC SSE 细节

9 个端点（`mcp_clients.py` L215-223）：

    https://agent.qcc.com/mcp/executive/stream
    https://agent.qcc.com/mcp/company/stream
    https://agent.qcc.com/mcp/risk/stream
    https://agent.qcc.com/mcp/ipr/stream
    https://agent.qcc.com/mcp/operation/stream
    https://agent.qcc.com/mcp/history/stream
    https://agent.qcc.com/mcp/regulation/stream
    https://agent.qcc.com/mcp/case/stream
    https://agent.qcc.com/mcp/document/stream

调用函数 `_call_sse(url, token, payload, timeout=8)`：

- `POST`，`Content-Type: application/json`
- `Accept: application/json, text/event-stream`
- `Authorization: Bearer <token>`（token 从 `.env` 的 `QCC_TOKEN` 读）
- 返回 `{status, body, raw_sha256}`，原始字节留 sha256 作为证据

解析函数 `_extract_data(body)`：按 `data: ` 切块 → 取 `result.content[].text` → 再 `json.loads`。

**工具白名单只有 2 个**（`ALLOWED_QCC_TOOLS`，L80）：

    ALLOWED_QCC_TOOLS = {
        "get_company_by_query",
        "get_key_personnel",
    }

代码注释解释了为什么不接更多：不接 `get_shareholder_info`（20 积分，key_personnel 已含股权结构）、不接 `get_actual_controller`（5 积分，已含）、不接董监高 6 个工具（留给人工核实）、不接 `get_external_investments` / `get_change_records` / `get_company_risk_scan` 等 200+ 工具。**实控人判定规则写死在注释里**：`get_key_personnel` 结果中"董事长"+"持股比例最大"= 实际控制人。

### 2.3 鲸海 REST 细节

    JINGHAI_API_BASE = os.environ.get("JINGXIAN_API_BASE", "https://www.kqdaas.com")
    JINGHAI_API_PATH_COMPANY = "/DataService/api/v3/company/detail"

鉴权头（`_jingxian_auth_headers`）：

    {"Accept": "application/json",
     "X-Jinghai-App-Id": app_id,
     "X-Jinghai-Api-Key": secret}

**踩过的坑**：AppID 首字母必须小写 `j`（`X-Jinghai-App-Id`），曾因此 401，见 `20260723_result_执行宝v0.7.21_鲸海官方鉴权修复与最终定位.md`。

计价：¥0.05/次，内部换算 5 积分/次，额度 1000 次。策略文件 `API_COST_POLICY_v1.yaml` 里写 `jinghai_estimated_cny_per_call: 0.05`、`jinghai_estimated_points_per_call: 5`、`internal_point_cny: 0.01`。

接口全景与分档在 `20260723_CODEX_鲸海68接口调取总思路方案.md`：68 个接口分 25 顶级 + 25 中等 + 18 长尾，实测跑通 11 家真调 10/11 = 91%。

### 2.4 六道闸门

出处：`app/billing_orchestrator.py` 的 `QueryOrchestrator`。

| 闸门 | 方法 | 作用 |
|:--|:--|:--|
| 1 | `gate1_auth` | 鉴权（admin token / 内测码） |
| 2 | `gate2_payment` | 支付校验 |
| 3 | `gate3_subject` | 主体锁定 |
| 4 | `gate4_tier_allowlist` | 套餐档位允许的 dataset 白名单 |
| 5 | `gate5_cache_and_idempotency` | 缓存 + 幂等 |
| 6 | `gate6_budget` | 预算 |

**主体锁定硬规则**（`validate_subject`，`billing_orchestrator.py` L90-123）：

- 企业必须：全称 ≥ 8 字符 **且** 含公司 / 集团 / 有限等关键词 **且** 18 位 USCC
- 自然人必须：姓名 + 关联企业全称 + 关联企业 USCC
- 简称、只给名字 → 直接 `SUBJECT_INPUT_INVALID`

策略文件 `subject_lock` 段同时写了 `forbid_fuzzy_paid_search: true` 和 `forbid_name_only_person_search: true`。

### 2.5 不可变台账

出处：`app/external_api_ledger.py`。SQLite 不可变台账，原始记录永不修改，纠错只能新增 `event_type=adjustment` 行。

台账必填维度（策略文件 `ledger.required_dimensions`）：subject_key / subject_name / order_id / case_id / dataset_id / dataset_kind / provider / estimated_points / estimated_cny / actual_points / actual_cny / cache_status / snapshot_id / actor / purpose。

展示时三列分开：调取次数 / 积分 / 费用元。

### 2.6 策略文件（服务端强制，不是提示词）

`config/API_COST_POLICY_v1.yaml`，`mode: deny_by_default`：

- `fail_closed_when_policy_missing: true` —— 策略文件缺失即拒绝，不是放行
- `agent_direct_provider_access: false` / `h5_direct_provider_access: false` —— Agent 和 H5 都不许直连供应商，必须过网关
- `automatic_retry: 0` —— 不自动重试
- `max_live_calls_per_user_action: 10`
- `live_test_requires_admin_confirmation: true`
- `front_report.allowed_dataset_kinds: [subject_base, overview, list]`，`forbidden_dataset_kinds: [record_detail]`
- `detail_research.channel: lawyer_admin_only`，`front_h5_visible: false`，`agent_tool_exposed: false`
- 12 个 error_codes：`DIRECT_PROVIDER_CALL_FORBIDDEN` / `PAYMENT_NOT_VERIFIED` / `SUBJECT_NOT_LOCKED` / `DATASET_NOT_ALLOWED` / `DETAIL_FRONTEND_FORBIDDEN` / `DETAIL_LIST_RECORD_REQUIRED` / `DETAIL_CONFIRMATION_REQUIRED` / `DETAIL_LIMIT_EXCEEDED` / `BUDGET_EXCEEDED` / `LIVE_TEST_BUDGET_EXCEEDED` / `SNAPSHOT_REFRESH_PAYMENT_REQUIRED`

`config/datasets.yaml`：8 个标准列表（company_search_list / company_detail / subject_base / jh_10029 立案 / jh_10031 终本 / jh_10034 被执行 / jh_10035 失信 / jh_10036 限高 / jh_10037 动产抵押）+ 3 个条件列表（股东 / 主要人员 / 开庭，限 pro 套餐），detail 禁用，unverified 禁用清单。

### 2.7 数据集与套餐

`app/product_catalog.py`：

- v1 三档：basic 49 / pro 99 / lawyer_consult 399
- v2 七档：name_free 0 / identity 1 元 / screening 9 元 / full 49 元 / interpret 89 元 / interpret 99 元 / strategy 399 元

---

## 3. 文档与代码对应表

| 方法论文档 | 实现载体 |
|:--|:--|
| 4 轮递进法 | `app/provider_gateway.py` + `app/billing_orchestrator.py` 的闸门顺序 |
| D 类 9 种公开查询 | `app/mcp_clients.py` QCC SSE + `app/providers/jinghai.py` REST |
| 6 大维度 48 项 | `app/report_html.py` / `app/report_pdf.py` 的资产线索章节 |
| 75+ 方法 A-G | `skills/zhixingbao-backcheck/references/财产线索方法库.md` |
| 14 执行路径 | `app/api_report.py` 行动清单段 |
| 11 类 AI 工作流 | `app/api_report.py` + 本仓库 Skill 的 5 步流程 |
| 接案评估 2 小时 | `app/api_free.py`（免费主体确认入口） |
| 卷宗读取 SOP | `app/api_admin.py` 案件详情 + `app/case_matcher.py` |
| 拒执罪 13 项情形 | `app/api_report.py` 罪名矩阵 + 构成要件对照表 |
| 律师调查令路径 | `app/api_admin.py` 律师后台 + `docs/` 模板 |
| 知识飞轮 | `app/snapshot_store.py` + `app/report_jobs.py` |

---

## 4. 关于"二四十几类产品"的数字对照

你口述里提到"那二四十几类产品的分析"。电脑上的执行线材料里同时存在多套不同口径的数字，我按出处列全，对上哪一套就行：

| 数字 | 含义 | 出处 |
|:--|:--|:--|
| **48 项** | 六维度覆盖的财产类型清单 | `pattern/6大维度财产线索_v3.1.md`（frontmatter tags 写"48项清单"，速查要点第 1 条重申） |
| **75 种** | 财产线索方法（A22+B9+C10+D9+E8+F12+G5） | 读书笔记 v2.0 第 01.2 节 |
| **37 条** | 法规清单条数（文中标称 30+ 部） | 读书笔记 v2.0 第 00 节 |
| 14 条 | 执行路径 | 读书笔记 v2.0 第 02 节 |
| 11 类 | AI 工作流 | 读书笔记 v2.0 第 03 节 |
| 9 类 | 某讲师 32 视频的索引分类 | 读书笔记 v2.0 第 04 节 |
| 4 维度 | 被执行人策略方法论 | `pattern/4维度方法论_被执行人角度_v3.1.md` |
| 10 条 | 调查路径优先级排序 | `pattern/6大维度财产线索_v3.1.md` B.6 |
| **68 个** | 鲸海接口总数（25 顶级 + 25 中等 + 18 长尾） | `20260723_CODEX_鲸海68接口调取总思路方案.md` |
| 111 份 | 民商法律产品目录 v1.13 | `民商法律产品/00_总览/01_产品矩阵与索引/系统目录/products_catalog.md` |
| 6 道 | 成本闸门 | `app/billing_orchestrator.py` |
| 15 个维度 | 台账必填字段 | 策略文件 `ledger.required_dimensions` |

**最接近"二四十几类"、且和你说的"全网公开线索查询"并列的，是 48 项财产类型清单和 75 种方法两套。** 数字我按原文抄的，没有推断。

---

## 5. 这套方法现在缺什么

| 缺口 | 现状 | 影响 |
|:--|:--|:--|
| 律师调查令被拒后的路径 | 文档状态仍是 `proposed`，无实际回执 | 第 3 轮拿不准法官会不会签 |
| 鲸海主体精确匹配 | 金塔山、实济公两家未返回精确主体，系统以 `subject_mismatch` 安全阻断 | 需要先从营业执照 / 国家企业信用信息公示系统 / 卷宗取准确 USCC 再补查，**不能选相似公司绕过** |
| 执行宝付费闭环 | 只有 2026-07-31 内部测试数据（49 元报告 14 份、99 元 3 份） | 没有真实"付费 → 出报告 → 复购"证据 |
| 公开版本可用性 | 本仓库是脱敏后的 MIT 版本，真实当事人数据留在本地 | 开源版能跑通流程，不能复现真实案件 |

---

## 6. 回源索引

全部文件在本机：

    D:\Wiki知识库\wiki\execution\
    ├─ pattern\   财产深挖4轮递进法.md / 6大维度财产线索_v3.1.md / 4维度方法论_被执行人角度_v3.1.md
    │             接案评估流程.md / 卷宗读取SOP.md / 律师调查令被拒后的执行路径.md
    ├─ concept\   某委托人3案全景_信源标记版.md / 拒执罪.md / 律师调查令.md / 终本.md / 续封续冻.md
    ├─ overview\  知识飞轮_v3.1.md / 强制执行全景.md / Dashboard.md
    ├─ tool\      75+财产线索方法.md / 司法解释库入口.md
    └─ 校核\      法条元典校核_2026-07-22 ~ 2026-10-19（11 期）

    D:\案件\执行案件\
    └─ 案件卷宗ocr 详细 可分析信源\卷宗深入分析 切片\
       └─ 20260710_执行案件知识库_读书笔记_v2.0.md（757 行）

    D:\执行宝H5\
    ├─ app\     mcp_clients.py / billing_orchestrator.py / external_api_ledger.py / provider_gateway.py
    ├─ config\  API_COST_POLICY_v1.yaml / datasets.yaml
    └─ 20260723_CODEX_鲸海68接口调取总思路方案.md

---

*本文件随 zhixingbao-open 仓库分发，MIT 协议。原件中的当事人信息已全部替换为占位符，方法论与结构未改。*

