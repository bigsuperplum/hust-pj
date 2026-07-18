#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HUST 评教 命令行自动提交工具（纯 HTTP，不打开浏览器）
================================================

原理：评教答案的本质是问卷 HTML 里 <input> 的选中项。我们直接
  1. 用登录 Cookie 调接口枚举 学期 -> 评价表 -> 待评课堂
  2. GET 每个课堂的问卷 HTML（服务器渲染，纯文本，脚本不会执行）
  3. 用 html.parser 解析出表单，逐题选“最高分”选项，算分，序列化
  4. POST /pj/newesReception/saveQuestionnaire 直接提交
反作弊 JS 在浏览器里才运行；这里根本不渲染页面，故天然绕过。

用法：
  1. 把浏览器里的 Cookie 存到同目录 cookie.txt（一行，形如 a=1; b=2; ...）
     —— 本仓库已附带一份当前 Cookie，过期后重新导出即可。
  2. 预览待评课堂（不提交）：   python hust_auto_pj.py --dry-run
  3. 实际提交全部：            python hust_auto_pj.py
  4. 遇到“必答/简答”被拒时自动回填“无”重试；也可强制：--fill-text

依赖：仅 Python 3 标准库。
"""

import argparse
import glob
import json
import os
import socket
import struct
import sys
import time
import urllib.request
import urllib.parse
from html.parser import HTMLParser

ORIGIN = "https://smartcourse.hust.edu.cn"
API = {
    "semesters": "/pj/semesterV2/findSemesterList",
    "list": "/pj/newesReceptionV2/GetMyEvaluationList",
    "detail": "/pj/newesReceptionV2/GetMyEvaluationQuestionnaireById",
    "qinfo": "/pj/newesReception/questionnaireInfo",
    "save": "/pj/newesReception/saveQuestionnaire",
}
FILL_TEXT = "无"  # 无
NEED_TEXT_HINTS = ("必答", "不能为空", "简答")  # 必答/不能为空/简答

# ----------------------------------------------------------------------------
# Auto cookie: pull login cookies straight from Chrome via CDP. No external deps
# (minimal WebSocket client over the DevTools endpoint) and NO dependency on
# browser-harness. Two ways to reach Chrome:
#   * an already-running Chrome that has a remote-debugging port open, or
#   * a Chrome this script launches itself on a dedicated profile (--launch-chrome).
# ----------------------------------------------------------------------------
import base64

CHROME_EXES = [
    os.path.join(os.environ.get("PROGRAMFILES", ""), r"Google\Chrome\Application\chrome.exe"),
    os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), r"Google\Chrome\Application\chrome.exe"),
    os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\Application\chrome.exe"),
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome", "/usr/bin/chromium", "/usr/bin/chromium-browser",
]

def _chrome_exe():
    import shutil
    for p in CHROME_EXES:
        if p and os.path.exists(p):
            return p
    return shutil.which("chrome") or shutil.which("google-chrome") or shutil.which("chromium")


class _CDP:
    """Tiny CDP-over-WebSocket client (stdlib only)."""
    def __init__(self, ws_url):
        from urllib.parse import urlparse
        u = urlparse(ws_url)
        host, port, path = u.hostname, u.port, (u.path or "/")
        self.sock = socket.create_connection((host, port), timeout=6)
        self.sock.settimeout(5)  # so a stale/dead endpoint fails fast instead of hanging
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key)).encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("DevTools handshake closed")
            buf += chunk
        if b"101" not in buf.split(b"\r\n", 1)[0]:
            raise RuntimeError("DevTools handshake failed")
        self._id = 0

    def _send(self, payload):
        data = payload.encode("utf-8")
        hdr = bytearray([0x81])
        n = len(data)
        mask = os.urandom(4)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126); hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127); hdr += struct.pack(">Q", n)
        hdr += mask
        self.sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _recv(self):
        def rn(n):
            b = b""
            while len(b) < n:
                c = self.sock.recv(n - len(b))
                if not c:
                    raise RuntimeError("DevTools socket closed")
                b += c
            return b
        b0 = rn(2)
        ln = b0[1] & 0x7f
        if ln == 126:
            ln = struct.unpack(">H", rn(2))[0]
        elif ln == 127:
            ln = struct.unpack(">Q", rn(8))[0]
        return rn(ln) if ln else b""

    def call(self, method, params=None, timeout=15):
        self._id += 1
        mid = self._id
        self._send(json.dumps({"id": mid, "method": method, "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            msg = json.loads(self._recv().decode("utf-8"))
            if msg.get("id") == mid:
                if msg.get("error"):
                    raise RuntimeError(msg["error"])
                return msg.get("result") or {}
        raise TimeoutError("CDP call timed out: " + method)

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


def _ws_url_on_port(port, timeout=12):
    """Resolve a browser-level WS URL for a given debug port (/json/version, else DevToolsActivePort)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            data = json.loads(urllib.request.urlopen(
                "http://127.0.0.1:%d/json/version" % port, timeout=1).read())
            if data.get("webSocketDebuggerUrl"):
                return data["webSocketDebuggerUrl"]
        except Exception:
            pass
        time.sleep(0.25)
    return None

