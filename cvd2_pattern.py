import json
import random
import numpy as np
import colorsys
import streamlit as st
import requests
from math import log2
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formatdate
import sys
import os
import uuid
import base64
import html
import colour  # pip install colour-science
import re
import time

COMP_WEIGHT = 0.55  # 補色マッチの減衰係数（1.0=現行と同じ、0.0=補色マッチ無効）
VALID_TONES = {"v", "b", "s", "dp", "lt", "sf", "d", "dk", "p", "ltg", "g", "dkg"}

# --- 実験用固定パラメータ ---
CVD_SIMULATE = True
CVD_DEFICIENCY = "Deuteranomaly"
CVD_SEVERITY = 0.3
W_H_I = 0.5      # 総合バランス (調和 ⟷ 印象)
W_T_HUE = 0.5    # 印象バランス (トーン ⟷ 色相)

# --- Streamlitページ設定 ---
st.set_page_config(
    page_title="感性駆動型三色配色GA (Dify連携)",
    layout="wide",
    initial_sidebar_state="collapsed"
)

# --- カスタムCSS ---
st.markdown("""
<style>
[data-testid="stSidebar"],
[data-testid="stSidebarCollapsedControl"],
[data-testid="collapsedControl"] {
    display: none;
}
.stApp {
    padding-top: 1rem;
    padding-bottom: 1rem;
}
.generation-palette-container {
    display: flex;
    flex-wrap: wrap; 
    gap: 20px; 
    justify-content: flex-start; 
    border-radius: 5px;
    padding: 10px;
}
.palette-item {
    width: calc(50% - 10px); 
    box-sizing: border-box;
    padding: 10px;
    border-radius: 5px;
    border: 1px solid #eee; 
}
.color-swatch-group {
    display: flex;
    margin-top: 5px;
}
.color-swatch {
    width: 80px; 
    height: 40px; 
    box-sizing: border-box;
}
.stCheckbox {
    margin-top: -10px;
}
.finish-btn-container {
    display: flex;
    justify-content: flex-end;
    align-items: center;
}
</style>""", unsafe_allow_html=True)


# --- 色覚多様性 (CVD) シミュレーション Machado (2009) ---
def simulate_cvd_hex(hex_color, deficiency, severity):
    if severity == 0.0:
        return hex_color
    try:
        # HEXからRGB (0.0~1.0) へ変換
        hex_color = hex_color.lstrip('#')
        rgb = np.array([int(hex_color[i:i+2], 16) / 255.0 for i in (0, 2, 4)])
        
        # sRGBからLinear RGBへデコード
        rgb_linear = colour.cctf_decoding(rgb)
        
        # Machado 2009 のマトリクスを取得
        M = colour.blindness.matrix_cvd_Machado2009(deficiency, severity)
        
        # マトリクスを適用
        rgb_cvd_linear = np.dot(M, rgb_linear)
        
        # Linear RGBからsRGBへエンコード（クリッピング処理を含む）
        rgb_cvd_srgb = colour.cctf_encoding(np.clip(rgb_cvd_linear, 0, 1))
        
        # RGB (0-1) から HEX へ変換
        return '#{:02x}{:02x}{:02x}'.format(
            int(rgb_cvd_srgb[0] * 255),
            int(rgb_cvd_srgb[1] * 255),
            int(rgb_cvd_srgb[2] * 255)
        )
    except Exception as e:
        st.error(f"CVD変換エラー: {e}")
        return hex_color


# --- Dify API呼び出し関数 ---
def _parse_hue_value(val):
    if isinstance(val, bool):
        raise ValueError(f"色相が真偽値です: {val}")
    if isinstance(val, int):
        h = val
    elif isinstance(val, str) and re.fullmatch(r"\d+", val.strip()):
        h = int(val.strip())
    else:
        raise ValueError(f"色相が整数ではありません: {val}")
    h = 24 if h == 0 else h
    if not (2 <= h <= 24 and h % 2 == 0):
        raise ValueError(f"色相が2〜24の偶数ではありません: {h}")
    return h


# --- Dify API呼び出し関数（再試行・正規化・検証付き） ---
def call_dify_api(base_color_id, input_text, max_retries=3, timeout_sec=45):
    API_ENDPOINT = "https://api.dify.ai/v1/workflows/run"
    API_KEY = st.secrets["DIFY_API_KEY"]

    headers = {"Authorization": f"Bearer {API_KEY}", "Content-Type": "application/json"}
    payload = {
        "inputs": {"base_color_id": base_color_id, "input_text": input_text},
        "query": f"AI分析 for ID: {base_color_id}",
        "user": "ga-research-user",
        "response_mode": "blocking",
    }

    last_err = None
    last_response = None
    for attempt in range(max_retries):
        response = None
        try:
            response = requests.post(API_ENDPOINT, headers=headers, json=payload, timeout=timeout_sec)
            last_response = response
            if response.status_code in (429, 502, 503, 504):
                raise RuntimeError(f"一時的なHTTPエラー ({response.status_code})")
            response.raise_for_status()
            response_data = response.json()

            outputs = (response_data.get("data") or {}).get("outputs")
            if not isinstance(outputs, dict) or not outputs:
                raise ValueError("AI応答に有効な 'outputs' がありません。")

            if (
                "structured_output" in outputs
                and isinstance(outputs["structured_output"], dict)
                and isinstance(outputs["structured_output"].get("data"), list)
            ):
                target_data_list = outputs["structured_output"]["data"]
            else:
                if "text" in outputs:
                    raw_output = outputs["text"]
                elif "result" in outputs:
                    raw_output = outputs["result"]
                else:
                    raw_output = outputs[next(iter(outputs))]

                if isinstance(raw_output, list):
                    target_data_list = raw_output
                elif isinstance(raw_output, dict) and isinstance(raw_output.get("data"), list):
                    target_data_list = raw_output["data"]
                elif isinstance(raw_output, str):
                    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_output.strip(), flags=re.IGNORECASE).strip()
                    try:
                        parsed = json.loads(cleaned)
                    except json.JSONDecodeError:
                        m = re.search(r"\[.*\]", cleaned, flags=re.DOTALL)
                        if not m:
                            raise ValueError(f"JSON配列を検出できませんでした: {cleaned[:200]}")
                        parsed = json.loads(m.group(0))
                    target_data_list = (
                        parsed["data"]
                        if isinstance(parsed, dict) and isinstance(parsed.get("data"), list)
                        else parsed
                    )
                else:
                    raise ValueError("AI 'outputs' フィールドが予期しない形式です。")

            if not isinstance(target_data_list, list) or not target_data_list:
                raise ValueError("AIはターゲットのリストを返しませんでした。")

            validated_list = []
            for target in target_data_list:
                if not isinstance(target, dict) or not all(
                    k in target for k in ("target_tone_1", "target_tone_2", "target_hue_1", "target_hue_2")
                ):
                    st.warning(f"AIの解釈の一部に必要なキーがありません: {target}")
                    continue
                t1 = str(target["target_tone_1"]).strip()
                t2 = str(target["target_tone_2"]).strip()
                if t1 not in VALID_TONES or t2 not in VALID_TONES:
                    st.warning(f"不正なトーンを除外しました: {target}")
                    continue
                try:
                    h1 = _parse_hue_value(target["target_hue_1"])
                    h2 = _parse_hue_value(target["target_hue_2"])
                except ValueError as ve:
                    st.warning(f"不正な色相を除外しました: {ve}")
                    continue
                validated_list.append({
                    "name": str(target.get("name", "Unnamed Interpretation")).strip(),
                    "target_tone_1": t1,
                    "target_tone_2": t2,
                    "target_hue_1": h1,
                    "target_hue_2": h2,
                })

            if not validated_list:
                raise ValueError("AIの応答リストに有効なターゲットが含まれていません。")

            
            return validated_list

        except requests.exceptions.HTTPError:
            status = response.status_code if response is not None else "unknown"
            st.error(f"Dify API HTTPエラー: ステータスコード {status}")
            if response is not None:
                st.code(f"エラー詳細: {response.text}", language="json")
            return None
        except (requests.exceptions.RequestException, RuntimeError, json.JSONDecodeError, KeyError, ValueError) as e:
            last_err = e
            if attempt < max_retries - 1:
                time.sleep(2 * (attempt + 1))
                continue

    if last_response is not None and last_response.status_code in (429, 502, 503, 504):
        st.error(f"Dify API 混雑エラー（再試行上限到達）: ステータスコード {last_response.status_code}")
        st.code(f"エラー詳細: {last_response.text}", language="json")
    else:
        st.error(f"Dify API 呼び出し・解析エラー: {last_err}")
    return None


