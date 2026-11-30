#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把本机的 DSH Agent（`dsh --profile headless`）当成写作引擎来调用。

为什么要绕这一层：文章生成与改稿是"需要检索 + 需要判断"的活，纯模板做不好；
而 DSH 的 headless 模式本身自带 web_search / web_fetch / write / bash，
正好满足"事实要核、来源要留、要能落盘成 markdown"的要求。

本模块负责：找到 dsh、探测可用的 provider、把一次 Agent 运行变成可流式播报的事件。
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import time

DEFAULT_MODEL_PATCH = {
    "id": "agent-default-model",
    "name": "@deepseek-ai/dsh-agent-default-model",
    "config": {"provider": "deepseek-account", "model": "deepseek-flash"},
}

CANDIDATE_DSH_PATHS = [
    os.path.expanduser("~/.local/bin/dsh"),
    "/usr/local/bin/dsh",
    "/opt/homebrew/bin/dsh",
    os.path.expanduser("~/.dsh/bin/dsh"),
    "/Applications/Deepseek Harness Desktop.app/Contents/Resources/bin/dsh",
]

PROFILE_PATCH = os.path.expanduser("~/.dsh/profiles/tauri/cordis.patch.yml")


def find_dsh():
    p = shutil.which("dsh")
    if p:
        return p
    for c in CANDIDATE_DSH_PATHS:
        if os.path.isfile(c) and os.access(c, os.X_OK):
            return c
    return None


