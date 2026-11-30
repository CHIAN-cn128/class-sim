"""
empirical.py — 經驗分布（Empirical Distribution）蒙地卡羅模擬

想法：不假設作業時間是常態分布、指數分布……，而是「直接從實際做過的紀錄裡抽樣」。
  例：ST08 實際做過 31 次，模擬時每做一件，就從這 31 筆裡隨機抽一筆（可以重複抽），
      連「那一筆是不是重工／不良」也一起抽，所以重工率、不良率也跟實際資料一樣。

一次模擬（針對一組產線）：
  1. 從資料推出工序：哪一站要等哪幾站做完 ———————————— infer_routing()
  2. 建立每站的經驗分布（實際做過的秒數＋狀態清單）—————— build_samples()
  3. 排程：每站一次只做一件、依半成品順序先到先做 ———— simulate_once()
       延續模式：已經做完的作業照實際時間保留；沒做完的半成品，加上「再生產 N 件」，
                 從資料最後一刻（現在）開始用抽樣生成後續作業
       全新模式：整批 N 件全部用抽樣從頭生成
  4. 重複很多次（蒙地卡羅），每次都用 simulation.py 的同一套指標公式計算，
     最後彙總平均、中位數、90% 範圍 ——————————————— run_empirical()

生成的資料只回傳給網頁看、可以下載 CSV，不會寫進任何資料庫（老師的資料庫也不會動到）。
"""
from __future__ import annotations

import random
import re
import statistics
from collections import Counter, defaultdict
from datetime import timedelta

from simulation import (START_STATION_WIP, _gantt, _line_metrics, _percentile, _r, _station_key,
                        normalize_events, taipei_now)

PRECEDENCE_THRESHOLD = 0.8   # 至少八成的半成品是「A 完工後 B 才開工」，才認定 A 是 B 的前一道工序
MIN_SAMPLES = 3              # 用「本組資料」時，某站樣本少於這個數，就改用全部組別的資料
MAX_REPS = 300
MAX_NEW = 100
MAX_WORK = 400_000           # 模擬次數 × 作業筆數的上限（避免免費主機算太久）

# 老師如果有正式的工序圖，可以寫在這裡（會取代自動推論），例如：
# ROUTING_OVERRIDE = {"ST05": ["ST01", "ST02", "ST03", "ST04"], "ST06": [...], ...}
ROUTING_OVERRIDE: dict[str, list[str]] | None = None


class EmpiricalError(ValueError):
    """參數或資料不足，訊息會直接顯示在網頁上"""


# ---------------------------------------------------------------- 小工具
def _pnum(product_id: str) -> int | None:
    m = re.search(r"(\d+)\s*$", str(product_id).rsplit("-", 1)[-1])
    return int(m.group(1)) if m else None


def _prefix(product_id: str) -> str:
    """TEST2-P03 → TEST2-P；P03 → P（新半成品沿用同樣的編號格式）"""
    pid = str(product_id)
    head, _, tail = pid.rpartition("-")
    letters = re.sub(r"\d+$", "", tail)
    return f"{head}-{letters}" if head else letters


def _stats(xs: list) -> dict:
    xs = [x for x in xs if x is not None]
    if not xs:
        return {"mean": None, "p5": None, "p50": None, "p95": None, "n": 0}
    return {"mean": _r(statistics.fmean(xs), 2), "p5": _r(_percentile(xs, 0.05), 2),
            "p50": _r(_percentile(xs, 0.50), 2), "p95": _r(_percentile(xs, 0.95), 2), "n": len(xs)}