# --- HSV → HEX 変換 ---
def hsv_to_rgb_hex(h, s, v):
    r, g, b = colorsys.hsv_to_rgb(h / 360, s, v) 
    return '#{:02x}{:02x}{:02x}'.format(int(r * 255), int(g * 255), int(b * 255))


# --- SVGロゴ生成関数 (重複バグ防止のためuuidを付与) ---
def generate_logo_svg(current_hexes):
    uid = str(uuid.uuid4())[:8]
    return f"""
    <svg id="_レイヤー_1_{uid}" xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 875.13 877.13" style="width:100%; max-width:200px; height:auto; margin:10px 0;">
        <defs>
            <clipPath id="clippath_{uid}">
                <rect x="0" y="0" width="284.99" height="493.61" style="fill:none;"/>
            </clipPath>
            <pattern id="_헥사곤_패턴_{uid}" x="0" y="0" width="284.99" height="493.61" patternTransform="translate(1525.5352 1551.4831) scale(1.2738)" patternUnits="userSpaceOnUse" viewBox="0 0 284.99 493.61">
                <rect width="284.99" height="493.61" style="fill:none;"/>
                <g style="clip-path:url(#clippath_{uid});">
                    <rect x="0" y="0" width="284.99" height="493.61" style="fill:{current_hexes[0]};"/>
                    <polygon points="42.03 68.11 107.49 105.9 124.99 95.8 124.99 75.59 59.53 37.8 81.35 0 40.94 0 0 70.9 20.21 105.9 42.03 68.11" style="fill:{current_hexes[1]};"/>
                    <polygon points="59.53 174.01 124.99 136.21 124.99 116.01 107.49 105.9 42.03 143.7 20.21 105.9 0 140.9 40.94 211.81 81.35 211.81 59.53 174.01" style="fill:{current_hexes[1]};"/>
                    <polygon points="225.46 37.8 159.99 75.59 159.99 95.8 177.49 105.9 242.96 68.11 264.78 105.9 284.99 70.9 244.05 0 203.64 0 225.46 37.8" style="fill:{current_hexes[1]};"/>
                    <polygon points="159.99 211.81 159.99 136.21 142.49 126.11 124.99 136.21 124.99 211.81 81.35 211.81 101.56 246.81 183.43 246.81 203.64 211.81 159.99 211.81" style="fill:{current_hexes[1]};"/>
                    <polygon points="124.99 0 124.99 75.59 142.49 85.7 159.99 75.59 159.99 0 203.64 0 183.43 -35 101.56 -35 81.35 0 124.99 0" style="fill:{current_hexes[1]};"/>
                    <polygon points="264.78 105.9 242.96 143.7 177.49 105.9 159.99 116.01 159.99 136.21 225.46 174.01 203.64 211.81 244.05 211.81 284.99 140.9 264.78 105.9" style="fill:{current_hexes[1]};"/>
                    <polygon points="183.43 246.81 223.84 246.81 244.05 211.81 203.64 211.81 183.43 246.81" style="fill:{current_hexes[2]};"/>
                    <polygon points="284.99 140.9 305.19 105.9 284.99 70.9 264.78 105.9 284.99 140.9" style="fill:{current_hexes[2]};"/>
                    <polygon points="244.05 0 223.84 -35 183.43 -35 203.64 0 244.05 0" style="fill:{current_hexes[2]};"/>
                    <polygon points="101.56 -35 61.14 -35 40.94 0 81.35 0 101.56 -35" style="fill:{current_hexes[2]};"/>
                    <polygon points="0 70.9 -20.21 105.9 0 140.9 20.21 105.9 0 70.9" style="fill:{current_hexes[2]};"/>
                    <polygon points="40.94 211.81 61.14 246.81 101.56 246.81 81.35 211.81 40.94 211.81" style="fill:{current_hexes[2]};"/>
                    <polygon points="159.99 75.59 142.49 85.7 124.99 75.59 124.99 95.8 107.49 105.9 124.99 116.01 124.99 136.21 142.49 126.11 159.99 136.21 159.99 116.01 177.49 105.9 159.99 95.8 159.99 75.59" style="fill:{current_hexes[2]};"/>
                    <polygon points="42.03 561.72 107.49 599.52 124.99 589.41 124.99 569.21 59.53 531.41 81.35 493.61 40.94 493.61 0 564.52 20.21 599.52 42.03 561.72" style="fill:{current_hexes[1]};"/>
                    <polygon points="59.53 667.62 124.99 629.83 124.99 609.62 107.49 599.52 42.03 637.31 20.21 599.52 0 634.52 40.94 705.42 81.35 705.42 59.53 667.62" style="fill:{current_hexes[1]};"/>
                    <polygon points="225.46 531.41 159.99 569.2 159.99 589.41 177.49 599.52 242.96 561.72 264.78 599.52 284.99 564.52 244.05 493.61 203.64 493.61 225.46 531.41" style="fill:{current_hexes[1]};"/>
                    <polygon points="159.99 705.42 159.99 629.83 142.49 619.72 124.99 629.83 124.99 705.42 81.35 705.42 101.56 740.42 183.43 740.42 203.64 705.42 159.99 705.42" style="fill:{current_hexes[1]};"/>
                    <polygon points="124.99 493.61 124.99 569.21 142.49 579.31 159.99 569.2 159.99 493.61 203.64 493.61 183.43 458.61 101.56 458.61 81.35 493.61 124.99 493.61" style="fill:{current_hexes[1]};"/>
                    <polygon points="264.78 599.52 242.96 637.31 177.49 599.52 159.99 609.62 159.99 629.83 225.46 667.62 203.64 705.42 244.05 705.42 284.99 634.52 264.78 599.52" style="fill:{current_hexes[1]};"/>
                    <polygon points="183.43 740.42 223.84 740.42 244.05 705.42 203.64 705.42 183.43 740.42" style="fill:{current_hexes[2]};"/>
                    <polygon points="284.99 634.52 305.19 599.52 284.99 564.52 264.78 599.52 284.99 634.52" style="fill:{current_hexes[2]};"/>
                    <polygon points="244.05 493.61 223.84 458.61 183.43 458.61 203.64 493.61 244.05 493.61" style="fill:{current_hexes[2]};"/>
                    <polygon points="101.56 458.61 61.14 458.61 40.94 493.61 81.35 493.61 101.56 458.61" style="fill:{current_hexes[2]};"/>
                    <polygon points="0 564.52 -20.21 599.52 0 634.52 20.21 599.52 0 564.52" style="fill:{current_hexes[2]};"/>
                    <polygon points="40.94 705.42 61.14 740.42 101.56 740.42 81.35 705.42 40.94 705.42" style="fill:{current_hexes[2]};"/>
                    <polygon points="159.99 569.2 142.49 579.31 124.99 569.21 124.99 589.41 107.49 599.52 124.99 609.62 124.99 629.83 142.49 619.72 159.99 629.83 159.99 609.62 177.49 599.52 159.99 589.41 159.99 569.2" style="fill:{current_hexes[2]};"/>
                    <polygon points="-100.46 314.91 -35 352.71 -17.5 342.61 -17.5 322.4 -82.96 284.6 -61.14 246.81 -101.56 246.81 -142.49 317.71 -122.29 352.71 -100.46 314.91" style="fill:{current_hexes[1]};"/>
                    <polygon points="-82.96 420.82 -17.5 383.02 -17.5 362.81 -35 352.71 -100.46 390.51 -122.29 352.71 -142.49 387.71 -101.56 458.61 -61.14 458.61 -82.96 420.82" style="fill:{current_hexes[1]};"/>
                    <polygon points="82.97 284.6 17.5 322.4 17.5 342.61 35 352.71 100.46 314.91 122.29 352.71 142.49 317.71 101.56 246.81 61.14 246.81 82.97 284.6" style="fill:{current_hexes[1]};"/>
                    <polygon points="17.5 458.61 17.5 383.02 0 372.92 -17.5 383.02 -17.5 458.61 -61.14 458.61 -40.94 493.61 40.94 493.61 61.14 458.61 17.5 458.61" style="fill:{current_hexes[1]};"/>
                    <polygon points="-17.5 246.81 -17.5 322.4 0 332.5 17.5 322.4 17.5 246.81 61.14 246.81 40.94 211.81 -40.94 211.81 -61.14 246.81 -17.5 246.81" style="fill:{current_hexes[1]};"/>
                    <polygon points="122.29 352.71 100.46 390.51 35 352.71 17.5 362.81 17.5 383.02 82.96 420.82 61.14 458.61 101.56 458.61 142.49 387.71 122.29 352.71" style="fill:{current_hexes[1]};"/>
                    <polygon points="40.94 493.61 81.35 493.61 101.56 458.61 61.14 458.61 40.94 493.61" style="fill:{current_hexes[2]};"/>
                    <polygon points="142.49 387.71 162.7 352.71 142.49 317.71 122.29 352.71 142.49 387.71" style="fill:{current_hexes[2]};"/>
                    <polygon points="101.56 246.81 81.35 211.81 40.94 211.81 61.14 246.81 101.56 246.81" style="fill:{current_hexes[2]};"/>
                    <polygon points="-40.94 211.81 -81.35 211.81 -101.56 246.81 -61.14 246.81 -40.94 211.81" style="fill:{current_hexes[2]};"/>
                    <polygon points="-142.49 317.71 -162.7 352.71 -142.49 387.71 -122.29 352.71 -142.49 317.71" style="fill:{current_hexes[2]};"/>
                    <polygon points="-101.56 458.61 -81.35 493.61 -40.94 493.61 -61.14 458.61 -101.56 458.61" style="fill:{current_hexes[2]};"/>
                    <polygon points="17.5 322.4 0 332.5 -17.5 322.4 -17.5 342.61 -35 352.71 -17.5 362.81 -17.5 383.02 0 372.92 17.5 383.02 17.5 362.81 35 352.71 17.5 342.61 17.5 322.4" style="fill:{current_hexes[2]};"/>
                    <polygon points="184.52 314.91 249.99 352.71 267.49 342.61 267.49 322.4 202.02 284.6 223.84 246.81 183.43 246.81 142.49 317.71 162.7 352.71 184.52 314.91" style="fill:{current_hexes[1]};"/>
                    <polygon points="202.02 420.82 267.49 383.02 267.49 362.81 249.99 352.71 184.52 390.51 162.7 352.71 142.49 387.71 183.43 458.61 223.84 458.61 202.02 420.82" style="fill:{current_hexes[1]};"/>
                    <polygon points="367.95 284.6 302.49 322.4 302.49 342.61 319.99 352.71 385.45 314.91 407.27 352.71 427.48 317.71 386.54 246.81 346.13 246.81 367.95 284.6" style="fill:{current_hexes[1]};"/>
                    <polygon points="302.49 458.61 302.49 383.02 284.99 372.92 267.49 383.02 267.49 458.61 223.84 458.61 244.05 493.61 325.92 493.61 346.13 458.61 302.49 458.61" style="fill:{current_hexes[1]};"/>
                    <polygon points="267.49 246.81 267.49 322.4 284.99 332.5 302.49 322.4 302.49 246.81 346.13 246.81 325.92 211.81 244.05 211.81 223.84 246.81 267.49 246.81" style="fill:{current_hexes[1]};"/>
                    <polygon points="407.27 352.71 385.45 390.51 319.99 352.71 302.49 362.81 302.49 383.02 367.95 420.82 346.13 458.61 386.54 458.61 427.48 387.71 407.27 352.71" style="fill:{current_hexes[1]};"/>
                    <polygon points="325.92 493.61 366.34 493.61 386.54 458.61 346.13 458.61 325.92 493.61" style="fill:#242424;"/>
                    <polygon points="427.48 387.71 447.69 352.71 427.48 317.71 407.27 352.71 427.48 387.71" style="fill:{current_hexes[2]};"/>
                    <polygon points="386.54 246.81 366.34 211.81 325.92 211.81 346.13 246.81 386.54 246.81" style="fill:{current_hexes[2]};"/>
                    <polygon points="244.05 211.81 203.64 211.81 183.43 246.81 223.84 246.81 244.05 211.81" style="fill:{current_hexes[2]};"/>
                    <polygon points="142.49 317.71 122.29 352.71 142.49 387.71 162.7 352.71 142.49 317.71" style="fill:{current_hexes[2]};"/>
                    <polygon points="183.43 458.61 203.64 493.61 244.05 493.61 223.84 458.61 183.43 458.61" style="fill:{current_hexes[2]};"/>
                    <polygon points="302.49 322.4 284.99 332.5 267.49 322.4 267.49 342.61 249.99 352.71 267.49 362.81 267.49 383.02 284.99 372.92 302.49 383.02 302.49 362.81 319.99 352.71 302.49 342.61 302.49 322.4" style="fill:{current_hexes[2]};"/>
                </g>
            </pattern>
        </defs>
        <rect y="1" width="875.13" height="875.13" style="fill:url(#_헥사곤_패턴_{uid});"/>
    </svg>"""


