# DeepRead

英语精读学习平台：上传视频 / 音频，自动生成精读课程。

## 工作原理

1. **上传**任意视频 / 音频（mp4 / mkv / mp3 / m4a …）
2. **多通道文本获取**：
   - 调用你配置的 OpenAI 兼容中转 API（`/v1/audio/transcriptions`）分段转写
   - 自动提取视频内嵌字幕轨（mov_text / srt / ass / webvtt）
   - 链接导入时下载平台 CC 字幕（B站 / YouTube，需先在 **导入设置** 配置 cookies），中文字幕自动作为译文
3. **对齐融合**：字幕轨与转写按时间轴对齐、相似度校对，不一致处标记「不确定」，显著提升原文准确率
4. **精讲生成**（chat completions）：逐句翻译（中英互译）+ 词汇精讲 + 语法注释 + 长难句拆解 + 口语表达 + 行业词汇 + 文化背景 + 跟读提示
5. 在学习页逐句精读：播放同步高亮、点击跳转、生词卡自测、A-B 循环跟读、倍速播放

学习进度保存在服务器本地，换浏览器不丢失。

## 部署（Docker Compose）

```bash
mkdir deepread && cd deepread
# 创建 docker-compose.yml（见下），然后：
docker compose up -d
```

```yaml
services:
  deepread:
    image: ghcr.io/hyperion858/deepread:latest
    container_name: deepread
    ports:
      - "8000:8000"
    volumes:
      - ./data:/app/data
    restart: unless-stopped
```

支持 `linux/amd64` 与 `linux/arm64`。打开 `http://<主机IP>:8000`，先到 **设置** 页配置中转 API（Base URL、Key、转写模型、Chat 模型），然后上传素材即可。

## 数据

所有数据都在 `./data` 目录（volume 挂载）：

- `config.json` — API 配置（含 key，注意备份）
- `deepread.db` — 用户、会话、素材归属与课程授权
- `cookies/<platform>.txt` — 抖音 / B站 / YouTube 登录 cookies（含登录态，注意权限）
- `materials/<id>/` — 素材元数据、原始媒体、内嵌/下载字幕
- `courses/<id>/` — 课程 JSON、`progress_<user>.json`、`calibration_<user>.json`
  - `runlog.jsonl` — 当前这轮生成的运行日志
  - `runlog-<run_id>.jsonl` / `runs.json` — 历史运行日志与索引
- `logs/{runtime,pipeline,action,material}.jsonl` — 运行 / 审计日志（自动按大小轮转）

日志保留量可用环境变量调整：`DEEPREAD_LOG_MAX_BYTES`（单文件字节数，默认 5MB）、
`DEEPREAD_LOG_KEEP`（归档份数，默认 5）、`DEEPREAD_RUNLOG_KEEP`（每门课程保留的运行轮数，默认 20）。
设置 `DEEPREAD_LOG_CONSOLE=1` 可同时把日志输出到容器 stdout。

管理员的「日志」页分为两个视图：

- **审计日志**：登录、用户/权限、素材、课程操作，记录操作者、IP 与 request_id；
- **运行日志**：课程生成阶段、通道结果、慢请求与未捕获异常。

两个视图都支持 SSE 实时推送、关键字/用户/课程/级别过滤、游标分页、ZIP 导出和真正的服务端清空。

## 字幕与平台 Cookies

B站 CC / YouTube 字幕通常要求登录态。管理员在 **导入设置** 页按平台粘贴
`cookies.txt`、Cookie-Editor 导出的 JSON，或 `a=b; c=d` 格式；服务端保存在
`data/cookies/<platform>.txt`，接口只返回条数与更新时间，不回显内容。

- 新导入素材：下载视频时自动抓取 `zh.*` / `en.*` 的 CC 字幕；
- 已有素材：在素材库点「⤓ CC」只补字幕，再重新生成课程；
- 有字幕时优先使用字幕文本（英文为主），中文字幕作为逐句译文，跳过自动翻译；
- 字幕轨可信时自动跳过画面 OCR，节省视觉模型调用。

不想手动导出 cookies 时，可以安装项目自带的浏览器扩展：打开
[`extension/`](extension/README.md) 目录，在 Edge/Chrome 里「加载解压缩的扩展」，
点一下就能读取当前登录的抖音/B站/YouTube Cookie 并写入 DeepRead。

## 本地开发

```bash
docker compose up --build   # 本地构建镜像
```

或直接跑（需 Python 3.10+ 与 ffmpeg）：

```bash
pip install -r requirements.txt
uvicorn server:app --host 0.0.0.0 --port 8000
```

## CI

推送到 `main` 或打 `v*` tag 时，GitHub Actions 用 buildx 构建多架构镜像并推送到 `ghcr.io/hyperion858/deepread`。
