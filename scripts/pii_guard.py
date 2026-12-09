#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公开前敏感信息扫描器（PII GUARD）

扫仓库里的文本文件，找出会泄露当事人或凭证的字符串。
已知占位符在白名单里，不算命中。

用法：
    python scripts/pii_guard.py .

退出码 0 = 通过，1 = 有命中。
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv",
             ".pytest_cache", ".mypy_cache", "site-packages", "logs"}
SKIP_FILES = {".pii_guard_result.json", ".build_summary.json"}
TEXT_EXT = {".py", ".html", ".js", ".css", ".md", ".txt", ".json", ".yaml", ".yml",
            ".cfg", ".ini", ".toml", ".sh", ".ps1", ".cmd", ".bat", ".sql", ".csv",
            ".xml", ".example", ""}

# 已知安全的占位符 / 测试值
ALLOW = {
    # 合成统一社会信用代码
    "91440300MA5EXAMPL1", "91440300MA5EXAMPL2", "91440300MA5EXAMPL3",
    "91330100MA5EXAMPL4", "91440101MA5EXAMPL5", "91440300MA5EXAMPL6",
    "91440300MA5EXAMPL7", "91440300MA5EXAMPL8", "91440300MA5EXAMPL9",
    "91440300MA5EXAMPA0", "91440300MA5EXAMPA1", "91440300MA5EXAMPA2",
    "91440300MA5EXAMPA3", "91440300MA5EXAMPA4", "91440300MA5EXAMPA5",
    "91440300MA5EXAMPA6", "91440101MA5EXAMPA7", "91441900MA5EXAMPA8",
    "91440300MA5EXAMPA9", "91440300MA5EXAMPB0", "91441900MA5EXAMPB1",
    # 合成身份 / 手机号
    "440101199001011234", "13800000000", "13800000001", "13800000002",
    "13800000003", "13800138000",
    # 测试用管理员口令
    "TEST-ADMIN-TOKEN", "TEST_ADMIN_TOKEN", "ACTIVATION-ADMIN",
}

ALLOW_RE = [
    re.compile(r"^91440\d{3}MA5EXAM[PA-Z]\d$"),
    re.compile(r"^91330\d{3}MA5EXAM[PA-Z]\d$"),
    re.compile(r"^138\d{8}$"),
]

# 允许出现的通用目录前缀（示例 / 文档里引用的路径）
ALLOW_PATH_PREFIX = (
    "D:\\Wiki知识库", "D:\\案件", "D:\\执行宝H5", "D:\\执行线",
    "C:\\Program", "C:\\Users\\yourname", "C:\\Users\\abc\\.ssh",
)

PATTERNS = {
    "手机号": r"(?<!\d)1[3-9]\d{9}(?!\d)",
    "身份证号": r"(?<!\d)\d{17}[\dXx](?!\d)",
    "统一社会信用代码": r"(?<![0-9A-Z])[0-9A-HJ-NPQRTUWXY]{2}\d{6}[0-9A-HJ-NPQRTUWXY]{10}(?![0-9A-Z])",
    "银行卡号": r"(?<!\d)\d{16,19}(?!\d)",
    "Bearer令牌": r"(?i)bearer\s+[A-Za-z0-9._\-]{16,}",
    "疑似密钥赋值": r"(?i)(?:api[_-]?key|secret|app[_-]?id|token|password|passwd)\s*[:=]\s*[\"']([A-Za-z0-9_\-]{12,})[\"']",
    "长十六进制摘要": r"(?<![0-9A-Fa-f])[0-9A-Fa-f]{40,}(?![0-9A-Fa-f])",
    "邮箱": r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
    "本机绝对路径": r"[A-Za-z]:\\(?!Users\\abc)[^\s\"'<>|]{3,}",
}

# 真实当事人姓名（示例律师 / 示例… 已在正文使用替代词，这里只查漏）
REAL_NAMES = ["潘维达", "潘兆鸿", "潘可佳", "茆荣富", "茆伟", "陈志云", "陈聪燕",
              "陈燕才", "林江海", "林海飞", "邹慧敏", "梁华贵", "程劲松", "黄广明",
              "李傲然", "袁新生", "王火生", "邱海平", "黎慧", "郭芳", "何嘉豪",
              "莫勇", "何云", "刘莹"]


def is_allowed(value: str) -> bool:
    if value in ALLOW:
        return True
    return any(rx.match(value) for rx in ALLOW_RE)


def is_allowed_path(value: str) -> bool:
    return value.startswith(ALLOW_PATH_PREFIX)


def iter_files(root: Path):
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        if p.name in SKIP_FILES:
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.suffix.lower() not in TEXT_EXT:
            continue
        yield p


def main() -> int:
    hits = []
    for f in iter_files(ROOT):
        if f.resolve() == Path(__file__).resolve():
            continue
        try:
            text = f.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        rel = str(f.relative_to(ROOT))
        for name, pat in PATTERNS.items():
            for m in re.finditer(pat, text):
                value = m.group(1) if m.lastindex else m.group(0)
                if is_allowed(value):
                    continue
                if name == "本机绝对路径" and is_allowed_path(m.group(0)):
                    continue
                if name == "长十六进制摘要" and len(m.group(0)) == 64:
                    continue  # sha256 数据摘要，不是凭证
                hits.append({
                    "pattern": name, "file": rel,
                    "line": text.count("\n", 0, m.start()) + 1,
                    "match": (m.group(0) if name == "本机绝对路径" else value)[:120],
                })
        for name in REAL_NAMES:
            for m in re.finditer(re.escape(name), text):
                hits.append({
                    "pattern": "当事人姓名", "file": rel,
                    "line": text.count("\n", 0, m.start()) + 1,
                    "match": name,
                })

    if hits:
        print(f"PII GUARD FAIL  命中 {len(hits)} 条")
        for h in hits[:80]:
            print(f"  [{h['pattern']}] {h['file']}:{h['line']}  {h['match']}")
        out = ROOT / ".pii_guard_result.json"
        out.write_text(json.dumps(hits, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"-> {out}")
        return 1
    print("PII GUARD PASS  未发现当事人信息或凭证")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