# --- 色相調和スコア ---
def advanced_hue_harmony_score(hues):
    unique_hues = sorted({h % 24 for h in hues})
    n_hues = len(unique_hues)

    if n_hues == 1: return 0.95 

    if n_hues == 2:
        h1, h2 = unique_hues
        diff = min(abs(h1 - h2), 24 - abs(h1 - h2))
        if diff == 12: return 1.0 
        elif diff <= 4: return 0.95 
        elif diff >= 8 and diff <= 10: return 0.85 
        else: return 0.2

    if n_hues == 3:
        d1 = unique_hues[1] - unique_hues[0]
        d2 = unique_hues[2] - unique_hues[1]
        d3 = 24 - (unique_hues[2] - unique_hues[0])
        a, b, c = sorted([d1, d2, d3])
        
        if abs(a-8) <= 1 and abs(b-8) <= 1 and abs(c-8) <= 1: return 1.0
        if c >= 11 and c <= 13 and (a+b) == 24-c and a <= 7 and b <= 7: return 0.90
        if a <= 4 and b <= 4: return 0.8
        return 0.3 
        
    return 0.0


# --- Sat-Bri 空間 内角ベーススコア ---
def sb_angle_score(sb_list):
    pts = np.array(sb_list)
    if np.allclose(pts[0], pts[1]) and np.allclose(pts[1], pts[2]): return 1.0
    if (np.allclose(pts[0], pts[1]) or np.allclose(pts[1], pts[2]) or np.allclose(pts[0], pts[2])): return 0.8

    def calculate_angle(p1, p_center, p2):
        vec1 = p1 - p_center
        vec2 = p2 - p_center
        magnitudes_product = np.linalg.norm(vec1) * np.linalg.norm(vec2)
        if magnitudes_product < 1e-9: return 0.0
        cosval = np.dot(vec1, vec2) / magnitudes_product
        return np.degrees(np.arccos(np.clip(cosval, -1, 1)))

    angles = [calculate_angle(pts[1], pts[0], pts[2]), calculate_angle(pts[0], pts[1], pts[2]), calculate_angle(pts[0], pts[2], pts[1])]
    max_ang = max(angles)

    if max_ang >= 162: return 1.0
    diffs = [abs(angles[i] - angles[j]) for i in range(3) for j in range(i+1,3)]
    
    if any(diff < 5 for diff in diffs): return 0.75
    if all(ang < 90 for ang in angles): return 0.6
    
    score = (max_ang - 90) / 90
    return min(max(score, 0.0), 1.0)


