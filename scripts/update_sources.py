#!/usr/bin/env python3
"""
影视仓 / TVBox 接口自动采集、解码、测活与发布生成器。

流程：
1. 读取 config/sources.json 中的多仓订阅、聚合网页与精选直连种子；
2. 自动抓取并提取候选接口 URL，去重；
3. 并发使用影视仓标准 UA (okhttp/3.15) 拉取、解码并体检（校验 sites 数量、spider jar 可达性、延迟）；
4. 综合打分排序，自动输出：
   - dist/dc.json     : 多仓订阅（推荐在影视仓中配置，第 1 条自动为最稳最优线路）
   - dist/tvbox.json  : 最优单仓配置（相对路径已绝对化，GitHub 链接可选加速）
   - dist/status.json : 本次体检报告
"""

from __future__ import annotations

import concurrent.futures
import datetime
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from tvbox_decoder import (
    HAS_CRYPTO,
    absolutize_config,
    decode_tvbox_payload,
    normalize_idna_url,
    resolve_spider_url,
    rewrite_github_url,
)

ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "sources.json"
DIST_DIR = ROOT_DIR / "dist"

# 忽略部分小站自签名/过期 HTTPS 证书（影视仓本身也会宽容处理）
SSL_CTX = ssl.create_default_context()
SSL_CTX.check_hostname = False
SSL_CTX.verify_mode = ssl.CERT_NONE

URL_REGEX = re.compile(r"https?://[^\s\"'<>()\[\]{}，。；、]+")
EXCLUDED_EXTS = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
    ".css", ".woff", ".woff2", ".ttf", ".mp4", ".mp3", ".apk",
    ".zip", ".rar", ".7z", ".exe", ".dmg", ".pdf",
)
EXCLUDED_HOSTS = (
    "w3.org", "schema.org", "googleapis.com", "gstatic.com",
    "baidu.com", "bdstatic.com", "bcebos.com", "qq.com",
    "weixin.qq.com", "bilibili.com", "youtube.com",
    "twitter.com", "t.me", "telegram.me",
)


@dataclass
class Candidate:
    name: str
    url: str
    origin: str
    priority: int = 5


@dataclass
class CheckResult:
    name: str
    url: str
    origin: str
    priority: int
    ok: bool = False
    format_type: str = "invalid"
    latency_ms: int = 99999
    sites_count: int = 0
    has_lives: bool = False
    spider_url: str = ""
    spider_ok: bool = False
    domestic_friendly: bool = True
    score: float = 0.0
    error: str = ""
    config_data: Optional[Dict[str, Any]] = field(default=None, repr=False)


def http_get(
    url: str,
    user_agent: str = "okhttp/3.15",
    timeout: int = 10,
    max_bytes: int = 3 * 1024 * 1024,
    extra_headers: Optional[Dict[str, str]] = None,
) -> Tuple[int, bytes, str, int]:
    """发起 HTTP GET 请求，返回 (status_code, body_bytes, final_url, latency_ms)。"""
    req_url = normalize_idna_url(url)
    headers = {
        "User-Agent": user_agent,
        "Accept": "*/*",
    }
    if extra_headers:
        headers.update(extra_headers)

    req = urllib.request.Request(req_url, headers=headers)
    t0 = time.monotonic()
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as resp:
        data = resp.read(max_bytes)
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        return resp.getcode() or 200, data, resp.geturl(), elapsed_ms


def is_github_raw(url: str) -> bool:
    host = (urlsplit(normalize_idna_url(url)).hostname or "").lower()
    return host in ("raw.githubusercontent.com", "github.com", "gist.githubusercontent.com")


