#!/usr/bin/env python3
"""聯邦綠卡停車：抓五品牌名單＋聯邦條款 → 驗證 → 與舊 JSON 合併比對 → 寫回。

防呆（交接文件規定，不可省略）：
- 單一品牌抓不到、少於 5 場、或低於舊場數一半 → 保留該品牌舊名單，標記失敗。
- 五品牌全失敗 → 舊 JSON 原封不動，exit 1 讓 Actions 變紅。
- 以「場名＋座標小數 4 位」為唯一鍵合併；限高、車位數取非空，outdoor 取 OR。
- 既有場站沿用舊 id；新場站從歷來最大 id +1，移除的 id 永不回收（maxId 記在 JSON）。
- 條款解析失敗的欄位保留舊值。

用法：python scripts/update.py [--json parking-lots.json] [--summary 檔案] [--commit-msg 檔案]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import time
from typing import Callable

BRANDS = ["utg", "dodohome", "vivipark", "carmochi", "parkinsys"]
BRAND_URL = "https://park-park-go.com/parking/brand/{slug}.html"
TERMS_URL = "https://activity.ubot.com.tw/aws_act/freeparking/index.htm"
BANK_URL = "https://park-park-go.com/parking/bank/%E8%81%AF%E9%82%A6.html"
UA = "Mozilla/5.0 (compatible; parking-data-updater/1.0)"

MIN_LOTS_PER_BRAND = 5

# 人工查證限高：來源名單未標示、但已查證的場站（2026-12-19 查證）。
# 世貿一館站 B1 限高 2.0m（世貿中心官網）；世貿站 B1 限高 3.8m、B2 限高 1.9m（TICC 官網，高車停 B1）。
# 每週更新合併後套用，避免限高被洗掉、場站又被 App 預設篩選隱藏。
HEIGHT_OVERRIDES = {
    ("世貿一館站", "台北市信義區信義路五段5號B1停車場"): 2.0,
    ("世貿站", "台北市信義區信義路5段1號B1-B2(台北國際會議中心)"): 3.8,
}


def apply_height_overrides(lots) -> None:
    for lot in lots:
        h = HEIGHT_OVERRIDES.get((lot.get("name", ""), clean_addr(lot.get("address", ""))))
        if h is not None and (lot.get("heightM") is None or lot["heightM"] < h):
            lot["heightM"] = h
OUTDOOR_RE = re.compile(r"空地|平面|戶外")
# 台灣本島＋澎湖＋金門＋馬祖
TW_LAT = (21.5, 26.5)
TW_LNG = (118.0, 122.5)


# ---------------------------------------------------------------- 抓取

def fetch(url: str, tries: int = 3) -> str:
    import requests  # 延後 import，測試時不需要

    last = None
    for i in range(tries):
        try:
            r = requests.get(url, headers={"User-Agent": UA}, timeout=30)
            r.raise_for_status()
            r.encoding = r.apparent_encoding or "utf-8"
            return r.text
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


# ---------------------------------------------------------------- 解析：品牌頁

def _text(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el else ""


def clean_addr(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<br\s*/?>", "；", s or "", flags=re.I)).strip().replace(" ；", "；").replace("； ", "；")


def _city_from_h2(text: str) -> str:
    return re.split(r"[（(]", text, maxsplit=1)[0].strip()


def _height(text: str) -> float | None:
    m = re.search(r"限高\s*[:：]?\s*([0-9]+(?:\.[0-9]+)?)\s*(公尺|米|m|M|cm|公分)?", text)
    if not m:
        return None
    v = float(m.group(1))
    if (m.group(2) in ("cm", "公分")) or v > 10:
        v = v / 100
    return round(v, 2) if 1.0 <= v <= 5.0 else None


def _spaces(text: str) -> int | None:
    m = re.search(r"(?:車位|車格)\s*[:：]?\s*([0-9]+)", text) or re.search(r"([0-9]+)\s*(?:個車位|車位|格)", text)
    return int(m.group(1)) if m else None


def parse_brand_page(html: str, slug: str) -> list[dict]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    lots: list[dict] = []
    city = ""
    for br in soup.select(".addr br"):
        br.replace_with("；")
    for el in soup.find_all(["h2", "li"]):
        if el.name == "h2":
            t = _text(el)
            if re.search(r"[（(]\s*\d+\s*處", t):
                city = _city_from_h2(t)
            continue
        if not city:
            continue
        link = el.find("a", href=re.compile(r"destination="))
        if not link:
            continue
        m = re.search(r"destination=(-?[0-9.]+)(?:,|%2C)(-?[0-9.]+)", link["href"])
        if not m:
            continue
        lat, lng = float(m.group(1)), float(m.group(2))

        name = _text(el.select_one(".name"))
        addr = _text(el.select_one(".addr"))
        meta = _text(el.select_one(".meta"))
        if not name or not addr:  # 後備：依行解析
            lines = [s.strip() for s in el.get_text("\n").split("\n") if s.strip()]
            lines = [s for s in lines if "導航" not in s]
            name = name or (lines[0] if lines else "")
            if not addr:
                cands = [s for s in lines[1:] if re.search(r"[路街道號段巷]|交叉口", s)]
                addr = cands[0] if cands else ""
        addr = clean_addr(addr)
        if not name:
            continue
        whole = meta or _text(el)
        lots.append({
            "name": name,
            "brands": [slug],
            "city": city,
            "address": addr,
            "lat": lat,
            "lng": lng,
            "heightM": _height(whole),
            "spaces": _spaces(meta) if meta else None,
            "outdoor": bool(OUTDOOR_RE.search(name + addr)),
        })
    return lots


# ---------------------------------------------------------------- 解析：條款與更新日期

def parse_terms(html: str) -> dict:
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    out: dict = {}
    m = re.search(r"(\d{3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日\s*[(（]?[^)）]{0,3}[)）]?\s*[至~～－\-]\s*"
                  r"(\d{3})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日", text)
    if m:
        a = m.groups()
        out["period"] = f"{int(a[0])}年{int(a[1])}月{int(a[2])}日至{int(a[3])}年{int(a[4])}月{int(a[5])}日"
    m = re.search(r"一般消費[^0-9]{0,30}?([0-9][0-9,]{3,})\s*元", text)
    if m:
        out["thresholdTwd"] = int(m.group(1).replace(",", ""))
    m = re.search(r"[詮銓]營[^。]{0,60}?(\d{3})\s*[/年]\s*(\d{1,2})\s*[/月]\s*(\d{1,2})", text)
    if m:
        out["parkinsysUntil"] = f"{int(m.group(1))}/{int(m.group(2)):02d}/{int(m.group(3)):02d}"
    return out


def parse_source_updated(html: str) -> str | None:
    text = re.sub(r"<[^>]+>", " ", html)
    m = re.search(r"最後更新[^0-9]{0,15}(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", text)
    if not m:
        return None
    y, mo, d = map(int, m.groups())
    return f"{y:04d}-{mo:02d}-{d:02d}"


# ---------------------------------------------------------------- 合併與比對

def key_of(lot: dict) -> tuple:
    return (lot["name"].strip(), round(lot["lat"], 4), round(lot["lng"], 4))


def derive_district(address: str) -> str:
    m = re.match(r"^(?:台灣|臺灣)?(?:[^\s]{2}[縣市](?=.{2,}[區鄉鎮市]))?([^\s]{1,3}?[區鄉鎮市])(?![區鄉鎮市])", address)
    return m.group(1) if m else ""


def merge_lots(per_brand: dict[str, list[dict]]) -> dict[tuple, dict]:
    merged: dict[tuple, dict] = {}
    for slug in BRANDS:
        for lot in per_brand.get(slug, []):
            k = key_of(lot)
            if k not in merged:
                merged[k] = {**lot, "brands": list(lot["brands"])}
                continue
            cur = merged[k]
            for b in lot["brands"]:
                if b not in cur["brands"]:
                    cur["brands"].append(b)
            if cur.get("heightM") is None:
                cur["heightM"] = lot.get("heightM")
            if cur.get("spaces") is None:
                cur["spaces"] = lot.get("spaces")
            cur["outdoor"] = bool(cur.get("outdoor")) or bool(lot.get("outdoor"))
            if not cur.get("address"):
                cur["address"] = lot.get("address", "")
    for v in merged.values():
        v["brands"] = [b for b in BRANDS if b in v["brands"]]
    return merged


DIFF_FIELDS = ("brands", "address", "city", "heightM", "spaces", "outdoor")


def build(old: dict, fetched: dict[str, list[dict] | None], terms_new: dict, source_updated: str | None,
          now: str) -> tuple[dict | None, dict]:
    """回傳 (新 JSON 或 None, 報告)。None 代表不寫檔。"""
    old_lots = [dict(l, address=clean_addr(l.get("address", ""))) for l in old.get("lots", [])]
    old_by_key = {key_of(l): l for l in old_lots}
    report = {"failed": [], "brand_counts": {}, "added": [], "removed": [], "changed": []}

    per_brand: dict[str, list[dict]] = {}
    for slug in BRANDS:
        old_of_brand = [dict(l, brands=[slug]) for l in old_lots if slug in l["brands"]]
        got = fetched.get(slug)
        reason = None
        if got is None:
            reason = "抓取失敗"
        elif len(got) < MIN_LOTS_PER_BRAND:
            reason = f"只有 {len(got)} 場"
        elif old_of_brand and len(got) < len(old_of_brand) / 2:
            reason = f"{len(got)} 場，低於舊名單 {len(old_of_brand)} 場的一半"
        if reason:
            report["failed"].append(f"{slug}：{reason}，沿用舊名單")
            per_brand[slug] = old_of_brand
            report["brand_counts"][slug] = f"{len(old_of_brand)}（舊）"
        else:
            per_brand[slug] = got
            report["brand_counts"][slug] = len(got)

    if len(report["failed"]) == len(BRANDS):
        report["fatal"] = "五品牌全部失敗，整批放棄，舊 JSON 不動"
        return None, report

    merged = merge_lots(per_brand)
    apply_height_overrides(merged.values())

    max_id = max([old.get("maxId", 0)] + [l["id"] for l in old_lots])
    new_lots = []
    for k, lot in merged.items():
        prev = old_by_key.get(k)
        if prev:
            lot["id"] = prev["id"]
            # 地址沒變就沿用舊的行政區，避免解析規則差異造成假變更
            lot["district"] = prev.get("district", "") if prev.get("address") == lot["address"] else derive_district(lot["address"])
            if set(prev.get("brands", [])) == set(lot["brands"]):
                lot["brands"] = list(prev["brands"])  # 品牌相同就保留舊排序，避免假變更
            changes = [f for f in DIFF_FIELDS
                       if (set(prev.get(f) or []) != set(lot.get(f) or []) if f == "brands" else prev.get(f) != lot.get(f))]
            if changes:
                report["changed"].append(f"{lot['name']}（{'、'.join(changes)}）")
        else:
            max_id += 1
            lot["id"] = max_id
            lot["district"] = derive_district(lot["address"])
            report["added"].append(lot["name"])
        new_lots.append(lot)
    for k, l in old_by_key.items():
        if k not in merged:
            report["removed"].append(l["name"])

    # 最終驗證
    errors = validate(new_lots, len(old_lots))
    if errors:
        report["fatal"] = "驗證失敗：" + "；".join(errors)
        return None, report

    terms = {k: v for k, v in old.get("terms", {}).items()}
    terms.update({k: v for k, v in terms_new.items() if v})
    terms["brands"] = BRANDS
    if source_updated:
        terms["sourceUpdated"] = source_updated

    same_terms = {k: v for k, v in terms.items() if k != "updatedAt"} == \
                 {k: v for k, v in old.get("terms", {}).items() if k != "updatedAt"}
    if same_terms and not (report["added"] or report["removed"] or report["changed"]):
        report["nochange"] = True
        return None, report

    terms["updatedAt"] = now
    new_lots.sort(key=lambda l: (l["city"], l["district"], l["name"], l["id"]))
    out = {
        "terms": dict(sorted(terms.items())),
        "count": len(new_lots),
        "source_updated": terms.get("sourceUpdated", old.get("source_updated")),
        "maxId": max_id,
        "lots": [{f: l.get(f) for f in sorted(("id", "name", "brands", "city", "district", "address", "lat", "lng",
                                                "heightM", "spaces", "outdoor"))} for l in new_lots],
    }
    return out, report


def validate(lots: list[dict], old_count: int) -> list[str]:
    errs = []
    if len(lots) < 100:
        errs.append(f"總數只有 {len(lots)}")
    if old_count and len(lots) < old_count * 0.5:
        errs.append(f"總數 {len(lots)} 低於舊資料 {old_count} 的一半")
    ids = [l["id"] for l in lots]
    if len(ids) != len(set(ids)):
        errs.append("id 重複")
    bad = [l["name"] for l in lots if not (TW_LAT[0] < l["lat"] < TW_LAT[1] and TW_LNG[0] < l["lng"] < TW_LNG[1])]
    if bad:
        errs.append(f"{len(bad)} 場座標不在台灣範圍，例：{bad[:3]}")
    empty = [l for l in lots if not l["name"] or not l["brands"]]
    if empty:
        errs.append(f"{len(empty)} 場缺場名或品牌")
    return errs


def render_report(report: dict, out: dict | None) -> tuple[str, str]:
    a, r, c = len(report["added"]), len(report["removed"]), len(report["changed"])
    if report.get("fatal"):
        title = f"停車名單更新中止：{report['fatal']}"
    elif report.get("nochange"):
        title = "停車名單無變動"
    else:
        title = f"更新停車名單：新增 {a}、移除 {r}、變更 {c}（共 {out['count']} 場）"
        if report["failed"]:
            title += f"，{len(report['failed'])} 品牌沿用舊名單"
    lines = [f"## {title}", "", "| 品牌 | 場數 |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in report["brand_counts"].items()]
    for label, key in (("失敗", "failed"), ("新增", "added"), ("移除", "removed"), ("變更", "changed")):
        if report.get(key):
            items = report[key]
            lines += ["", f"### {label}（{len(items)}）"] + [f"- {x}" for x in items[:50]]
            if len(items) > 50:
                lines.append(f"- …另 {len(items) - 50} 筆")
    body = "\n".join(lines)
    return title, body


# ---------------------------------------------------------------- 主程式

def run(json_path: str, fetcher: Callable[[str], str] = fetch, now: str | None = None) -> tuple[dict | None, dict]:
    with open(json_path, encoding="utf-8") as f:
        old = json.load(f)
    fetched: dict[str, list[dict] | None] = {}
    for slug in BRANDS:
        try:
            fetched[slug] = parse_brand_page(fetcher(BRAND_URL.format(slug=slug)), slug)
        except Exception as e:  # noqa: BLE001
            print(f"[warn] {slug}: {e}", file=sys.stderr)
            fetched[slug] = None
    try:
        terms_new = parse_terms(fetcher(TERMS_URL))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] terms: {e}", file=sys.stderr)
        terms_new = {}
    try:
        src = parse_source_updated(fetcher(BANK_URL))
    except Exception as e:  # noqa: BLE001
        print(f"[warn] bank page: {e}", file=sys.stderr)
        src = None
    now = now or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return build(old, fetched, terms_new, src, now)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", default="parking-lots.json")
    ap.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    ap.add_argument("--commit-msg", default="commit-msg.txt")
    args = ap.parse_args()

    out, report = run(args.json)
    title, body = render_report(report, out)
    print(body)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(body + "\n")
    if out is not None:
        tmp = args.json + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(out, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, args.json)
        with open(args.commit_msg, "w", encoding="utf-8") as f:
            f.write(title + "\n\n" + body + "\n")
    return 1 if report.get("fatal") and not report.get("nochange") else 0


if __name__ == "__main__":
    sys.exit(main())