# ---------------------------------------------------------------- 1. 從資料推出工序
def infer_routing(ev: list[dict], stations: list[str]) -> dict[str, list[str]]:
    """
    看每一對工站 A、B：同時做過兩站的半成品裡，有幾成是「A 完工 ≤ B 開工」。
    達到 PRECEDENCE_THRESHOLD 就認定 A 在 B 之前；最後只留「直接」的前一站。
    起點站（wip_before_start = 9999，材料隨時都有）沒有前一站。
    """
    if ROUTING_OVERRIDE:
        return {s: [p for p in ROUTING_OVERRIDE.get(s, []) if p in stations] for s in stations}
    by_p = defaultdict(dict)
    for e in ev:
        if e["start"] and e["finish"]:
            # 每一組都有自己的 TEST2-P01，所以要用（組別, 產品）當鍵，不能只用產品編號
            by_p[(e["group_id"], e["product_id"])][e["station_id"]] = e
    starts = {e["station_id"] for e in ev if e["wip_before"] == START_STATION_WIP}
    after: dict[str, set] = {s: set() for s in stations}   # after[B] = 所有在 B 之前的站
    for a in stations:
        for b in stations:
            if a == b or b in starts:
                continue
            both = [p for p in by_p.values() if a in p and b in p]
            if len(both) < 2:
                continue
            ok = sum(1 for p in both if p[a]["finish"] <= p[b]["start"] + timedelta(seconds=1))
            if ok / len(both) >= PRECEDENCE_THRESHOLD:
                after[b].add(a)
    # 只留直接前站：如果 A→C→B，就拿掉 A→B
    direct = {}
    for b in stations:
        preds = after[b]
        direct[b] = sorted([a for a in preds if not any(a in after[c] for c in preds if c != a)], key=_station_key)
    # 有循環（資料太亂）就退回「照工站編號一站接一站」
    if _topo(stations, direct) is None:
        direct = {s: ([stations[i - 1]] if i else []) for i, s in enumerate(stations)}
    return direct


def _topo(stations: list[str], preds: dict[str, list[str]]) -> list[str] | None:
    order, done = [], set()
    while len(order) < len(stations):
        ready = [s for s in stations if s not in done and all(p in done for p in preds.get(s, []))]
        if not ready:
            return None
        for s in sorted(ready, key=_station_key):
            order.append(s)
            done.add(s)
    return order


def _descendants(stations: list[str], preds: dict[str, list[str]]) -> dict[str, set]:
    succ = defaultdict(set)
    for b, ps in preds.items():
        for a in ps:
            succ[a].add(b)
    out = {}
    for s in stations:
        seen, stack = set(), list(succ[s])
        while stack:
            x = stack.pop()
            if x not in seen:
                seen.add(x)
                stack.extend(succ[x])
        out[s] = seen
    return out


# ---------------------------------------------------------------- 2. 每站的經驗分布
def build_samples(group_ev: list[dict], test_ev: list[dict], stations: list[str], source: str):
    """每站的樣本清單 [(作業秒數, 狀態), ...]；回傳 (樣本, 說明表)"""
    samples, table = {}, []
    for s in stations:
        own = [(e["dur"], e["status"]) for e in group_ev if e["station_id"] == s and e["dur"] >= 0]
        allg = [(e["dur"], e["status"]) for e in test_ev if e["station_id"] == s and e["dur"] >= 0]
        if source == "group" and len(own) >= MIN_SAMPLES:
            pick, used = own, "本組"
        elif allg:
            pick, used = allg, ("全部組別" if source == "test" else f"全部組別（本組只有 {len(own)} 筆）")
        else:
            raise EmpiricalError(f"{s} 沒有任何作業紀錄，沒辦法建立經驗分布")
        samples[s] = pick
        d = [x for x, _ in pick]
        bad = sum(1 for _, st in pick if st.strip().upper() != "COMPLETED")
        table.append({"station_id": s, "source": used, "n": len(d), "mean": _r(statistics.fmean(d)),
                      "min": _r(min(d)), "p50": _r(_percentile(d, 0.5)), "max": _r(max(d)),
                      "non_ok_pct": _r(bad / len(d) * 100) if d else 0})
    return samples, table


