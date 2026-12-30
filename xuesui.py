#!/usr/bin/env python3
"""雪隧選邊：TDX VD 車道級速度 -> 只輸出「內側」或「外側」。

資料來源（依序）：
1. TDX 路況資訊 API v2 VD 即時資料（車道級 LaneID/Speed），金鑰只讀環境變數
   TDX_CLIENT_ID / TDX_CLIENT_SECRET（GitHub Secrets 注入，勿寫明文）。
2. 備援：高公局交通資料庫 tisvcloud VDLive_*.xml.gz（公開、免金鑰、1 分鐘更新），
   用 TDX VD 基本資料取得雪隧段 VDID 後比對。
LaneID 依交通部標準由車行方向左側起算：0=內側(左)、1=外側(右)。
雪隧單向 2 車道、洞內禁止變換車道，須進洞前選定。
用法：python xuesui.py --direction north|south|both [--discover] [--self-test]
stdout 只印一詞（both 時印兩行 北上/南下）；診斷訊息走 stderr。
"""
import argparse, gzip, io, os, statistics, sys, xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

TDX_TOKEN = "https://tdx.transportdata.tw/auth/realms/TDXConnect/protocol/openid-connect/token"
TDX_BASE = "https://tdx.transportdata.tw/api/basic"
VD_BASIC_PATHS = ["/v2/Road/Traffic/VD/Freeway"]
VD_LIVE_PATHS = ["/v2/Road/Traffic/Live/VD/Freeway", "/v2/Road/Traffic/VD/Live/Freeway"]
# 雪隧範圍（含兩端洞口外約 2km）：南口頭城 24.8478,121.791；北口坪林 24.9386,121.715
LAT_MIN, LAT_MAX, LON_MIN, LON_MAX = 24.83, 24.96, 121.69, 121.81
TPE = timezone(timedelta(hours=8))


def log(*a):
    print(*a, file=sys.stderr)


def tdx_token():
    cid, sec = os.environ.get("TDX_CLIENT_ID"), os.environ.get("TDX_CLIENT_SECRET")
    if not cid or not sec:
        raise RuntimeError("缺 TDX_CLIENT_ID/TDX_CLIENT_SECRET 環境變數")
    r = requests.post(TDX_TOKEN, data={"grant_type": "client_credentials",
                                       "client_id": cid, "client_secret": sec}, timeout=15)
    r.raise_for_status()
    return r.json()["access_token"]


def tdx_get(token, paths, params=None):
    last = None
    for p in paths:
        try:
            r = requests.get(TDX_BASE + p, headers={"Authorization": f"Bearer {token}"},
                             params=params or {"$format": "JSON"}, timeout=20)
            log(f"TDX {p} -> {r.status_code}")
            if r.ok:
                data = r.json()
                if isinstance(data, dict):  # 包一層時取第一個 list 值
                    for v in data.values():
                        if isinstance(v, list):
                            return v
                    return [data]
                return data
            last = r.status_code
        except Exception as e:
            log(f"TDX {p} 失敗: {e}")
            last = str(e)
    raise RuntimeError(f"TDX 查詢失敗（{last}）")


def is_snow_tunnel_vd(vd):
    try:
        lat, lon = float(vd.get("PositionLat")), float(vd.get("PositionLon"))
    except (TypeError, ValueError):
        return False
    road = str(vd.get("RoadName", "")) + str(vd.get("RoadID", ""))
    return LAT_MIN <= lat <= LAT_MAX and LON_MIN <= lon <= LON_MAX and ("5" in road or "五" in road)


def direction_of(vd):
    vdid = str(vd.get("VDID", ""))
    parts = vdid.split("-")
    if len(parts) >= 3 and parts[2] == "N":
        return "north"
    if len(parts) >= 3 and parts[2] == "S":
        return "south"
    s = " ".join(str(vd.get(k, "")) for k in ("RoadDirection", "Bearing", "Direction"))
    if "北" in s:
        return "north"
    if "南" in s:
        return "south"
    return None


def lane_speeds(record):
    """從一筆 VD live 取 {LaneID: Speed}，容忍巢狀 LinkFlows/Lanes。"""
    out = {}

    def walk(node):
        if isinstance(node, dict):
            if "LaneID" in node and "Speed" in node:
                try:
                    lid, spd = int(node["LaneID"]), float(node["Speed"])
                    if spd > 0:  # -99 為異常
                        out[lid] = spd
                except (TypeError, ValueError):
                    pass
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(record)
    return out