def _existing_ws_url():
    """Find an already-open Chrome debug endpoint: DevToolsActivePort files, then common ports."""
    la = os.environ.get("LOCALAPPDATA", "")
    home = os.path.expanduser("~")
    files = []
    for root, sub in [
        (la, r"Google\Chrome\User Data"), (la, r"Google\Chrome Beta\User Data"),
        (la, r"Google\Chrome SxS\User Data"), (la, r"Chromium\User Data"),
        (la, r"Microsoft\Edge\User Data"), (la, r"BraveSoftware\Brave-Browser\User Data"),
        (home, "Library/Application Support/Google/Chrome"),
        (home, ".config/google-chrome"), (home, ".config/chromium"),
    ]:
        if root:
            files.append(os.path.join(root, sub, "DevToolsActivePort"))
    if la:
        files += glob.glob(os.path.join(la, "*", "*", "User Data", "DevToolsActivePort"))
    for f in files:
        try:
            lines = open(f, "r").read().splitlines()
        except (OSError, ValueError):
            continue
        if len(lines) >= 2 and lines[0].strip().isdigit():
            port, path = int(lines[0].strip()), lines[1].strip()
            # prefer the live WS from /json/version; fall back to the file's path
            return _ws_url_on_port(port, timeout=2) or ("ws://127.0.0.1:%d%s" % (port, path))
    for port in (9222, 9223):
        ws = _ws_url_on_port(port, timeout=1)
        if ws:
            return ws
    return None

def _cookies_from_ws(ws_url, domain_filter):
    cdp = _CDP(ws_url)
    try:
        cookies = (cdp.call("Storage.getCookies").get("cookies")) or []
    finally:
        cdp.close()
    seen, pairs = set(), []
    for c in cookies:
        if domain_filter not in (c.get("domain") or ""):
            continue
        n = c.get("name")
        if n and n not in seen:
            seen.add(n)
            pairs.append("%s=%s" % (n, c.get("value", "")))
    return "; ".join(pairs)

def cookies_from_chrome(domain_filter="hust.edu.cn"):
    """Cookie header from an already-running debug-enabled Chrome, or ''."""
    ws = _existing_ws_url()
    if not ws:
        return ""
    try:
        return _cookies_from_ws(ws, domain_filter)
    except Exception as e:
        print("自动读取 Cookie 失败（连接 Chrome 调试端口）：%s" % e, file=sys.stderr)
        return ""

