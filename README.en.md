# zhixingbao-open

**Turn a company's public registry and judicial records into an asset-clue checklist and an action plan you can actually execute.**

License: MIT. Copyright (c) 2026 黄泰瑜 (Terry0918)

This repository contains two things:

1. **执行宝 H5** (`app/`) — a FastAPI backend plus static frontend, no build step. Query a subject, get a report, get an execution-center analysis.
2. **背调 Skill** (`skills/zhixingbao-backcheck/`) — a pure-stdlib script any agent can drive. Users plug in their own QCC MCP or 鲸海 REST credentials.

Plus `docs/案件流程设计与MCP连接还原.md`, a full write-up of the methodology: four escalation rounds, six asset dimensions, seven method families, six cost gates — and the mistakes that were made along the way.

## The core idea

Finding money in an enforcement case is the hard part. The method here is:

| Round | Method | Cost | Time | Hit rate |
|:--|:--|:--|:--|:--|
| 1 | Public-source search (9 channels) | free | ~2 h | 60% |
| 2 | Court file mining | filing fee | 1-3 d | 70% |
| 3 | Lawyer investigation order | free | 2-4 w | 85% |
| 4 | Refusal-to-enforce criminal complaint | free | 1-2 mo | 50-80% |

48 asset types across 6 dimensions, 75 investigation methods, 14 enforcement paths.

## Quick start

```bash
git clone https://github.com/Terry0918/zhixingbao-open.git
cd zhixingbao-open

# Run the backcheck script against the bundled synthetic cache — no credentials, no cost
python skills/zhixingbao-backcheck/scripts/backcheck.py \
    --name "示例印花材料有限公司" \
    --uscc 91440300MA5EXAMPL2 \
    --cache examples/sample_cache.json \
    --out ./out
```

Python 3.9+. No third-party packages required for the script.

To run the full service:

```bash
cp .env.example .env
pip install -r requirements.txt
uvicorn app.main:app --host 127.0.0.1 --port 8000
```

## Providers

Set credentials in `.env` (never in code, never in chat, never in git):

```ini
JINGXIAN_APP_ID=...        # 鲸海 REST — registry + judicial + enforcement + mortgage
JINGXIAN_API_SECRET=...
QCC_TOKEN=...              # 企查查 MCP SSE — company + key personnel
```

## Guarantees this project tries to keep

- Policy is `deny_by_default`; a missing policy file **blocks** requests.
- Agents and the frontend are both forbidden from calling providers directly.
- No automatic retry — retries burn money.
- The call ledger is append-only; corrections append, never overwrite.
- Fuzzy subject matching is forbidden. If the subject does not match, go get the exact USCC.
- Every report ends with an explicit "what this run did not cover" section.

## Contributing

Read [CONTRIBUTING.md](CONTRIBUTING.md) and [发布检查清单.md](发布检查清单.md).

```bash
python scripts/pii_guard.py .        # must print PII GUARD PASS
python -m compileall -q app
```

Party data, credentials, and cache files are rejected in PRs.

## Scope

This is a **sanitized** build. It contains no real party data. The tool surfaces clues and next actions; it is not legal advice.

