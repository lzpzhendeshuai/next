# -*- coding: utf-8 -*-
"""
Streamlit front-end for Aliyun OSS direct multipart upload + ECS background computation.
The actual big files are uploaded from the browser to OSS by ali-oss Browser SDK.
Streamlit only submits metadata and polls job status from FastAPI.
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Dict, Optional

import requests
import streamlit as st
import streamlit.components.v1 as components

st.set_page_config(page_title="指针式喷灌机变量灌溉处方图 云端版", layout="wide")
st.title("指针式喷灌机变量灌溉处方图：阿里云 OSS 分片上传 + ECS 后台计算版")
st.caption("大影像由浏览器直传 OSS，ECS Worker 后台分块读取并生成喷头控制处方。")


def parse_float_list(text: str):
    vals = []
    for item in text.replace("，", ",").split(","):
        item = item.strip()
        if item:
            vals.append(float(item))
    return vals


with st.sidebar:
    st.header("后端服务")
    backend_url = st.text_input("FastAPI 后端地址", value="http://127.0.0.1:8000", help="本地测试填 http://127.0.0.1:8000；Docker 内部可填 http://api:8000；公网部署时填 https://你的域名")

    st.header("机器参数")
    span_length_m = st.number_input("每跨长度 m", value=55.0, min_value=1.0, step=1.0)
    span_count = st.number_input("跨数", value=1, min_value=1, step=1)
    sprinkler_spacing_m = st.number_input("喷头间距 m", value=3.0, min_value=0.5, step=0.5)
    first_sprinkler_radius_m = st.number_input("第一个喷头距中心点 m", value=3.0, min_value=0.1, step=0.5)
    spray_radius_m = st.number_input("单喷头圆形喷洒半径 m", value=4.5, min_value=0.5, step=0.5)
    radial_width_m = st.number_input("单喷头代表径向宽度 m", value=3.0, min_value=0.5, step=0.5)
    center_x = st.number_input("支轴中心 X 坐标", value=0.0, step=1.0)
    center_y = st.number_input("支轴中心 Y 坐标", value=0.0, step=1.0)

    st.header("控制参数")
    sector_deg = st.selectbox("角度分区 deg", [0.5, 1.0, 2.0, 5.0], index=1)
    rotation_time_100_hr = st.number_input("100%速度完整转一圈时间 h", value=24.0, min_value=0.1, step=0.5)
    speed_levels_text = st.text_input("速度档位 %", value="40,60,80,100")
    pwm_period_s = st.number_input("PWM 控制周期 s", value=30.0, min_value=5.0, step=5.0)
    duty_levels_text = st.text_input("占空比档位 %", value="0,25,50,75,100")
    min_effective_duty_percent = st.number_input("低于该占空比则关阀 %", value=5.0, min_value=0.0, step=1.0)
    flow_mode_ui = st.radio("喷头流量", ["自动按半径匹配", "固定流量"], index=0)
    target_standard_depth_100_mm = st.number_input("自动流量：100%速度全开标准灌水深 mm", value=12.0, min_value=0.1, step=1.0)
    fixed_flow_lpm = st.number_input("固定流量 L/min", value=2.0, min_value=0.01, step=0.1)
    weighting_mode_ui = st.radio("喷洒核权重", ["高斯权重", "均匀权重"], index=0)

    st.header("遥感参数")
    coordinate_mode_ui = st.radio("坐标模式", ["GeoTIFF 投影坐标，单位 m", "本地像元尺寸坐标"], index=0)
    pixel_size_m = st.number_input("本地坐标像元大小 m", value=0.5, min_value=0.01, step=0.05)
    reflectance_scale = st.number_input("反射率缩放系数", value=10000.0, min_value=1.0, step=1000.0)
    sample_step = st.number_input("正式计算抽样步长", value=5, min_value=1, max_value=100, step=1)
    stats_sample_step = st.number_input("第一遍统计抽样步长", value=20, min_value=1, max_value=200, step=1)
    block_size = st.selectbox("分块大小", [512, 1024, 2048], index=1)
    ndvi_threshold = st.number_input("NDVI 植被阈值", value=0.25, min_value=-1.0, max_value=1.0, step=0.05)
    min_depth_mm = st.number_input("最低灌水量 mm", value=0.0, min_value=0.0, step=1.0)
    max_depth_mm = st.number_input("最高灌水量 mm", value=30.0, min_value=0.1, step=1.0)
    p_low = st.number_input("指数归一化低百分位", value=5.0, min_value=0.0, max_value=50.0, step=1.0)
    p_high = st.number_input("指数归一化高百分位", value=95.0, min_value=50.0, max_value=100.0, step=1.0)
    w_ndvi = st.number_input("NDVI 胁迫权重", value=0.30, min_value=0.0, step=0.05)
    w_ndre = st.number_input("NDRE 胁迫权重", value=0.30, min_value=0.0, step=0.05)
    w_gndvi = st.number_input("GNDVI 胁迫权重", value=0.20, min_value=0.0, step=0.05)
    w_evi = st.number_input("EVI/EVI2 胁迫权重", value=0.10, min_value=0.0, step=0.05)
    w_thermal = st.number_input("热红外 CWSI 权重", value=0.40, min_value=0.0, step=0.05)
    thermal_is_celsius = st.checkbox("热红外输入为摄氏度 ℃", value=True)
    use_manual_cwsi = st.checkbox("手动设置 CWSI 湿/干参考温度", value=False)
    wet_temp_c = st.number_input("湿参考温度 ℃", value=22.0, step=0.5)
    dry_temp_c = st.number_input("干参考温度 ℃", value=38.0, step=0.5)

if "session_id" not in st.session_state:
    st.session_state.session_id = str(uuid.uuid4())
if "object_keys" not in st.session_state:
    st.session_state.object_keys = {}

session_id = st.session_state.session_id
oss_prefix = f"raw/{session_id}/"

st.subheader("1. 浏览器直传 OSS：Red、Green、RedEdge、NIR 必选，Blue 和 Thermal 可选")
st.info("上传由浏览器直接传到 OSS，不经过 Streamlit 服务器。大文件推荐开启 OSS Bucket CORS，并使用 STS 临时凭证。")


def upload_component_html(backend_url: str, session_id: str, prefix: str) -> str:
    return f"""