# ---------------------------------------------------------------- 3. 排程一次
def simulate_once(rng: random.Random, real: list[dict], stations: list[str], preds: dict, order: list[str],
                  samples: dict, mode: str, new_products: int, group_id: str) -> list[dict]:
    """
    回傳這一次模擬的全部作業（實際保留的＋抽樣生成的，生成的有 gen=True）。
    規則：同一件半成品要等前一道工序做完才能開工；每站一次只做一件；依半成品編號先到先做。
    """
    final = stations[-1]
    desc = _descendants(stations, preds)
    start_stations = {s for s in stations if not preds.get(s)}
    if mode == "continue":
        keep = [dict(e) for e in real if e["start"] and e["finish"]]
        t_now = max(e["finish"] for e in keep)
        t_origin = min(e["start"] for e in keep)
    else:
        keep = []
        t_origin = t_now = min(e["start"] for e in real if e["start"])

    done = defaultdict(dict)                      # done[半成品][工站] = 作業
    for e in keep:
        done[e["product_id"]][e["station_id"]] = e
    free = {s: t_now for s in stations}           # 每站「最早什麼時候有空」
    for e in keep:
        free[e["station_id"]] = max(free[e["station_id"]], e["finish"])

    # 要處理的半成品：延續模式＝既有的（照編號）＋新的；全新模式＝新的 N 件
    existing = sorted(done, key=lambda p: (_pnum(p) is None, _pnum(p) or 0, p))
    pref = _prefix(existing[-1] if existing else real[0]["product_id"])
    width = max([len(re.sub(r"\D", "", p.rsplit("-", 1)[-1])) for p in existing] + [2])
    base_no = max([_pnum(p) or 0 for p in existing] + [0]) if mode == "continue" else 0
    new_ids = [f"{pref}{base_no + k:0{width}d}" for k in range(1, new_products + 1)]
    queue = existing + new_ids

    out = list(keep)
    for p in queue:
        have = done[p]
        if final in have:
            continue                                  # 已經完工的不動
        for s in order:
            if s in have:
                continue
            if any(d in have for d in desc[s]):
                continue                              # 後面的工序已經做過（多半是漏掃），當作這站已完成
            ready = max([have[q]["finish"] for q in preds.get(s, []) if q in have] + [t_now])
            st = max(ready, free[s])
            dur, status = rng.choice(samples[s])      # ← 經驗分布：從實際紀錄裡抽一筆
            fin = st + timedelta(seconds=dur)
            e = {"group_id": group_id, "product_id": p, "station_id": s, "status": status, "dur": dur,
                 "wip_before": START_STATION_WIP if s in start_stations else None,
                 "start": st, "finish": fin, "gen": True, "_ready": ready}
            have[s] = e
            free[s] = fin
            out.append(e)

    # 生成作業的「開工時站前齊套數」：當時已經可以做、但還沒開工的半成品數（含自己）
    by_st = defaultdict(list)
    for e in out:
        if e.get("gen") and e["wip_before"] is None:
            by_st[e["station_id"]].append(e)
    for s, evs in by_st.items():
        for e in evs:
            e["wip_before"] = sum(1 for x in evs if x["_ready"] <= e["start"] <= x["start"])
    for e in out:
        e.pop("_ready", None)
    return out


# ---------------------------------------------------------------- 4. 蒙地卡羅
KPI_KEYS = ["completed", "products", "cycle_time_sec", "makespan_sec", "avg_flow_sec", "avg_flow_process_sec",
            "avg_flow_wait_sec", "throughput_per_hr", "avg_util_pct", "avg_idle_pct", "balance_pct",
            "balance_delay_pct", "wip_avg", "little_lambda_w", "little_diff_pct", "avg_wait_sec", "avg_queue",
            "good", "defect", "good_after_rework", "rework_products", "yield_pct", "defect_pct", "rework_pct"]
OEE_KEYS = ["availability_pct", "performance_pct", "quality_pct", "oee_pct",
            "loss_availability_pct", "loss_performance_pct", "loss_quality_pct"]


