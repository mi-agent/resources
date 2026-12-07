#!/usr/bin/env python3
"""每日自动核实层：让仓库自己发现、佐证、过期处理免费资源，不依赖人工交互。

数据源（线索层）：awesome-freellm-apis 上游 README、cheahjs 目录、OpenRouter 实时模型价目（标价为 0）。
核实层：official_sources.json 里每个提供商的官方页，抓取后用确定性规则检测：
  - 免费信号：免费 / free tier / ¥0 / $0 / 0元 / credits / 每日 等关键词
  - 额度信号：数字 + Token/次/credits/requests 等计量词
  - 到期信号：截止/至/until 附近的 YYYY-MM-DD 日期
自动决策（保守，宁缺毋滥）：
  - 已收录提供商官方页连续 3 次未检出免费信号 -> 移入 remove（原因注明自动核实日期）；单次抓取失败不计数
  - 新候选（≥2 个线索源出现）且官方页同时检出免费+额度信号 -> 自动加入 add（标注自动核实）
  - 官方页检出到期日且条目尚无 expires -> 自动写入 expires（build.py 到期自动下架）
  - 已移除提供商官方页重新检出免费信号 -> 只进候选复核清单，不自动复活
输出：verified_overrides.json（机械变更）、verified/每日核实报告.md、state_verify.json（连续计数）。
局限：脚本做不了语义判断（活动细则、控制台内额度、大陆可用性），这类条目会留在报告的「待人工复核」区。
用法：python verify.py [--dry-run]
"""
import json, re, sys, os, datetime, urllib.request

TODAY = os.environ.get("BUILD_TODAY") or datetime.date.today().isoformat()
UA = "Mozilla/5.0 (compatible; free-resources-verify/1.0)"
DRY = "--dry-run" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))

FREE_RE = re.compile(r"免费|free\s*tier|free\s*plan|¥\s*0(?![\d.])|\$\s*0(?![\d.])|0\s*元|free\s*credits|免费额度|免费层|限时免费|公测免费", re.I)
QUOTA_RE = re.compile(r"(\d[\d,\.]*\s*(万|亿|k|m|b)?\s*(token|tokens|次|requests?|credits?|积分|neurons?|调用))", re.I)
DATE_RE = re.compile(r"(20\d{2})[-/年.](\d{1,2})[-/月.](\d{1,2})")
EXPIRY_CTX = re.compile(r"截止|至|until|ends?|valid|有效期|活动期", re.I)

def fetch(url, timeout=25):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except Exception:
        return None

def strip_html(t):
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", t, flags=re.S | re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    return re.sub(r"\s+", " ", t)

def check_official(urls):
    """返回 (reachable, free_signal, quota_signal, expiry_dates, evidence_url)"""
    dates = []
    for u in urls[:3]:
        raw = fetch(u)
        if raw is None:
            continue
        txt = strip_html(raw)[:200000]
        if len(txt) < 2000:
            continue  # JS 壳页面/内容不足，不作无免费信号的证据
        free = bool(FREE_RE.search(txt))
        quota = bool(QUOTA_RE.search(txt))
        for m in DATE_RE.finditer(txt):
            ctx = txt[max(0, m.start()-40):m.end()+10]
            if EXPIRY_CTX.search(ctx):
                try:
                    d = datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
                    if d >= TODAY: dates.append(d)
                except ValueError:
                    pass
        return True, free, quota, sorted(set(dates)), u
    return False, False, False, [], ""

def upstream_names():
    names = set()
    md = fetch("https://raw.githubusercontent.com/open-free-llm-api/awesome-freellm-apis/main/README.md") or ""
    for ln in md.splitlines():
        if ln.startswith("|") and "---" not in ln:
            cells = [c.strip() for c in ln.strip().strip("|").split("|")]
            if cells:
                n = re.sub(r"<[^>]+>|\[|\]|\(.*?\)", "", cells[0]).strip()
                if n and len(n) < 40: names.add(n)
    return names

def openrouter_free():
    raw = fetch("https://openrouter.ai/api/v1/models")
    provs = set()
    if not raw: return provs
    try:
        for m in json.loads(raw).get("data", []):
            pr = m.get("pricing", {})
            if float(pr.get("prompt", 1)) == 0 and float(pr.get("completion", 1)) == 0:
                provs.add(m["id"].split("/")[0])
    except Exception:
        pass
    return provs

def cheahjs_text():
    return (fetch("https://raw.githubusercontent.com/lloydchang/cheahjs-free-llm-api-resources/main/README.md") or "").lower()

def norm(s): return re.sub(r"[^a-z0-9\u4e00-\u9fff]", "", s.lower())

