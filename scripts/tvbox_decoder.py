#!/usr/bin/env python3
"""
TVBox / 影视仓配置解码与规范化工具。
支持：
1. 剥离 TVBox JSON 中常见的 // 行注释与 /* */ 块注释
2. 解码图片伪装 Base64（内容包含 **<base64>）
3. 解码 TVBox 常见 AES-128-CBC / AES-128-ECB 十六进制密文（需要 pycryptodome）
4. 将配置中的相对路径（如 ./xxx.jar、./lib/xxx.json）转为绝对 URL
5. 可选将 raw.githubusercontent.com 替换为国内直连加速地址
"""

from __future__ import annotations

import base64
import json
import re
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import unpad

    HAS_CRYPTO = True
except ImportError:
    HAS_CRYPTO = False


def normalize_idna_url(url: str) -> str:
    """将含中文域名的 URL 转换为 Punycode，避免 urllib 请求失败。"""
    url = url.strip()
    if not url:
        return url
    parts = urlsplit(url)
    if not parts.netloc:
        return url
    host = parts.hostname or ""
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except Exception:
        ascii_host = host
    netloc = ascii_host
    if parts.port:
        netloc = f"{ascii_host}:{parts.port}"
    if parts.username:
        auth = parts.username
        if parts.password:
            auth = f"{auth}:{parts.password}"
        netloc = f"{auth}@{netloc}"
    safe_path = quote(parts.path, safe="/:@!$&'()*+,;=-._~%")
    safe_query = quote(parts.query, safe="=&/:@!$'()*+,;?-._~%")
    return urlunsplit((parts.scheme, netloc, safe_path, safe_query, parts.fragment))


def strip_json_comments(text: str) -> str:
    """安全剥离 JSON 中的 // 和 /* */ 注释，不影响字符串字面量内的 URL（如 http://）。"""
    result = []
    i = 0
    n = len(text)
    in_string = False
    escape = False

    while i < n:
        ch = text[i]
        if in_string:
            result.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            result.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] not in ("\r", "\n"):
                i += 1
            continue

        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue

        result.append(ch)
        i += 1

    cleaned = "".join(result)
    # 去除对象或数组末尾多余的尾随逗号
    cleaned = re.sub(r",(\s*[}\]])", r"\1", cleaned)
    return cleaned.strip()


def try_parse_json(text: str) -> Optional[Dict[str, Any]]:
    """尝试将文本解析为 JSON dict（自动容错 BOM 与注释）。"""
    if not text:
        return None
    text = text.lstrip("\ufeff").strip()
    if not text:
        return None

    for candidate in (text, strip_json_comments(text)):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _pad_key_16(raw: bytes) -> bytes:
    if len(raw) >= 16:
        return raw[:16]
    return raw.ljust(16, b"0")


def _try_aes_cbc_hex(text: str) -> Optional[str]:
    """
    TVBox 经典 CBC 加密格式：
    2423<hex_key>2324<hex_ciphertext><26位hex_iv>
    其中 2423 = "$#", 2324 = "#$"
    """
    if not HAS_CRYPTO:
        return None
    s = text.strip()
    if not re.fullmatch(r"[0-9a-fA-F]+", s):
        return None
    if not s.startswith("2423") or "2324" not in s or len(s) < 60:
        return None

    try:
        idx = s.index("2324")
        key_hex = s[4:idx]
        key_bytes = _pad_key_16(bytes.fromhex(key_hex))
        iv_hex = s[-26:]
        iv_bytes = _pad_key_16(bytes.fromhex(iv_hex))
        cipher_hex = s[idx + 4 : -26]
        ciphertext = bytes.fromhex(cipher_hex)
        cipher = AES.new(key_bytes, AES.MODE_CBC, iv_bytes)
        plain = unpad(cipher.decrypt(ciphertext), AES.block_size)
        return plain.decode("utf-8", errors="ignore")
    except Exception:
        return None


def _try_aes_ecb_hex(text: str, key_hint: str = "") -> Optional[str]:
    """尝试以给定 key_hint 做 AES-128-ECB 解密。"""
    if not HAS_CRYPTO or not key_hint:
        return None
    s = text.strip()
    if not re.fullmatch(r"[0-9a-fA-F]+", s) or len(s) % 32 != 0:
        return None
    try:
        key_bytes = _pad_key_16(key_hint.encode("utf-8"))
        cipher = AES.new(key_bytes, AES.MODE_ECB)
        plain = unpad(cipher.decrypt(bytes.fromhex(s)), AES.block_size)
        return plain.decode("utf-8", errors="ignore")
    except Exception:
        return None