# --- PCCS色データ前処理 ---
def preprocess_colors(color_list):
    color_by_id = {c['ID']: c for c in color_list}
    tone_hue_map = {}
    tone_sb_coords_raw = {}
    for c in color_list:
        key = (c['Tone'], c['Hue'])
        tone_hue_map.setdefault(key, []).append(c)
        tone_sb_coords_raw.setdefault(c['Tone'], []).append((c['Sat'], c['Bri']))
    tone_sb_coords = {tone: (np.mean([s for s, b in lst]), np.mean([b for s, b in lst])) for tone, lst in tone_sb_coords_raw.items()}
    return color_by_id, tone_hue_map, tone_sb_coords


def get_individual_fingerprint(individual):
    ids = sorted([individual['base_color_data']['ID'], individual['gene1_color_data']['ID'], individual['gene2_color_data']['ID']])
    return tuple(ids)


# --- 印象一致スコア ---
# --- 印象一致スコア（補色マッチを減衰付きに変更） ---
def revised_impression_match_score(
    individual, single_target_data, base_color_data, tone_sb_coords,
    human_tone_weight, human_hue_weight, comp_weight=None
):
    if comp_weight is None:
        comp_weight = COMP_WEIGHT

    t1_coord = tone_sb_coords.get(single_target_data['target_tone_1'], (0, 0))
    t2_coord = tone_sb_coords.get(single_target_data['target_tone_2'], (0, 0))
    g1_coord = tone_sb_coords.get(individual['gene1_color_data']['Tone'], (0, 0))
    g2_coord = tone_sb_coords.get(individual['gene2_color_data']['Tone'], (0, 0))

    dist_case1 = (np.linalg.norm(np.array(g1_coord) - np.array(t1_coord)) + np.linalg.norm(np.array(g2_coord) - np.array(t2_coord))) / 2
    dist_case2 = (np.linalg.norm(np.array(g1_coord) - np.array(t2_coord)) + np.linalg.norm(np.array(g2_coord) - np.array(t1_coord))) / 2
    tone_match_score = max(0.0, 1.0 - (min(dist_case1, dist_case2) / 1.7))

    def calc_hue_similarity(gene_hue, target_hue):
        d_direct = abs(gene_hue - target_hue) % 24
        diff_direct = min(d_direct, 24 - d_direct)
        comp_hue = (target_hue + 12) % 24
        d_comp = abs(gene_hue - comp_hue) % 24
        diff_comp = min(d_comp, 24 - d_comp)

        score_direct = max(0.0, 1.0 - (diff_direct / 6.0))
        score_comp = max(0.0, 1.0 - (diff_comp / 6.0)) * comp_weight
        return max(score_direct, score_comp)

    g_hues = [individual['gene1_color_data']['Hue'], individual['gene2_color_data']['Hue']]
    t_hues = [single_target_data['target_hue_1'], single_target_data['target_hue_2']]

    score_case1 = (calc_hue_similarity(g_hues[0], t_hues[0]) + calc_hue_similarity(g_hues[1], t_hues[1])) / 2
    score_case2 = (calc_hue_similarity(g_hues[0], t_hues[1]) + calc_hue_similarity(g_hues[1], t_hues[0])) / 2
    hue_match_score = max(score_case1, score_case2)

    weighted_impression_score = (tone_match_score * human_tone_weight + hue_match_score * human_hue_weight) / (human_tone_weight + human_hue_weight + 1e-6)
    return weighted_impression_score, tone_match_score, hue_match_score

# --- 最終フィットネススコア ---
def calculate_full_fitness(individual, target_data_list, base_color_data, tone_sb_coords, human_weights):
    hues = [base_color_data['Hue'], individual['gene1_color_data']['Hue'], individual['gene2_color_data']['Hue']]
    harmony_score = (advanced_hue_harmony_score(hues) + sb_angle_score([(base_color_data['Sat'], base_color_data['Bri']), (individual['gene1_color_data']['Sat'], individual['gene1_color_data']['Bri']), (individual['gene2_color_data']['Sat'], individual['gene2_color_data']['Bri'])])) / 2
    
    impression_scores_possible = [revised_impression_match_score(individual, tgt, base_color_data, tone_sb_coords, human_weights["W_T"], human_weights["W_HUE"])[0] for tgt in target_data_list]

    final_score = (human_weights["W_H"] * harmony_score + human_weights["W_I"] * max(impression_scores_possible))
    return final_score * 10


