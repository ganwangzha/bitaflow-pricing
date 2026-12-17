#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
官网定价页快照抓取与文本清洗脚本 (零外部爬虫框架依赖)

用法：
  python3 scripts/fetch_snapshot.py                     # 抓取全部已配置厂商的官网定价页快照
  python3 scripts/fetch_snapshot.py --provider deepseek # 仅抓取指定厂商
  python3 scripts/fetch_snapshot.py --currency CNY      # 仅抓取国内人民币厂商
  python3 scripts/fetch_snapshot.py --via-jina          # 对纯前端 SPA 页面可选通过 r.jina.ai 渲染为 Markdown

输出：
  snapshots/<cny|usd>/<provider>.md（供 AI Agent 或人工比对官网最新价格变动）
"""

from __future__ import annotations

import argparse
import datetime as dt
import html.parser
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
PROVIDERS_DIR = ROOT_DIR / "providers"
SNAPSHOTS_DIR = ROOT_DIR / "snapshots"

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class HTMLToReadableText(html.parser.HTMLParser):
    """轻量将 HTML 表格与段落转换为干净的可读文本，剥离 script/style/svg 噪音。"""

    SKIP_TAGS = {"script", "style", "svg", "noscript", "path", "head", "footer", "nav"}
    BLOCK_TAGS = {"p", "div", "section", "article", "li", "tr", "h1", "h2", "h3", "h4", "br"}
    CELL_TAGS = {"td", "th"}

    def __init__(self) -> None:
        super().__init__()
        self._skip_depth = 0
        self._chunks: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        if t in ("h1", "h2", "h3", "h4"):
            level = int(t[1])
            self._chunks.append("\n" + "#" * level + " ")
        elif t == "li":
            self._chunks.append("\n- ")
        elif t in self.BLOCK_TAGS:
            self._chunks.append("\n")
        elif t in self.CELL_TAGS:
            self._chunks.append(" | ")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self.SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if self._skip_depth == 0 and t in self.BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        cleaned = re.sub(r"[ \t\r\f\v]+", " ", data)
        if cleaned.strip():
            self._chunks.append(cleaned)

    def get_text(self) -> str:
        raw = "".join(self._chunks)
        lines = [re.sub(r"\s*\|\s*", " | ", ln).strip() for ln in raw.splitlines()]
        compact: list[str] = []
        blank_run = 0
        for ln in lines:
            if not ln or ln == "|":
                blank_run += 1
                if blank_run <= 1:
                    compact.append("")
            else:
                blank_run = 0
                compact.append(ln)
        return "\n".join(compact).strip()


def fetch_url_content(url: str, via_jina: bool = False, timeout: int = 20) -> tuple[str, str]:
    target = f"https://r.jina.ai/{url}" if via_jina else url
    req = urllib.request.Request(
        target,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/markdown,text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        ctype = resp.headers.get("Content-Type", "")
        raw_bytes = resp.read(8 * 1024 * 1024)
    text = raw_bytes.decode("utf-8", errors="replace")
    if via_jina or "markdown" in ctype.lower() or "text/plain" in ctype.lower():
        return text.strip(), target
    parser = HTMLToReadableText()
    parser.feed(text)
    return parser.get_text(), target


def discover_providers(currency_filter: str | None, provider_filter: str | None) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    for cur in ("cny", "usd"):
        if currency_filter and cur.upper() != currency_filter.upper():
            continue
        subdir = PROVIDERS_DIR / cur
        if not subdir.exists():
            continue
        for yf in sorted(subdir.glob("*.yaml")):
            with yf.open("r", encoding="utf-8") as f:
                doc = yaml.safe_load(f) or {}
            pid = str(doc.get("provider", "")).strip()
            if provider_filter and pid.lower() != provider_filter.lower():
                continue
            items.append(
                {
                    "currency": cur,
                    "provider": pid,
                    "label": str(doc.get("label", pid)).strip(),
                    "pricing_url": str(doc.get("pricing_url", "")).strip(),
                    "yaml_file": str(yf.relative_to(ROOT_DIR)),
                }
            )
    return items


def main() -> int:
    parser = argparse.ArgumentParser(description="抓取各厂商官方定价页文本快照供 AI 核对")
    parser.add_argument("--provider", type=str, help="仅抓取指定厂商 ID（如 deepseek, openai）")
    parser.add_argument("--currency", choices=["CNY", "USD"], help="仅抓取指定币种目录")
    parser.add_argument("--via-jina", action="store_true", help="通过 r.jina.ai 渲染动态 SPA 页面为 Markdown")
    args = parser.parse_args()

    targets = discover_providers(args.currency, args.provider)
    if not targets:
        print("⚠️ 未匹配到任何厂商配置，请检查 --provider 或 --currency 参数。", file=sys.stderr)
        return 1

    now_iso = dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    ok_cnt = 0
    fail_cnt = 0

    for item in targets:
        url = item["pricing_url"]
        out_file = SNAPSHOTS_DIR / item["currency"] / f"{item['provider']}.md"
        out_file.parent.mkdir(parents=True, exist_ok=True)
        print(f"🌐 正在抓取 [{item['currency'].upper()}] {item['label']} ({url}) ...")
        try:
            body, actual_url = fetch_url_content(url, via_jina=args.via_jina)
            # 若直连抓取文本过短（典型纯客户端 SPA 空壳），自动回退尝试一次 r.jina.ai 渲染
            if len(body) < 200 and not args.via_jina:
                try:
                    jina_body, jina_url = fetch_url_content(url, via_jina=True)
                    if len(jina_body) > len(body):
                        body, actual_url = jina_body, jina_url
                except Exception:
                    pass
            header = (
                f"---\n"
                f"provider: {item['provider']}\n"
                f"label: {item['label']}\n"
                f"source_yaml: {item['yaml_file']}\n"
                f"pricing_url: {url}\n"
                f"fetched_via: {actual_url}\n"
                f"fetched_at: {now_iso}\n"
                f"---\n\n"
            )
            out_file.write_text(header + body + "\n", encoding="utf-8")
            print(f"   ✅ 已保存至 {out_file.relative_to(ROOT_DIR)} ({len(body)} chars)")
            ok_cnt += 1
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            print(f"   ⚠️ 抓取失败 ({item['provider']}): {exc}", file=sys.stderr)
            fail_cnt += 1

    print(f"\n📋 快照抓取完成: 成功 {ok_cnt} 个, 失败 {fail_cnt} 个。")
    return 0 if ok_cnt > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
