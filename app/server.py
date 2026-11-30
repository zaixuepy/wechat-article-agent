#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号写作 Agent · 本地控制台

一个零依赖（Python 标准库）的本地 Web 应用，把整条流水线摊开给作者看：

  选题雷达   定时/手动检索 GitHub、arXiv → 去重 → 打分 → 候选池
  写作台     选中选题 → 调用本机 DSH Agent 写稿（带文风规范 + 来源核查）
  审核台     提交审核意见 → Agent 自动读取并改出下一版 → 多轮迭代

启动：python3 server.py
"""

import argparse
import errno
import hashlib
import json
import os
import re
import socket
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import urlparse, parse_qs, quote

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(HERE)
STATIC_DIR = os.path.join(HERE, "static")
REF_DIR = os.path.join(SKILL_DIR, "references")

sys.path.insert(0, HERE)
import topic_radar  # noqa: E402
import prompts  # noqa: E402
import md_render  # noqa: E402
import ark_engine  # noqa: E402
from agent_bridge import AgentBridge  # noqa: E402

DEFAULT_DATA_DIR = os.path.expanduser("~/.wechat-article-agent")
STYLE_CANDIDATES = ["罗博脉动-文风规范.md", "文风规范.md", "style-guide.md"]


# ==========================================================================
# 存储
# ==========================================================================

class Store(object):
    def __init__(self, data_dir):
        self.root = data_dir
        self.lock = threading.RLock()
        for sub in ("articles", "jobs"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def read_json(self, rel, default):
        p = self.path(rel)
        try:
            with open(p, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:  # noqa: BLE001
            return default

    def write_json(self, rel, obj):
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = p + ".tmp"
        with self.lock:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        return p

    def read_text(self, rel, default=""):
        try:
            with open(self.path(rel), "r", encoding="utf-8") as f:
                return f.read()
        except Exception:  # noqa: BLE001
            return default

    def write_text(self, rel, text):
        p = self.path(rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with self.lock:
            with open(p, "w", encoding="utf-8") as f:
                f.write(text)
        return p

    # -- 高层对象 --------------------------------------------------------
    def config(self):
        cfg = self.read_json("config.json", {})
        return topic_radar.merged_config(cfg)

    def save_config(self, patch):
        cfg = self.read_json("config.json", {})
        cfg.update(patch or {})
        self.write_json("config.json", cfg)
        return topic_radar.merged_config(cfg)

    def topics(self):
        return self.read_json("topics.json", {"seen": [], "items": []})

    def save_topics(self, doc):
        self.write_json("topics.json", doc)

    def articles_index(self):
        return self.read_json("articles.json", {"items": []})

    def save_articles_index(self, doc):
        self.write_json("articles.json", doc)

    def article_meta(self, aid):
        return self.read_json(os.path.join("articles", aid, "meta.json"), None)

    def write_article_meta(self, aid, meta):
        self.write_json(os.path.join("articles", aid, "meta.json"), meta)

    def article_revs(self, aid):
        d = self.path("articles", aid)
        revs = []
        if os.path.isdir(d):
            for fn in os.listdir(d):
                m = re.match(r"^v(\d+)\.md$", fn)
                if m:
                    revs.append(int(m.group(1)))
        return sorted(revs)

    def reviews(self, aid):
        return self.read_json(os.path.join("articles", aid, "reviews.json"), {"items": []})

    def save_reviews(self, aid, doc):
        self.write_json(os.path.join("articles", aid, "reviews.json"), doc)


def slug_id(url, title, salt=""):
    h = hashlib.sha1((url or title or salt).encode("utf-8")).hexdigest()[:10]
    return h


def safe_slug(text, limit=40):
    text = re.sub(r"[^\w\u4e00-\u9fff\- ]+", "", (text or "").strip())
    text = re.sub(r"\s+", "-", text)
    return (text[:limit] or "article").strip("-") or "article"


# ==========================================================================
# 任务系统
# ==========================================================================

class Jobs(object):
    MAX_CONCURRENT = 3

    def __init__(self, store):
        self.store = store
        self.lock = threading.RLock()
        self.items = {}          # id -> job dict
        self._load()

    def _load(self):
        d = self.store.path("jobs")
        try:
            files = sorted(os.listdir(d))[-40:]
        except Exception:  # noqa: BLE001
            files = []
        for fn in files:
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(d, fn), "r", encoding="utf-8") as f:
                    job = json.load(f)
                if job.get("status") in ("queued", "running"):
                    job["status"] = "interrupted"
                    job["error"] = job.get("error") or "应用重启，任务已中断"
                self.items[job["id"]] = job
            except Exception:  # noqa: BLE001
                continue

    def _persist(self, job):
        try:
            self.store.write_json(os.path.join("jobs", job["id"] + ".json"), job)
        except Exception:  # noqa: BLE001
            pass

    def create(self, kind, title, **kw):
        jid = "%s-%s" % (kind, hashlib.sha1(("%s%.6f" % (title, time.time())).encode()).hexdigest()[:8])
        job = {
            "id": jid, "kind": kind, "title": title, "status": "queued",
            "log": [], "createdAt": time.time(), "startedAt": None, "endedAt": None,
            "error": "", "result": {}, "meta": kw,
        }
        with self.lock:
            self.items[jid] = job
        self._persist(job)
        return job

    def log(self, job, kind, text):
        entry = {"t": round(time.time(), 2), "kind": kind, "text": text}
        with self.lock:
            job["log"].append(entry)
            if len(job["log"]) > 4000:
                del job["log"][:1000]
        self._persist(job)
        return entry

    def set(self, job, **kw):
        with self.lock:
            job.update(kw)
        self._persist(job)

    def get(self, jid):
        with self.lock:
            return self.items.get(jid)

    def recent(self, limit=30):
        with self.lock:
            items = list(self.items.values())
        items.sort(key=lambda j: j.get("createdAt", 0), reverse=True)
        return items[:limit]

    def running_count(self):
        with self.lock:
            return len([j for j in self.items.values() if j["status"] in ("queued", "running")])

    def spawn(self, job, fn):
        """把任务丢进后台线程。fn(job) 抛异常会被记录，不会打死服务。"""
        def runner():
            self.set(job, status="running", startedAt=time.time())
            try:
                fn(job)
                if job["status"] == "running":
                    self.set(job, status="done", endedAt=time.time())
            except Exception as e:  # noqa: BLE001
                self.log(job, "error", "任务失败：%s" % e)
                self.log(job, "error", traceback.format_exc()[-1200:])
                self.set(job, status="error", error=str(e), endedAt=time.time())
        t = threading.Thread(target=runner)
        t.daemon = True
        t.start()
        return job


# ==========================================================================
# 应用
# ==========================================================================

class App(object):
    def __init__(self, data_dir):
        self.store = Store(data_dir)
        self.jobs = Jobs(self.store)
        self.agent = AgentBridge(data_dir)
        self.scheduler = Scheduler(self)
        self._scan_lock = threading.Lock()
        self._ark = None

    # -- 写作引擎选择 -----------------------------------------------------
    def ark_engine(self):
        """惰性构建 Ark 兜底引擎；没配密钥返回 None。"""
        cfg = self.store.config()
        key = (cfg.get("ark_api_key") or "").strip()
        if not key:
            return None
        model = cfg.get("ark_model") or "DeepSeek-V4-Pro"
        if self._ark is None or self._ark.api_key != key or self._ark.model != model:
            self._ark = ark_engine.ArkEngine(key, model)
        return self._ark

    def pick_engine(self):
        """返回本次该用哪个引擎：'harness' 或 'ark'。"""
        cfg = self.store.config()
        mode = cfg.get("engine_mode", "auto")
        harness_ok = self.agent.status().get("available")
        if mode == "harness":
            return "harness"
        if mode == "ark":
            return "ark"
        # auto：harness 优先，不可用则 Ark 兜底；都没配好退回 harness（让报错更准）
        if harness_ok:
            return "harness"
        ark = self.ark_engine()
        if ark is not None and ark.status().get("available"):
            return "ark"
        return "harness"

    def _ark_complete(self, job, system, user, max_tokens=8000):
        eng = self.ark_engine()
        if eng is None:
            raise RuntimeError("harness 不可用，且 Ark 兜底引擎未配置（设置页填 API Key）")
        self.jobs.log(job, "step", "使用 Ark 兜底引擎（%s）" % eng.model)
        try:
            return eng.complete(system, user, max_tokens=max_tokens)
        except RuntimeError as e:
            raise RuntimeError("Ark 兜底失败：%s" % e)

    # -- 文风规范 --------------------------------------------------------
    def style_guides(self):
        """列出 references/ 下可作为文风规范的文件名（文件名含「文风」或 style）。"""
        out = []
        try:
            for fn in sorted(os.listdir(REF_DIR)):
                if fn.endswith(".md") and not fn.startswith("."):
                    if "文风" in fn or "style" in fn.lower():
                        out.append(fn)
        except OSError:
            pass
        return out

    def style_guide(self):
        cfg = self.store.config()
        want = (cfg.get("style_guide_file") or "").strip()
        if want:
            p = os.path.join(REF_DIR, want)
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
        for name in STYLE_CANDIDATES:
            p = os.path.join(REF_DIR, name)
            if os.path.isfile(p):
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
        p = self.store.path("文风规范.md")
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read()
        return ""

    # -- inbox：agent 投递的按需选题 --------------------------------------
    def merge_inbox(self):
        """把 inbox/*.json 里 agent 投递的选题合并进选题池。返回 (added, skipped, errors)。"""
        inbox = self.store.path("inbox")
        if not os.path.isdir(inbox):
            return (0, 0, [])
        files = sorted(f for f in os.listdir(inbox) if f.endswith(".json"))
        if not files:
            return (0, 0, [])
        doc = self.store.topics()
        known = set(doc.get("seen") or [])
        items = doc.get("items") or []
        have = set(it.get("id") for it in items)
        cfg = self.store.config()
        added, skipped, errors = 0, 0, []
        now = time.time()
        changed = False
        for fn in files:
            fp = os.path.join(inbox, fn)
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    payload = json.load(f)
                rows = payload.get("topics") if isinstance(payload, dict) else payload
                if not isinstance(rows, list):
                    raise ValueError("必须是数组或 {\"topics\": [...]}")
            except Exception as e:  # noqa: BLE001
                errors.append("%s: %s" % (fn, e))
                self._inbox_archive(fp, bad=True)
                continue
            for idx, row in enumerate(rows):
                try:
                    item = self._normalize_drop(row)
                except Exception as e:  # noqa: BLE001
                    skipped += 1
                    errors.append("%s 第%d条: %s" % (fn, idx + 1, e))
                    continue
                fpnt = topic_radar.fingerprint(item)
                tid = slug_id(item.get("url"), item.get("title"))
                if fpnt in known or tid in have:
                    skipped += 1
                    continue
                if item.get("published"):
                    ts = topic_radar._parse_iso(item["published"])
                    if ts:
                        item["age_days"] = max(0.0, (now - ts) / 86400.0)
                topic_radar.score(item, cfg)
                if item.get("score", 0) < cfg.get("min_score", 0):
                    skipped += 1
                    continue
                item["id"] = tid
                item["status"] = "new"
                item["discoveredAt"] = now
                item["discoveredBy"] = "on-demand"
                item["reasons"] = (["按需投递：%s" % (row.get("query") or row.get("note") or fn)]
                                   + (item.get("reasons") or []))[:6]
                items.insert(0, item)
                have.add(tid)
                known.add(fpnt)
                added += 1
                changed = True
            self._inbox_archive(fp, bad=False)
        if changed:
            doc["items"] = items[:800]
            doc["seen"] = sorted(known)
            self.store.save_topics(doc)
        return (added, skipped, errors)

    def _normalize_drop(self, row):
        if not isinstance(row, dict):
            raise ValueError("不是对象")
        title = (row.get("title") or "").strip()
        url = (row.get("url") or "").strip()
        if not url and row.get("arxiv_id"):
            url = "https://arxiv.org/abs/%s" % str(row["arxiv_id"]).strip()
        if not title:
            raise ValueError("缺 title")
        if not url:
            raise ValueError("缺 url/arxiv_id")
        source = row.get("source") or (
            "arxiv" if "arxiv.org" in url else ("github" if "github.com" in url else "web"))
        return {
            "title": title, "url": url, "source": source,
            "summary": (row.get("summary") or "")[:1200],
            "published": (row.get("published") or "")[:10],
            "authors": row.get("authors") or [],
            "stars": row.get("stars") or 0,
            "extra": {"via": "inbox-drop",
                      "query": row.get("query") or "", "note": row.get("note") or ""},
        }

    def _inbox_archive(self, fp, bad):
        try:
            target = os.path.join(os.path.dirname(fp), "bad" if bad else "done")
            os.makedirs(target, exist_ok=True)
            os.replace(fp, os.path.join(target, os.path.basename(fp)))
        except Exception:  # noqa: BLE001
            pass

    # -- 选题检索 --------------------------------------------------------
    def start_scan(self, manual=True):
        job = self.jobs.create("scan", "检索选题（%s）" % ("手动" if manual else "定时"))
        self.jobs.spawn(job, self._run_scan)
        return job

    def _run_scan(self, job):
        cfg = self.store.config()
        doc = self.store.topics()
        known = set(doc.get("seen") or [])
        self.jobs.log(job, "step", "开始检索：GitHub %d 组关键词 / arXiv %s" % (
            len(cfg["github_keywords"]), ", ".join(cfg["arxiv_categories"])))
        t0 = time.time()
        items, stats, warnings = topic_radar.run_scan(
            cfg, known, progress=lambda msg: self.jobs.log(job, "step", msg))
        for w in warnings:
            self.jobs.log(job, "warn", w)
        self.jobs.log(job, "step", "原始命中 %d 条（GitHub %d / arXiv %d / HF 论文 %d），去重后新增 %d 条" % (
            stats["raw"], stats["github"], stats["arxiv"], stats.get("hf_papers", 0), stats["new"]))

        now = time.time()
        existing = doc.get("items") or []
        have = set(it["id"] for it in existing)
        added = []
        for it in items:
            if it.get("score", 0) < cfg.get("min_score", 0):
                continue
            tid = slug_id(it.get("url"), it.get("title"))
            if tid in have:
                continue
            it["id"] = tid
            it["status"] = "new"
            it["discoveredAt"] = now
            it["discoveredBy"] = "manual" if job["meta"].get("manual", True) else "auto"
            added.append(it)
            have.add(tid)
            known.add(topic_radar.fingerprint(it))

        doc["seen"] = sorted(known)
        doc["items"] = (added + existing)[:800]
        doc["lastScanAt"] = now
        doc["lastStats"] = stats
        self.store.save_topics(doc)
        self.jobs.set(job, result={"added": len(added), "stats": stats,
                                   "top": [{"title": a["title"], "score": a["score"]} for a in added[:5]]})
        self.jobs.log(job, "ok", "新增 %d 条候选，用时 %.1fs" % (len(added), time.time() - t0))
        if self.store.config().get("auto_rerank_after_scan") and added:
            try:
                ids = [t["id"] for t in added[:15]]
                self.start_rerank(ids)
                self.jobs.log(job, "step", "已自动发起 AI 精选排序（%d 条新选题）" % len(ids))
            except Exception as e:  # noqa: BLE001
                self.jobs.log(job, "warn", "自动 AI 精选启动失败：%s" % e)

    # -- 写稿 ------------------------------------------------------------
    def start_generate(self, topic_id):
        doc = self.store.topics()
        topic = next((t for t in doc["items"] if t.get("id") == topic_id), None)
        if not topic:
            raise ValueError("找不到这个选题，可能已被清空，请重新检索")
        aid = "art-" + topic_id
        job = self.jobs.create("generate", "写初稿：%s" % topic.get("title", "")[:40],
                               topicId=topic_id, articleId=aid)
        self.jobs.spawn(job, self._run_generate)
        return job

    def _run_generate(self, job):
        topic_id = job["meta"]["topicId"]
        aid = job["meta"]["articleId"]
        doc = self.store.topics()
        topic = next((t for t in doc["items"] if t.get("id") == topic_id), None)
        if not topic:
            raise RuntimeError("选题已不存在")

        art_dir = self.store.path("articles", aid)
        os.makedirs(art_dir, exist_ok=True)
        out_path = os.path.join(art_dir, "v1.md")
        style = self.style_guide()
        cfg = self.store.config()
        self.jobs.log(job, "step", "已装载文风规范（%d 字）" % len(style) if style else
                      "未找到文风规范文件，将使用通用科技公众号文风")
        length = cfg.get("default_length", "auto")
        if self.pick_engine() == "ark":
            system, user = prompts.ark_generation_prompt(topic, style, length)
            final = self._ark_complete(job, system, user)
            self.store.write_text(os.path.join("articles", aid, "v1.md"), final)
        else:
            prompt = prompts.generation_prompt(topic, out_path, style, default_length=length)
            res = self.agent.run(prompt, cwd=art_dir,
                                 on_event=lambda k, t: self.jobs.log(job, k, t))
            if not res["ok"]:
                raise RuntimeError(res["error"] or "Agent 未返回内容")
            if not os.path.isfile(out_path):
                raise RuntimeError("Agent 跑完了但没有写出 v1.md，请查看日志")
            final = res["final"]

        meta = {
            "id": aid, "topicId": topic_id, "title": topic.get("title"),
            "topic": topic, "createdAt": time.time(), "latestRev": 1,
            "status": "draft", "revisions": [
                {"rev": 1, "at": time.time(), "kind": "generate",
                 "note": "初稿", "jobId": job["id"]}],
            "summary": (final or "")[:2000],
        }
        self.store.write_article_meta(aid, meta)
        self.store.save_reviews(aid, {"items": []})
        self._touch_article_index(meta)

        topic["status"] = "written"
        topic["articleId"] = aid
        self.store.save_topics(doc)
        self.jobs.set(job, result={"articleId": aid, "rev": 1})
        self.jobs.log(job, "ok", "初稿完成：v1.md（%d 字）" % len(self.store.read_text(
            os.path.join("articles", aid, "v1.md"))))
        if self.store.config().get("auto_ai_review"):
            try:
                self.start_ai_review(aid, auto=True)
                self.jobs.log(job, "step", "已自动发起 AI 一审（设置里可关闭）")
            except Exception as e:  # noqa: BLE001
                self.jobs.log(job, "warn", "自动 AI 一审启动失败：%s" % e)

    def _touch_article_index(self, meta):
        idx = self.store.articles_index()
        items = [i for i in idx.get("items", []) if i.get("id") != meta["id"]]
        items.insert(0, {
            "id": meta["id"], "topicId": meta.get("topicId"),
            "title": meta.get("title"), "latestRev": meta.get("latestRev", 1),
            "status": meta.get("status", "draft"), "updatedAt": time.time(),
        })
        idx["items"] = items[:200]
        self.store.save_articles_index(idx)

    # -- 改稿 ------------------------------------------------------------
    def start_revise(self, article_id, comment):
        comment = (comment or "").strip()
        if not comment:
            raise ValueError("审核意见是空的")
        meta = self.store.article_meta(article_id)
        if not meta:
            raise ValueError("找不到这篇文章")
        round_no = meta.get("latestRev", 1)
        job = self.jobs.create("revise", "按审核意见改稿 → v%d" % (round_no + 1),
                               articleId=article_id, round=round_no, comment=comment)
        self.jobs.spawn(job, self._run_revise)
        return job

    def _run_revise(self, job):
        aid = job["meta"]["articleId"]
        round_no = job["meta"]["round"]
        comment = job["meta"]["comment"]
        meta = self.store.article_meta(aid) or {}
        topic = meta.get("topic") or {}
        art_dir = self.store.path("articles", aid)
        prev_path = os.path.join(art_dir, "v%d.md" % round_no)
        if not os.path.isfile(prev_path):
            raise RuntimeError("找不到第 %d 版原文" % round_no)
        out_path = os.path.join(art_dir, "v%d.md" % (round_no + 1))

        history = ""
        revs = meta.get("revisions") or []
        if len(revs) > 1:
            history = "# 三-B、历史改稿记录（避免反复横跳）\n" + "\n".join(
                "- v%d：%s" % (r.get("rev"), (r.get("note") or "")[:120]) for r in revs) + "\n\n"

        style = self.style_guide()
        self.jobs.log(job, "step", "审核意见 %d 字" % len(comment))
        if self.pick_engine() == "ark":
            prev_md = self.store.read_text(os.path.join("articles", aid, "v%d.md" % round_no))
            system, user = prompts.ark_revision_prompt(topic, prev_md, comment, round_no, style)
            final = self._ark_complete(job, system, user)
            self.store.write_text(os.path.join("articles", aid, "v%d.md" % (round_no + 1)), final)
        else:
            prompt = prompts.revision_prompt(topic, prev_path, out_path, comment, round_no,
                                             style, history)
            res = self.agent.run(prompt, cwd=art_dir,
                                 on_event=lambda k, t: self.jobs.log(job, k, t))
            if not res["ok"]:
                raise RuntimeError(res["error"] or "Agent 未返回内容")
            if not os.path.isfile(out_path):
                raise RuntimeError("Agent 跑完了但没有写出 v%d.md" % (round_no + 1))
            final = res["final"]

        revs.append({"rev": round_no + 1, "at": time.time(), "kind": "revise",
                     "note": (final or "")[:2000], "jobId": job["id"],
                     "comment": comment})
        meta["revisions"] = revs
        meta["latestRev"] = round_no + 1
        meta["status"] = "revised"
        self.store.write_article_meta(aid, meta)

        rv = self.store.reviews(aid)
        rv["items"].append({"round": round_no, "comment": comment, "at": time.time(),
                            "jobId": job["id"], "producedRev": round_no + 1,
                            "summary": (final or "")[:2000], "status": "done"})
        self.store.save_reviews(aid, rv)
        self._touch_article_index(meta)
        self.jobs.set(job, result={"articleId": aid, "rev": round_no + 1})
        self.jobs.log(job, "ok", "v%d 已生成" % (round_no + 1))

    # -- 人工直接编辑存为新版本 ------------------------------------------
    def save_manual_edit(self, body):
        aid = (body or {}).get("articleId") or ""
        md = (body or {}).get("markdown") or ""
        note = ((body or {}).get("note") or "").strip()
        if not md.strip():
            raise ValueError("内容是空的，没有保存")
        meta = self.store.article_meta(aid)
        if not meta:
            raise ValueError("找不到这篇文章")
        revs = self.store.article_revs(aid)
        next_rev = (max(revs) if revs else meta.get("latestRev", 1)) + 1
        os.makedirs(self.store.path("articles", aid), exist_ok=True)
        self.store.write_text(os.path.join("articles", aid, "v%d.md" % next_rev), md)
        revs_list = meta.get("revisions") or []
        revs_list.append({"rev": next_rev, "at": time.time(), "kind": "manual-edit",
                          "note": note or "人工直接编辑", "jobId": None})
        meta["revisions"] = revs_list
        meta["latestRev"] = next_rev
        meta["status"] = "edited"
        self.store.write_article_meta(aid, meta)
        self._touch_article_index(meta)
        return {"ok": True, "articleId": aid, "rev": next_rev}

    # -- AI 一审 ---------------------------------------------------------
    def start_ai_review(self, article_id, auto=False):
        meta = self.store.article_meta(article_id)
        if not meta:
            raise ValueError("找不到这篇文章")
        rev = meta.get("latestRev", 1)
        job = self.jobs.create("ai-review", "AI 一审：%s v%d" % ((meta.get("title") or "")[:30], rev),
                               articleId=article_id, rev=rev, auto=auto)
        self.jobs.spawn(job, self._run_ai_review)
        return job

    def _run_ai_review(self, job):
        aid = job["meta"]["articleId"]
        rev = job["meta"]["rev"]
        meta = self.store.article_meta(aid) or {}
        topic = meta.get("topic") or {}
        art_dir = self.store.path("articles", aid)
        art_path = os.path.join(art_dir, "v%d.md" % rev)
        if not os.path.isfile(art_path):
            raise RuntimeError("找不到 v%d.md" % rev)
        style = self.style_guide()
        if self.pick_engine() == "ark":
            md = self.store.read_text(os.path.join("articles", aid, "v%d.md" % rev))
            system, user = prompts.ark_review_prompt(topic, md, rev, style)
            final = self._ark_complete(job, system, user)
        else:
            prompt = prompts.ai_review_prompt(topic, art_path, rev, style)
            res = self.agent.run(prompt, cwd=art_dir,
                                 on_event=lambda k, t: self.jobs.log(job, k, t))
            if not res["ok"]:
                raise RuntimeError(res["error"] or "Agent 未返回内容")
            final = res["final"]
        rv = self.store.reviews(aid)
        rv["items"].append({"round": rev, "comment": final[:6000], "at": time.time(),
                            "jobId": job["id"], "producedRev": None, "kind": "ai",
                            "status": "suggestion"})
        self.store.save_reviews(aid, rv)
        self.jobs.set(job, result={"articleId": aid, "rev": rev})
        self.jobs.log(job, "ok", "AI 一审完成，意见已写入修订轨迹")

    # -- AI 精选 ---------------------------------------------------------
    def start_rerank(self, topic_ids):
        doc = self.store.topics()
        picked = [t for t in doc["items"] if t.get("id") in set(topic_ids)]
        if not picked:
            raise ValueError("没有可排序的选题")
        job = self.jobs.create("rerank", "AI 精选 %d 条选题" % len(picked),
                               topicIds=[t["id"] for t in picked])
        self.jobs.spawn(job, self._run_rerank)
        return job

    def _run_rerank(self, job):
        doc = self.store.topics()
        picked = [t for t in doc["items"] if t.get("id") in set(job["meta"]["topicIds"])]
        if self.pick_engine() == "ark":
            system, user = prompts.ark_rerank_prompt(
                picked, "文风参考：%s" % (self.style_guide()[:400]))
            final = self._ark_complete(job, system, user, max_tokens=4000)
        else:
            prompt = prompts.rerank_prompt(picked, "文风参考：%s" % (self.style_guide()[:400]))
            res = self.agent.run(prompt, cwd=self.store.root,
                                 on_event=lambda k, t: self.jobs.log(job, k, t))
            if not res["ok"]:
                raise RuntimeError(res["error"] or "Agent 未返回内容")
            final = res["final"]
        data = _extract_json_array(final)
        if data is None:
            self.jobs.log(job, "warn", "没能从回复里解析出 JSON，原始回复已存入日志")
            self.jobs.set(job, result={"raw": final[:4000]})
            return
        by_index = {}
        for row in data:
            try:
                by_index[int(row.get("index"))] = row
            except Exception:  # noqa: BLE001
                continue
        applied = 0
        for i, t in enumerate(picked):
            row = by_index.get(i + 1)
            if not row:
                continue
            t["aiScore"] = row.get("score")
            t["aiReason"] = row.get("reason")
            t["aiAngle"] = row.get("angle")
            t["aiReject"] = bool(row.get("reject"))
            applied += 1
        doc["items"].sort(key=lambda x: (-(x.get("aiScore") or 0), -x.get("score", 0)))
        self.store.save_topics(doc)
        self.jobs.set(job, result={"applied": applied})
        self.jobs.log(job, "ok", "已用 AI 评分刷新 %d 条选题" % applied)


def _extract_json_array(text):
    if not text:
        return None
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", text, re.S)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(text[start:end + 1])
        return data if isinstance(data, list) else None
    except Exception:  # noqa: BLE001
        return None


# ==========================================================================
# 定时检索
# ==========================================================================

class Scheduler(object):
    """到点就自动扫一次。用最笨的轮询线程实现，够用且不会和别的东西打架。"""

    def __init__(self, app):
        self.app = app
        self.next_at = None
        self._stop = threading.Event()
        t = threading.Thread(target=self._loop)
        t.daemon = True
        t.start()

    def _loop(self):
        while not self._stop.is_set():
            try:
                cfg = self.app.store.config()
                minutes = int(cfg.get("auto_scan_minutes") or 0)
                if minutes > 0:
                    if self.next_at is None:
                        self.next_at = time.time() + minutes * 60
                    if time.time() >= self.next_at:
                        if self.app.jobs.running_count() == 0:
                            self.app.start_scan(manual=False)
                        self.next_at = time.time() + minutes * 60
                else:
                    self.next_at = None
            except Exception:  # noqa: BLE001
                pass
            self._stop.wait(20)

    def state(self):
        return {"nextScanAt": self.next_at, "isStopped": self._stop.is_set()}


# ==========================================================================
# HTTP
# ==========================================================================

class Handler(BaseHTTPRequestHandler):
    server_version = "WeChatArticleAgent/1.0"
    app = None

    def log_message(self, fmt, *args):  # 静音，服务端日志已经够吵了
        pass

    # -- 工具 -----------------------------------------------------------
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _download(self, body, filename, ctype):
        """下载响应：Content-Disposition 用 RFC 5987 的 percent 编码，中文文件名不乱码。"""
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''%s" % quote(filename))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except BrokenPipeError:
            pass

    def _json_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n).decode("utf-8", "replace")
        try:
            return json.loads(raw)
        except Exception:  # noqa: BLE001
            return {}

    def _file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                self._send(200, f.read(), ctype)
        except FileNotFoundError:
            self._send(404, {"error": "not found"})

    # -- GET ------------------------------------------------------------
    def do_GET(self):
        u = urlparse(self.path)
        p, q = u.path, parse_qs(u.query)
        app = self.app
        try:
            if p in ("/", "/index.html"):
                return self._file(os.path.join(STATIC_DIR, "index.html"), "text/html; charset=utf-8")
            if p.startswith("/static/"):
                fn = os.path.basename(p)
                ctype = {"css": "text/css", "js": "application/javascript",
                         "svg": "image/svg+xml", "png": "image/png"}.get(fn.rsplit(".", 1)[-1],
                                                                        "text/plain")
                return self._file(os.path.join(STATIC_DIR, fn), ctype + "; charset=utf-8")
            if p == "/api/health":
                return self._send(200, {"ok": True, "ts": time.time()})
            if p == "/api/state":
                return self._send(200, self._state())
            if p == "/api/job":
                job = app.jobs.get(q.get("id", [""])[0])
                return self._send(200, job or {"error": "no such job"})
            if p == "/api/article":
                aid = q.get("id", [""])[0]
                meta = app.store.article_meta(aid)
                if not meta:
                    return self._send(404, {"error": "找不到文章"})
                revs = app.store.article_revs(aid)
                rev = int(q.get("rev", [0])[0] or 0) or (max(revs) if revs else 1)
                md = app.store.read_text(os.path.join("articles", aid, "v%d.md" % rev))
                return self._send(200, {"meta": meta, "rev": rev, "revs": revs,
                                        "markdown": md,
                                        "reviews": app.store.reviews(aid)["items"]})
            if p == "/api/export":
                aid = q.get("id", [""])[0]
                fmt = (q.get("fmt", ["md"])[0] or "md").lower()
                meta = app.store.article_meta(aid) or {}
                revs = app.store.article_revs(aid)
                rev = int(q.get("rev", [0])[0] or 0) or (max(revs) if revs else 1)
                md = app.store.read_text(os.path.join("articles", aid, "v%d.md" % rev))
                title = meta.get("title") or aid
                slug = "%s-v%d" % (safe_slug(title), rev)
                if fmt == "md":
                    return self._download(md.encode("utf-8"), slug + ".md",
                                          "text/markdown; charset=utf-8")
                if fmt in ("html", "doc"):
                    body_html = md_render.render_markdown(md)
                    src = (meta.get("topic") or {}).get("url") or ""
                    meta_line = "罗博脉动 · 工作稿 v%d%s · 导出于 %s" % (
                        rev, (" · 来源：" + src) if src else "",
                        time.strftime("%Y-%m-%d %H:%M"))
                    page = md_render.render_page(title, body_html, meta_line)
                    if fmt == "html":
                        return self._download(page.encode("utf-8"), slug + ".html",
                                              "text/html; charset=utf-8")
                    # Word 导出：同一预设风格页面以 .doc 下发，Word/WPS 直接打开，
                    # 排版与 HTML 完全一致，且保持项目零依赖。
                    return self._download(page.encode("utf-8"), slug + ".doc",
                                          "application/msword; charset=utf-8")
                return self._send(400, {"error": "fmt 只支持 md / html / doc"})
            return self._send(404, {"error": "unknown route"})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": str(e), "trace": traceback.format_exc()[-800:]})

    # -- POST -----------------------------------------------------------
    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        app = self.app
        body = self._json_body()
        try:
            if p == "/api/scan":
                if app.jobs.running_count() >= Jobs.MAX_CONCURRENT:
                    return self._send(429, {"error": "后台任务太多了，等一会儿再试"})
                job = app.start_scan(manual=True)
                return self._send(200, {"ok": True, "jobId": job["id"]})
            if p == "/api/select":
                return self._send(200, self._set_topic_status(body.get("topicId"), "selected"))
            if p == "/api/dismiss":
                return self._send(200, self._set_topic_status(body.get("topicId"), "dismissed"))
            if p == "/api/restore":
                return self._send(200, self._set_topic_status(body.get("topicId"), "new"))
            if p == "/api/generate":
                job = app.start_generate(body.get("topicId"))
                return self._send(200, {"ok": True, "jobId": job["id"],
                                        "articleId": job["meta"]["articleId"]})
            if p == "/api/review":
                job = app.start_revise(body.get("articleId"), body.get("comment"))
                return self._send(200, {"ok": True, "jobId": job["id"]})
            if p == "/api/article/edit":
                return self._send(200, app.save_manual_edit(body))
            if p == "/api/ai-review":
                job = app.start_ai_review(body.get("articleId"))
                return self._send(200, {"ok": True, "jobId": job["id"]})
            if p == "/api/rerank":
                ids = body.get("topicIds") or [t["id"] for t in app.store.topics()["items"][:25]]
                job = app.start_rerank(ids)
                return self._send(200, {"ok": True, "jobId": job["id"]})
            if p == "/api/config":
                cfg = app.store.save_config(body.get("config") or {})
                return self._send(200, {"ok": True, "config": cfg})
            if p == "/api/agent/probe":
                return self._send(200, {"ok": True, "agent": app.agent.probe(force=True)})
            return self._send(404, {"error": "unknown route"})
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            return self._send(500, {"error": str(e), "trace": traceback.format_exc()[-800:]})

    def _set_topic_status(self, topic_id, status):
        app = self.app
        doc = app.store.topics()
        found = None
        for t in doc["items"]:
            if t.get("id") == topic_id:
                t["status"] = status
                found = t
                break
        if not found:
            raise ValueError("找不到这个选题")
        app.store.save_topics(doc)
        return {"ok": True, "topic": found}

    def _state(self):
        app = self.app
        added, skipped, errs = app.merge_inbox()
        doc = app.store.topics()
        cfg = app.store.config()
        arts = []
        for item in app.store.articles_index().get("items", []):
            revs = app.store.article_revs(item["id"])
            arts.append(dict(item, revs=revs, latestRev=max(revs) if revs else item.get("latestRev", 1)))
        ark = app.ark_engine()
        return {
            "config": cfg,
            "agent": app.agent.status(),
            "ark": ark.status() if ark else {"available": False, "model": cfg.get("ark_model"),
                                            "detail": "未配置 Ark API Key"},
            "arkModels": ark_engine.ARK_MODELS,
            "styleGuides": app.style_guides(),
            "scan": dict(app.scheduler.state(), lastScanAt=doc.get("lastScanAt"),
                         lastStats=doc.get("lastStats")),
            "topics": doc.get("items", []),
            "articles": arts,
            "jobs": app.jobs.recent(25),
            "inbox": ({"added": added, "skipped": skipped, "errors": errs[:3]}
                      if (added or skipped or errs) else None),
            "dataDir": app.store.root,
            "now": time.time(),
        }


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def free_port(preferred):
    for port in [preferred] + list(range(preferred + 1, preferred + 20)):
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError as e:
            s.close()
            if e.errno in (errno.EADDRINUSE, errno.EACCES):
                continue
            raise
    return 0


def main():
    ap = argparse.ArgumentParser(description="公众号写作 Agent · 本地控制台")
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--data-dir", default=DEFAULT_DATA_DIR)
    ap.add_argument("--no-probe", action="store_true", help="启动时不探测 Agent 通道")
    args = ap.parse_args()

    app = App(args.data_dir)
    Handler.app = app

    port = free_port(args.port) if args.host in ("127.0.0.1", "localhost") else args.port
    httpd = Server((args.host, port), Handler)
    url = "http://%s:%d/" % ("127.0.0.1" if args.host == "0.0.0.0" else args.host, port)

    print("=" * 62)
    print("  公众号写作 Agent · 本地控制台")
    print("  入口： %s" % url)
    print("  数据： %s" % args.data_dir)
    print("  退出： Ctrl+C")
    print("=" * 62)
    sys.stdout.flush()

    if not args.no_probe:
        def probe():
            st = app.agent.probe()
            print("[agent] %s" % st["detail"])
            sys.stdout.flush()
        t = threading.Thread(target=probe)
        t.daemon = True
        t.start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n再见。")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