# --- GAコア関数 ---
# --- GAコア関数（5解釈 × 直球枠＋近傍ゆらぎ枠の初期集団生成） ---
def generate_initial_population(
    base_color_data, color_by_id, tone_hue_map, tone_sb_coords, all_colors_list,
    n=10, target_data_list=None, human_weights=None
):
    population = []
    existing_fingerprints = set()
    chromatic_colors = [c for c in all_colors_list if c['Tone'] not in ('W', 'Bk', 'Gy')]
    base_id = base_color_data['ID']

    def hue_dist(h1, h2):
        d = abs(h1 - h2) % 24
        return min(d, 24 - d)

    def get_candidates(target_tone, target_hue, exclude_ids, max_tone_dist, max_hue_diff):
        norm_hue = 24 if target_hue == 0 else target_hue
        t_coord = np.array(tone_sb_coords.get(target_tone, (0, 0)))
        cands = []
        for c in chromatic_colors:
            if c['ID'] in exclude_ids:
                continue
            c_coord = np.array(tone_sb_coords.get(c['Tone'], (0, 0)))
            t_dist = np.linalg.norm(c_coord - t_coord)
            h_diff = hue_dist(c['Hue'], norm_hue)
            if t_dist <= max_tone_dist and h_diff <= max_hue_diff:
                cands.append(c)
        return cands

    def make_individual(g1, g2):
        hues = [base_color_data['Hue'], g1['Hue'], g2['Hue']]
        h_score = advanced_hue_harmony_score(hues)
        sb_score = sb_angle_score([
            (base_color_data['Sat'], base_color_data['Bri']),
            (g1['Sat'], g1['Bri']),
            (g2['Sat'], g2['Bri']),
        ])
        ind = {
            'base_color_data': base_color_data,
            'gene1_color_data': g1,
            'gene2_color_data': g2,
            'hues': hues,
            'score': (h_score, sb_score),
            'user_score': 5,
        }
        if target_data_list and human_weights:
            ind['final_score'] = calculate_full_fitness(
                ind, target_data_list, base_color_data, tone_sb_coords, human_weights
            )
        else:
            ind['final_score'] = ((h_score + sb_score) / 2.0) * 10.0
        return ind

    def pick_for_target(tgt, max_tone_dist, max_hue_diff, avoid_ids=None, trials=80):
        avoid_ids = avoid_ids or set()
        base_exclude = {base_id} | avoid_ids
        tiers = [
            (base_exclude, max_tone_dist, max_hue_diff),
            ({base_id}, max_tone_dist, max_hue_diff),
            ({base_id}, max(max_tone_dist, 1.45), max(max_hue_diff, 2)),
            ({base_id}, max(max_tone_dist, 1.45), max(max_hue_diff, 4)),
            ({base_id}, 9.9, 12),
        ]

        for exclude, t_lim, h_lim in tiers:
            cands1 = get_candidates(tgt['target_tone_1'], tgt['target_hue_1'], exclude, t_lim, h_lim)
            cands2 = get_candidates(tgt['target_tone_2'], tgt['target_hue_2'], exclude, t_lim, h_lim)
            if not cands1 or not cands2:
                continue

            if len(cands1) * len(cands2) <= trials:
                pairs = [(g1, g2) for g1 in cands1 for g2 in cands2]
                random.shuffle(pairs)
            else:
                pairs = [(random.choice(cands1), random.choice(cands2)) for _ in range(trials)]

            best_ind = None
            best_rank = -1.0
            for g1, g2 in pairs:
                if len({base_id, g1['ID'], g2['ID']}) < 3:
                    continue
                ind = make_individual(g1, g2)
                fp = get_individual_fingerprint(ind)
                if fp in existing_fingerprints:
                    continue

                # 枠の選定は直球一致(comp_weight=0.0)＋調和で評価
                if target_data_list and human_weights:
                    imp_direct = revised_impression_match_score(
                        ind, tgt, base_color_data, tone_sb_coords,
                        human_weights["W_T"], human_weights["W_HUE"], comp_weight=0.0
                    )[0]
                    harmony = sum(ind['score']) / 2.0
                    rank = human_weights["W_H"] * harmony + human_weights["W_I"] * imp_direct
                else:
                    rank = ind['final_score']

                if rank > best_rank:
                    best_rank = rank
                    best_ind = ind

            if best_ind is not None:
                return best_ind
        return None

    if target_data_list and human_weights:
        # 1周目：各解釈の直球枠（5解釈なら最大5案）
        for tgt in target_data_list:
            if len(population) >= n:
                break
            slot1 = pick_for_target(tgt, max_tone_dist=0.1, max_hue_diff=0)
            if slot1:
                population.append(slot1)
                existing_fingerprints.add(get_individual_fingerprint(slot1))

        # 2周目以降：各解釈の近傍ゆらぎ枠で n 件まで埋める
        while len(population) < n:
            added_in_round = False
            for tgt in target_data_list:
                if len(population) >= n:
                    break
                used_ids = (
                    {p['gene1_color_data']['ID'] for p in population}
                    | {p['gene2_color_data']['ID'] for p in population}
                )
                slot2 = pick_for_target(tgt, max_tone_dist=1.45, max_hue_diff=2, avoid_ids=used_ids)
                if slot2:
                    population.append(slot2)
                    existing_fingerprints.add(get_individual_fingerprint(slot2))
                    added_in_round = True
            if not added_in_round:
                break

    # 万一 n 件に届かない場合・target無し時のフォールバック
    attempts = 0
    while len(population) < n and attempts < n * 1000:
        attempts += 1
        pool = [c for c in chromatic_colors if c['ID'] != base_id]
        if len(pool) < 2:
            break
        g1, g2 = random.sample(pool, 2)
        ind = make_individual(g1, g2)
        fp = get_individual_fingerprint(ind)
        if fp not in existing_fingerprints:
            population.append(ind)
            existing_fingerprints.add(fp)

    population.sort(key=lambda x: -x['final_score'])
    return population[:n]


def generate_next_generation(population, color_by_id, tone_hue_map, tone_sb_coords, all_colors_list, target_data_list, human_weights):
    base_color_data = population[0]['base_color_data']
    next_gen = []
    existing_fingerprints = set()
    
    for p in population:
        p['final_score'] = p.get('user_score', 5) if p.get('user_score', 5) != 5 else calculate_full_fitness(p, target_data_list, base_color_data, tone_sb_coords, human_weights)
    
    for elite in sorted([p for p in population if p['final_score'] >= 9.0], key=lambda x: -x['final_score']):
        fp = get_individual_fingerprint(elite)
        if fp not in existing_fingerprints:
            next_gen.append(json.loads(json.dumps(elite)))
            existing_fingerprints.add(fp)

    parent_pool = [p for p in population if p['final_score'] >= 6.0]
    
    if len(parent_pool) < 2:
        parent_pool = sorted(population, key=lambda x: -x['final_score'])
        if len(parent_pool) < 2:
            raise ValueError("エラー: 母集団(population)の数が2未満です。初期生成を見直してください。")

    attempts = 0
    while len(next_gen) < len(population) and attempts < len(population) * 500:
        attempts += 1
        p1, p2 = random.sample(parent_pool, 2)
        new_g1, new_g2 = dict(p1['gene1_color_data']), dict(p2['gene2_color_data'])

        if random.random() < 0.20:
            mut_tgt = random.choice(target_data_list)
            gene_ref = random.choice([new_g1, new_g2])
            mut_cand = dict(gene_ref)
            
            tgt_tone = mut_tgt['target_tone_1'] if gene_ref is new_g1 else mut_tgt['target_tone_2']
            tgt_hue = mut_tgt['target_hue_1'] if gene_ref is new_g1 else mut_tgt['target_hue_2']

            valid_colors = [c for c in all_colors_list if c['Tone'] == mut_cand['Tone'] and c['Tone'] not in ('W','Bk','Gy')]
            if valid_colors: mut_cand = random.choice(valid_colors)

            if gene_ref is new_g1: new_g1 = mut_cand
            else: new_g2 = mut_cand

        if len({base_color_data['ID'], new_g1['ID'], new_g2['ID']}) < 3: continue
        
        ind = {'base_color_data': base_color_data, 'gene1_color_data': new_g1, 'gene2_color_data': new_g2, 'score': (0,0), 'user_score': 5}
        ind['final_score'] = calculate_full_fitness(ind, target_data_list, base_color_data, tone_sb_coords, human_weights)
        
        fp = get_individual_fingerprint(ind)
        if fp not in existing_fingerprints:
            next_gen.append(ind)
            existing_fingerprints.add(fp)
    
    sorted_pop = sorted(population, key=lambda x: -x['final_score'])
    for p in sorted_pop:
        if len(next_gen) >= len(population): break
        c_p = json.loads(json.dumps(p))
        c_p['user_score'] = 5
        fp = get_individual_fingerprint(c_p)
        if fp not in existing_fingerprints:
            next_gen.append(c_p)
            existing_fingerprints.add(fp)

    return next_gen[:len(population)]