def fetch_multi_repo_candidates(
    repo: Dict[str, Any],
    user_agent: str,
    timeout: int,
    github_proxies: List[str],
    depth: int = 0,
    visited: Optional[set] = None,
) -> List[Candidate]:
    """从上游多仓/总仓 JSON 中递归提取所有子接口 URL（最多展开 2 层）。"""
    if visited is None:
        visited = set()
    name = repo.get("name", "多仓")
    url = repo.get("url", "").strip()
    if not url or depth > 2:
        return []

    norm_key = normalize_idna_url(url).rstrip("/").lower()
    if norm_key in visited:
        return []
    visited.add(norm_key)

    urls_to_try = [url]
    if is_github_raw(url):
        urls_to_try = [rewrite_github_url(url, p) for p in github_proxies] + [url]

    for attempt_url in urls_to_try:
        try:
            _, body, final_url, _ = http_get(attempt_url, user_agent=user_agent, timeout=timeout)
            data, _ = decode_tvbox_payload(body, final_url)
            if not data:
                continue

            results: List[Candidate] = []
            # 总仓 storeHouse：递归展开每一个子多仓
            store_house = data.get("storeHouse")
            if isinstance(store_house, list) and depth < 2:
                for sh in store_house:
                    if not isinstance(sh, dict):
                        continue
                    sh_url = (sh.get("sourceUrl") or sh.get("url") or "").strip()
                    sh_name = (sh.get("sourceName") or sh.get("name") or name).strip()
                    if sh_url.startswith(("http://", "https://")):
                        results.extend(
                            fetch_multi_repo_candidates(
                                {"name": sh_name, "url": sh_url},
                                user_agent,
                                timeout,
                                github_proxies,
                                depth=depth + 1,
                                visited=visited,
                            )
                        )

            # 多仓 urls：收集为候选单仓
            items = data.get("urls") or []
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    sub_url = (item.get("url") or "").strip()
                    sub_name = (item.get("name") or name).strip()
                    if sub_url.startswith(("http://", "https://")):
                        results.append(Candidate(name=sub_name, url=sub_url, origin=f"multi:{name}", priority=6))

            if results:
                if depth == 0:
                    print(f"[采集] 多仓 {name} 提取到 {len(results)} 条候选线路")
                return results
        except Exception:
            continue

    if depth == 0:
        print(f"[采集] 多仓 {name} 抓取失败: {url}")
    return []


def fetch_web_page_candidates(
    page: Dict[str, Any],
    timeout: int,
) -> List[Candidate]:
    """从聚合网页 HTML 中智能提取候选 TVBox 接口链接。"""
    name = page.get("name", "聚合站")
    url = page.get("url", "").strip()
    if not url:
        return []

    try:
        _, body, _, _ = http_get(
            url,
            user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 Chrome/126.0 Safari/537.36",
            timeout=timeout,
            max_bytes=1024 * 1024,
        )
        html = body.decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"[采集] 聚合页 {name} 访问失败: {e}")
        return []

    raw_urls = URL_REGEX.findall(html)
    results: List[Candidate] = []
    seen = set()
    for u in raw_urls:
        u = u.rstrip(".,;:!?\"'")
        lower = u.lower()
        if lower in seen:
            continue
        if any(lower.endswith(ext) for ext in EXCLUDED_EXTS):
            continue
        host = (urlsplit(normalize_idna_url(u)).hostname or "").lower()
        if any(host == h or host.endswith("." + h) for h in EXCLUDED_HOSTS):
            continue
        # 启发式筛选：包含 json、/tv、api、box、kstore、nxog 等常见影视接口特征
        if any(kw in lower for kw in (".json", "/tv", "api", "tvbox", "kstore", "nxog", "m.json", "dc")):
            seen.add(lower)
            results.append(Candidate(name=f"{name}-{len(results)+1}", url=u, origin=f"web:{name}", priority=5))

    print(f"[采集] 聚合页 {name} 提取到 {len(results)} 条候选链接")
    return results


def check_spider_alive(spider_url: str, user_agent: str, timeout: int) -> bool:
    """验证 spider 指向的 jar 文件是否真实可下载。"""
    if not spider_url or not spider_url.startswith(("http://", "https://")):
        return False
    try:
        status, data, _, _ = http_get(
            spider_url,
            user_agent=user_agent,
            timeout=min(timeout, 8),
            max_bytes=2048,
            extra_headers={"Range": "bytes=0-1023"},
        )
        return status in (200, 206) and len(data) > 64
    except Exception:
        return False