def cookies_via_launch(profile_dir, login_url, domain_filter="hust.edu.cn", port=9765, wait_login=300):
    """Launch our own dedicated-profile Chrome (no browser-harness) and read cookies.
    First run: opens the login page and waits until you log in. The profile persists,
    so later runs return cookies immediately without prompting."""
    import subprocess
    exe = _chrome_exe()
    if not exe:
        print("找不到 chrome.exe，无法自启动 Chrome；请用 --cookie-source file。", file=sys.stderr)
        return ""
    os.makedirs(profile_dir, exist_ok=True)
    # pick a free port starting at `port`
    for p in range(port, port + 20):
        try:
            t = socket.create_connection(("127.0.0.1", p), timeout=0.3); t.close()
        except OSError:
            port = p; break
    proc = subprocess.Popen(
        [exe, "--remote-debugging-port=%d" % port, "--user-data-dir=" + profile_dir,
         "--no-first-run", "--no-default-browser-check", login_url],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        ws = _ws_url_on_port(port, timeout=20)
        if not ws:
            print("自启动的 Chrome 未开放调试端口。", file=sys.stderr)
            return ""
        cookie = _cookies_from_ws(ws, domain_filter)
        if cookie and "JSESSIONID" in cookie:
            return cookie
        # not logged in yet: prompt, then poll until cookies appear
        print("\n>>> 已打开一个专用 Chrome 窗口。请在其中登录华科智慧课程（评教页面）。")
        print(">>> 登录完成后回到这里按回车继续（最长等待 %d 秒）……" % wait_login)
        try:
            input()
        except EOFError:
            pass
        end = time.time() + wait_login
        while time.time() < end:
            cookie = _cookies_from_ws(ws, domain_filter)
            if cookie and "JSESSIONID" in cookie:
                return cookie
            time.sleep(2)
        print("等待登录超时。", file=sys.stderr)
        return cookie
    finally:
        # leave the browser running so the session persists for next time;
        # only reap it if we failed to get anything useful.
        pass


# ----------------------------------------------------------------------------
# HTTP
# ----------------------------------------------------------------------------
class Client:
    def __init__(self, cookie):
        self.cookie = cookie.strip()

    def _headers(self, post=False):
        h = {
            "Cookie": self.cookie,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) hust-auto-pj/1.0",
            "Accept": "*/*",
            "Referer": ORIGIN + "/pj/frontv2/evaluateList/whatIEvaluated",
        }
        if post:
            h["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"
            h["X-Requested-With"] = "XMLHttpRequest"
        return h

    def get(self, path, params=None):
        url = ORIGIN + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self._headers())
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", "replace")

    def get_json(self, path, params=None):
        return json.loads(self.get(path, params))

    def post(self, path, body):
        req = urllib.request.Request(
            ORIGIN + path, data=body.encode("utf-8"),
            headers=self._headers(post=True), method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode("utf-8", "replace"))


# ----------------------------------------------------------------------------
# HTML form parser  (linear; captures elements inside <form id="formId">)
# ----------------------------------------------------------------------------
class FormParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_form = False
        self.elements = []          # ordered list of dicts
        self.form_classes = set()   # class tokens of real elements inside the form
        self._select = None
        self._opt = None
        self._textarea = None

    def handle_starttag(self, tag, attrs):
        a = {k: (v if v is not None else "") for k, v in attrs}
        if tag == "form":
            # first form on the page is #formId
            if a.get("id") == "formId" or not self.in_form:
                self.in_form = True
            return
        if not self.in_form:
            return
        for tok in (a.get("class", "") or "").split():
            self.form_classes.add(tok)
        if tag == "input":
            a["kind"] = "input"
            a.setdefault("type", "text")
            self.elements.append(a)
        elif tag == "select":
            self._select = {"kind": "select", "name": a.get("name", ""), "options": []}
            self.elements.append(self._select)
        elif tag == "option" and self._select is not None:
            self._opt = {"value": a.get("value", ""), "selected": "selected" in a, "text": ""}
            self._select["options"].append(self._opt)
        elif tag == "textarea":
            self._textarea = {"kind": "textarea", "name": a.get("name", ""), "text": ""}
            self.elements.append(self._textarea)

    def handle_endtag(self, tag):
        if tag == "form" and self.in_form:
            self.in_form = False
        elif tag == "select":
            self._select = None
            self._opt = None
        elif tag == "option":
            self._opt = None
        elif tag == "textarea":
            self._textarea = None

    def handle_data(self, data):
        if self._textarea is not None:
            self._textarea["text"] += data
        elif self._opt is not None:
            self._opt["text"] += data


# ----------------------------------------------------------------------------
# answering logic
# ----------------------------------------------------------------------------
def _trailing_number(s):
    import re
    m = re.search(r"-?\d+(?:\.\d+)?$", s or "")
    return float(m.group(0)) if m else None

def radio_score(el):
    sa = el.get("score", "")
    try:
        if sa != "":
            return float(sa)
    except ValueError:
        pass
    n = _trailing_number(el.get("value", ""))
    return n if n is not None else 0.0

