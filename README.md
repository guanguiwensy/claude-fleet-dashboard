# Claude Fleet Dashboard 🚁

A tiny, zero-dependency local dashboard to watch **many Claude Code projects at once**.

When you run several Claude Code sessions across different folders, it's easy to lose
track of which one is doing what — and to forget a project you haven't touched in days.
This dashboard reads Claude Code's own session transcripts and shows every project's
live status at a glance:

- 🟢 **running** — the agent is actively working
- 🟡 **your turn** — the model finished and is waiting for you
- ⚪ **idle** — untouched for a while

Click **Refresh** and it uses any OpenAI-compatible API to summarize each project's
latest model message into a few short bullets, so you can see *what each project is
actually up to* without opening it:

```
🟡 jiangbei_piptide   your turn   12m ago   ★ 📂
   • hard-to-treat = immune activation, cross-validated
   • HSP signal ruled a processing artifact
   • next: add high-quality samples to batch A
```

## Features

- **Auto status** — reads `~/.claude/projects/*.jsonl`; nothing to install inside your projects.
- **AI progress summaries** — 2–4 bullets per project via DeepSeek / OpenAI / OpenRouter / local Ollama / any OpenAI-compatible endpoint. Runs **only when you click Refresh**; the 5-second auto-poll just updates status.
- **Watch any folders** — point it at one or more parent folders; each subfolder becomes a row.
- **Focus & filter** — star the projects you care about, pin them on top, hide the rest.
- **Desktop notifications** — get pinged when a project flips to "your turn".
- **Bilingual** — 中文 / English, switch live (auto-picks from your browser).
- **In-app settings** — configure folders and API from the ⚙ gear; no JSON editing required.
- **Local & private** — binds to `127.0.0.1` only; zero third-party Python dependencies.

## Requirements

- Python 3.8+
- [Claude Code](https://claude.com/claude-code) (the dashboard reads its local session files)

No `pip install` needed — Python standard library only.

## Quick start

```bash
git clone https://github.com/guanguiwensy/claude-fleet-dashboard.git
cd claude-fleet-dashboard
python fleet_dashboard.py
```

Your browser opens automatically. Click the ⚙ gear, add a folder that contains your
projects (e.g. `D:\code` or `/home/me/projects`), optionally paste an API key for
summaries, and you're set.

- Windows: double-click `start.bat`
- macOS / Linux: `bash start.sh`

## Configuration

Settings live in `fleet_config.json` (created next to the script; copy from
`fleet_config.example.json`). Everything is also editable from the in-app ⚙ panel.

| key | meaning |
|-----|---------|
| `roots` | list of parent folders to watch |
| `focus` | starred project names (managed by the ★ button) |
| `api_base_url` | OpenAI-compatible base URL |
| `api_key` | your API key (leave empty to disable summaries) |
| `api_model` | model name |
| `summary_language` | `zh` or `en` |
| `running_seconds` | transcript touched within N seconds ⇒ "running" (default 40) |
| `stale_days` | untouched for N days ⇒ "idle" (default 2) |
| `port` | default 8770 |

### API examples

The app POSTs to `<api_base_url>/chat/completions` in the OpenAI format.

| Provider | `api_base_url` | `api_model` |
|----------|----------------|-------------|
| DeepSeek | `https://api.deepseek.com` | `deepseek-chat` |
| OpenAI | `https://api.openai.com/v1` | `gpt-4o-mini` |
| OpenRouter | `https://openrouter.ai/api/v1` | `deepseek/deepseek-chat` |
| Moonshot (Kimi) | `https://api.moonshot.cn/v1` | `moonshot-v1-8k` |
| Ollama (local) | `http://localhost:11434/v1` | `llama3.1` |

Use the **Test** button in Settings to verify your endpoint.

## How status is decided

Each project's newest session transcript is inspected:

- **running** — written within `running_seconds` and the last event is mid-tool-loop.
- **your turn** — the model's last turn ended (`end_turn`); the ball is in your court.
- **idle** — no activity for `stale_days`.

Non-ASCII folder names (e.g. Chinese) are matched by the real `cwd` stored inside each
transcript, not by decoding the directory name.

## Privacy & security

- The server binds to `127.0.0.1` only — not exposed to your network.
- Summaries are generated **only when you click Refresh**. At that point each project's
  *latest model message* is sent to the API endpoint you configured. With no API key set,
  nothing ever leaves your machine.
- `fleet_config.json` holds your API key and is **gitignored** — don't commit it.

## 中文说明

一个零依赖的本地小仪表盘,用来**同时盯着很多个 Claude Code 项目**。它读取 Claude Code
自己的会话记录,一眼看清每个项目此刻是 🟢 在跑 / 🟡 等你 / ⚪ 闲置。点「刷新」时,用任意
OpenAI 兼容接口(DeepSeek / OpenAI / 本地 Ollama…)把每个项目"模型最后一句话"总结成
几条要点;平时每 5 秒自动刷新只更新状态、不调用接口。

- 运行:`python fleet_dashboard.py`(Windows 可双击 `start.bat`)
- 打开网页后点 ⚙ 添加要监控的父文件夹、填 API key(可留空,只看模型原话)
- 只绑定 `127.0.0.1`,仅本机可见;要点仅在你点刷新时发往你自己填的接口
- API key 存在 `fleet_config.json`(已被 `.gitignore` 排除,请勿提交)

## License

[MIT](LICENSE)