def run_empirical(rows: list[dict], batch: str, group_id: str, mode: str = "continue", new_products: int = 10,
                  reps: int = 50, source: str = "group", seed: int | None = None) -> dict:
    if mode not in ("continue", "fresh"):
        raise EmpiricalError("模式只能是「延續」或「全新」")
    if source not in ("group", "test"):
        raise EmpiricalError("作業時間來源只能是「本組」或「全部組別」")
    reps = int(reps)
    new_products = int(new_products)
    if not 1 <= reps <= MAX_REPS:
        raise EmpiricalError(f"模擬次數要在 1～{MAX_REPS} 之間")
    if not 0 <= new_products <= MAX_NEW:
        raise EmpiricalError(f"再生產件數要在 0～{MAX_NEW} 之間")
    if mode == "fresh" and new_products < 1:
        raise EmpiricalError("全新模式至少要生產 1 件")

    test_ev = [e for e in normalize_events(rows) if e["start"] and e["finish"]]
    group_ev = [e for e in test_ev if e["group_id"] == group_id]
    if not group_ev:
        have = sorted({e["group_id"] for e in test_ev if e["group_id"]})
        hint = f"。有資料的組別：{'、'.join(have[:12])}{' 等' if len(have) > 12 else ''}" if have else ""
        raise EmpiricalError(f"{group_id} 在 {batch} 還沒有完整的作業紀錄，沒辦法模擬{hint}")
    stations = sorted({e["station_id"] for e in test_ev}, key=_station_key)
    if reps * (len(group_ev) + (new_products + 5) * len(stations)) > MAX_WORK:
        raise EmpiricalError("模擬次數 × 件數太大，請減少模擬次數或件數")

    preds = infer_routing(test_ev, stations)
    order = _topo(stations, preds) or stations
    samples, dist_table = build_samples(group_ev, test_ev, stations, source)
    final = stations[-1]

    if seed is None:                     # 沒指定就隨機挑一個，並回傳給網頁，之後填同一個數字可以重現結果
        seed = random.SystemRandom().randrange(1, 1_000_000)
    rng = random.Random(seed)
    runs, kpis = [], defaultdict(list)
    bn_counter = Counter()
    for _ in range(reps):
        L = simulate_once(rng, group_ev, stations, preds, order, samples, mode, new_products, group_id)
        m = _line_metrics(L, final)
        runs.append((m, L))
        for k in KPI_KEYS:
            kpis[k].append(m.get(k))
        for k in OEE_KEYS:
            kpis["oee." + k].append((m.get("oee") or {}).get(k))
        if m.get("bottleneck"):
            bn_counter[m["bottleneck"]] += 1

    # 實際資料（目前為止）的指標，用來對照
    actual = _line_metrics([dict(e) for e in group_ev], final)

    # 平均值組成一份「跟實際指標同格式」的結果，網頁的數字卡與圓餅圖可以直接用
    mean = {k: _stats(kpis[k])["mean"] for k in KPI_KEYS}
    mean["oee"] = {k: _stats(kpis["oee." + k])["mean"] for k in OEE_KEYS} if any(kpis["oee.oee_pct"]) else None
    mean["bottleneck"] = bn_counter.most_common(1)[0][0] if bn_counter else None
    # 各站：利用率、等待、佇列取各次平均
    st_rows = []
    for s in stations:
        per = [next((x for x in m["stations"] if x["station_id"] == s), None) for m, _ in runs]
        per = [x for x in per if x]
        st_rows.append({"station_id": s,
                        "mean": _stats([x["mean"] for x in per])["mean"],
                        "util_pct": _stats([x["util_pct"] for x in per])["mean"],
                        "idle_pct": _stats([x["idle_pct"] for x in per])["mean"],
                        "avg_wait_sec": _stats([x["avg_wait_sec"] for x in per])["mean"],
                        "avg_queue": _stats([x["avg_queue"] for x in per])["mean"],
                        "is_start": not preds.get(s)})
    mean["stations"] = st_rows

    # 代表性的一次：完工時間最接近中位數的那一次（甘特圖、CSV 用這一次）
    mk = [m.get("makespan_sec") or 0 for m, _ in runs]
    med = _percentile(mk, 0.5) or 0
    rep_m, rep_L = min(runs, key=lambda r: abs((r[0].get("makespan_sec") or 0) - med))
    gantt = _gantt(rep_L, stations)
    t0 = min(e["start"] for e in rep_L)
    now_off = (max(e["finish"] for e in group_ev) - t0).total_seconds() if mode == "continue" else None
    csv_rows = [{"group_id": e["group_id"], "product_id": e["product_id"], "station_id": e["station_id"],
                 "start_time": e["start"].isoformat(), "finish_time": e["finish"].isoformat(),
                 "duration_sec": round(e["dur"], 1),
                 "wip_before_start": e["wip_before"], "status": e["status"],
                 "generated": 1 if e.get("gen") else 0}
                for e in sorted(rep_L, key=lambda e: (e["start"], e["station_id"]))]

    return {
        "batch": batch, "group_id": group_id, "mode": mode, "source": source,
        "reps": reps, "new_products": new_products, "seed": seed,
        "routing": {s: preds.get(s, []) for s in stations},
        "distributions": dist_table,
        "kpi": {k: _stats(v) for k, v in kpis.items()},
        "bottleneck_freq": [{"station_id": s, "count": c, "pct": _r(c / reps * 100)} for s, c in bn_counter.most_common()],
        "mean": mean,
        "actual": {k: actual.get(k) for k in KPI_KEYS + ["bottleneck", "oee"]},
        "makespans": [_r(x) for x in mk],
        "representative": {"makespan_sec": _r(rep_m.get("makespan_sec")), "gantt": gantt, "now_sec": _r(now_off),
                           "generated_events": sum(1 for e in rep_L if e.get("gen")),
                           "real_events": sum(1 for e in rep_L if not e.get("gen"))},
        "csv": csv_rows,
        "computed_at": taipei_now().isoformat(),
    }
