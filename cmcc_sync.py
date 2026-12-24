#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""中国移动签到 QX -> Loon 自动同步（GitHub Actions 版）

1. 拉取上游 cmcc-sign.snippet 及其引用的 JS 脚本
2. 注入 QX -> Loon 兼容层（$prefs / $notify / $task.fetch，含响应 headers 透传）
3. 生成 cmcc_loon.js 与 cmcc.list（Loon 3.5.1(983)+ 新版远程脚本订阅语法）
4. 用 node --check 做语法校验，校验通过且内容有变化才写盘
"""

import os
import re
import subprocess
import sys
import tempfile
import urllib.request

SNIPPET_URL = "https://raw.githubusercontent.com/ZenmoFeiShi/Qx/main/docs/qx/cmcc-sign.snippet?v=1.0.1"
REPO = os.environ.get("GITHUB_REPOSITORY", "132148/SCRIPT")
REF = os.environ.get("GITHUB_REF_NAME", "main")
BASE = os.path.dirname(os.path.abspath(__file__))
OUT_JS = "cmcc_loon.js"
OUT_LIST = "cmcc.list"

SHIM = r"""/* ===== QX -> Loon 兼容层（转换注入，不改动下方原脚本逻辑）=====
   将 QX 的 $prefs / $notify / $task.fetch 映射到 Loon 运行时；
   $task.fetch 额外透传 response.headers，供原脚本读取 set-cookie。
   仅在 Loon 环境（存在 $persistentStore）下激活。 */