def pick_best(group):
    pref = [r for r in group if r.get("isother") != "1"] or group
    best, bs = pref[0], float("-inf")
    for r in pref:
        s = radio_score(r)
        if s > bs:
            bs, best = s, r
    return best

UNSUPPORTED_MARKERS = ("q_scale_ul", "matrix", "single-slider", "zs_t_r", "starLength")

def answer(elements, form_classes, fill_text):
    """Mutate elements: set 'checked'/'selected'/'value'. Returns (score, unsupported)."""
    # detect widget question types we cannot faithfully serialize, using the
    # class tokens of REAL elements inside the form (not raw-HTML text, which
    # would match JS/comments and CSS scaffolding).
    unsupported = [m for m in UNSUPPORTED_MARKERS if m in form_classes]

    # radios
    groups = {}
    for el in elements:
        if el["kind"] == "input" and el.get("type") == "radio" and el.get("name"):
            groups.setdefault(el["name"], []).append(el)
    for g in groups.values():
        best = pick_best(g)
        for r in g:
            r["checked"] = (r is best)
            if r is best:
                r.pop("disabled", None)  # page JS enables answers before submit

    # checkboxes: one most-positive per group (satisfies "至少一项")
    cgroups = {}
    for el in elements:
        if el["kind"] == "input" and el.get("type") == "checkbox" and el.get("name"):
            cgroups.setdefault(el["name"], []).append(el)
    for g in cgroups.values():
        best = pick_best(g)
        for c in g:
            c["checked"] = (c is best)
            if c is best:
                c.pop("disabled", None)

    # selects
    for el in elements:
        if el["kind"] == "select" and el.get("options"):
            opts = [o for o in el["options"] if o["value"] != ""]
            if not opts:
                continue
            best, bs = opts[0], float("-inf")
            for o in opts:
                s = _label_score(o["text"])
                if s > bs:
                    bs, best = s, o
            for o in el["options"]:
                o["selected"] = (o is best)

    # dafen numeric inputs -> max
    for el in elements:
        if el["kind"] == "input" and "dafen" in el.get("class", ""):
            mx = el.get("max", "")
            try:
                el["value"] = str(float(mx)) if mx else "100"
            except ValueError:
                el["value"] = "100"

    # optional required-text fill
    if fill_text:
        for el in elements:
            if el["kind"] == "textarea" and not (el.get("text") or "").strip():
                el["text"] = FILL_TEXT
            elif (el["kind"] == "input" and el.get("type") == "text"
                  and "dafen" not in el.get("class", "") and not (el.get("value") or "").strip()):
                el["value"] = FILL_TEXT

    # saveType = 2 (提交并返回)
    for el in elements:
        if el["kind"] == "input" and (el.get("id") == "saveType" or el.get("name") == "saveType"):
            el["value"] = "2"

    return compute_score(elements), unsupported