def main():
    ov = json.load(open(os.path.join(HERE, "verified_overrides.json"), encoding="utf-8"))
    reg = json.load(open(os.path.join(HERE, "official_sources.json"), encoding="utf-8"))
    try: st = json.load(open(os.path.join(HERE, "state_verify.json"), encoding="utf-8"))
    except Exception: st = {"miss": {}}
    up = upstream_names(); orf = openrouter_free(); ch = cheahjs_text()
    known = {norm(p["name"]): p["name"] for p in ov.get("add", [])}
    known.update({norm(n): n for n in ov.get("correct", {})})
    removed = ov.get("remove", {})
    events, report, review = [], [], []

    def sources_of(name, aliases):
        hits = 0
        nn = norm(name)
        if any(norm(u) == nn or nn in norm(u) or norm(u) in nn for u in up): hits += 1
        if any(norm(a) in ch for a in aliases if len(a) > 2): hits += 1
        if any(norm(o) in nn or nn in norm(o) for o in orf): hits += 1
        return hits

    # 1) 复核已收录提供商
    for p in list(ov.get("add", [])):
        name = p["name"]; e = reg.get(name, {})
        if not e.get("urls"):
            review.append(f"{name}：无官方页登记，待人工补 official_sources.json"); continue
        ok, free, quota, dates, url = check_official(e["urls"])
        if not ok:
            report.append(f"| {name} | 抓取失败 | - | - | 跳过（不计数） |"); continue
        report.append(f"| {name} | {'有免费信号' if free else '无免费信号'} | {'有额度信号' if quota else '-'} | {','.join(dates) or '-'} | {url} |")
        if free:
            st["miss"].pop(name, None)
            if dates and not p.get("expires"):
                p["expires"] = dates[0]; events.append(f"{name}：官方页检出到期日 {dates[0]}，已写入 expires")
        elif e.get("manual"):
            review.append(f"{name}：人工核实条目，官方页未检出免费信号（页面可能改版/JS 渲染），待人工复核，不自动移除")
        else:
            st["miss"][name] = st["miss"].get(name, 0) + 1
            if st["miss"][name] >= 3:
                ov["add"].remove(p)
                removed[name] = f"官方页连续 3 次未检出免费层（自动核实 {TODAY}）"
                events.append(f"{name}：连续 3 次无免费信号，已移入 remove")
                st["miss"].pop(name, None)
            else:
                review.append(f"{name}：官方页未检出免费信号（第 {st['miss'][name]} 次），待人工复核")
    # 2) 已移除提供商：只进复核清单，不自动复活
    for name in list(removed):
        e = reg.get(name, {})
        if not e.get("urls"): continue
        ok, free, quota, dates, url = check_official(e["urls"])
        if ok and free:
            review.append(f"{name}：已移除但官方页检出免费信号，可能恢复，待人工确认后手动移回")
    # 3) 新候选：≥2 线索源 + 官方免费&额度信号 -> 自动加入
    cand = {}
    STOP = {"Model","Models","Provider","Providers","Tool","Name","Free","API","Type","Context","Rate","Limit","Card","Region","Tier"}
    for u in up:
        if u in STOP or len(u) < 3: continue
        cand.setdefault(u, 0); cand[u] += 1
    for name in list(cand):
        nn = norm(name)
        if nn in known or any(norm(r) == nn for r in removed): continue
        e = reg.get(name)
        if not e:
            # 尝试按别名匹配登记表
            for rn, re_ in reg.items():
                if any(norm(a) == nn for a in re_.get("aliases", [])): e = re_; name = rn; break
        if not e or not e.get("urls"):
            if sources_of(name, [name]) >= 2:
                review.append(f"{name}：多源出现但无官方页登记，待人工补登记后核实")
            continue
        if sources_of(name, e.get("aliases", [name])) < 2: continue
        ok, free, quota, dates, url = check_official(e["urls"])
        if ok and free and quota:
            entry = {"name": name, "tier": "每日免费池", "models": 1, "card": "需注册", "ctx": "", "mod": "text",
                     "key": e["urls"][0], "base": "", "top": [[name, "free", "text", f"自动核实 {TODAY}"]]}
            if dates: entry["expires"] = dates[0]
            ov["add"].append(entry); known[norm(name)] = name
            events.append(f"{name}：多源佐证 + 官方页免费/额度信号，自动加入")
        elif ok:
            review.append(f"{name}：多源出现，官方页信号不足（free={free}, quota={quota}），待人工复核")

    ov["_meta"]["date"] = TODAY
    ov["_meta"]["source"] = "三轮官方页核实（V1 2026-12-05 / V2 2026-12-05 / V3 2026-12-07）+ verify.py 每日自动核实"
    if not DRY:
        json.dump(ov, open(os.path.join(HERE, "verified_overrides.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        json.dump(st, open(os.path.join(HERE, "state_verify.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        os.makedirs(os.path.join(HERE, "verified"), exist_ok=True)
        lines = [f"# 每日核实报告（{TODAY}）", "",
                 "由 verify.py 自动生成：线索源（上游目录/OpenRouter 价目/cheahjs）只作线索，官方页信号决定收录、到期与移除。连续 3 次无免费信号才移除；新候选需多源佐证 + 官方免费&额度信号才自动加入。", "",
                 "## 本日自动变更", ""] + ([f"- {e}" for e in events] or ["- 无"]) + [
                 "", "## 待人工复核", ""] + ([f"- {r}" for r in review] or ["- 无"]) + [
                 "", "## 已收录提供商官方页检查", "", "| 提供商 | 免费信号 | 额度信号 | 到期日检出 | 证据页 |", "|---|---|---|---|---|"] + report
        open(os.path.join(HERE, "verified", "每日核实报告.md"), "w", encoding="utf-8").write("\n".join(lines) + "\n")
    print(f"verify done: events={len(events)} review={len(review)} checked={len(report)} dry={DRY}")
    for e in events: print("EVENT:", e)
    for r in review[:10]: print("REVIEW:", r)

if __name__ == "__main__":
    main()