def decode_tvbox_payload(raw_bytes: bytes, source_url: str = "") -> Tuple[Optional[Dict[str, Any]], str]:
    """
    将原始 HTTP 响应字节解码为 TVBox 配置 dict。
    返回: (parsed_dict_or_None, format_label)
    format_label 可为: "json", "base64_image", "aes_cbc", "aes_ecb", "encrypted_unknown", "invalid"
    """
    if not raw_bytes:
        return None, "invalid"

    # 1. 直接尝试作为 UTF-8 JSON 解析
    text = raw_bytes.decode("utf-8", errors="ignore").strip()
    parsed = try_parse_json(text)
    if parsed is not None:
        return parsed, "json"

    # 2. 检测图片伪装 **<base64>
    marker_idx = raw_bytes.find(b"**")
    if marker_idx != -1:
        b64_part = raw_bytes[marker_idx + 2 :].strip()
        # 过滤非 base64 尾随字符
        b64_clean = re.sub(rb"[^A-Za-z0-9+/=]", b"", b64_part)
        if len(b64_clean) > 16:
            try:
                decoded = base64.b64decode(b64_clean).decode("utf-8", errors="ignore")
                parsed = try_parse_json(decoded)
                if parsed is not None:
                    return parsed, "base64_image"
                # 有些图片伪装内部还套了一层 AES CBC
                cbc_plain = _try_aes_cbc_hex(decoded)
                if cbc_plain:
                    parsed = try_parse_json(cbc_plain)
                    if parsed is not None:
                        return parsed, "aes_cbc"
            except Exception:
                pass

    # 3. 检测纯文本 AES-CBC 十六进制密文
    cbc_plain = _try_aes_cbc_hex(text)
    if cbc_plain:
        parsed = try_parse_json(cbc_plain)
        if parsed is not None:
            return parsed, "aes_cbc"

    # 4. 检测基于 URL 的 AES-ECB
    if source_url:
        ecb_plain = _try_aes_ecb_hex(text, source_url)
        if ecb_plain:
            parsed = try_parse_json(ecb_plain)
            if parsed is not None:
                return parsed, "aes_ecb"

    # 5. 如果看起来是十六进制密文但缺少 pycryptodome，标记为 encrypted_unknown
    if text.startswith("2423") and "2324" in text:
        return None, "encrypted_needs_crypto"

    return None, "invalid"


def resolve_spider_url(spider_value: str, base_url: str) -> str:
    """从 spider 字段提取真实可访问的 jar URL（去掉 ;md5;... 并解析相对路径）。"""
    if not spider_value or not isinstance(spider_value, str):
        return ""
    jar_part = spider_value.split(";")[0].strip()
    if not jar_part:
        return ""
    if jar_part.startswith(("http://", "https://")):
        return jar_part
    return urljoin(base_url, jar_part)


def rewrite_github_url(url: str, proxy_prefix: str) -> str:
    """将 raw.githubusercontent.com 链接重写为国内加速前缀。"""
    if not proxy_prefix or not url:
        return url
    if "raw.githubusercontent.com" in url and not url.startswith(proxy_prefix):
        # 避免重复套代理
        m = re.search(r"(https?://raw\.githubusercontent\.com/.+)", url)
        if m:
            return proxy_prefix.rstrip("/") + "/" + m.group(1)
    return url


def absolutize_config(
    config: Dict[str, Any],
    base_url: str,
    github_proxy: str = "",
) -> Dict[str, Any]:
    """
    将单仓配置中的相对路径（spider、sites.ext、sites.api、lives.url 等）转为绝对 URL，
    这样即使把 JSON 托管到 Gitee 上，投影仪依然能正确加载原站的 jar 和子规则。
    """
    def _fix_url(val: str) -> str:
        val_s = val.strip()
        if val_s.startswith("./") or val_s.startswith("../"):
            abs_u = urljoin(base_url, val_s)
            return rewrite_github_url(abs_u, github_proxy)
        if val_s.startswith(("http://", "https://")):
            return rewrite_github_url(val_s, github_proxy)
        return val

    result = json.loads(json.dumps(config, ensure_ascii=False))

    # 1. 处理 spider（可能带有 ;md5;xxx）
    spider = result.get("spider")
    if isinstance(spider, str) and spider.strip():
        parts = spider.split(";")
        parts[0] = _fix_url(parts[0])
        result["spider"] = ";".join(parts)

    # 2. 处理 sites 中的 api / ext / jar
    sites = result.get("sites")
    if isinstance(sites, list):
        for site in sites:
            if not isinstance(site, dict):
                continue
            for field in ("api", "ext", "jar"):
                v = site.get(field)
                if isinstance(v, str):
                    if field == "jar" and ";" in v:
                        p = v.split(";")
                        p[0] = _fix_url(p[0])
                        site[field] = ";".join(p)
                    else:
                        site[field] = _fix_url(v)

    # 3. 处理 lives 中的 url
    lives = result.get("lives")
    if isinstance(lives, list):
        for live in lives:
            if isinstance(live, dict) and isinstance(live.get("url"), str):
                live["url"] = _fix_url(live["url"])

    return result
