#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""火山方舟 Ark 兜底写作引擎（OpenAI 兼容，纯 LLM 补全，无工具）。

主引擎是 DSH harness（带 web_fetch / bash / write 工具的 agent，走 subprocess）。
当 harness 不可用时，用本模块兜底：把 prompt 直接交给 Ark 的 chat/completions，
拿回一段文本。

**关键区别**：Ark 是纯 LLM 补全，没有 web_fetch / write 等工具，所以：
- 写稿：prompt 必须强调「基于选题档案信息写，查不到的数字不写」，返回全文后由 server 落盘 v1.md；
- 它无法「打开链接核实」，这是它与 harness 的本质差距，也是它只能当兜底的原因。

零依赖：只用 Python 标准库 urllib。
"""

import json
import urllib.error
import urllib.request

ARK_ENDPOINT = "https://ark.cn-beijing.volces.com/api/plan/v1/chat/completions"

# 用户提供的可用模型（model 字段直接填名称，均已实测连通）
ARK_MODELS = [
    "Kimi-K3",
    "Kimi-K2.8-Preview",
    "DeepSeek-V4.1-Flash",
    "DeepSeek-V4.1-Flash-Economy",
    "DeepSeek-V4-Pro",
    "DeepSeek-V4-Flash",
    "GLM-5.3-Flash",
    "GLM-5.3",
]


class ArkEngine(object):
    """Ark 补全引擎：一次配置好、可反复调用 complete()。"""

    def __init__(self, api_key, model="DeepSeek-V4-Pro", timeout=180):
        self.api_key = api_key or ""
        self.model = model or "DeepSeek-V4-Pro"
        self.timeout = timeout

    def complete(self, system, user, max_tokens=8000):
        """把 system + user 两条消息交给 Ark，返回模型输出的纯文本 str。

        失败抛 RuntimeError，错误信息里带上 Ark 返回的可读原因（限流 / 鉴权 / 参数错）。
        """
        if not self.api_key:
            raise RuntimeError("未配置 Ark API Key（设置页「写作引擎」里填）")
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": max_tokens,
            "temperature": 0.7,
        }
        req = urllib.request.Request(
            ARK_ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": "Bearer " + self.api_key,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                body = e.read().decode("utf-8", "replace")
                err = json.loads(body).get("error") or {}
                detail = err.get("message") or body[:300]
            except Exception:  # noqa: BLE001
                detail = "HTTP %s" % e.code
            raise RuntimeError("Ark 请求失败（%s）：%s" % (e.code, detail))
        except urllib.error.URLError as e:
            raise RuntimeError("Ark 网络错误：%s" % e.reason)
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise RuntimeError("Ark 返回格式异常：%s" % json.dumps(data, ensure_ascii=False)[:300])
        if not content:
            rc = data["choices"][0]["message"].get("reasoning_content")
            if rc:
                raise RuntimeError("模型只返回了推理过程、没有正文（推理模型把 max_tokens 吃光了，调大 max_tokens 再试）")
            raise RuntimeError("Ark 返回空内容")
        return content

    def status(self):
        return {
            "available": bool(self.api_key),
            "model": self.model,
            "endpoint": ARK_ENDPOINT,
            "detail": ("Ark 兜底引擎就绪（%s）" % self.model) if self.api_key else "未配置 Ark API Key",
        }


if __name__ == "__main__":
    import os
    key = os.environ.get("ARK_API_KEY", "")
    eng = ArkEngine(key, model=os.environ.get("ARK_MODEL", "DeepSeek-V4-Pro"))
    print(json.dumps(eng.status(), ensure_ascii=False, indent=2))
    if key:
        try:
            out = eng.complete("你是连接测试助手。", "只回复四个字：连接成功", max_tokens=64)
            print("返回：", out.strip())
        except RuntimeError as e:
            print("失败：", e)
