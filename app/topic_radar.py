#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""选题雷达：从 GitHub / arXiv 拉取最新项目与论文，去重、打分、入库。

只依赖 Python 标准库，任何一步失败都不会抛到调用方（返回 warnings），
因为选题源随时可能限流或改接口，雷达不应该因此整个挂掉。
"""

import concurrent.futures
import difflib
import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

UA = {"User-Agent": "wechat-article-agent/1.0 (+topic-radar)"}
ARXIV_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
}

# 领域关键词：命中越多，选题分越高。分组只是给理由用的。
DOMAIN_KEYWORDS = {
    "机器人本体": ["humanoid", "robot", "robotic", "quadruped", "manipulator", "gripper",
                   "actuator", "legged", "locomotion", "人形机器人", "机器人"],
    "具身智能": ["embodied", "vla", "vision-language-action", "world model", "sim2real",
                 "manipulation", "teleoperation", "具身智能", "操作"],
    "模型与算法": ["foundation model", "diffusion policy", "reinforcement learning",
                   "imitation learning", "policy learning", "transformer", "vlm"],
    "产业动态": ["funding", "series a", "ipo", "量产", "融资", "开源"],
}


def _now() -> float:
    return time.time()


def _http_get(url: str, timeout: int = 25, retries: int = 3, backoff: float = 3.0) -> bytes:
    """带退避重试的 GET。arXiv / GitHub 都会偶发 429，重试比直接失败划算得多。"""
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
                continue
            raise
        except Exception as e:  # noqa: BLE001
            last = e
            if attempt < retries - 1:
                time.sleep(backoff * (attempt + 1))
                continue
            raise
    raise last  # pragma: no cover


def _norm_title(t: str) -> str:
    t = html.unescape(t or "").lower()
    t = re.sub(r"[^\w\u4e00-\u9fff]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


_ARXIV_ID_RE = re.compile(r"^\d{4}\.\d{4,5}$")


def _norm_url(u: str) -> str:
    u = (u or "").strip().lower()
    u = re.sub(r"^https?://", "", u)
    u = re.sub(r"^www\.", "", u)
    u = u.rstrip("/")
    # 1) arXiv 的版本号 vN 不参与同一性判断。
    #    arXiv API 返回的是 https://arxiv.org/abs/2609.40177v1，
    #    而 HuggingFace 每日论文返回的是不带 vN 的同一篇论文 ——
    #    不剥版本号会让同一篇论文在同一轮里入库两次（已实测漏网 5 对）。
    m = re.match(r"arxiv\.org/(?:abs|pdf)/([^/]+?)(?:v\d+)?$", u)
    if m:
        return "arxiv.org/abs/" + m.group(1)
    # 2) HuggingFace 的 /papers/<arxiv-id> 就是同一篇 arXiv 论文，统一归到 arXiv 域名。
    m = re.match(r"huggingface\.co/papers/([^/]+?)(?:v\d+)?$", u)
    if m and _ARXIV_ID_RE.match(m.group(1)):
        return "arxiv.org/abs/" + m.group(1)
    return u


def fingerprint(item: dict) -> str:
    """去重指纹：优先用规范化 URL，其次标题。"""
    u = _norm_url(item.get("url", ""))
    if u:
        return u
    return "title:" + _norm_title(item.get("title", ""))


# --------------------------------------------------------------------------
# GitHub
# --------------------------------------------------------------------------

def _github_query(kw, since, per_query, sort="stars"):
    q = "%s created:>%s" % (kw, since)
    url = ("https://api.github.com/search/repositories?"
           + urllib.parse.urlencode({
               "q": q, "sort": sort, "order": "desc", "per_page": per_query}))
    return json.loads(_http_get(url).decode("utf-8", "replace"))


def fetch_github(keywords, days=30, per_query=12, min_stars=0, progress=None):
    """用 GitHub 搜索 API 找最近创建的高星项目。

    多关键词并发发请求（匿名限流是 10 次/分钟，5-6 个关键词并发不会踩线），
    单个关键词失败只记 warning，不影响其它关键词。
    """
    since = time.strftime("%Y-%m-%d", time.localtime(_now() - days * 86400))
    out, warnings = [], []
    seen_ids = set()

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max(1, len(keywords)))) as ex:
        futures = {ex.submit(_github_query, kw, since, per_query): kw for kw in keywords}
        results = []
        for fut in concurrent.futures.as_completed(futures):
            kw = futures[fut]
            try:
                results.append((kw, fut.result()))
            except urllib.error.HTTPError as e:
                warnings.append("GitHub 检索 %r 失败：HTTP %s（匿名接口限流，10 次/分钟，稍后重试即可）"
                                % (kw, e.code))
                if progress:
                    progress("GitHub %r 失败：HTTP %s" % (kw, e.code))
            except Exception as e:  # noqa: BLE001
                warnings.append("GitHub 检索 %r 失败：%s" % (kw, e))
                if progress:
                    progress("GitHub %r 失败：%s" % (kw, e))

    for kw, data in results:
        if progress:
            progress("GitHub %r：拿到 %d 个仓库" % (kw, len(data.get("items", []))))
        for repo in data.get("items", []):
            rid = repo.get("id")
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            stars = repo.get("stargazers_count", 0) or 0
            if stars < min_stars:
                continue
            created = (repo.get("created_at") or "")[:10]
            age_days = max(0.0, (_now() - _parse_iso(repo.get("created_at"))) / 86400.0)
            out.append({
                "source": "github",
                "title": repo.get("full_name") or repo.get("name"),
                "summary": (repo.get("description") or "").strip(),
                "url": repo.get("html_url"),
                "published": created,
                "age_days": round(age_days, 1),
                "stars": stars,
                "forks": repo.get("forks_count", 0) or 0,
                "language": repo.get("language") or "",
                "topics": repo.get("topics") or [],
                "extra": {
                    "open_issues": repo.get("open_issues_count", 0),
                    "pushed_at": (repo.get("pushed_at") or "")[:10],
                    "homepage": repo.get("homepage") or "",
                },
            })
    return out, warnings


def _parse_iso(s):
    if not s:
        return _now()
    s = s.replace("Z", "+00:00")
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s[:len(fmt) + 6], fmt)) if "%z" not in fmt \
                else time.mktime(time.strptime(s[:19], "%Y-%m-%dT%H:%M:%S"))
        except Exception:  # noqa: BLE001
            continue
    try:
        return time.mktime(time.strptime(s[:10], "%Y-%m-%d"))
    except Exception:  # noqa: BLE001
        return _now()


# --------------------------------------------------------------------------
# arXiv
# --------------------------------------------------------------------------

def _arxiv_feed(category, max_results, timeout=90):
    """单个分类一次请求。分类分开查比 OR 合查快得多，也不容易整体超时。"""
    url = ("http://export.arxiv.org/api/query?"
           + urllib.parse.urlencode({
               "search_query": "cat:%s" % category,
               "sortBy": "submittedDate",
               "sortOrder": "descending",
               "max_results": max_results}))
    return ET.fromstring(_http_get(url, timeout=timeout, retries=2).decode("utf-8", "replace"))


def fetch_arxiv(categories=("cs.RO", "cs.AI", "cs.LG"), days=14, max_results=25, progress=None):
    """逐分类拉 arXiv 最新投稿。

    arXiv 的公开 API 相当不稳定（429/503/读超时都很常见），所以：
    每个分类独立请求、独立失败，一个挂了不影响其它分类。
    """
    out, warnings = [], []
    root = None
    for cat in categories:
        try:
            root = _arxiv_feed(cat, max_results)
        except Exception as e:  # noqa: BLE001
            warnings.append("arXiv %s 拉取失败：%s" % (cat, e))
            if progress:
                progress("arXiv %s 拉取失败：%s" % (cat, e))
            continue
        got = 0
        cutoff = _now() - days * 86400
        entries = root.findall("atom:entry", ARXIV_NS)
        out.extend(_arxiv_entries(entries, cutoff, cat))
        got = len(entries)
        if progress:
            progress("arXiv %s：%d 条投稿" % (cat, got))
        time.sleep(1.0)  # arXiv 官方建议请求间隔 ≥ 3s，这里折中一下
    return out, warnings


def _arxiv_entries(entries, cutoff, category):
    out = []
    for entry in entries:
        aid = (entry.findtext("atom:id", "", ARXIV_NS) or "").strip()
        title = (entry.findtext("atom:title", "", ARXIV_NS) or "").strip()
        summary = re.sub(r"\s+", " ", (entry.findtext("atom:summary", "", ARXIV_NS) or "")).strip()
        published = (entry.findtext("atom:published", "", ARXIV_NS) or "")[:10]
        authors = [a.findtext("atom:name", "", ARXIV_NS)
                   for a in entry.findall("atom:author", ARXIV_NS)]
        primary = entry.find("arxiv:primary_category", ARXIV_NS)
        primary_cat = primary.get("term") if primary is not None else category
        comment = (entry.findtext("arxiv:comment", "", ARXIV_NS) or "").strip()
        journal = (entry.findtext("arxiv:journal_ref", "", ARXIV_NS) or "").strip()
        pub_ts = _parse_iso(published)
        if pub_ts < cutoff:
            continue
        out.append({
            "source": "arxiv",
            "title": re.sub(r"\s+", " ", title),
            "summary": summary,
            "url": aid,
            "published": published,
            "age_days": round(max(0.0, (_now() - pub_ts) / 86400.0), 1),
            "authors": [a for a in authors if a][:6],
            "category": primary_cat,
            "extra": {"comment": comment, "journal_ref": journal, "via": "arxiv-api",
                      "pdf": aid.replace("/abs/", "/pdf/")},
        })
    return out


def fetch_hf_papers(days=7, limit=50, progress=None):
    """HuggingFace Daily Papers 作为 arXiv 的备用/补充入口。

    arXiv 官方 API 经常 429/503，而 HF 的每日论文榜又快又稳，且条目本身就是 arXiv 论文。
    两条路都走，靠 URL 指纹自然去重。
    """
    out, warnings = [], []
    url = "https://huggingface.co/api/daily_papers?limit=%d" % limit
    try:
        data = json.loads(_http_get(url, timeout=40).decode("utf-8", "replace"))
    except Exception as e:  # noqa: BLE001
        warnings.append("HuggingFace 每日论文拉取失败：%s" % e)
        return out, warnings
    if not isinstance(data, list):
        return out, warnings

    cutoff = _now() - days * 86400
    for row in data:
        try:
            paper = row.get("paper") or {}
            pid = str(paper.get("id") or row.get("paper_id") or "").strip()
            title = (row.get("title") or paper.get("title") or "").strip()
            if not title:
                continue
            published = (row.get("publishedAt") or paper.get("publishedAt") or "")[:10]
            pub_ts = _parse_iso(published)
            if pub_ts < cutoff:
                continue
            arxiv_id = pid if re.match(r"^\d{4}\.\d{4,5}(v\d+)?$", pid) else ""
            link = ("https://arxiv.org/abs/%s" % arxiv_id) if arxiv_id else \
                ("https://huggingface.co/papers/%s" % pid)
            authors = [a.get("name") for a in (paper.get("authors") or []) if isinstance(a, dict)]
            out.append({
                "source": "arxiv",
                "title": re.sub(r"\s+", " ", title),
                "summary": re.sub(r"\s+", " ", (row.get("summary") or paper.get("summary") or "")).strip(),
                "url": link,
                "published": published,
                "age_days": round(max(0.0, (_now() - pub_ts) / 86400.0), 1),
                "authors": [a for a in authors if a][:6],
                "category": (paper.get("category") or ""),
                "extra": {"via": "huggingface-daily", "upvotes": row.get("upvotes"),
                          "hf_url": "https://huggingface.co/papers/%s" % pid,
                          "pdf": ("https://arxiv.org/pdf/%s" % arxiv_id) if arxiv_id else ""},
            })
        except Exception:  # noqa: BLE001
            continue
    if progress:
        progress("HuggingFace 每日论文：%d 条" % len(out))
    return out, warnings


# --------------------------------------------------------------------------
# 去重 / 打分
# --------------------------------------------------------------------------

def dedupe(items, known_fingerprints, fuzzy_ratio=0.92):
    """先按指纹去掉历史重复，再在本次批次内做模糊标题去重。"""
    kept, dropped, titles = [], [], []
    for it in items:
        fp = fingerprint(it)
        if fp in known_fingerprints:
            dropped.append((it, "历史重复"))
            continue
        nt = _norm_title(it.get("title", ""))
        dup_of = None
        for prev_nt, prev in titles:
            if not nt or not prev_nt:
                continue
            if difflib.SequenceMatcher(None, nt, prev_nt).ratio() >= fuzzy_ratio:
                dup_of = prev
                break
        if dup_of is not None:
            # 被模糊判重丢掉的条目也要写进指纹集合，否则下一轮检索又会原样入库。
            known_fingerprints.add(fp)
            dropped.append((it, "与本批《%s》疑似同一选题" % dup_of.get("title")))
            continue
        kept.append(it)
        titles.append((nt, it))
        known_fingerprints.add(fp)
    return kept, dropped


def score(item, config=None):
    """启发式打分 0-100，并给出可解释的理由。分数只是排序建议，最终由人/ Agent 定夺。

    config 可选，用于读入「入池闸门」：boost_keywords 命中加分、exclude_keywords 命中直接淘汰（score=-1）。
    """
    reasons = []
    s = 0.0

    age = item.get("age_days", 999)
    if age <= 3:
        s += 30; reasons.append("3 天内发布")
    elif age <= 7:
        s += 24; reasons.append("一周内发布")
    elif age <= 14:
        s += 16; reasons.append("两周内发布")
    elif age <= 30:
        s += 8
    else:
        s += 2

    if item.get("source") == "github":
        stars = item.get("stars", 0) or 0
        if stars > 0:
            s += min(30.0, 6.0 * math.log10(stars + 1) * 2)
        if stars >= 1000:
            reasons.append("已破千星（%s★）" % stars)
        elif stars >= 200:
            reasons.append("%s★ 增速可观" % stars)
        if item.get("extra", {}).get("pushed_at"):
            pushed_age = max(0.0, (_now() - _parse_iso(item["extra"]["pushed_at"])) / 86400.0)
            if pushed_age <= 7:
                s += 6; reasons.append("一周内仍在更新")
    else:
        s += 14  # 论文默认给一点基础分
        cat = item.get("category", "")
        if cat in ("cs.RO", "cs.AI", "cs.LG", "cs.CV"):
            s += 6
        if item.get("extra", {}).get("comment"):
            reasons.append("作者备注：" + item["extra"]["comment"][:60])
        if item.get("extra", {}).get("journal_ref"):
            s += 4; reasons.append("已有期刊/会议收录")
        up = item.get("extra", {}).get("upvotes")
        if up:
            s += min(12.0, 3.0 * math.log10(up + 1) * 2)
            if up >= 20:
                reasons.append("HF 每日论文 %s 赞" % up)

    text = " ".join([item.get("title", ""), item.get("summary", ""),
                     " ".join(item.get("topics", []) or [])]).lower()
    hits = []
    for group, kws in DOMAIN_KEYWORDS.items():
        if any(k in text for k in kws):
            hits.append(group)
    s += min(20.0, 7.0 * len(hits))
    if hits:
        reasons.append("命中" + "/".join(hits))

    # 入池闸门（用户自定义）：加分词命中 +5/个（上限 +15），排除词命中直接淘汰
    excluded = False
    if config:
        for kw in (config.get("boost_keywords") or []):
            if kw and kw.lower() in text:
                s += 5
                reasons.append("命中加分词「%s」" % kw)
        for kw in (config.get("exclude_keywords") or []):
            if kw and kw.lower() in text:
                excluded = True
                reasons.append("命中排除词「%s」，直接淘汰" % kw)
                break

    # 降噪：纯清单仓库、无描述的仓库、教程/课程类内容通常不值得写成公众号文章
    if item.get("source") == "github":
        name = (item.get("title") or "").lower()
        if name.startswith("awesome-") or "/awesome-" in name:
            s -= 18; reasons.append("疑似清单仓库，深度有限")
        if not (item.get("summary") or "").strip():
            s -= 12; reasons.append("仓库无描述，信息量不足")
        if any(k in name for k in ("tutorial", "course", "homework", "dotfiles", "template")):
            s -= 15; reasons.append("教程/模板类，不适合做选题")
        if any(k in name for k in ("interview", "leetcode", "roadmap")):
            s -= 15; reasons.append("求职/学习路线类，与账号定位不符")

    item["score"] = -1 if excluded else int(max(0, min(100, round(s))))
    item["reasons"] = reasons
    return item


def run_scan(config, known_fingerprints, progress=None):
    """执行一次完整检索，返回 (新增选题列表, 统计, 警告)。

    progress(text) 会在每个数据源有结果时被调用，让前端能在 1-2 分钟的检索里看到动静。
    三个数据源互相独立：任何一个挂掉，剩下的结果照常入库。
    """
    warnings = []

    def note(msg):
        if progress:
            try:
                progress(msg)
            except Exception:  # noqa: BLE001
                pass

    gh_kw = config.get("github_keywords") or DEFAULT_CONFIG["github_keywords"]
    gh_days = int(config.get("github_days", 30))
    arx_cats = config.get("arxiv_categories") or DEFAULT_CONFIG["arxiv_categories"]
    arx_days = int(config.get("arxiv_days", 14))

    note("① 检索 GitHub（%d 组关键词，%d 天内新建）…" % (len(gh_kw), gh_days))
    gh, w1 = fetch_github(gh_kw, days=gh_days, progress=note)
    warnings += w1

    note("② 检索 HuggingFace 每日论文榜（快、稳，作为 arXiv 的兜底）…")
    hf, w3 = fetch_hf_papers(days=max(arx_days, 7), progress=note)
    warnings += w3

    note("③ 检索 arXiv 最新投稿（%s）…" % ", ".join(arx_cats))
    ax, w2 = fetch_arxiv(arx_cats, days=arx_days, progress=note)
    warnings += w2

    pool = gh + hf + ax
    raw_count = len(pool)
    kept, dropped = dedupe(pool, known_fingerprints)
    for it in kept:
        score(it, config)
    kept.sort(key=lambda x: (-x.get("score", 0), x.get("age_days", 99)))

    stats = {
        "raw": raw_count,
        "github": len(gh),
        "arxiv": len(ax),
        "hf_papers": len(hf),
        "new": len(kept),
        "dropped": len(dropped),
        "dropped_reasons": [{"title": d[0].get("title"), "why": d[1]} for d in dropped[:20]],
    }
    return kept, stats, warnings


DEFAULT_CONFIG = {
    "github_keywords": ["humanoid robot", "embodied AI", "vision-language-action",
                        "robot manipulation", "world model robot"],
    "github_days": 30,
    "arxiv_categories": ["cs.RO", "cs.AI", "cs.LG"],
    "arxiv_days": 14,
    "auto_scan_minutes": 1440,       # 0 = 关闭自动检索；默认每天自动跑一次
    "min_score": 0,                  # 入池闸门：低于此分的选题不入库
    "boost_keywords": [],            # 入池闸门：命中加分的自定义关键词
    "exclude_keywords": [],          # 入池闸门：命中直接淘汰（score=-1）
    # 下面两个开关的消费者是 server.py：初稿完成后自动 AI 一审、检索后自动 AI 精选排序
    "auto_ai_review": True,
    "auto_rerank_after_scan": True,
    # 写作引擎与文风（消费方是 server.py）
    "engine_mode": "auto",           # auto = harness 优先、Ark 兜底；harness / ark = 强制
    "ark_api_key": "",               # 方舟兜底密钥（空 = 不启用兜底）
    "ark_model": "DeepSeek-V4-Pro",  # 方舟模型（见 ark_engine.ARK_MODELS）
    "style_guide_file": "",          # 空 = 自动选第一个文风文件；否则用 references/ 下指定文件名
    "default_length": "auto",        # auto / deep / short：写稿篇幅默认档
}


def merged_config(cfg):
    out = dict(DEFAULT_CONFIG)
    out.update({k: v for k, v in (cfg or {}).items() if v not in (None, "")})
    return out


if __name__ == "__main__":
    # 命令行自测：python3 topic_radar.py
    cfg = merged_config({})
    items, st, ws = run_scan(cfg, set())
    print(json.dumps(st, ensure_ascii=False, indent=2))
    for w in ws:
        print("WARN", w)
    for it in items[:10]:
        print("%3d  %-8s %s  %s" % (it["score"], it["source"], it["title"][:60], it["url"]))