(function () {
  if (typeof $persistentStore === "undefined") return;
  var g = (typeof globalThis !== "undefined") ? globalThis : this;
  if (typeof g.$prefs === "undefined") {
    g.$prefs = {
      valueForKey: function (k) { return $persistentStore.read(k); },
      setValueForKey: function (v, k) {
        return $persistentStore.write(v == null ? "" : String(v), k);
      }
    };
  }
  if (typeof g.$notify === "undefined") {
    g.$notify = function (title, subtitle, content) {
      $notification.post(String(title || ""), String(subtitle || ""), String(content || ""));
    };
  }
  if (typeof g.$task === "undefined") {
    g.$task = {
      fetch: function (opts) {
        return new Promise(function (resolve, reject) {
          opts = opts || {};
          var method = String(opts.method || "GET").toUpperCase();
          var fn = $httpClient && $httpClient[method.toLowerCase()];
          if (typeof fn !== "function") {
            reject(new Error("Unsupported HTTP method: " + method));
            return;
          }
          var req = { url: opts.url, headers: opts.headers || {} };
          if (opts.timeout) req.timeout = opts.timeout;
          if (opts.body !== undefined) req.body = opts.body;
          fn(req, function (error, response, data) {
            if (error) { reject(new Error(String(error))); return; }
            resolve({
              statusCode: response && response.status,
              headers: (response && response.headers) || {},
              body: data == null ? "" : (typeof data === "string" ? data : String(data))
            });
          });
        });
      }
    };
  }
})();
/* ===== 兼容层结束 ===== */
"""

LOON_NATIVE = {
    "$request", "$response", "$done", "$persistentStore", "$notification",
    "$httpClient", "$argument", "$delay", "$console", "$info", "$error",
    "$log", "$loon", "$script", "$config", "$environment"
}
SHIMMED = {"$prefs", "$notify", "$task"}
QX_ONLY = {
    "$achieve", "$device", "$system", "$network", "$keychain", "$calendar",
    "$photo", "$app", "$file", "$crypto", "$utils", "$image", "$location",
    "$polyfill", "$httpAPI", "$intents", "$widget", "$video", "$audio"
}
RULE_TAGS = [
    "中国移动签到-活动CK",
    "中国移动签到-登录凭证",
    "中国移动签到-App登录请求",
    "中国移动签到-App登录响应",
    "中国移动签到-自动登录请求",
    "中国移动签到-自动登录响应",
]


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Loon-Sync/1.0)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_snippet(text):
    info = {"name": "中国移动签到", "update": "", "rules": [], "script_url": "", "hostnames": ""}
    m = re.search(r"^#!name\s*=\s*(.+)$", text, re.M)
    if m:
        info["name"] = m.group(1).strip()
    m = re.search(r"^#!update\s*=\s*(\S+)", text, re.M)
    if m:
        info["update"] = m.group(1).strip()
    m = re.search(r"^hostname\s*=\s*(.+)$", text, re.M)
    if m:
        info["hostnames"] = m.group(1).strip()
    for line in text.splitlines():
        m = re.match(r"^(\^.+?)\s+url\s+script-(request|response)-(header|body)\s+(\S+)", line.strip(), re.I)
        if m:
            info["rules"].append((m.group(1).strip(), m.group(2).lower(), m.group(3).lower(), m.group(4).strip()))
    if info["rules"]:
        info["script_url"] = info["rules"][0][3]
    return info


def parse_meta(script_text):
    info = {"version": "", "cron": "5 8 * * *", "tag": "中国移动签到"}
    m = re.search(r"^@[Vv]ersion[：:]\s*(.+)$", script_text, re.M)
    if m:
        info["version"] = m.group(1).strip()
    m = re.search(r"^@[Nn]ame[：:]\s*(.+)$", script_text, re.M)
    if m:
        info["tag"] = m.group(1).strip()
    m = re.search(r"\[task_local\]\s*\n\s*(\S+\s+\S+\s+\S+\s+\S+\s+\S+)", script_text)
    if m:
        info["cron"] = " ".join(m.group(1).split()[:5])
    return info


def build_list(snip, meta, script_url):
    lines = [
        "# " + meta["tag"] + " —— Loon 远程脚本订阅（自动生成，随上游更新）",
        "# 上游更新: " + (snip["update"] or "-") + " | @Version: " + (meta["version"] or "-"),
        "# MITM hostname = " + (snip["hostnames"] or "-"),
        "",
    ]
    for i, (pattern, phase, where, _url) in enumerate(snip["rules"]):
        tag = RULE_TAGS[i] if i < len(RULE_TAGS) else (meta["tag"] + "-" + str(i + 1))
        line = (phase + " if ${url} ~= /" + pattern + "/ then script(\"" + script_url + "\")"
                + " with tag=\"" + tag + "\"")
        if where == "body":
            line += ", requires_body=true"
        lines.append(line)
    lines.append('cron "' + meta["cron"] + '" then script("' + script_url
                 + '") with tag="' + meta["tag"] + '", timeout=300')
    return "\n".join(lines) + "\n"


def validate(script_text):
    errors, warnings = [], []
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(script_text)
        tmp = tf.name
    try:
        r = subprocess.run(["node", "--check", tmp], capture_output=True, text=True)
        if r.returncode != 0:
            errors.append("JS 语法错误: " + r.stderr.strip()[:400])
    except FileNotFoundError:
        warnings.append("无 node，跳过语法检查")
    finally:
        os.unlink(tmp)

    for marker in ["$persistentStore.read", "$persistentStore.write", "$notification.post",
                   "$httpClient", "QX -> Loon 兼容层"]:
        if marker not in script_text:
            errors.append("兼容层缺失: " + marker)

    body = script_text.split("/* ===== 兼容层结束 ===== */", 1)[-1]
    used = set(re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*", body))
    unknown = (used - LOON_NATIVE - SHIMMED) & QX_ONLY
    if unknown:
        errors.append("新增未覆盖 QX API: " + ", ".join(sorted(unknown)))
    other = sorted(used - LOON_NATIVE - SHIMMED - QX_ONLY)
    if other:
        warnings.append("未在白名单的 $ 对象: " + ", ".join(other))
    return errors, warnings


def write_if_changed(path, content):
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old == content:
        return False
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    return True


def main():
    snip_text = fetch(SNIPPET_URL)
    snip = parse_snippet(snip_text)
    if not snip["rules"] or not snip["script_url"]:
        print("[ERROR] snippet 未解析到 rewrite 规则")
        return 1
    orig = fetch(snip["script_url"])
    meta = parse_meta(orig)

    script = SHIM + orig
    errors, warnings = validate(script)
    if errors:
        print("[ERROR] 校验未通过，不写入：")
        for e in errors:
            print(" - " + e)
        return 1

    script_url = "https://raw.githubusercontent.com/" + REPO + "/" + REF + "/" + OUT_JS
    subscription = build_list(snip, meta, script_url)
    c1 = write_if_changed(os.path.join(BASE, OUT_JS), script)
    c2 = write_if_changed(os.path.join(BASE, OUT_LIST), subscription)

    print("上游更新: " + (snip["update"] or "-") + " | @Version: " + (meta["version"] or "-")
          + " | cron: " + meta["cron"] + " | 规则数: " + str(len(snip["rules"])))
    print("Loon 订阅地址: https://raw.githubusercontent.com/" + REPO + "/" + REF + "/" + OUT_LIST)
    if c1 or c2:
        print("[CHANGED] 已更新: " + " ".join([n for n, c in [(OUT_JS, c1), (OUT_LIST, c2)] if c]))
    else:
        print("[UNCHANGED] 与仓库现有内容一致，无需提交")
    for w in warnings:
        print("[WARN] " + w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