# --- 配色表示 (配置入れ替え対応) ---
def display_population_with_input(population):
    st.markdown('<div class="generation-palette-container">', unsafe_allow_html=True)
    sorted_population = sorted(population, key=lambda p: -p['final_score'])

    st.session_state.population = sorted_population

    for i, p in enumerate(st.session_state.population):
        if i % 2 == 0: cols = st.columns(2)
        with cols[i % 2]:
            b, g1, g2 = p['base_color_data'], p['gene1_color_data'], p['gene2_color_data']
            items = sorted([(c['Hue'], c['ID'], hsv_to_rgb_hex(c['h'], c['s'], c['v'])) for c in (b, g1, g2)], key=lambda x: x[0])
            
            original_hexes = [item[2] for item in items]
            original_ids = [item[1] for item in items]
            
            # --- 3色の配置パターン ---
            patterns = [
                (0, 1, 2), (0, 2, 1), 
                (1, 0, 2), (1, 2, 0), 
                (2, 0, 1), (2, 1, 0)
            ]
            
            pattern_labels = [
                f"パターン{idx+1}: {original_ids[p1]}, {original_ids[p2]}, {original_ids[p3]}" 
                for idx, (p1, p2, p3) in enumerate(patterns)
            ]
            
            order_key = f"order_{st.session_state.gen}_{i}"
            selected_label = st.selectbox("配色の順番を変更", pattern_labels, key=order_key)
            selected_idx = pattern_labels.index(selected_label)
            selected_pattern = patterns[selected_idx]
            
            current_hexes = [
                original_hexes[selected_pattern[0]], 
                original_hexes[selected_pattern[1]], 
                original_hexes[selected_pattern[2]]
            ]
            
            # --- CVD シミュレーションの適用 ---
            # --- CVD シミュレーションの適用 ---
            display_hexes = current_hexes
            if st.session_state.get('cvd_simulate', False):
                display_hexes = [
                    simulate_cvd_hex(
                        h, 
                        st.session_state.get('cvd_deficiency', 'Deuteranomaly'), 
                        st.session_state.get('cvd_severity', 0.3)
                    ) for h in current_hexes
                ]

            # --- 終了ボタンをタイトルの横に配置 ---
            header_col1, header_col2 = st.columns([0.6, 0.4])
            with header_col1:
                st.markdown(f"##### No.{i+1} (スコア: {p.get('final_score', 5.0):.1f})")
            with header_col2:
                if st.button(f"✨ 制作を終了", key=f"finish_{st.session_state.gen}_{i}", use_container_width=True):
                    if not st.session_state.participant_name:
                        st.warning("上にスクロールして、実験参加者名を入力してから終了してください！")
                    else:
                        for j, pop_item in enumerate(st.session_state.population):
                            state_key = f"score_gen{st.session_state.gen}_idx{j}"
                            if state_key in st.session_state:
                                pop_item['user_score'] = st.session_state[state_key]

                        if st.session_state.history:
                            st.session_state.history[-1]["population"] = json.loads(json.dumps(st.session_state.population))

                        # 記録用にオリジナルのHEXとIDを保存（シミュレーション前の実データ）
                        st.session_state.final_hexes_ordered = current_hexes
                        st.session_state.final_ids_ordered = [original_ids[selected_pattern[0]], original_ids[selected_pattern[1]], original_ids[selected_pattern[2]]]

                        st.session_state.final_selection = p
                        st.session_state.is_finished = True
                        st.rerun()
            
            dynamic_svg = generate_logo_svg(display_hexes)

            cvd_badge = ""
            if st.session_state.get('cvd_simulate', False):
                cvd_badge = f'<span style="background-color: #ff4b4b; color: white; padding: 2px 6px; border-radius: 4px; font-size: 0.6em; margin-left: 10px;">{st.session_state.cvd_deficiency} ({st.session_state.cvd_severity:.1f})</span>'

            st.markdown(f"""
            <div class="palette-item" style="border: 1px solid #eee; padding: 10px;">
                <div style="display: flex; gap: 15px;">
                    <div style="flex-direction: column; gap: 4px;">
                        <div class="color-swatch" style="background:{display_hexes[0]};"></div>
                        <div class="color-swatch" style="background:{display_hexes[1]};"></div>
                        <div class="color-swatch" style="background:{display_hexes[2]};"></div>
                    </div>
                    <div>{dynamic_svg}</div>
                </div>
                <p style="font-size: 0.7em; margin-top: 8px;">Original IDs: {', '.join(original_ids)} {cvd_badge}</p>
            </div>
            """, unsafe_allow_html=True)
            
            state_key = f"score_gen{st.session_state.gen}_idx{i}"
            if state_key not in st.session_state:
                st.session_state[state_key] = p.get('user_score', 5)

            st.number_input(
                f"評価 (0〜10)", 0, 10, 
                key=state_key
            )
            p['user_score'] = st.session_state[state_key]
    st.markdown('</div>', unsafe_allow_html=True)


# ================================================
# --- メインロジック ---
# ================================================

try:
    with open("color_GA.json", encoding="utf-8") as f:
        colors = json.load(f)
except FileNotFoundError:
    st.error("エラー: `color_GA.json` が見つかりません。")
    st.stop()

color_by_id, tone_hue_map, tone_sb_coords = preprocess_colors(colors)

# --- セッションステートの初期化 ---
if 'selected_gene' not in st.session_state: st.session_state.selected_gene = None
if 'participant_name' not in st.session_state: st.session_state.participant_name = ""
if 'history' not in st.session_state: st.session_state.history = []
if 'is_finished' not in st.session_state: st.session_state.is_finished = False
if 'final_selection' not in st.session_state: st.session_state.final_selection = None
if 'mail_sent' not in st.session_state: st.session_state.mail_sent = False
if 'target_data_list' not in st.session_state: st.session_state.target_data_list = None
if 'gen' not in st.session_state: st.session_state.gen = 0
if 'population' not in st.session_state: st.session_state.population = []
if 'input_text' not in st.session_state: st.session_state.input_text = ""
if 'final_hexes_ordered' not in st.session_state: st.session_state.final_hexes_ordered = []
if 'final_ids_ordered' not in st.session_state: st.session_state.final_ids_ordered = []

# CVD用セッションステートの初期化
# CVD用セッションステートの設定（実験用に固定）
st.session_state.cvd_simulate = CVD_SIMULATE
st.session_state.cvd_deficiency = CVD_DEFICIENCY
st.session_state.cvd_severity = CVD_SEVERITY