def detect_model_from_profile():
    """从用户现有的 DSH profile 里读出他真正在用的 provider/model。

    这样写出来的稿子和用户在 GUI 里聊天用的是同一个模型，不需要额外配 key；
    读不到就退回默认值。
    """
    provider, model = None, None
    try:
        with open(PROFILE_PATCH, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
        for i, ln in enumerate(lines):
            if "provider:" in ln and provider is None:
                provider = ln.split("provider:", 1)[1].strip().strip('"\'')
            if "model:" in ln and model is None:
                model = ln.split("model:", 1)[1].strip().strip('"\'')
            if provider and model:
                break
    except Exception:  # noqa: BLE001
        pass
    return provider, model


class AgentBridge(object):
    """一次配置好、可反复调用的 Agent 通道。"""

    def __init__(self, data_dir, provider=None, model=None, timeout=1800, profile="headless"):
        self.data_dir = data_dir
        self.profile = profile
        self.timeout = timeout
        self.dsh = find_dsh()
        det_p, det_m = detect_model_from_profile()
        self.provider = provider or det_p or DEFAULT_MODEL_PATCH["config"]["provider"]
        self.model = model or det_m or DEFAULT_MODEL_PATCH["config"]["model"]
        self.patch_path = os.path.join(data_dir, "dsh-headless-patch.yml")
        self._mode = None           # "patch" | "bare" | "unavailable"
        self._detail = "尚未探测"
        self._lock = threading.Lock()
        self.write_patch()

    # -- 环境准备 ---------------------------------------------------------
    def write_patch(self):
        body = [
            "# 由 wechat-article-agent 自动生成：让 headless 模式复用你已登录的模型账号。",
            "- id: %s" % DEFAULT_MODEL_PATCH["id"],
            "  name: \"%s\"" % DEFAULT_MODEL_PATCH["name"],
            "  config:",
            "    provider: %s" % self.provider,
            "    model: %s" % self.model,
            "",
        ]
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            with open(self.patch_path, "w", encoding="utf-8") as f:
                f.write("\n".join(body))
        except Exception:  # noqa: BLE001
            pass

    def _cmd(self, prompt, with_patch):
        if not self.dsh:
            raise RuntimeError("找不到 dsh 可执行文件")
        cmd = [self.dsh, "--profile", self.profile]
        if with_patch:
            cmd += ["--patch", self.patch_path]
        cmd += ["--json", prompt]
        return cmd

    def _env(self):
        env = dict(os.environ)
        # GUI 启动的进程有时 PATH 很干净，补上常见目录，免得子进程找不到工具
        extra = [os.path.expanduser("~/.local/bin"), "/usr/local/bin", "/opt/homebrew/bin"]
        env["PATH"] = os.pathsep.join(extra + [env.get("PATH", "")])
        env.setdefault("PYTHONIOENCODING", "utf-8")
        return env

    # -- 探测 -------------------------------------------------------------
    def probe(self, force=False):
        with self._lock:
            if self._mode and not force:
                return self.status()
            if not self.dsh:
                self._mode, self._detail = "unavailable", "没找到 dsh 命令（请在 DSH 桌面端里运行本应用）"
                return self.status()
            for with_patch, mode in ((True, "patch"), (False, "bare")):
                try:
                    proc = subprocess.run(
                        self._cmd("只回复两个字：就绪", with_patch=with_patch),
                        capture_output=True, text=True, env=self._env(), timeout=180,
                        cwd=self.data_dir)
                    blob = (proc.stdout or "") + (proc.stderr or "")
                    if proc.returncode == 0 and "就绪" in blob:
                        self._mode, self._detail = mode, "Agent 通道正常（%s / %s）" % (
                            self.provider, self.model)
                        return self.status()
                    self._detail = blob.strip().splitlines()[-1][:300] if blob.strip() else "未知错误"
                except subprocess.TimeoutExpired:
                    self._detail = "探测超时（180s）"
                except Exception as e:  # noqa: BLE001
                    self._detail = str(e)[:300]
            self._mode = "unavailable"
            return self.status()

    def status(self):
        return {
            "available": self._mode in ("patch", "bare"),
            "mode": self._mode,
            "detail": self._detail,
            "dsh": self.dsh,
            "provider": self.provider,
            "model": self.model,
        }

    # -- 运行 -------------------------------------------------------------
    def run(self, prompt, cwd, on_event=None, timeout=None):
        """跑一次 Agent，事件通过 on_event(kind, text) 实时回传。

        返回 dict：{ok, final, error, events, duration_s}
        """
        if self._mode is None:
            self.probe()
        if self._mode == "unavailable":
            return {"ok": False, "final": "", "error": self._detail, "events": [], "duration_s": 0}
        if not os.path.isdir(cwd):
            os.makedirs(cwd, exist_ok=True)

        cmd = self._cmd(prompt, with_patch=(self._mode == "patch"))
        t0 = time.time()
        events = []

        def emit(kind, text):
            events.append({"kind": kind, "text": text, "t": round(time.time() - t0, 1)})
            if on_event:
                try:
                    on_event(kind, text)
                except Exception:  # noqa: BLE001
                    pass

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, bufsize=1, env=self._env(), cwd=cwd)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "final": "", "error": str(e), "events": events,
                    "duration_s": round(time.time() - t0, 1)}

        finals = []
        err_lines = []
        hard_timeout = timeout or self.timeout

        def drain_err():
            try:
                for line in proc.stderr:
                    line = line.rstrip("\n")
                    if line.strip():
                        err_lines.append(line)
            except Exception:  # noqa: BLE001
                pass

        t_err = threading.Thread(target=drain_err)
        t_err.daemon = True
        t_err.start()

        try:
            for line in proc.stdout:
                if time.time() - t0 > hard_timeout:
                    proc.kill()
                    emit("error", "运行超过 %ss，已中止" % hard_timeout)
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    ev = json.loads(line)
                except Exception:  # noqa: BLE001
                    continue
                kind = ev.get("type")
                if kind == "tool_call":
                    emit("tool", _describe_tool(ev))
                elif kind == "text":
                    txt = (ev.get("text") or "").strip()
                    if txt:
                        finals.append(txt)
                        emit("say", txt)
                elif kind == "thinking":
                    txt = (ev.get("text") or "").strip()
                    if txt:
                        emit("think", txt[:400])
                elif kind == "status" and ev.get("phase") == "step_end":
                    u = ev.get("usage") or {}
                    if u:
                        emit("usage", "本步 tokens: in %s / out %s" % (
                            u.get("inputTokens"), u.get("outputTokens")))
                elif kind == "error":
                    emit("error", json.dumps(ev, ensure_ascii=False)[:400])
        except Exception as e:  # noqa: BLE001
            emit("error", "读取事件流出错：%s" % e)
        finally:
            try:
                proc.wait(timeout=30)
            except Exception:  # noqa: BLE001
                proc.kill()
            t_err.join(timeout=3)

        duration = round(time.time() - t0, 1)
        ok = proc.returncode == 0 and bool(finals)
        err = ""
        if not ok:
            err = "\n".join(err_lines[-8:]) or "Agent 未返回内容（退出码 %s）" % proc.returncode
        emit("done", "用时 %.1fs，%s" % (duration, "完成" if ok else "失败"))
        return {"ok": ok, "final": "\n\n".join(finals[-3:]), "error": err,
                "events": events, "duration_s": duration}


def _describe_tool(ev):
    tool = ev.get("tool") or "?"
    inp = ev.get("input") or {}
    if tool == "web_search":
        q = inp.get("queries") or []
        return "web_search：%s" % ("；".join(q[:2]) if isinstance(q, list) else q)
    if tool in ("web_fetch", "fetch"):
        return "web_fetch：%s" % inp.get("url", "")
    if tool == "write":
        return "write：%s" % os.path.basename(str(inp.get("file_path", "")))
    if tool == "read":
        return "read：%s" % os.path.basename(str(inp.get("file_path", "")))
    if tool == "bash":
        return "bash：%s" % str(inp.get("command", ""))[:80]
    return "%s：%s" % (tool, json.dumps(inp, ensure_ascii=False)[:120])


if __name__ == "__main__":
    bridge = AgentBridge(os.path.expanduser("~/.wechat-article-agent"))
    print(json.dumps(bridge.probe(), ensure_ascii=False, indent=2))
