import math
import re
import time
import urllib.parse
import uuid
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pandas as pd
import requests
import streamlit as st
from bs4 import BeautifulSoup

st.set_page_config(page_title="nomikai-hub", layout="wide")

st.title("🍻 nomikai-hub")

st.markdown(
    """
    ### 飲み会の『ちょうどいい駅』を自動で提案
    nomikai-hub は、メンバーの最寄駅から **実際の乗車時間** をもとに、
    みんなが集まりやすい中間駅を自動で見つけるサービスです。
    """
)

# --- APIキーの設定 ---
HOTPEPPER_API_KEY = "e341cd10b36b67d8"

# --- セッション状態の初期化 ---
if "members" not in st.session_state:
    st.session_state.members = [
        {"id": str(uuid.uuid4()), "name": ""},
        {"id": str(uuid.uuid4()), "name": ""},
    ]

if "search_results" not in st.session_state:
    st.session_state.search_results = None

# --- サイドバーUI（メンバーの追加・削除） ---
st.sidebar.header("🗺️ メンバーの最寄駅")
st.sidebar.caption("2人〜最大10人まで設定できます")

MIN_MEMBERS = 2
MAX_MEMBERS = 10

# メンバー追加ボタン
if st.sidebar.button("＋ メンバーを追加"):
    if len(st.session_state.members) < MAX_MEMBERS:
        st.session_state.members.append({"id": str(uuid.uuid4()), "name": ""})
        st.rerun()
    else:
        st.sidebar.warning(f"メンバーは最大{MAX_MEMBERS}人までです。")

# 削除機能付きの動的入力欄生成
to_delete = None
for i, member in enumerate(st.session_state.members):
    col_input, col_del = st.sidebar.columns([4, 1], vertical_alignment="bottom")

    with col_input:
        member["name"] = col_input.text_input(
            f"{i + 1}人目の最寄駅",
            value=member["name"],
            key=f"input_{member['id']}",
        )

    with col_del:
        if len(st.session_state.members) > MIN_MEMBERS:
            if col_del.button(
                "✕",
                key=f"del_{member['id']}",
                help="このメンバーを削除",
                use_container_width=True,
            ):
                to_delete = i

if to_delete is not None:
    st.session_state.members.pop(to_delete)
    st.rerun()

st.sidebar.header("🍔 お店のこだわり条件")
genre = st.sidebar.text_input("ジャンル", "居酒屋", help="例：居酒屋 / 焼肉 / イタリアン / カフェ")

search_radius_km = st.sidebar.slider(
    "候補駅の探索範囲（km）",
    min_value=1, max_value=20, value=10,
    help="重心地点からどの範囲まで駅を探すか設定できます（基本は10km推奨）"
)

session = requests.Session()
session.headers.update({
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
})

CANDIDATE_LIMIT = 40

# --- ロジック関数 ---

def clean_station_name(name):
    if not name:
        return ""
    name = name.replace("駅", "").replace("市ケ谷", "市ヶ谷").replace("ケ", "ヶ")
    return name.strip()

def get_station_coords(station_name):
    """駅名から座標を取得（エラータイプを別返却）"""
    search_name = clean_station_name(station_name)
    url = "https://express.heartrails.com/api/json?method=getStations"
    try:
        response = session.get(url, params={"name": search_name}, timeout=5)
        if response.status_code == 200:
            stations = response.json().get("response", {}).get("station", [])
            if stations:
                display_name = stations[0]["name"]
                if not display_name.endswith("駅"):
                    display_name += "駅"
                return (float(stations[0]["y"]), float(stations[0]["x"]), display_name), None
            else:
                return None, "not_found"
    except requests.exceptions.RequestException:
        return None, "network_error"
    except Exception:
        return None, "unknown_error"
    
    return None, "not_found"