def check_candidate(
    cand: Candidate,
    user_agent: str,
    timeout: int,
    min_sites: int,
    github_proxies: List[str],
) -> CheckResult:
    """对单个候选接口做完整体检（连通性、解码、sites 数量、spider 存活、国内直连友好度）。"""
    res = CheckResult(
        name=cand.name,
        url=cand.url,
        origin=cand.origin,
        priority=cand.priority,
        domestic_friendly=not is_github_raw(cand.url),
    )

    urls_to_try = [cand.url]
    if is_github_raw(cand.url) and github_proxies:
        # 优先使用国内加速前缀，依次回退
        urls_to_try = [rewrite_github_url(cand.url, p) for p in github_proxies]

    status, body, final_url, latency_ms = 0, b"", "", 99999
    last_err = ""
    for attempt_url in urls_to_try:
        try:
            status, body, final_url, latency_ms = http_get(attempt_url, user_agent=user_agent, timeout=timeout)
            if status == 200 and body:
                res.url = attempt_url
                res.domestic_friendly = not is_github_raw(attempt_url)
                res.latency_ms = latency_ms
                last_err = ""
                break
            last_err = f"HTTP {status}"
        except Exception as e:
            last_err = f"请求失败: {type(e).__name__}"

    if last_err or not body:
        res.error = last_err or "空响应"
        return res

    parsed, fmt = decode_tvbox_payload(body, final_url)
    res.format_type = fmt

    if parsed is None:
        if fmt == "encrypted_needs_crypto":
            res.error = "加密接口（需安装 pycryptodome 解码）"
        else:
            res.error = "非有效 TVBox JSON 配置"
        return res

    # 如果它本身其实是一个多仓配置而不是单仓，则不作为单仓纳入
    if "urls" in parsed and not parsed.get("sites"):
        res.error = "多仓索引文件（非单仓）"
        return res

    sites = parsed.get("sites")
    if not isinstance(sites, list) or len(sites) < min_sites:
        res.error = f"有效站点不足 ({len(sites) if isinstance(sites, list) else 0} < {min_sites})"
        return res

    valid_sites = [s for s in sites if isinstance(s, dict) and s.get("key") and s.get("api")]
    if len(valid_sites) < min_sites:
        res.error = f"有效站点结构不足 ({len(valid_sites)})"
        return res

    res.sites_count = len(valid_sites)
    res.has_lives = bool(parsed.get("lives"))

    # 检查 spider jar 存活
    spider_raw = parsed.get("spider", "")
    if isinstance(spider_raw, str) and spider_raw.strip():
        spider_url = resolve_spider_url(spider_raw, final_url)
        if is_github_raw(spider_url) and github_proxies:
            spider_url = rewrite_github_url(spider_url, github_proxies[0])
        res.spider_url = spider_url
        res.spider_ok = check_spider_alive(spider_url, user_agent=user_agent, timeout=timeout)
    else:
        # 少数纯采集/JS 源不依赖 jar
        res.spider_ok = True

    res.ok = True
    res.config_data = parsed

    # 综合评分：spider 存活 (+40) + 基础优先级 (*3) + 站点数封顶 (+20) + 直播 (+5) + 延迟加分 (+25)
    latency_score = max(0.0, 25.0 - (res.latency_ms / 200.0))
    sites_score = min(20.0, res.sites_count * 0.4)
    spider_score = 40.0 if res.spider_ok else 0.0
    lives_score = 5.0 if res.has_lives else 0.0
    domestic_score = 10.0 if res.domestic_friendly else 0.0
    res.score = round(
        spider_score + cand.priority * 3.0 + sites_score + lives_score + domestic_score + latency_score,
        2,
    )
    return res


def deduplicate_candidates(candidates: List[Candidate]) -> List[Candidate]:
    """按规范化 URL 去重，保留优先级更高的条目。"""
    best_by_url: Dict[str, Candidate] = {}
    for c in candidates:
        key = normalize_idna_url(c.url).rstrip("/").lower()
        if key not in best_by_url or c.priority > best_by_url[key].priority:
            best_by_url[key] = c
    return list(best_by_url.values())


