# Web to Markdown

一个可复用的 Codex Skill，用于安全地抓取公开网页、提取正文、下载图片，并转换为带来源元数据的本地 Markdown 文件。

Skill 调用名：`$scrape-web-to-markdown`

## 功能

- 抓取单个网页或 URL 列表
- 同域递归抓取，支持深度、页数和请求间隔限制
- 使用 Playwright 渲染 JavaScript 动态页面
- 使用 Trafilatura 提取正文，失败时自动回退到内置提取器
- 下载 `img`、`srcset` 和 CSS 背景图片，并按内容哈希去重
- 修复常见中文乱码，保留链接、表格和 LaTeX 内容
- 输出标题、来源、作者、发布时间、抓取时间和内容哈希等 frontmatter
- 自动识别未变化页面，支持覆盖、跳过、备份、差异和 dry-run
- 默认遵守 `robots.txt`，并拦截内网及特殊用途 IP

## 安装为 Codex Skill

需要 Python 3.10 或更高版本。

Windows PowerShell：

```powershell
git clone https://github.com/cypf420/web-to-markdown.git "$HOME\.codex\skills\scrape-web-to-markdown"
python -m pip install -r "$HOME\.codex\skills\scrape-web-to-markdown\scripts\requirements.txt"
python -m playwright install chromium
```

macOS / Linux：

```bash
git clone https://github.com/cypf420/web-to-markdown.git "$HOME/.codex/skills/scrape-web-to-markdown"
python -m pip install -r "$HOME/.codex/skills/scrape-web-to-markdown/scripts/requirements.txt"
python -m playwright install chromium
```

安装后重新启动 Codex 或新建任务，然后调用：

```text
使用 $scrape-web-to-markdown 把 https://example.com/article 保存成 Markdown
```

> `requirements.txt` 是 Python 依赖版本的唯一正式清单。其中已限制 Trafilatura 与 lxml 的兼容版本范围。

## 命令行使用

以下示例假设当前目录是仓库根目录。

抓取单个网页并下载图片：

```powershell
python scripts/scrape_to_markdown.py "https://example.com/article" -o ".\article.md"
```

批量抓取 `urls.txt` 中的地址：

```powershell
python scripts/scrape_to_markdown.py --url-file ".\urls.txt" --output-dir ".\notes"
```

递归抓取同一域名下的页面：

```powershell
python scripts/scrape_to_markdown.py "https://example.com/docs/" `
  --crawl --max-depth 2 --max-pages 100 --delay 1 `
  --output-dir ".\docs"
```

检查更新但不写入文件：

```powershell
python scripts/scrape_to_markdown.py --url-file ".\urls.txt" --output-dir ".\notes" --dry-run
```

更新时保留备份并生成差异：

```powershell
python scripts/scrape_to_markdown.py "https://example.com/policy" `
  -o ".\policy.md" --update backup --diff
```

等待动态页面正文出现：

```powershell
python scripts/scrape_to_markdown.py "https://example.com/app" `
  -o ".\app.md" --render browser --wait-selector "article" --scroll 3
```

查看所有参数：

```powershell
python scripts/scrape_to_markdown.py --help
```

## 输出结构

单页抓取通常生成：

```text
article.md
assets/
└── article/
    ├── image-a1b2c3d4.png
    └── image-e5f6a7b8.webp
```

批量或递归抓取还会生成 `.scrape-manifest.json`，记录每个 URL 的输出路径和处理状态。

Markdown 文件包含类似以下 frontmatter：

```yaml
---
title: "示例文章"
source_url: "https://example.com/article"
final_url: "https://example.com/article"
canonical_url: "https://example.com/article"
author: "作者"
published_at: "2026-07-13"
fetched_at: "2026-07-13T16:30:00+08:00"
language: "zh-CN"
extractor: "trafilatura"
content_hash: "sha256:..."
---
```

## 安全说明

- 仅抓取你有权访问和保存的公开内容。
- 不要用它绕过登录、验证码、付费墙或其他访问控制。
- 默认遵守 `robots.txt`。
- 默认拒绝 localhost、局域网、保留地址和特殊用途 IP。
- `--allow-private-network` 仅用于明确授权的本地开发环境。
- `--ignore-robots` 仅在你拥有目标网站或获得明确授权时使用。
- 使用 `--allowed-domain example.com` 可以进一步限制允许访问的域名。

## 测试

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
```

测试覆盖网络安全限制、`robots.txt`、响应体积限制、正文提取、图片去重、批量递归、同名文件冲突、增量更新、备份、diff 和 dry-run。

## 仓库结构

```text
web-to-markdown/
├── SKILL.md
├── README.md
├── agents/
│   └── openai.yaml
├── scripts/
│   ├── import_pipeline.py
│   ├── requirements.txt
│   └── scrape_to_markdown.py
└── tests/
    └── test_scrape_to_markdown.py
```