def decide(inner, outer):
    # 差 <3 km/h 視為相當，選內側（外側有大客車、匯入車流干擾）
    return "外側" if outer - inner >= 3 else "內側"


def aggregate(pairs):
    inners = [p[0] for p in pairs if p[0] is not None]
    outers = [p[1] for p in pairs if p[1] is not None]
    if not inners or not outers:
        return None
    return statistics.median(inners), statistics.median(outers), len(pairs)


def from_tdx(direction, discover=False):
    token = tdx_token()
    basics = [v for v in tdx_get(token, VD_BASIC_PATHS) if is_snow_tunnel_vd(v)]
    log(f"雪隧段 VD 基本資料 {len(basics)} 筆")
    if discover:
        for v in basics:
            log(v.get("VDID"), v.get("RoadName"), v.get("RoadDirection"),
                v.get("PositionLat"), v.get("PositionLon"))
    want = {str(v.get("VDID")): direction_of(v) for v in basics}
    lives = tdx_get(token, VD_LIVE_PATHS)
    if discover:
        sample = next((r for r in lives if str(r.get("VDID", "")) in want), None)
        log("Live樣本", sample)
    pairs = []
    for rec in lives:
        vdid = str(rec.get("VDID", ""))
        if vdid in want and want[vdid] == direction:
            ls = lane_speeds(rec)
            if ls:
                pairs.append((ls.get(0), ls.get(1)))
                log(f"VD {vdid} 車道速度 {ls}")
    return aggregate(pairs), want


def from_tisvcloud(direction, want):
    """備援：高公局公開 VDLive xml.gz，往回試最近 5 分鐘。"""
    now = datetime.now(TPE)
    for back in range(1, 7):
        t = now - timedelta(minutes=back)
        url = (f"https://tisvcloud.freeway.gov.tw/history/motc20/VD/"
               f"{t:%Y%m%d}/VDLive_{t:%H%M}.xml.gz")
        try:
            r = requests.get(url, timeout=20)
            log(f"tisvcloud {t:%H%M} -> {r.status_code}")
            if not r.ok:
                continue
            root = ET.fromstring(gzip.decompress(r.content))
        except Exception as e:
            log(f"tisvcloud 失敗: {e}")
            continue
        pairs = []
        for vd in root.iter():
            if not vd.tag.endswith("VDLive"):
                continue
            vdid = next((c.text for c in vd if c.tag.endswith("VDID")), None)
            if vdid not in want or want[vdid] != direction:
                continue
            ls = {}
            for lane in vd.iter():
                if lane.tag.endswith("Lane"):
                    lid = next((c.text for c in lane if c.tag.endswith("LaneID")), None)
                    spd = next((c.text for c in lane if c.tag.endswith("Speed")), None)
                    try:
                        if float(spd) > 0:
                            ls[int(lid)] = float(spd)
                    except (TypeError, ValueError):
                        pass
            if ls:
                pairs.append((ls.get(0), ls.get(1)))
                log(f"tisvcloud VD {vdid} 車道速度 {ls}")
        agg = aggregate(pairs)
        if agg:
            return agg
    return None


def query(direction, discover=False):
    agg, want = None, {}
    try:
        agg, want = from_tdx(direction, discover)
    except Exception as e:
        log(f"TDX 路徑失敗，改備援: {e}")
    if not agg and want:
        agg = from_tisvcloud(direction, want)
    if not agg:
        raise RuntimeError("查無雪隧車道速度（VD 無資料或方向欄位未對上，先跑 --discover 看 VD 清單）")
    inner, outer, n = agg
    log(f"{direction}: 內側中位 {inner:.0f} km/h、外側中位 {outer:.0f} km/h（{n} 支 VD）")
    return decide(inner, outer)


def self_test():
    assert decide(80, 90) == "外側" and decide(90, 80) == "內側" and decide(85, 86) == "內側"
    assert lane_speeds({"LinkFlows": [{"Lanes": [{"LaneID": 0, "Speed": 88},
                                                  {"LaneID": 1, "Speed": -99}]}]}) == {0: 88.0}
    assert aggregate([(80, 90), (82, 92)])[:2] == (81, 91)
    print("self-test ok")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--direction", choices=["north", "south", "both"], default="both")
    ap.add_argument("--discover", action="store_true", help="印雪隧段 VD 清單到 stderr")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        self_test(); sys.exit(0)
    try:
        if a.direction == "both":
            print("北上", query("north", a.discover))
            print("南下", query("south", a.discover))
        else:
            print(query(a.direction, a.discover))
    except Exception as e:
        log(f"錯誤: {e}")
        sys.exit(1)