def _label_score(t):
    if not t:
        return 0
    s = 0
    import re
    nums = [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", t)]
    if nums:
        s += max(nums) * 2
    pos = ["非常满意", "很满意", "非常好", "很好",
           "满意", "优秀", "符合", "同意", "好"]
    neg = ["不满意", "很差", "较差", "不符合",
           "不同意", "差", "一般"]
    for i, w in enumerate(pos):
        if w in t:
            s += (len(pos) - i) + 20
    for w in neg:
        if w in t:
            s -= 30
    return s

def compute_score(elements):
    BIG = 1e12
    total = 0.0
    for el in elements:
        if el["kind"] != "input":
            continue
        cls = el.get("class", "")
        if "inputvalue" in cls and el.get("checked"):
            sa = el.get("score", "")
            try:
                sc = float(sa)
            except (ValueError, TypeError):
                continue
            weight = el.get("weight", "")
            try:
                w = float(weight)
            except (ValueError, TypeError):
                w = 0.0
            if el.get("qtype") == "1" and w > 0:
                total += sc * BIG * w / 100
            else:
                total += sc * BIG
        elif "dafen" in cls:
            try:
                dv = float(el.get("value", "0")) * BIG
            except ValueError:
                dv = 0
            if dv > 0:
                try:
                    w = float(el.get("weight", ""))
                except (ValueError, TypeError):
                    w = 0.0
                total += dv * w / 100 if w > 0 else dv
    return total / BIG

def serialize(elements):
    """jQuery.serialize()-compatible."""
    parts = []
    for el in elements:
        if el["kind"] == "select":
            if not el.get("name"):
                continue
            for o in el["options"]:
                if o.get("selected"):
                    parts.append((el["name"], o["value"]))
            continue
        if el["kind"] == "textarea":
            if el.get("name"):
                parts.append((el["name"], el.get("text", "")))
            continue
        # input
        name = el.get("name")
        if not name:
            continue
        if "disabled" in el:
            continue
        typ = (el.get("type") or "text").lower()
        if typ in ("submit", "button", "reset", "file"):
            continue
        if typ in ("radio", "checkbox") and not el.get("checked"):
            continue
        parts.append((name, el.get("value", "")))
    return urllib.parse.urlencode(parts, quote_via=urllib.parse.quote_plus)


# ----------------------------------------------------------------------------
# orchestration
# ----------------------------------------------------------------------------
def cookie_val(cookie, name):
    for kv in cookie.split(";"):
        kv = kv.strip()
        if kv.startswith(name + "="):
            return kv[len(name) + 1:]
    return ""

def qinfo_url(cookie, form, row):
    fid = (cookie_val(cookie, "website_fid") or cookie_val(cookie, "spaceFid")
           or cookie_val(cookie, "fid") or form.get("fid") or "")
    return API["qinfo"] + "?" + urllib.parse.urlencode({
        "fid": fid, "uId": "", "alreadyId": row["alreadyObjectId"], "grantId": row["grantId"],
        "questionnaireId": form["questionnaireId"], "type": 1, "classificationId": "",
        "isNewPage": "true", "source": 14,
    })

def submit_one(cli, cookie, form, row, fill_text):
    html = cli.get(qinfo_url(cookie, form, row))
    p = FormParser()
    p.feed(html)
    if not p.elements:
        return {"ok": False, "reason": "no-form"}
    score, unsupported = answer(p.elements, p.form_classes, fill_text)
    if unsupported:
        return {"ok": False, "reason": "unsupported:" + "+".join(unsupported)}
    body = serialize(p.elements)
    if "saveType=" not in body:
        body += "&saveType=2"
    body += "&checkScore=" + urllib.parse.quote_plus(str(score))
    data = cli.post(API["save"], body)
    if data.get("status") == 1:
        return {"ok": True, "score": score}
    msg = data.get("msg", "") or ""
    need = any(h in msg for h in NEED_TEXT_HINTS)
    return {"ok": False, "reason": "status=%s %s" % (data.get("status"), msg), "need_text": need}

def run(cli, cookie, dry_run, fill_text, pace):
    sem = cli.get_json(API["semesters"])
    cur = next((s for s in (sem.get("data") or []) if int(s.get("iscurrent", 0)) == 1), {})
    sid = cur.get("id", -1)
    forms = (cli.get_json(API["list"], {
        "evaluateObjType": "", "semesterId": sid, "title": "", "sort": 2,
        "pageIndex": 1, "pageSize": 100}).get("data") or {}).get("list") or []
    pending_forms = [f for f in forms
                     if int(f.get("hasFinished", 0)) != 1
                     and int(f.get("questionnaireStatus", 0)) != 1
                     and int(f.get("isStopSend", 0)) != 1]
    print("学期 %s：评价表 %d 张，未完成 %d 张" % (sid, len(forms), len(pending_forms)))

    done = fail = 0
    for form in pending_forms:
        classes = (cli.get_json(API["detail"], {
            "questionnaireId": form["questionnaireId"], "pageIndex": 1,
            "pageSize": 500, "kw": ""}).get("data") or {}).get("list") or []
        pend = [r for r in classes if int(r.get("submitStatus", 0)) != 2]
        print("\n[%s] 待评 %d / 共 %d" % (form.get("title", form["questionnaireId"]), len(pend), len(classes)))
        for row in pend:
            name = (row.get("alreadyObject") or {}).get("alreadyName") or row["alreadyObjectId"]
            if dry_run:
                print("  - 待评:", name)
                continue
            try:
                r = submit_one(cli, cookie, form, row, fill_text)
                if not r["ok"] and r.get("need_text"):
                    r = submit_one(cli, cookie, form, row, True)
                if r["ok"]:
                    done += 1
                    print("  OK  %s (score %s)" % (name, r["score"]))
                else:
                    fail += 1
                    print("  FAIL %s: %s" % (name, r["reason"]))
            except Exception as e:
                fail += 1
                print("  ERR %s: %s" % (name, e))
            time.sleep(pace)

    if not dry_run:
        print("\n=== 提交成功 %d，失败 %d ===" % (done, fail))
        if fail:
            print("失败项多为不支持的题型（量表/星级/矩阵/滑动），请手动完成；其余可重跑本脚本重试。")


def main():
    # Windows consoles default to GBK; force UTF-8 so Chinese output isn't mojibake.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="HUST 评教命令行自动提交（纯 HTTP，不开浏览器）")
    here = os.path.dirname(os.path.abspath(__file__))
    ap.add_argument("--cookie-file", default=os.path.join(here, "cookie.txt"),
                    help="Cookie 文件路径（默认同目录 cookie.txt）")
    ap.add_argument("--dry-run", action="store_true", help="只列出待评课堂，不提交")
    ap.add_argument("--fill-text", action="store_true", help="强制给所有空白问答题填“无”")
    ap.add_argument("--pace", type=float, default=0.4, help="每次提交间隔秒数（默认 0.4）")
    ap.add_argument("--cookie-source", choices=["auto", "chrome", "launch", "file"], default="auto",
                    help="Cookie 来源：auto=依次尝试[环境变量]->[已开调试端口的Chrome]->[cookie.txt]（默认，不会弹窗）；"
                         "chrome=只从已开调试端口的 Chrome 读；launch=自启动一个专用 Chrome 登录并读取（不依赖 browser-harness）；"
                         "file=只用文件/环境变量")
    ap.add_argument("--chrome-profile", default=os.path.join(here, ".chrome-profile"),
                    help="launch 模式下专用 Chrome 的用户数据目录（登录态持久保存在此）")
    ap.add_argument("--save-cookie", action="store_true",
                    help="把读到的 Cookie 写回 cookie.txt，方便离线复用")
    args = ap.parse_args()

    login_url = ORIGIN + "/pj/frontv2/evaluateList/whatIEvaluated"
    cookie = ""
    src = ""
    # 1. explicit env override (for auto/file)
    if args.cookie_source in ("auto", "file") and os.environ.get("HUST_COOKIE"):
        cookie, src = os.environ["HUST_COOKIE"].strip(), "env"
    # 2. an already-running debug-enabled Chrome (fast-fail if none/stale)
    if not cookie and args.cookie_source in ("auto", "chrome"):
        c = cookies_from_chrome()
        if c:
            cookie, src = c, "chrome"
    # 3. launch our own dedicated Chrome (fully browser-harness-independent).
    #    Only when explicitly requested — 'auto' won't pop a browser window on you.
    if not cookie and args.cookie_source == "launch":
        c = cookies_via_launch(args.chrome_profile, login_url)
        if c:
            cookie, src = c, "launch"
    # 4. fall back to the cookie file
    if not cookie and args.cookie_source in ("auto", "file"):
        if os.path.exists(args.cookie_file):
            with open(args.cookie_file, "r", encoding="utf-8") as fh:
                cookie, src = fh.read().strip(), "file"
    if not cookie:
        sys.exit("拿不到 Cookie：\n"
                 "  * 用 --cookie-source launch 让脚本自启动一个专用 Chrome 登录一次（不依赖 browser-harness）；\n"
                 "  * 或把 Cookie 存到 %s（一行）；\n"
                 "  * 或设置环境变量 HUST_COOKIE。" % args.cookie_file)
    if args.save_cookie and src in ("chrome", "launch", "env"):
        try:
            with open(args.cookie_file, "w", encoding="utf-8") as fh:
                fh.write(cookie)
            print("已保存 Cookie 到 %s" % args.cookie_file)
        except OSError as e:
            print("保存 Cookie 失败：%s" % e, file=sys.stderr)
    print("Cookie 来源：%s" % src)
    if "JSESSIONID" not in cookie:
        print("警告：Cookie 里没有 JSESSIONID，可能未登录或已过期。", file=sys.stderr)

    cli = Client(cookie)
    run(cli, cookie, args.dry_run, args.fill_text, args.pace)


if __name__ == "__main__":
    main()