@st.cache_data(ttl=3600)
def get_all_nearby_stations(lat, lng, radius_km):
    url = "https://express.heartrails.com/api/json?method=getStations"
    lat_diff = radius_km / 111
    lng_diff = radius_km / (111 * math.cos(math.radians(lat)))
    
    step_count = 6
    points = [
        (y, x) 
        for y in np.linspace(lat - lat_diff, lat + lat_diff, step_count)
        for x in np.linspace(lng - lng_diff, lng + lng_diff, step_count)
    ]
    
    stations_found = []
    seen = set()

    def fetch_stations_at_point(pt):
        try:
            res = session.get(url, params={"y": pt[0], "x": pt[1]}, timeout=4)
            if res.status_code == 200:
                return res.json().get("response", {}).get("station", [])
        except Exception:
            pass
        return []

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = executor.map(fetch_stations_at_point, points)

    for station_list in results:
        for s in station_list:
            name = s["name"]
            s_lat, s_lng = float(s["y"]), float(s["x"])
            distance = math.sqrt(((s_lat - lat) * 111) ** 2 + ((s_lng - lng) * 111 * math.cos(math.radians(lat))) ** 2)
            
            if distance <= radius_km and name not in seen:
                seen.add(name)
                stations_found.append({"name": name, "distance": distance, "lat": s_lat, "lng": s_lng})
    
    return stations_found

@st.cache_data(ttl=1800)
def scrape_travel_time(from_station, to_station):
    if clean_station_name(from_station) == clean_station_name(to_station):
        return 0

    f_station = from_station if from_station.endswith("駅") else f"{from_station}駅"
    t_station = to_station if to_station.endswith("駅") else f"{to_station}駅"

    url = "https://transit.yahoo.co.jp/search/result"
    params = {
        "from": f_station,
        "to": t_station,
        "y": "2026", "m": "05", "d": "10", "hh": "18", "m2": "0", "type": "1"
    }

    for attempt in range(2):
        try:
            response = session.get(url, params=params, timeout=5)
            if response.status_code != 200:
                time.sleep(0.2)
                continue

            soup = BeautifulSoup(response.text, "html.parser")
            
            route_summary = soup.select_one(".routeSummary")
            if route_summary:
                text = route_summary.get_text()
                match = re.search(r"（(\d+)分）", text)
                if match:
                    return int(match.group(1))
                match_alt = re.search(r"(\d+)分", text)
                if match_alt:
                    return int(match_alt.group(1))

            time_els = soup.select(".srt_time, .cas_time")
            for el in time_els:
                text = el.get_text()
                match = re.search(r"（?(\d+)分）?", text)
                if match:
                    return int(match.group(1))

        except Exception:
            pass
        time.sleep(0.2)
    return None

def get_shop_count_and_list_by_coords(lat, lng, genre_name):
    url = "https://webservice.recruit.co.jp/hotpepper/gourmet/v1/"
    params = {
        "key": HOTPEPPER_API_KEY,
        "lat": lat,
        "lng": lng,
        "range": "3",
        "keyword": genre_name,
        "format": "json",
        "count": 5
    }
    try:
        response = session.get(url, params=params, timeout=5)
        if response.status_code == 200:
            results = response.json().get("results", {})
            return int(results.get("results_available", 0)), results.get("shop", [])
    except Exception:
        pass
    return 0, []