# ================================================
# --- 画面表示の切り替え（通常モード vs 終了モード） ---
# ================================================
if st.session_state.is_finished:
    # --- 終了後のレポート・メール送信画面 ---
    st.success("🎉 ロゴ制作が完了しました！ご参加ありがとうございました。")

    script_name = os.path.basename(sys.argv[0])
    orig_hexes = st.session_state.final_hexes_ordered
    orig_ids = st.session_state.final_ids_ordered

    # フィルターあり（CVDシミュレーション適用後）の色とラベルを作成
    if st.session_state.cvd_simulate:
        sim_hexes = [
            simulate_cvd_hex(
                h,
                st.session_state.cvd_deficiency,
                st.session_state.cvd_severity
            ) for h in orig_hexes
        ]
        sim_label = f"フィルターあり（{st.session_state.cvd_deficiency} / 強度: {st.session_state.cvd_severity}）"
        sim_setting_text = f"有効 ({st.session_state.cvd_deficiency} / 強度: {st.session_state.cvd_severity})"
    else:
        sim_hexes = list(orig_hexes)
        sim_label = "フィルターあり（無効）"
        sim_setting_text = "無効 (Normal)"

    # フィルターありロゴSVG（Base64エンコードしてimgタグ化）
    sim_logo_svg = generate_logo_svg(sim_hexes)
    b64_sim_svg = base64.b64encode(sim_logo_svg.encode('utf-8')).decode('utf-8')
    img_tag_sim_svg = f'<img src="data:image/svg+xml;base64,{b64_sim_svg}" alt="Filtered Logo" style="width:100%; max-width:200px; height:auto; margin:10px 0;">'

    # フィルターなし（オリジナル実色）ロゴSVG（Base64エンコードしてimgタグ化）
    orig_logo_svg = generate_logo_svg(orig_hexes)
    b64_orig_svg = base64.b64encode(orig_logo_svg.encode('utf-8')).decode('utf-8')
    img_tag_orig_svg = f'<img src="data:image/svg+xml;base64,{b64_orig_svg}" alt="Original Logo" style="width:100%; max-width:200px; height:auto; margin:10px 0;">'

    # SVGの生コードをテキストとして出力するためのエスケープ処理（フィルターなし・実色）
    raw_svg_code = html.escape(orig_logo_svg.strip())
    safe_name = html.escape(st.session_state.participant_name)
    safe_prompt = html.escape(st.session_state.input_text)
    safe_targets_json = html.escape(
        json.dumps(st.session_state.target_data_list, indent=2, ensure_ascii=False)
    )

    def build_color_rows(ids, hexes):
        return "".join([
            f"""
            <div style="display:flex; align-items:center; gap:10px;">
                <div style="width:50px; height:45px; background-color:{hx}; border:1px solid #555; border-radius:3px;"></div>
                <span>{cid} ({hx})</span>
            </div>
            """
            for cid, hx in zip(ids, hexes)
        ])

    # --- HTMLレポート（pattern_net.pyベース ＋ フィルターあり／なし比較） ---
    report_html = f"""
    <html>
    <body style="font-family: sans-serif; background-color: #1e1e1e; color: #ffffff; padding: 20px;">
        <h2 style="color: #ffffff;">📊 配色GA実験レポート</h2>
        <ul>
            <li><strong>参加者:</strong> {safe_name}</li>
            <li><strong>入力プロンプト:</strong> {safe_prompt}</li>
            <li><strong>シミュレーション設定:</strong> {sim_setting_text}</li>
            <li><strong>実行ファイル名:</strong> {script_name}</li>
        </ul>

        <h3 style="color: #ffffff;">🎨 最終決定した配色と完成ロゴ（比較）</h3>
        <div style="display: flex; gap: 20px; flex-wrap: wrap; align-items: stretch;">
            <div style="flex: 1 1 380px; background-color: #2b2b2b; padding: 20px; border-radius: 8px; border: 1px solid #444;">
                <h4 style="color: #ffffff; margin-top: 0;">{sim_label}</h4>
                <div style="display: flex; gap: 25px; align-items: flex-start; flex-wrap: wrap;">
                    <div style="display: flex; flex-direction: column; gap: 10px;">
                        {build_color_rows(orig_ids, sim_hexes)}
                    </div>
                    <div style="display: flex; flex-direction: column; align-items: center; min-width: 200px;">
                        {img_tag_sim_svg}
                    </div>
                </div>
            </div>
            <div style="flex: 1 1 380px; background-color: #2b2b2b; padding: 20px; border-radius: 8px; border: 1px solid #444;">
                <h4 style="color: #ffffff; margin-top: 0;">フィルターなし（オリジナル / 実色）</h4>
                <div style="display: flex; gap: 25px; align-items: flex-start; flex-wrap: wrap;">
                    <div style="display: flex; flex-direction: column; gap: 10px;">
                        {build_color_rows(orig_ids, orig_hexes)}
                    </div>
                    <div style="display: flex; flex-direction: column; align-items: center; min-width: 200px;">
                        {img_tag_orig_svg}
                    </div>
                </div>
            </div>
        </div>

        <h3 style="color: #ffffff;">📝 完成ロゴのSVGコード（フィルターなし・実色 / コピペ用）</h3>
        <div style="background-color: #2b2b2b; padding: 10px; border-radius: 5px; border: 1px solid #444;">
            <p style="font-size: 12px; color: #bbb; margin-top: 0;">※ 以下のコードをコピーして <code>.svg</code> 拡張子で保存するか、HTMLに貼り付けてください。</p>
            <pre style="color: #a6e22e; white-space: pre-wrap; font-size: 11px; overflow-x: auto; margin: 0;">{raw_svg_code}</pre>
        </div>

        <h3 style="color: #ffffff;">🤖 LLMの解釈（ターゲットデータ）</h3>
        <pre style="background-color: #2b2b2b; color: #ffffff; padding: 10px; border-radius: 5px; border: 1px solid #444; white-space: pre-wrap;">{safe_targets_json}</pre>

        <h3 style="color: #ffffff;">📈 世代ごとの履歴（オリジナル / 実色）</h3>
    """

    for gen_data in st.session_state.history:
        report_html += f"<h4 style='color: #ffffff;'>世代 {gen_data['gen']}</h4><div style='display:flex; flex-wrap:wrap; gap:10px;'>"
        for idx, ind in enumerate(gen_data['population']):
            b, g1, g2 = ind['base_color_data'], ind['gene1_color_data'], ind['gene2_color_data']
            items = sorted(
                [(c['Hue'], c['ID'], hsv_to_rgb_hex(c['h'], c['s'], c['v'])) for c in (b, g1, g2)],
                key=lambda x: x[0]
            )
            h1, h2, h3 = items[0][2], items[1][2], items[2][2]
            id1, id2, id3 = items[0][1], items[1][1], items[2][1]
            user_score_display = ind.get('user_score', '-')

            report_html += f"""
            <div style='border:1px solid #555; background-color: #2b2b2b; padding:10px; font-size:12px; margin-bottom: 5px; color: #ffffff; border-radius: 5px;'>
                <div style='margin-bottom: 5px;'><strong>No.{idx+1}</strong> (Sys:{ind.get('final_score', 0):.1f} | User:{user_score_display})</div>
                <div style='display:flex; align-items:center; gap:5px; margin-bottom:3px;'>
                    <div style='width:20px; height:20px; background-color:{h1}; border:1px solid #444;'></div> <span>{id1} ({h1})</span>
                </div>
                <div style='display:flex; align-items:center; gap:5px; margin-bottom:3px;'>
                    <div style='width:20px; height:20px; background-color:{h2}; border:1px solid #444;'></div> <span>{id2} ({h2})</span>
                </div>
                <div style='display:flex; align-items:center; gap:5px;'>
                    <div style='width:20px; height:20px; background-color:{h3}; border:1px solid #444;'></div> <span>{id3} ({h3})</span>
                </div>
            </div>
            """
        report_html += "</div><hr style='border-color: #555;'>"
    report_html += "</body></html>"

    # レポートを画面に表示
    st.components.v1.html(report_html, height=900, scrolling=True)

    if not st.session_state.mail_sent:
        try:
            from_email = st.secrets["GMAIL_ADDRESS"]
            to_email = st.secrets["GMAIL_ADDRESS"]
            password = st.secrets["GMAIL_APP_PASSWORD"]

            msg = MIMEMultipart()
            msg['Subject'] = f"【実験データ】配色GA - {st.session_state.participant_name}様"
            msg['From'] = from_email
            msg['To'] = to_email
            msg['Date'] = formatdate(localtime=True)
            msg.attach(MIMEText(report_html, 'html'))

            with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
                server.login(from_email, password)
                server.send_message(msg)

            st.session_state.mail_sent = True

        except Exception as e:
            st.error(f"データの自動送信に失敗しました（設定を確認してください）: {e}")
            st.info("※ 実験データは画面上に表示されていますので、スクリーンショット等で保存してください。")

    st.markdown("### ご協力ありがとうございました！")
    if st.button("🔄 新しい実験を始める"):
        st.session_state.clear()
        st.rerun()

