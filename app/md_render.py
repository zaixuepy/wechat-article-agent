#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""导出渲染：把文章 markdown 渲染成带预设风格的完整 HTML 页面。

render_markdown 是前端 app.js 里 md() 的 Python 移植（行为保持一致）；
render_page 用 PRESET_CSS 包出完整页面，保证每次导出风格一致。
Word 导出复用同一页面：以 .doc + application/msword 下发，Word 可直接打开，
排版与 HTML 导出完全一致，且保持零依赖（不引入 python-docx）。
"""

import html as _html
import re


def _esc(s):
    return _html.escape(s if s is not None else "", quote=True).replace("&#x27;", "&#39;")


def _inline(s):
    # autolink（<https://…> / <mailto:…>）先于转义提取，否则尖括号会被 _esc 吃掉
    autolinks = []

    def _al(m):
        autolinks.append(m.group(1))
        return '\x00%d\x00' % len(autolinks)

    s = re.sub(r'<(https?://[^>\s]+|mailto:[^>\s]+)>', _al, s)
    s = _esc(s)
    for i, url in enumerate(autolinks, 1):
        s = s.replace('\x00%d\x00' % i,
                      '<a href="%s" target="_blank" rel="noopener">%s</a>' % (_esc(url), _esc(url)))
    s = re.sub(r'`([^`]+)`', r'<code>\1</code>', s)
    s = re.sub(r'!\[([^\]]*)\]\(([^)\s]+)\)', r'<img alt="\1" src="\2">', s)
    s = re.sub(r'\[([^\]]+)\]\(([^)\s]+)\)', r'<a href="\2" target="_blank" rel="noopener">\1</a>', s)
    s = re.sub(r'\*\*([^*]+)\*\*', r'<strong>\1</strong>', s)
    s = re.sub(r'(^|[\s(])\*([^*\n]+)\*', r'\1<em>\2</em>', s)
    s = re.sub(r'~~([^~]+)~~', r'<del>\1</del>', s)
    return s


def render_markdown(src):
    """与前端 md() 行为一致的 markdown → HTML 片段渲染。"""
    if not src:
        return '<p class="muted">（空）</p>'
    lines = re.sub(r'\r\n?', '\n', src).split('\n')
    out = []
    para = []

    def flush():
        if para:
            out.append('<p>' + _inline(' '.join(para)) + '</p>')
            para.clear()

    i = 0
    while i < len(lines):
        ln = lines[i]
        if re.match(r'^\s*```', ln):
            flush()
            code = []
            i += 1
            while i < len(lines) and not re.match(r'^\s*```', lines[i]):
                code.append(lines[i])
                i += 1
            i += 1
            out.append('<pre><code>' + _esc('\n'.join(code)) + '</code></pre>')
            continue
        h = re.match(r'^(#{1,6})\s+(.*)$', ln)
        if h:
            flush()
            level = len(h.group(1))
            out.append('<h%d>%s</h%d>' % (level, _inline(h.group(2)), level))
            i += 1
            continue
        if re.match(r'^\s*(---|\*\*\*|___)\s*$', ln):
            flush()
            out.append('<hr>')
            i += 1
            continue
        if re.match(r'^\s*>', ln):
            flush()
            bq = []
            while i < len(lines) and re.match(r'^\s*>', lines[i]):
                bq.append(re.sub(r'^\s*>\s?', '', lines[i]))
                i += 1
            out.append('<blockquote>' + _inline('\n'.join(bq)) + '</blockquote>')
            continue
        if (re.match(r'^\s*\|.*\|\s*$', ln) and i + 1 < len(lines)
                and re.match(r'^\s*\|[\s:|-]+\|\s*$', lines[i + 1])):
            flush()
            head = [c.strip() for c in ln.split('|')[1:-1]]
            i += 2
            rows = []
            while i < len(lines) and re.match(r'^\s*\|.*\|\s*$', lines[i]):
                rows.append([c.strip() for c in lines[i].split('|')[1:-1]])
                i += 1
            h = ('<table><thead><tr>'
                 + ''.join('<th>%s</th>' % _inline(c) for c in head)
                 + '</tr></thead><tbody>')
            for r in rows:
                h += '<tr>' + ''.join('<td>%s</td>' % _inline(c) for c in r) + '</tr>'
            out.append(h + '</tbody></table>')
            continue
        m1 = re.match(r'^\s*([-*+])\s+(.*)$', ln)
        m2 = re.match(r'^\s*(\d+)[.)]\s+(.*)$', ln)
        if m1 or m2:
            flush()
            ordered = bool(m2)
            items = []
            while i < len(lines):
                mm1 = re.match(r'^\s*([-*+])\s+(.*)$', lines[i])
                mm2 = re.match(r'^\s*(\d+)[.)]\s+(.*)$', lines[i])
                if ordered and mm2:
                    items.append(mm2.group(2))
                    i += 1
                elif not ordered and mm1:
                    items.append(mm1.group(2))
                    i += 1
                else:
                    break
            tag = 'ol' if ordered else 'ul'
            out.append('<%s>%s</%s>' % (tag, ''.join('<li>%s</li>' % _inline(t) for t in items), tag))
            continue
        if re.match(r'^\s*$', ln):
            flush()
            i += 1
            continue
        para.append(ln.strip())
        i += 1
    flush()
    return '\n'.join(out)


# 「罗博脉动」预设风格：暖白底、黑正文、橙色点缀，与控制台的编辑页观感一致。
# 每次导出都内联同一份 CSS，不依赖任何外部资源，风格恒定。
PRESET_CSS = """
body { max-width: 760px; margin: 0 auto; padding: 48px 32px;
  font-family: -apple-system, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  font-size: 16px; line-height: 1.8; color: #2b2b2b; background: #fff; }
h1 { font-size: 24px; line-height: 1.4; margin: 0 0 8px; color: #1a1a1a; }
h2 { font-size: 19px; margin: 36px 0 12px; padding-left: 10px; border-left: 4px solid #d84315; color: #1a1a1a; }
h3 { font-size: 17px; margin: 28px 0 10px; color: #1a1a1a; }
h4, h5, h6 { font-size: 16px; margin: 24px 0 8px; color: #333; }
p { margin: 14px 0; }
a { color: #d84315; text-decoration: none; border-bottom: 1px solid #f0c4b3; }
blockquote { margin: 16px 0; padding: 10px 16px; background: #faf7f5; border-left: 3px solid #e0c9bf; color: #6b5d55; }
code { font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 0.9em; background: #f4f2f0; padding: 1px 5px; border-radius: 4px; }
pre { background: #f7f5f3; padding: 14px; border-radius: 8px; overflow-x: auto; }
pre code { background: none; padding: 0; }
table { border-collapse: collapse; width: 100%; margin: 16px 0; font-size: 14px; }
th, td { border: 1px solid #e5ddd7; padding: 8px 10px; text-align: left; }
th { background: #faf7f5; }
hr { border: none; border-top: 1px solid #e8e2dc; margin: 32px 0; }
img { max-width: 100%; }
ul, ol { padding-left: 24px; }
.meta { color: #8a7f76; font-size: 13px; border-bottom: 1px solid #eee6e0; padding-bottom: 16px; margin-bottom: 24px; }
.muted { color: #8a7f76; }
""".strip()


def render_page(title, body_html, meta_text=""):
    """包出完整 HTML 页面（预设风格内联，风格恒定）。"""
    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s</title>
<style>
%s
</style>
</head><body>
<div class="meta">%s</div>
%s
</body></html>
""" % (_esc(title), PRESET_CSS, _esc(meta_text), body_html)