<!DOCTYPE html>
<html>
<head>
<meta charset="UTF-8">
<script src="https://gosspublic.alicdn.com/aliyun-oss-sdk-6.20.0.min.js"></script>
<style>
body {{ font-family: Arial, sans-serif; font-size: 14px; }}
.card {{ border:1px solid #ddd; border-radius:10px; padding:14px; margin:6px 0; }}
.row {{ display:grid; grid-template-columns: 130px 1fr; gap:8px; align-items:center; margin:8px 0; }}
button {{ padding:8px 14px; border-radius:8px; border:0; background:#1769aa; color:white; cursor:pointer; }}
button:disabled {{ background:#aaa; }}
progress {{ width: 100%; height:18px; }}
pre {{ white-space: pre-wrap; background:#f7f7f7; padding:10px; border-radius:8px; }}
</style>
</head>
<body>
<div class="card">
  <div class="row"><b>Red 必选</b><input id="red" type="file" accept=".tif,.tiff"></div>
  <div class="row"><b>Green 必选</b><input id="green" type="file" accept=".tif,.tiff"></div>
  <div class="row"><b>RedEdge 必选</b><input id="rededge" type="file" accept=".tif,.tiff"></div>
  <div class="row"><b>NIR 必选</b><input id="nir" type="file" accept=".tif,.tiff"></div>
  <div class="row"><b>Blue 可选</b><input id="blue" type="file" accept=".tif,.tiff"></div>
  <div class="row"><b>Thermal 可选</b><input id="thermal" type="file" accept=".tif,.tiff"></div>
  <button id="uploadBtn" onclick="uploadAll()">开始分片上传到 OSS</button>
  <p id="status">等待选择文件。</p>
  <progress id="bar" value="0" max="100"></progress>
  <pre id="result"></pre>
</div>
<script>
const BACKEND = {json.dumps(backend_url.rstrip('/'))};
const SESSION_ID = {json.dumps(session_id)};
const PREFIX = {json.dumps(prefix)};

function fileOf(id) {{
  const el = document.getElementById(id);
  return el && el.files && el.files.length > 0 ? el.files[0] : null;
}}

async function uploadAll() {{
  const btn = document.getElementById('uploadBtn');
  const status = document.getElementById('status');
  const bar = document.getElementById('bar');
  const result = document.getElementById('result');
  btn.disabled = true;
  bar.value = 0;
  result.textContent = '';

  const bands = ['red','green','rededge','nir','blue','thermal'];
  const required = ['red','green','rededge','nir'];
  for (const b of required) {{
    if (!fileOf(b)) {{
      status.textContent = '缺少必选波段：' + b;
      btn.disabled = false;
      return;
    }}
  }}

  try {{
    status.textContent = '正在获取 OSS STS 临时凭证...';
    const stsResp = await fetch(BACKEND + '/api/oss/sts?prefix=' + encodeURIComponent(PREFIX));
    if (!stsResp.ok) throw new Error(await stsResp.text());
    const sts = await stsResp.json();

    const client = new OSS({{
      region: sts.region,
      accessKeyId: sts.accessKeyId,
      accessKeySecret: sts.accessKeySecret,
      stsToken: sts.stsToken,
      bucket: sts.bucket,
      endpoint: sts.endpoint,
      secure: true
    }});

    const keys = {{}};
    let doneCount = 0;
    const totalCount = bands.filter(b => fileOf(b)).length;

    for (const band of bands) {{
      const file = fileOf(band);
      if (!file) {{ keys[band] = null; continue; }}
      const safeName = file.name.replace(/[^a-zA-Z0-9_.-]/g, '_');
      const key = PREFIX + band + '_' + Date.now() + '_' + safeName;
      status.textContent = '正在上传 ' + band + ' 到 OSS：' + file.name;
      await client.multipartUpload(key, file, {{
        partSize: 10 * 1024 * 1024,
        parallel: 4,
        progress: function(p, checkpoint) {{
          const globalProgress = ((doneCount + p) / totalCount) * 100;
          bar.value = globalProgress;
          status.textContent = '正在上传 ' + band + '：' + Math.round(p * 100) + '%';
        }}
      }});
      keys[band] = key;
      doneCount += 1;
      bar.value = (doneCount / totalCount) * 100;
    }}

    status.textContent = '上传完成，正在回写文件信息到后端...';
    const completeResp = await fetch(BACKEND + '/api/uploads/' + SESSION_ID + '/complete', {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify({{ object_keys: keys }})
    }});
    if (!completeResp.ok) throw new Error(await completeResp.text());
    const completed = await completeResp.json();
    status.textContent = '上传完成。请回到页面点击“读取已上传文件”。';
    result.textContent = JSON.stringify(completed.object_keys, null, 2);
  }} catch (err) {{
    status.textContent = '上传失败：' + err.message;
    result.textContent = String(err.stack || err);
  }} finally {{
    btn.disabled = false;
  }}
}}
</script>
</body>
</html>
"""

components.html(upload_component_html(backend_url, session_id, oss_prefix), height=520, scrolling=True)

colA, colB, colC = st.columns([1, 1, 2])
with colA:
    if st.button("读取已上传文件", type="primary"):
        try:
            r = requests.get(f"{backend_url.rstrip('/')}/api/uploads/{session_id}", timeout=15)
            r.raise_for_status()
            data = r.json()
            if data.get("ready"):
                st.session_state.object_keys = data.get("object_keys", {})
                st.success("已读取 OSS object_key。")
            else:
                st.warning("后端暂未收到上传完成信息。")
        except Exception as e:
            st.error(f"读取失败：{e}")
with colB:
    if st.button("重置上传会话"):
        st.session_state.session_id = str(uuid.uuid4())
        st.session_state.object_keys = {}
        st.rerun()

st.write("当前上传会话：", session_id)
st.json(st.session_state.object_keys)

st.subheader("2. 创建 ECS 后台计算任务")

with st.form("create_job_form"):
    project_name = st.text_input("项目名称", value="pivot_vri_project")
    object_keys_text = st.text_area("OSS object_key，可自动读取，也可手动粘贴 JSON", value=json.dumps(st.session_state.object_keys, ensure_ascii=False, indent=2), height=170)
    submitted = st.form_submit_button("提交后台计算任务", type="primary")

if submitted:
    try:
        object_keys = json.loads(object_keys_text)
        payload = {
            "project_name": project_name,
            "object_keys": object_keys,
            "machine": {
                "span_length_m": span_length_m,
                "span_count": int(span_count),
                "sprinkler_spacing_m": sprinkler_spacing_m,
                "first_sprinkler_radius_m": first_sprinkler_radius_m,
                "sector_deg": sector_deg,
                "spray_radius_m": spray_radius_m,
                "radial_width_m": radial_width_m,
                "rotation_time_100_hr": rotation_time_100_hr,
                "speed_levels_percent": parse_float_list(speed_levels_text),
                "pwm_period_s": pwm_period_s,
                "duty_levels_percent": parse_float_list(duty_levels_text),
                "min_effective_duty_percent": min_effective_duty_percent,
                "target_standard_depth_100_mm": target_standard_depth_100_mm,
                "flow_mode": "auto" if flow_mode_ui == "自动按半径匹配" else "fixed",
                "fixed_flow_lpm": fixed_flow_lpm,
                "weighting_mode": "gaussian" if weighting_mode_ui == "高斯权重" else "uniform",
                "center_x": center_x,
                "center_y": center_y,
            },
            "remote_sensing": {
                "reflectance_scale": reflectance_scale,
                "coordinate_mode": "geotiff" if coordinate_mode_ui == "GeoTIFF 投影坐标，单位 m" else "local",
                "pixel_size_m": pixel_size_m,
                "sample_step": int(sample_step),
                "stats_sample_step": int(stats_sample_step),
                "block_size": int(block_size),
                "ndvi_threshold": ndvi_threshold,
                "max_depth_mm": max_depth_mm,
                "min_depth_mm": min_depth_mm,
                "p_low": p_low,
                "p_high": p_high,
                "w_ndvi": w_ndvi,
                "w_ndre": w_ndre,
                "w_gndvi": w_gndvi,
                "w_evi": w_evi,
                "w_thermal": w_thermal,
                "thermal_is_celsius": thermal_is_celsius,
                "use_manual_cwsi": use_manual_cwsi,
                "wet_temp_c": wet_temp_c,
                "dry_temp_c": dry_temp_c,
                "stretch_stress": False,
                "non_veg_to_zero": True,
            }
        }
        resp = requests.post(f"{backend_url.rstrip('/')}/api/jobs", json=payload, timeout=30)
        resp.raise_for_status()
        job = resp.json()
        st.session_state["job_id"] = job["job_id"]
        st.success(f"任务已提交：{job['job_id']}")
    except Exception as e:
        st.error(f"任务提交失败：{e}")

st.subheader("3. 查询任务进度和下载结果")
job_id = st.text_input("任务 ID", value=st.session_state.get("job_id", ""))
col1, col2 = st.columns(2)
with col1:
    if st.button("查询任务状态") and job_id:
        try:
            resp = requests.get(f"{backend_url.rstrip('/')}/api/jobs/{job_id}/status", timeout=20)
            resp.raise_for_status()
            data = resp.json()
            st.json(data)
            st.progress(int(data.get("progress", 0)) / 100.0, text=data.get("message", ""))
            if data.get("download_url"):
                st.link_button("下载处方结果 ZIP", data["download_url"])
        except Exception as e:
            st.error(f"查询失败：{e}")
with col2:
    auto = st.checkbox("自动轮询当前任务", value=False)

if auto and job_id:
    placeholder = st.empty()
    prog = st.progress(0.0)
    for _ in range(300):
        try:
            data = requests.get(f"{backend_url.rstrip('/')}/api/jobs/{job_id}/status", timeout=20).json()
            placeholder.json(data)
            prog.progress(int(data.get("progress", 0)) / 100.0, text=data.get("message", ""))
            if data.get("status") in ["finished", "failed", "stopped"]:
                if data.get("download_url"):
                    st.link_button("下载处方结果 ZIP", data["download_url"])
                break
        except Exception as e:
            st.error(f"轮询失败：{e}")
            break
        time.sleep(5)