def main() -> int:
    if not CONFIG_PATH.exists():
        print(f"配置文件不存在: {CONFIG_PATH}", file=sys.stderr)
        return 1

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    settings = cfg.get("settings", {})
    user_agent = settings.get("user_agent", "okhttp/3.15")
    timeout = int(settings.get("timeout_seconds", 10))
    max_workers = int(settings.get("max_workers", 12))
    min_sites = int(settings.get("min_sites", 3))
    max_dc_urls = int(settings.get("max_dc_urls", 25))
    github_proxies = settings.get("github_proxies", [])
    rewrite_gh = bool(settings.get("rewrite_github_in_single", True))

    print(f"=== 影视仓自动测活开始 (AES解码支持: {HAS_CRYPTO}) ===")

    candidates: List[Candidate] = []

    # 1. 精选直连种子
    for item in cfg.get("direct_urls", []):
        u = item.get("url", "").strip()
        if u:
            candidates.append(
                Candidate(
                    name=item.get("name", "未命名"),
                    url=u,
                    origin="direct",
                    priority=int(item.get("priority", 8)),
                )
            )

    # 2. 并发拉取上游多仓与聚合网页
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futs = []
        for repo in cfg.get("multi_repos", []):
            futs.append(pool.submit(fetch_multi_repo_candidates, repo, user_agent, timeout, github_proxies))
        for page in cfg.get("web_pages", []):
            futs.append(pool.submit(fetch_web_page_candidates, page, timeout))
        for fut in concurrent.futures.as_completed(futs):
            try:
                candidates.extend(fut.result())
            except Exception as e:
                print(f"[采集异常] {e}")

    candidates = deduplicate_candidates(candidates)
    print(f"[去重] 共收集 {len(candidates)} 条待检测候选接口，开始并发测活...")

    # 3. 并发体检
    results: List[CheckResult] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(check_candidate, c, user_agent, timeout, min_sites, github_proxies)
            for c in candidates
        ]
        for fut in concurrent.futures.as_completed(futs):
            r = fut.result()
            results.append(r)
            status_tag = "OK " if r.ok else "ERR"
            detail = (
                f"score={r.score} sites={r.sites_count} spider={'OK' if r.spider_ok else 'FAIL'} {r.latency_ms}ms [{r.format_type}]"
                if r.ok
                else r.error
            )
            print(f"  [{status_tag}] {r.name:<14} | {detail} | {r.url}")

    healthy = [r for r in results if r.ok]
    healthy.sort(key=lambda x: x.score, reverse=True)

    # 优先保留 spider 存活的源；若全部 spider 探测失败则退回全部健康源
    spider_healthy = [r for r in healthy if r.spider_ok]
    final_list = spider_healthy if spider_healthy else healthy

    if not final_list:
        print("错误：本次未检测到任何可用接口，保留旧文件不覆盖。", file=sys.stderr)
        return 2

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    now_bj = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    now_str = now_bj.strftime("%Y-%m-%d %H:%M:%S +0800")
    short_ts = now_bj.strftime("%m-%d %H:%M")

    # 4. 生成多仓配置 dist/dc.json（影视仓配置此地址即可无感自动用第 1 条最稳线路）
    dc_urls = []
    seen_names: Dict[str, int] = {}
    for idx, r in enumerate(final_list[:max_dc_urls], start=1):
        base_name = r.name
        seen_names[base_name] = seen_names.get(base_name, 0) + 1
        display_name = base_name if seen_names[base_name] == 1 else f"{base_name}-{seen_names[base_name]}"
        if idx == 1:
            display_name = f"★推荐-{display_name} [{short_ts}]"
        dc_urls.append({"url": r.url, "name": display_name})

    dc_payload = {"urls": dc_urls}
    (DIST_DIR / "dc.json").write_text(json.dumps(dc_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    # 5. 生成最优单仓配置 dist/tvbox.json（取第 1 名，自动把相对路径转为绝对路径）
    best = final_list[0]
    gh_proxy = github_proxies[0] if (rewrite_gh and github_proxies) else ""
    best_config = absolutize_config(best.config_data or {}, best.url, github_proxy=gh_proxy)
    (DIST_DIR / "tvbox.json").write_text(json.dumps(best_config, ensure_ascii=False, indent=2), encoding="utf-8")

    # 6. 生成健康报告 dist/status.json
    status_payload = {
        "updated_at": now_str,
        "total_checked": len(results),
        "healthy_count": len(final_list),
        "best_source": {
            "name": best.name,
            "url": best.url,
            "sites_count": best.sites_count,
            "latency_ms": best.latency_ms,
            "spider_ok": best.spider_ok,
            "score": best.score,
        },
        "sources": [
            {
                "name": r.name,
                "url": r.url,
                "origin": r.origin,
                "format": r.format_type,
                "sites_count": r.sites_count,
                "spider_ok": r.spider_ok,
                "latency_ms": r.latency_ms,
                "score": r.score,
            }
            for r in final_list[:max_dc_urls]
        ],
    }
    (DIST_DIR / "status.json").write_text(json.dumps(status_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n=== 完成！共 {len(final_list)}/{len(results)} 条接口可用 ===")
    print(f"最佳线路: {best.name} ({best.url}) | {best.sites_count} 站点 | {best.latency_ms}ms")
    print(f"已生成:\n  - {DIST_DIR / 'dc.json'}\n  - {DIST_DIR / 'tvbox.json'}\n  - {DIST_DIR / 'status.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