else:
    # --- 通常の操作画面 ---
    st.session_state.participant_name = st.text_input("👤 参加者番号（必須）", st.session_state.participant_name)
    
    st.header("1. ベース色を選択 👆")

    def on_base_change(checkbox_key, color_data):
        if st.session_state.get(checkbox_key):
            st.session_state.selected_gene = color_data
            for k in st.session_state.keys():
                if k.startswith("chk_base_") and k != checkbox_key:
                    st.session_state[k] = False
        else:
            if st.session_state.selected_gene and st.session_state.selected_gene['ID'] == color_data['ID']:
                st.session_state.selected_gene = None

    num_cols = 12
    for i in range(0, len(colors), num_cols):
        cols = st.columns(num_cols)
        for j in range(num_cols):
            if i + j < len(colors):
                c = colors[i + j]
                original_hex = hsv_to_rgb_hex(c['h'], c['s'], c['v'])
                
                
                # 🌟 ベース色選択画面のプレビューにもCVDシミュレーションを適用
                display_hex = original_hex
                if st.session_state.get('cvd_simulate', False):
                    display_hex = simulate_cvd_hex(
                        original_hex, 
                        st.session_state.get('cvd_deficiency', 'Deuteranomaly'), 
                        st.session_state.get('cvd_severity', 0.3)
                    )

                is_selected = (st.session_state.selected_gene is not None and c['ID'] == st.session_state.selected_gene['ID'])
                chk_key = f"chk_base_{c['ID']}"
                
                with cols[j]:
                    border = "3px solid #3b82f6" if is_selected else "1px solid #ccc"
                    shadow = "0 0 8px rgba(59,130,246,0.6)" if is_selected else "none"
                    st.markdown(f'''
                        <div style="background-color:{display_hex}; width:30px; height:30px; border-radius:50%; border:{border}; box-shadow:{shadow}; margin-bottom: 5px;"></div>
                    ''', unsafe_allow_html=True)
                    st.checkbox(c['ID'], key=chk_key, value=is_selected, on_change=on_base_change, args=(chk_key, c))

    if st.session_state.selected_gene:
        c = st.session_state.selected_gene
        original_hex = hsv_to_rgb_hex(c['h'], c['s'], c['v'])
        display_hex = original_hex
        if st.session_state.get('cvd_simulate', False):
            display_hex = simulate_cvd_hex(
                original_hex, 
                st.session_state.get('cvd_deficiency', 'Deuteranomaly'), 
                st.session_state.get('cvd_severity', 0.3)
            )
        st.markdown(
            f'''
            <div style="display: flex; align-items: center; gap: 15px; margin-top: 20px; padding: 10px; background-color: #f0f2f6; border-radius: 8px;">
                <div style="width: 50px; height: 50px; border-radius: 50%; background-color: {display_hex}; border: 2px solid #aaa;"></div>
                <span style="font-size: 1.2em; font-weight: bold; color: #333;">現在選択中の色: {c['ID']}</span>
            </div>
            ''', unsafe_allow_html=True
        )
    else:
        st.warning("上のリストからベース色を選んでチェックを入れてください。")


    st.header("2. 印象語・文章を入力 ✍️")
    st.session_state.input_text = st.text_area("残りの2色に反映したいイメージを入力（例: 暖かく、活動的な印象）", value=st.session_state.input_text, height=100)

    with st.expander("📝 実験用: 意図するトーン印象の記録（任意）", expanded=True):
        cols = st.columns(3)
        pccs_tones = ["v", "b", "s", "dp", "lt", "sf", "d", "dk", "p", "ltg", "g", "dkg"]
        st.session_state.experiment_user_intent = [t for i, t in enumerate(pccs_tones) if cols[i % 3].checkbox(t, key=f"chk_{t}")]

    human_weights = {"W_H": W_H_I, "W_I": 1.0 - W_H_I, "W_T": W_T_HUE, "W_HUE": 1.0 - W_T_HUE}

    if st.session_state.target_data_list and st.session_state.gen > 0:
        st.subheader("AI分析結果（5つの解釈）")
        st.json(st.session_state.target_data_list)

    btn_text = "▶️ AI分析＆配色生成" if st.session_state.gen==0 else "🔄 次の世代へ"

    if st.button(label=btn_text):
        if not st.session_state.participant_name:
            st.error("実験参加者名を入力してください。")
            st.stop()
        if not st.session_state.selected_gene:
            st.error("ベース色を選択してください。")
            st.stop()
        if not st.session_state.input_text:
            st.error("印象語を入力してください。")
            st.stop()

        if st.session_state.gen == 0:
            with st.spinner("AI分析中..."):
                target_list = call_dify_api(st.session_state.selected_gene['ID'], st.session_state.input_text)
            if target_list is None: st.stop()
            
            st.session_state.target_data_list = target_list
            st.session_state.population = generate_initial_population(st.session_state.selected_gene, color_by_id, tone_hue_map, tone_sb_coords, colors, 10, target_list, human_weights)
            st.session_state.gen = 1
            
            st.session_state.history.append({
                "gen": 1,
                "population": json.loads(json.dumps(st.session_state.population))
            })
            
        else:
            for i, p in enumerate(st.session_state.population):
                state_key = f"score_gen{st.session_state.gen}_idx{i}"
                if state_key in st.session_state:
                    p['user_score'] = st.session_state[state_key]
            
            if st.session_state.history:
                st.session_state.history[-1]["population"] = json.loads(json.dumps(st.session_state.population))

            if st.session_state.target_data_list:
                st.session_state.population = generate_next_generation(st.session_state.population, color_by_id, tone_hue_map, tone_sb_coords, colors, st.session_state.target_data_list, human_weights)
                st.session_state.gen += 1
                
                st.session_state.history.append({
                    "gen": st.session_state.gen,
                    "population": json.loads(json.dumps(st.session_state.population))
                })

        st.rerun()

    st.subheader(f"3. 世代 {st.session_state.gen} の配色候補 🌈")
    if st.session_state.population:
        display_population_with_input(st.session_state.population)
    else:
        st.info("印象語を入力してボタンを押してください。")