# --- メインロジック処理 ---
if st.sidebar.button("中間駅を検索する 🚀"):
    input_stations = [m["name"].strip() for m in st.session_state.members if m["name"].strip()]
    
    if len(input_stations) < 2:
        st.sidebar.error("有効な駅名を2つ以上入力してください。")
    else:
        with st.spinner("📍 メンバーの位置情報を解析中..."):
            valid_coords = []
            normalized_inputs = []
            network_error_flag = False
            not_found_list = []

            for s in input_stations:
                res, err_type = get_station_coords(s)
                if res:
                    valid_coords.append((res[0], res[1]))
                    normalized_inputs.append(res[2])
                elif err_type == "network_error":
                    network_error_flag = True
                elif err_type == "not_found":
                    not_found_list.append(s)

            # エラー表示（ネットワークエラーは1度だけ集約して出力）
            if network_error_flag:
                st.error("❌ ネットワーク通信エラーが発生しました。インターネット接続を確認してください。")
            for nf_station in not_found_list:
                st.error(f"❌ 『{nf_station}』という駅名が見つかりませんでした。")
            
        if not network_error_flag and not not_found_list and len(valid_coords) == len(input_stations):
            avg_lat = sum(c[0] for c in valid_coords) / len(valid_coords)
            avg_lng = sum(c[1] for c in valid_coords) / len(valid_coords)
            
            # 1. 重心周辺の駅を取得
            with st.spinner(f"🚉 重心から半径 {search_radius_km}km 圏内の駅を探索中..."):
                all_stations = get_all_nearby_stations(avg_lat, avg_lng, search_radius_km)
            
            # 入力駅も候補に追加
            existing_names = {clean_station_name(s["name"]) for s in all_stations}
            for orig_name, (o_lat, o_lng) in zip(normalized_inputs, valid_coords):
                clean_orig = clean_station_name(orig_name)
                if clean_orig not in existing_names:
                    all_stations.append({
                        "name": clean_orig,
                        "distance": 0.0,
                        "lat": o_lat,
                        "lng": o_lng
                    })
                    existing_names.add(clean_orig)

            if not all_stations:
                st.error("指定された範囲内に駅が見つかりませんでした。探索範囲を広げてください。")
            else:
                with st.spinner("📐 候補駅の地理的絞り込み中..."):
                    for station in all_stations:
                        dist_scores = []
                        for orig_lat, orig_lng in valid_coords:
                            d = math.sqrt(((station["lat"] - orig_lat) * 111) ** 2 + ((station["lng"] - orig_lng) * 111 * math.cos(math.radians(orig_lat))) ** 2)
                            dist_scores.append(d)
                        
                        station["geo_score"] = np.mean(dist_scores) + (max(dist_scores) * 1.0)
                
                all_stations = sorted(all_stations, key=lambda x: x["geo_score"])
                detected_candidates = all_stations[:CANDIDATE_LIMIT]
                
                # 2. 飲食店数の調査
                shop_bar = st.progress(0, text="🛒 厳選された駅周辺の飲食店数を調査中...")
                final_candidates = []
                
                for idx, station in enumerate(detected_candidates):
                    shop_bar.progress((idx + 1) / len(detected_candidates), text=f"🔍 {station['name']}駅の『{genre}』店舗数を調査中...")
                    count, shops = get_shop_count_and_list_by_coords(station["lat"], station["lng"], genre)
                    
                    if count > 0:
                        station["shop_count"] = count
                        station["shops"] = shops
                        final_candidates.append(station)
                
                shop_bar.empty()
                
                if not final_candidates:
                    st.error(f"地理的に近い駅の周辺に『{genre}』に該当するお店が見つかりませんでした。探索範囲を広げるか、ジャンル名を変えてみてください。")
                else:
                    # 3. 乗車時間をスクレイピング
                    travel_times = {origin: {} for origin in normalized_inputs}
                    tasks = [(orig, dest["name"]) for orig in normalized_inputs for dest in final_candidates]
                    
                    scrape_bar = st.progress(0, text="乗車時間データを収集...")
                    completed_count = 0
                    
                    with ThreadPoolExecutor(max_workers=5) as executor:
                        futures = {executor.submit(scrape_travel_time, t[0], t[1]): t for t in tasks}
                        for future in futures:
                            orig, dest_name = futures[future]
                            try:
                                travel_times[orig][dest_name] = future.result()
                            except Exception:
                                travel_times[orig][dest_name] = None
                            
                            completed_count += 1
                            scrape_bar.progress(completed_count / len(tasks), text="🚃 精密な路線ルート情報を解析中...")
                    
                    scrape_bar.empty()
                    
                    # 4. 最終スコアリング
                    scores = []
                    for candidate in final_candidates:
                        c_name = candidate["name"]
                        times = []
                        for i, orig in enumerate(normalized_inputs):
                            t = travel_times[orig][c_name]
                            if t is None:
                                orig_lat, orig_lng = valid_coords[i]
                                dist = math.sqrt(((candidate["lat"] - orig_lat) * 111) ** 2 + ((candidate["lng"] - orig_lng) * 111 * math.cos(math.radians(orig_lat))) ** 2)
                                t = max(2, int(dist * 3.5) + 4)
                            times.append(t)

                        avg_time = np.mean(times)
                        worst_time = max(times)
                        max_diff = worst_time - min(times)
                        
                        time_score = avg_time + (worst_time * 1.5) + (max_diff * 0.5)
                        shop_bonus = min(12, math.log1p(candidate["shop_count"]) * 2.5)
                        final_score = time_score - shop_bonus

                        display_station_name = c_name if c_name.endswith("駅") else f"{c_name}駅"

                        scores.append({
                            "station": display_station_name, "times": times, "avg_time": avg_time,
                            "worst_time": worst_time, "max_diff": max_diff,
                            "score": final_score, "shop_count": candidate["shop_count"], "shops": candidate["shops"]
                        })
                    
                    if scores:
                        st.session_state.search_results = sorted(scores, key=lambda x: x["score"])[:5]
                        st.session_state.normalized_inputs = normalized_inputs
                    else:
                        st.error("条件に合う中間駅の算出に失敗しました。")

