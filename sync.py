#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
特来电 QX 订阅 -> Loon 自动转换（GitHub Actions 版）

由 GitHub Actions 定时运行：
  1. 拉取上游 QX snippet 及其引用的脚本
  2. 注入 QX->Loon 兼容层，生成 teld_loon.js
  3. 动态生成 Loon [Remote Script] 订阅文件 scripts.list
     （里面的脚本 URL 指向本仓库 raw 地址，随 GITHUB_REPOSITORY 自动确定）
  4. 严格校验，通过后才写入文件；内容无变化则不写，避免无意义提交
"""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
import urllib.request

SNIPPET_URL = "https://raw.githubusercontent.com/ZenmoFeiShi/Qx/main/docs/qx/teld.snippet?v=1.0.0"
REPO = os.environ.get("GITHUB_REPOSITORY", "")  # 例: yourname/teld-loon
REF = os.environ.get("GITHUB_REF_NAME", "main")
BASE = os.path.dirname(os.path.abspath(__file__))

LOON_NATIVE = {"$request", "$done", "$persistentStore", "$notification", "$httpClient",
               "$argument", "$delay", "$console", "$info", "$error", "$log"}
SHIMMED = {"$prefs", "$notify", "$task"}
QX_ONLY = {"$achieve", "$device", "$system", "$network", "$keychain", "$calendar",
           "$photo", "$app", "$file", "$crypto", "$utils", "$image", "$location",
           "$polyfill", "$httpAPI", "$intents", "$widget", "$video", "$audio"}

SHIM = r'''/* ===== QX -> Loon 兼容层（转换注入，不改动下方原脚本逻辑）=====
   将 QX 的 $prefs / $notify / $task.fetch 映射到 Loon 运行时。
   仅在 Loon 环境（存在 $persistentStore）下激活。 */
(function () {
  if (typeof $persistentStore === "undefined") return;
  var g = (typeof globalThis !== "undefined") ? globalThis : this;
  if (typeof g.$prefs === "undefined") {
    g.$prefs = {
      valueForKey: function (k) { return $persistentStore.read(k); },
      setValueForKey: function (v, k) { return $persistentStore.write(v == null ? v : String(v), k); }
    };
  }
  if (typeof g.$notify === "undefined") {
    g.$notify = function (title, subtitle, content) {
      $notification.post(title, subtitle, content || "");
    };
  }
  if (typeof g.$task === "undefined") {
    g.$task = {
      fetch: function (opts) {
        return new Promise(function (resolve, reject) {
          var method = String((opts && opts.method) || "GET").toUpperCase();
          var fn = $httpClient && $httpClient[method.toLowerCase()];
          if (typeof fn !== "function") { reject(new Error("Unsupported HTTP method: " + method)); return; }
          var req = { url: opts.url, headers: opts.headers || {} };
          if (opts.body !== undefined) req.body = opts.body;
          fn(req, function (error, response, data) {
            if (error) { reject(new Error(String(error))); return; }
            resolve({ statusCode: response && response.status, body: data });
          });
        });
      }
    };
  }
})();
/* ===== 兼容层结束 ===== */
'''


def fetch(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Loon-Sync/1.0)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def parse_snippet(text):
    info = {}
    m = re.search(r"^#!update\s*=\s*(\S+)", text, re.M)
    info["update"] = m.group(1) if m else ""
    m = re.search(r"^(\^.+?)\s+url\s+script-request-header\s+(\S+)", text, re.M)
    if not m:
        raise ValueError("snippet 未找到 script-request-header 规则")
    info["regex"], info["script_url"] = m.group(1).strip(), m.group(2).strip()
    m = re.search(r"^hostname\s*=\s*(.+)$", text, re.M)
    if not m:
        raise ValueError("snippet 未找到 hostname")
    info["hostname"] = m.group(1).strip()
    return info


def parse_meta(text):
    info = {}
    for k in ("Version", "Name"):
        m = re.search(r"@" + k + r"[：:]\s*(.+)", text)
        info[k.lower()] = m.group(1).strip() if m else ""
    m = re.search(r"\[task_local\]\s*\n\s*(\S+\s+\S+\s+\S+\s+\S+\s+\S+)", text)
    info["cron"] = m.group(1).strip() if m else "25 8 * * *"
    return info


def build_list(snip, meta, script_url):
    """生成 Loon [Remote Script] 订阅内容（新版语法 3.5.1(983)+）"""
    return "\n".join([
        "# 特来电签到 —— Loon 远程脚本订阅（自动生成，随上游更新）",
        f"# 上游更新: {snip['update']} | @Version: {meta.get('version','')}",
        f'request if ${{url}} ~= /{snip["regex"]}/ then script("{script_url}") with tag="特来电CK捕获"',
        f'cron "{meta["cron"]}" then script("{script_url}") with tag="特来电签到与CK刷新", timeout=300',
        "",
    ])


def validate(script_text, snip, meta):
    errors, warnings = [], []
    with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False, encoding="utf-8") as tf:
        tf.write(script_text)
        tmp = tf.name
    try:
        r = subprocess.run(["node", "--check", tmp], capture_output=True, text=True)
        if r.returncode != 0:
            errors.append("JS 语法错误: " + r.stderr.strip()[:300])
    except FileNotFoundError:
        warnings.append("无 node，跳过语法检查")
    finally:
        os.unlink(tmp)

    for k in ["$persistentStore.read", "$persistentStore.write", "$notification.post",
              "$httpClient", "QX -> Loon 兼容层"]:
        if k not in script_text:
            errors.append("兼容层缺失: " + k)

    body = script_text.split("/* ===== 兼容层结束 ===== */", 1)[-1]
    used = set(re.findall(r"\$[A-Za-z_][A-Za-z0-9_]*", body))
    unknown = (used - LOON_NATIVE - SHIMMED) & QX_ONLY
    if unknown:
        errors.append("新增未覆盖 QX API: " + ", ".join(sorted(unknown)))
    other = sorted(used - LOON_NATIVE - SHIMMED - QX_ONLY)
    if other:
        warnings.append("未在白名单的 $ 对象: " + ", ".join(other))

    try:
        rx = re.compile(snip["regex"])
        for h in [x.strip() for x in snip["hostname"].split(",") if x.strip()]:
            for path in ("/api/invoke", "/api/Invoke"):
                if not rx.search(f"https://{h}{path}"):
                    errors.append(f"正则不匹配: https://{h}{path}")
    except re.error as e:
        errors.append("正则非法: " + str(e))
    if len(meta["cron"].split()) != 5:
        errors.append("cron 非 5 段: " + meta["cron"])
    return errors, warnings


def write_if_changed(path, content):
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old == content:
        return False
    open(path, "w", encoding="utf-8").write(content)
    return True


def main():
    snip_text = fetch(SNIPPET_URL)
    snip = parse_snippet(snip_text)
    orig = fetch(snip["script_url"])
    meta = parse_meta(orig)
    script = SHIM + orig

    errors, warnings = validate(script, snip, meta)
    if errors:
        print("[ERROR] 校验未通过，不写入：")
        for e in errors:
            print("  - " + e)
        return 1

    # 仓库自身 raw 地址：Loon 从本仓库拉取脚本，实现永久自动跟随
    if REPO:
        script_url = f"https://raw.githubusercontent.com/{REPO}/{REF}/teld_loon.js"
    else:
        script_url = "https://raw.githubusercontent.com/你的用户名/仓库名/main/teld_loon.js"
    scripts_list = build_list(snip, meta, script_url)

    c1 = write_if_changed(os.path.join(BASE, "teld_loon.js"), script)
    c2 = write_if_changed(os.path.join(BASE, "scripts.list"), scripts_list)
    digest = hashlib.sha256((snip_text + orig).encode("utf-8")).hexdigest()[:16]
    print(f"上游更新: {snip['update']} | @Version: {meta.get('version','')} | 指纹: {digest}")
    print(f"cron: {meta['cron']} | MITM: {snip['hostname']}")
    if c1 or c2:
        print(f"[CHANGED] 已更新: {'teld_loon.js ' if c1 else ''}{'scripts.list' if c2 else ''}")
    else:
        print("[UNCHANGED] 与仓库现有内容一致，无需提交")
    for w in warnings:
        print("[WARN] " + w)
    return 0


if __name__ == "__main__":
    sys.exit(main())
