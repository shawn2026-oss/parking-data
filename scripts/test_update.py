"""離線測試更新防呆。執行：python -m pytest scripts/test_update.py -q"""
import copy
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import update as U  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOW = "2026-12-14T00:00:00.000Z"


@pytest.fixture(scope="module")
def old():
    with open(os.path.join(ROOT, "parking-lots.json"), encoding="utf-8") as f:
        return json.load(f)


def brand_html(lots, slug):
    """依交接文件描述的品牌頁結構產生 HTML。"""
    by_city = {}
    for l in lots:
        if slug in l["brands"]:
            by_city.setdefault(l["city"], []).append(l)
    parts = ["<html><body><h1>品牌</h1>"]
    for city, ls in by_city.items():
        parts.append(f"<h2>{city}（{len(ls)} 處）</h2><ul>")
        for l in ls:
            meta = []
            if l.get("heightM") is not None:
                meta.append(f"限高 {l['heightM']} 米")
            if l.get("spaces") is not None:
                meta.append(f"車位 {l['spaces']}")
            parts.append(
                f'<li><div class="name">{l["name"]}</div><span class="badge">X</span>'
                f'<div class="addr">{l["address"]}</div><div class="meta">{" ・ ".join(meta)}</div>'
                f'<a href="https://www.google.com/maps/dir/?api=1&destination={l["lat"]},{l["lng"]}">導航</a></li>')
        parts.append("</ul>")
    return "".join(parts) + "</body></html>"


def fetched_from(lots):
    return {s: U.parse_brand_page(brand_html(lots, s), s) for s in U.BRANDS}


def test_roundtrip_no_change(old):
    out, rep = U.build(old, fetched_from(old["lots"]), {}, old["source_updated"], NOW)
    assert out is None and rep.get("nochange"), rep


def test_single_brand_failure_keeps_old(old):
    lots = copy.deepcopy(old["lots"])
    new = dict(lots[0], name="測試新場", lat=25.1, lng=121.5, brands=["utg"], heightM=2.2)
    fetched = fetched_from(lots + [new])
    fetched["dodohome"] = None
    out, rep = U.build(old, fetched, {}, None, NOW)
    assert out is not None
    assert any("dodohome" in x for x in rep["failed"])
    assert sum("dodohome" in l["brands"] for l in out["lots"]) == sum("dodohome" in l["brands"] for l in old["lots"])
    assert rep["added"] == ["測試新場"]
    added = [l for l in out["lots"] if l["name"] == "測試新場"][0]
    assert added["id"] == max(l["id"] for l in old["lots"]) + 1
    assert out["maxId"] == added["id"]
    assert out["count"] == old["count"] + 1


def test_brand_too_few_or_halved_keeps_old(old):
    fetched = fetched_from(old["lots"])
    fetched["carmochi"] = fetched["carmochi"][:300]      # 624 → 300，低於一半
    fetched["parkinsys"] = fetched["parkinsys"][:3]      # 少於 5 場
    out, rep = U.build(old, fetched, {}, None, NOW)
    assert out is None and rep.get("nochange")           # 兩個都沿用舊名單，等於沒變
    assert len(rep["failed"]) == 2


def test_all_fail_aborts(old):
    out, rep = U.build(old, {s: None for s in U.BRANDS}, {}, None, NOW)
    assert out is None and "五品牌全部失敗" in rep["fatal"]


def test_removed_id_never_reused(old):
    lots = copy.deepcopy(old["lots"])
    top = max(lots, key=lambda l: l["id"])
    lots.remove(top)
    out1, rep1 = U.build(old, fetched_from(lots), {}, None, NOW)
    assert rep1["removed"] == [top["name"]] and out1["maxId"] == top["id"]
    new = dict(lots[0], name="另一新場", lat=24.0, lng=120.6, brands=["vivipark"])
    out2, rep2 = U.build(out1, fetched_from(out1["lots"] + [new]), {}, None, NOW)
    assert [l["id"] for l in out2["lots"] if l["name"] == "另一新場"] == [top["id"] + 1]


def test_multibrand_merge(old):
    multi = [l for l in old["lots"] if len(l["brands"]) > 1]
    assert multi
    out, rep = U.build(old, fetched_from(old["lots"]), {"thresholdTwd": 15000}, None, NOW)
    m = {l["id"]: l for l in out["lots"]}
    for l in multi:
        assert m[l["id"]]["brands"] == l["brands"]
    assert out["terms"]["thresholdTwd"] == 15000 and out["terms"]["updatedAt"] == NOW


def test_fallback_parse_without_classes():
    html = """<h2>新北市（2 處）</h2><ul>
    <li>台灣科學園區停車場<br>車麻吉銓營<br>汐止區大同路一段237號<br>限高 2.1m
      <a href="https://www.google.com/maps/dir/?api=1&destination=25.0578335,121.6348861">在 Google 地圖開啟導航 →</a></li>
    <li>某某平面場<br>三峽區復興路399號
      <a href="https://www.google.com/maps/dir/?api=1&destination=24.9386011,121.3632132">導航</a></li></ul>"""
    lots = U.parse_brand_page(html, "parkinsys")
    assert [l["name"] for l in lots] == ["台灣科學園區停車場", "某某平面場"]
    assert lots[0]["address"] == "汐止區大同路一段237號" and lots[0]["heightM"] == 2.1
    assert lots[1]["outdoor"] is True and lots[0]["city"] == "新北市"


def test_terms_and_date():
    html = ("<p>活動期間：115年2月1日至116年1月31日</p><p>前月一般消費滿新臺幣12,000元</p>"
            "<p>詮營停車場配合至115年12月31日止</p>")
    t = U.parse_terms(html)
    assert t == {"period": "115年2月1日至116年1月31日", "thresholdTwd": 12000, "parkinsysUntil": "115/12/31"}
    assert U.parse_source_updated("<span>最後更新：2026-12-07</span>") == "2026-12-07"


def test_validation_rejects_bad_coords(old):
    lots = copy.deepcopy(old["lots"])
    lots[0]["lat"], lots[0]["lng"] = 31.2, 121.4   # 上海
    assert U.validate(lots, len(lots))


def test_height_overrides_survive_update(old):
    # 來源名單沒標限高時，人工查證表要把世貿兩場限高補回來，不被每週更新洗掉
    lots = copy.deepcopy(old["lots"])
    for l in lots:
        if l["name"] in ("世貿一館站", "世貿站"):
            l["heightM"] = None
    out, rep = U.build(old, fetched_from(lots), {}, None, NOW)
    assert out is None and rep.get("nochange"), rep