# --- 結果の描画 ---
if st.session_state.search_results:
    best_fair_stations = st.session_state.search_results
    normalized_inputs = st.session_state.normalized_inputs
    
    st.success("🎉 お店の多さ × 移動の公平性を両立したベスト中間駅が決定しました！")
    
    tabs = st.tabs([f"⚖️ {r+1}位: {item['station']} (店: {item['shop_count']}件)" for r, item in enumerate(best_fair_stations)])
    
    for tab, item in zip(tabs, best_fair_stations):
        with tab:
            st.write("#### 🚃 各メンバーの所要時間")
            cols = st.columns(len(normalized_inputs))
            for col, orig, t in zip(cols, normalized_inputs, item["times"]):
                col.metric(label=f"{orig} から", value=f"{t} 分")
                
                # Yahoo!乗換案内検証用リンクを生成して配置
                yahoo_url = f"https://transit.yahoo.co.jp/search/result?from={urllib.parse.quote(orig)}&to={urllib.parse.quote(item['station'])}"
                col.markdown(f"[🔍 Yahoo!でルート確認]({yahoo_url})")
            
            st.write("")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("平均移動時間", f"{item['avg_time']:.1f}分")
            m2.metric("最長移動時間", f"{item['worst_time']}分")
            m3.metric("最大時間差", f"{item['max_diff']}分")
            m4.metric(f"駅周辺の{genre}の総数", f"{item['shop_count']}件")
            
            st.write("---")
            st.write(f"### 🍻 {item['station']} 周辺のおすすめ店舗")
            
            map_data = [{"lat": float(s["lat"]), "lon": float(s["lng"])} for s in item["shops"] if "lat" in s and "lng" in s]
            if map_data:
                st.map(pd.DataFrame(map_data), latitude="lat", longitude="lon", size=30)
            
            st.write("---")
            for shop in item["shops"]:
                col1, col2 = st.columns([1, 4])
                with col1:
                    if shop.get("logo_image"):
                        st.image(shop["logo_image"], width=80)
                with col2:
                    st.subheader(shop["name"], anchor=False)
                    st.write(f"🚶 アクセス: {shop.get('access', '情報なし')}")
                    st.write(f"💰 予算: {shop.get('budget', {}).get('name', '情報なし')}")
                    st.write(f"🔗 [ホットペッパーで詳細を見る]({shop.get('urls', {}).get('pc', '#')})")
                st.divider()