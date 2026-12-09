# -*- coding: utf-8 -*-
"""
执行宝 · FastAPI 入口(内测版 v0.7.43 · 报告加厚 + 4 档路由 + UI 统一)

⚠️ 演示版硬闸门(README.md §0 / CONTRACT.md §0):
- 真实支付未接通 → /api/pay/create 仅返回 DEMO_ 占位订单号
- 生产数据接口未接通 → 仅从 subject_snapshot.json 读
- 备案未做 / 人工复核未上线 → 严禁升级

v0.7.43 改动(最近,示例律师 7-24 07:30+ 严令):
- 4 档 confirmPlan 路由修复:0 元跳 0 元报告、49 元跳 49 元报告、99 元跳 99 元报告、399 元跳 natural-person.html
- plans.html 原价写法:原价划线灰在前 + 现价大字橙黄 + 单位
- 报告加厚:99 元档 4 段案件分析 + 8 条资产线索 + 8 条行动清单 + 3 部法条 + 4 类罪名 + 16 条问诊答案
- pay.html 删"看完报告再决定"卡 + 删 59/99 + 340 错乱文案
- report.html 删"已支付 X 元 + 补 Y 元"错乱文案
- 全栈 7 HTML 页面 FAB 浮动按钮统一:微信图标 + 弹微信二维码 modal
- /api/consult/book demo case_id 跳过 case 校验(修 7-24 07:30+ 404 bug)
v0.7.42 改动(历史):
- 示例律师 7-24 07:27 严令"4 个问题":① 删 subject-confirm.html demo 备注 ② 99 元档不再显示升级 ③ pay.html 关联案件 ④ plans.html 原价写法 + 0 元档
- plans.html confirmPlan 拆 4 档(0 元/free 跳报告,49/99 调 /api/pay/create,399 跳联系律师)
- report.html 从 URL 读 plan 传给 /api/report/demo
- pay.html demo case_id(DEMO/DEMO_demo_case_b) 跳过 /api/clue 调,直接生成 demo 订单
- plans.html 原价写法改成"原价 ¥99 划线灰 + ¥49 大字橙黄"在前
v0.7.40 改动(历史):
- 修 v0.7.39 /api/report/demo 不按 case_id 路由问题,加 demo_case_b/demo_case_a 真实当事人快照
- 示例律师 7-24 00:53 严令测试幸运印花/张三 → 走 subject_snapshot_demo_case_b.json
- 幸运印花 5 维评分 60/100 C 档 + 案件分析 + 罪名矩阵定制
v0.7.35 改动(历史):
- 补 plans.html(4 档套餐 + demo 模式),接通 subject-confirm 的 3 处跳转
- 5 个 H5 页面统一样式:深蓝顶栏 + 橙黄 step bar + 微信二维码 FAB 浮按钮
- 加测试脚本 测试服务是否跑起来.bat(30s 全测 6 页面 + 4 API + 微信图 + PID)
- 启动脚本 启动执行宝.bat v3.0:Start-Process 脱壳,引用测试脚本
- main.py 版本号 0.3 → 0.7.35

v0.3 改动(历史):
- 启动 init_db() / load_all() / seed_beta_lawyers()
- 挂载 /api/admin/* (律师后台) + /api/beta/* (内测律师端)
- /admin/console.html 静态入口
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

# 让 api_*.py 也能直接 import
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

# v0.7.28:自动加载 .env(避免依赖 python-dotenv,stdlib 即可)
# 注意:P0 铁律 - 凭证只入 .env,严禁入聊天/日志/wiki/result
_ENV_PATH = ROOT.parent / ".env"
if _ENV_PATH.exists() and os.environ.get("ZHXB_SKIP_DOTENV", "0") != "1":
    with _ENV_PATH.open("r", encoding="utf-8") as _f:
        for _line in _f:
            _line = _line.strip()
            if not _line or _line.startswith("#") or "=" not in _line:
                continue
            _k, _v = _line.split("=", 1)
            _v = _v.strip().strip('"').strip("'")
            # v0.7.40:剥掉行内 # 注释(之前 # 后台管理员 token 会被算进 value)
            if " #" in _v:
                _v = _v.split(" #", 1)[0].rstrip()
            os.environ[_k.strip()] = _v  # v0.7.39:覆盖(不用 setdefault)避免父进程 env 干扰
    print(f"[startup] loaded .env ({_ENV_PATH})", flush=True)
    print(f"[startup] env vars set: {sum(1 for k in os.environ if not k.startswith('_'))}", flush=True)

from api_admin import router as admin_router  # noqa: E402
from api_clue import router as clue_router  # noqa: E402
from api_pay import beta_router, consult_router, router as pay_router  # noqa: E402
from api_report import router as report_router  # noqa: E402
from api_v6 import router as v6_router  # noqa: E402
from store import DB_BACKEND, init_db, load_all, seed_beta_lawyers  # noqa: E402
from external_api_ledger import init_ledger  # noqa: E402
from api_free import router as free_router  # noqa: E402  v0.7.32 §3A 免费公司确认
from api_lawyer_detail import router as lawyer_detail_router  # noqa: E402  v0.7.32 §7 律师后台单条详情
from api_qcc import router as qcc_router  # noqa: E402  v0.7.39 QCC 同意闸门(示例律师 7-24 00:53 严令)

# v0.7.32 §2:启动时加载策略文件,失败则服务起不来
try:
    from policy_loader import load_policy, PolicyLoadError
    _POLICY = load_policy(force=True)
    print(f"[startup] 策略已加载: version={_POLICY.get('version')} effective_date={_POLICY.get('effective_date')} max_live_calls={_POLICY['global']['max_live_calls_per_user_action']}")
except PolicyLoadError as _e:
    print(f"[startup] FATAL 策略加载失败: {_e}", flush=True)
    raise SystemExit(2)

# v0.7.44:统一 APP_VERSION 单点源,所有元数据/健康接口/启动脚本都从这里读
# v1.1.0:单点源挪到 app/version.py,admin 导出等模块也能引用
from version import APP_VERSION  # noqa: E402
from deployment_config import DeploymentSettings  # noqa: E402
from public_security import PublicSecurityMiddleware  # noqa: E402
from runtime_paths import RUNTIME_DATA_DIR  # noqa: E402
from report_jobs import reconcile_paid_report_jobs, resume_queued_jobs  # noqa: E402

_DEPLOYMENT = DeploymentSettings.from_environment()

app = FastAPI(
    title=f"执行宝 · 内测版 {APP_VERSION}",
    description="执行案件 / 执行不回款 / 拒执罪案件 / 执行中止案件 · 内测版",
    version=APP_VERSION,
    docs_url="/docs",
    redoc_url=None,
)

# v0.3:启动时建 SQLite + 从 SQLite 加载历史数据 + 种 3 名内测律师
init_db()
init_ledger()
_load_stats = load_all()
_seed_count = seed_beta_lawyers()
print(f"[startup] DB_BACKEND={DB_BACKEND} 加载 SQLite 数据:{_load_stats} 内测律师种子 +{_seed_count}")
_recovered_report_jobs = resume_queued_jobs()
_reconciled_report_jobs = reconcile_paid_report_jobs()
print(
    f"[startup] report_jobs resumed={_recovered_report_jobs} reconciled={_reconciled_report_jobs}",
    flush=True,
)

# 演示版:CORS 全开(仅本地)
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(_DEPLOYMENT.cors_origins),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(PublicSecurityMiddleware, settings=_DEPLOYMENT)

# 静态文件(先挂载,再补 alias)
STATIC_DIR = ROOT / "static"
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> Response:
    return Response(status_code=204)


# v0.4 + v0.7.33:页面 alias(老链接 /clue.html 直接 200,不再 404)
# v0.7.33 加 start / query / subject-confirm / plans(任务书 §6 双层流程)
# 示例律师浏览器书签或老版本可能用裸路径,这里给所有 H5 页面加 alias
# 写一个 wrapper:接受 Request(Starlette 协议)但忽略它,直接返回 FileResponse
for _page in ("index", "start", "query", "subject-confirm", "plans",
              "clue", "report", "report-lookup", "pay", "success", "preview", "assessment", "admin", "natural-person"):
    _path = STATIC_DIR / f"{_page}.html"
    if _path.exists():
        # closure 绑 path;接收 request 但不使用(Starlette 调用协议)
        def _alias_handler(request, _p: str = str(_path)):
            return FileResponse(_p)
        app.add_route(f"/{_page}.html", _alias_handler, methods=["GET"])
        # 同时挂裸路径(用户可能手输 /clue 而非 /clue.html)
        app.add_route(f"/{_page}", _alias_handler, methods=["GET"])

# 路由挂载
app.include_router(clue_router, prefix="/api/clue", tags=["线索"])
app.include_router(report_router, prefix="/api/report", tags=["报告"])
app.include_router(pay_router, prefix="/api/pay", tags=["支付(占位)"])
app.include_router(consult_router, prefix="/api/consult", tags=["律师预约"])
app.include_router(beta_router, prefix="/api/beta", tags=["内测律师"])
app.include_router(admin_router, prefix="/api/admin", tags=["律师管理后台"])
app.include_router(v6_router, prefix="/api/v6", tags=["v0.6 多要素表单"])
app.include_router(free_router, prefix="/api/free", tags=["v0.7.32 免费公司确认"])
app.include_router(lawyer_detail_router, prefix="/api/lawyer", tags=["v0.7.32 律师后台详情"])
app.include_router(qcc_router, prefix="/api/qcc", tags=["v0.7.39 QCC 同意闸门"])


@app.get("/api/site-config")
def public_site_config() -> dict:
    """v1.1.0 A5:公开品牌配置(无 token;只含律师姓名/电话/微信/律所/副标题/二维码,绝不含 key)"""
    from site_config import get_public_config
    return get_public_config()


@app.get("/health")
def health() -> dict:
    """探活 + 版本号 + 加载统计。v0.7.44:版本号统一读 APP_VERSION,不再硬编码 0.7.35。"""
    return {
        "status": "ok",
        "service_id": "zhixingbao-h5",
        "version": APP_VERSION,
        "app_title": app.title,
        "db_backend": DB_BACKEND,
        "runtime_data_dir": str(RUNTIME_DATA_DIR),
        "ts": os.environ.get("DEMO_TS", ""),
        "loaded": _load_stats,
        "beta_lawyers_seeded": _seed_count,
    }


@app.get("/admin/console.html", response_model=None)
def admin_console():
    """律师管理后台 H5 入口(token 通过 URL hash 传,不入日志)"""
    idx = STATIC_DIR / "admin.html"
    if idx.exists():
        return FileResponse(str(idx))
    return JSONResponse({"msg": "admin.html 尚未部署"}, status_code=404)


@app.get("/", response_model=None)
def index():
    """根路径直接重定向到首页 H5。"""
    idx = STATIC_DIR / "index.html"
    if idx.exists():
        return FileResponse(str(idx))
    return JSONResponse(
        {"msg": f"执行宝内测版 {APP_VERSION} API", "docs": "/docs", "health": "/health", "admin": "/admin/console.html"},
        status_code=200,
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=False)
