# 指针式喷灌机变量灌溉处方图：阿里云 OSS 分片上传 + ECS 后台计算版

本项目把原来的单体 Streamlit 大图上传版改造成正式云端架构：

```text
浏览器前端
↓
阿里云 OSS 分片上传无人机 GeoTIFF
↓
FastAPI 后端签发 STS 凭证并创建计算任务
↓
Redis/RQ 任务队列
↓
ECS Worker 后台下载影像到本地缓存
↓
Rasterio 分块读取影像并生成处方矩阵
↓
结果 ZIP 上传 OSS
↓
前端查询任务状态并下载结果
```

## 1. 目录结构

```text
pivot_vri_aliyun_oss_ecs/
├─ backend/
│  ├─ main.py              # FastAPI 接口
│  ├─ worker.py            # RQ Worker 启动入口
│  ├─ worker_tasks.py      # 后台任务：下载影像、计算、上传结果
│  ├─ vri_core.py          # 处方图核心算法，分块读取 GeoTIFF
│  ├─ oss_utils.py         # OSS、STS、签名下载工具
│  ├─ schemas.py           # API 参数模型
│  ├─ config.py            # 环境变量配置
│  ├─ requirements.txt
│  └─ Dockerfile
│
├─ frontend/
│  ├─ app.py               # Streamlit 前端，内嵌 OSS Browser.js SDK 上传组件
│  ├─ requirements.txt
│  └─ Dockerfile
│
├─ nginx/
│  └─ nginx.conf
│
├─ docker-compose.yml
├─ .env.example
└─ README.md
```

## 2. 阿里云准备工作

### 2.1 创建 OSS Bucket

建议 Bucket 与 ECS 在同一个地域，例如杭州：

```text
Bucket: pivot-vri-data
Region: oss-cn-hangzhou
```

建议目录：

```text
raw/       # 前端上传的原始影像
results/   # 后台计算输出结果
```

### 2.2 设置 OSS CORS

为了让浏览器直传 OSS，需要在 OSS Bucket 中设置跨域规则。

建议测试阶段：

```text
AllowedOrigin: *
AllowedMethod: GET, PUT, POST, DELETE, HEAD
AllowedHeader: *
ExposeHeader: ETag, x-oss-request-id
MaxAgeSeconds: 3600
```

正式上线后把 `AllowedOrigin` 改成你的域名，例如：

```text
https://vri.yourdomain.com
```

### 2.3 创建 RAM 角色和 STS 授权

前端不能暴露长期 AccessKey，所以后端通过 STS 给浏览器签发临时凭证。你需要：

1. 创建 RAM 角色，例如 `pivot-vri-oss-upload-role`。
2. 授权该角色访问指定 OSS Bucket 的 `raw/*` 前缀。
3. 允许你的后端 RAM 用户调用 `sts:AssumeRole`。
4. 在 `.env` 中填写 `OSS_ROLE_ARN`。

测试阶段可以给较宽权限，正式版建议最小权限。

## 3. ECS 部署

### 3.1 安装 Docker 和 Docker Compose

在 Ubuntu ECS 上执行：

```bash
sudo apt update
sudo apt install -y docker.io docker-compose-plugin git
sudo systemctl enable docker
sudo systemctl start docker
sudo usermod -aG docker $USER
```

退出 SSH 后重新登录，使 docker 用户组生效。

### 3.2 上传项目到 ECS

```bash
git clone 你的仓库地址 pivot_vri_aliyun_oss_ecs
cd pivot_vri_aliyun_oss_ecs
cp .env.example .env
nano .env
```

修改 `.env`：

```env
OSS_BUCKET=pivot-vri-data
OSS_REGION=oss-cn-hangzhou
OSS_ENDPOINT=https://oss-cn-hangzhou.aliyuncs.com
OSS_INTERNAL_ENDPOINT=https://oss-cn-hangzhou-internal.aliyuncs.com
OSS_ACCESS_KEY_ID=你的RAM用户AccessKeyId
OSS_ACCESS_KEY_SECRET=你的RAM用户AccessKeySecret
OSS_ROLE_ARN=acs:ram::你的账号ID:role/pivot-vri-oss-upload-role
```

### 3.3 启动服务

```bash
docker compose up -d --build
```

查看服务：

```bash
docker compose ps
```

查看日志：

```bash
docker compose logs -f api

docker compose logs -f worker

docker compose logs -f frontend
```

访问：

```text
http://服务器公网IP
```

或直接访问 Streamlit：

```text
http://服务器公网IP:8501
```

## 4. 使用流程

1. 打开网页。
2. 填写 FastAPI 后端地址。公网部署时建议填：

```text
http://服务器公网IP
```

3. 选择 Red、Green、RedEdge、NIR，Blue 和 Thermal 可选。
4. 点击“开始分片上传到 OSS”。
5. 上传完成后点击“读取已上传文件”。
6. 填写支轴中心坐标、喷头参数、遥感参数。
7. 点击“提交后台计算任务”。
8. 查询任务状态。
9. 任务完成后下载结果 ZIP。

## 5. 输出结果

结果 ZIP 包含：

```text
01_sprinkler_parameters.csv
02_polar_target_depth.csv
03_sector_speed_prescription.csv
04_sprinkler_control_long.csv
05_duty_matrix_wide.csv
06_index_percentile_stats.csv
07_run_summary.csv
```

最重要的是：

```text
04_sprinkler_control_long.csv
```

包含角度扇区、行走速度、喷头编号、目标灌水量、电磁阀占空比、开阀时间和关阀时间。

## 6. 大影像加速建议

正式应用建议：

1. 无人机影像先裁剪到指针机覆盖范围。
2. 降采样到 0.3–1.0 m。
3. 保证 Red、Green、RedEdge、NIR、Blue、Thermal 的尺寸、范围、分辨率和坐标系完全一致。
4. ECS 与 OSS 使用同地域。
5. Worker 从 OSS 下载到 ECS 本地 SSD 后再分块读取。
6. 如果需要启用 COG 转换，把 `.env` 中设置为：

```env
ENABLE_COG=true
```

## 7. 注意事项

- Streamlit 前端只负责上传、提交任务和下载结果，不执行大影像计算。
- ECS Worker 执行真正的影像处理和处方图生成。
- 浏览器直传 OSS 需要正确设置 Bucket CORS。
- 前端上传使用 STS 临时凭证，不能把长期 AccessKey 写到浏览器端。
- 真实工程应用前，喷头流量、喷洒半径、支轴中心坐标和最大灌水量必须结合田间实测校准。
