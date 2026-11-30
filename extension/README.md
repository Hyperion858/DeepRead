# DeepRead Cookie 导入扩展

一个 Chrome / Edge Manifest V3 扩展：在浏览器里点一下，读取当前登录的
**抖音 / B站 / YouTube** Cookie，写入你的 DeepRead 服务器。不需要手动导出
`cookies.txt`，也不会把 Cookie 存到扩展里。

## 安装（Edge）

1. 打开 `edge://extensions`；
2. 打开左下角「开发人员模式」；
3. 点「加载解压缩的扩展」，选择本仓库的 `extension/` 目录
   （例如 `D:\workspace\ClaudeCode\DeepRead\extension`）；
4. 在工具栏的扩展菜单里把「DeepRead Cookie 导入」固定出来。

Chrome 同理：`chrome://extensions` → 开发人员模式 → 加载已解压的扩展程序。

## 使用

1. 先在浏览器里登录 DeepRead **管理员**账号，并登录需要导入的平台
   （`bilibili.com`、`youtube.com`、`douyin.com`）；
2. 打开扩展，首次填写 DeepRead 地址（例如 `http://192.168.10.2:8000`），
   之后会自动记住；只填写你自己的 DeepRead 地址；
3. 点对应平台的「读取并上传」。首次上传会弹出访问该 DeepRead 地址的权限请求，
   允许即可；
4. 成功后如果「导入设置」页已打开会自动刷新，能看到「已配置 · N 条 · 含登录态」；
5. 素材库点「⤓ CC」补字幕，或重新导入素材；字幕要重新生成课程后才生效。

> 如果授权弹窗导致扩展浮层关闭，重新打开扩展再点一次即可，权限已经保留。

## 它做了什么

- `chrome.cookies` 读取对应平台域名的 Cookie，包含 HttpOnly 的 `SESSDATA`、
  YouTube 登录 Cookie 等普通脚本读不到的内容；
- 转成 Netscape `cookies.txt` 文本；
- 找到（或新开）同源的 DeepRead 标签页，在页面里执行一次
  `PUT /api/cookies/<platform>`。请求走同源 `fetch`，自动带上你已经登录的
  DeepRead 管理员会话，不经过第三方服务；
- 上传成功后只刷新「导入设置」页，不会刷新你正在看的课程页。

## 权限说明

| 权限 | 用途 |
| --- | --- |
| `cookies` | 读取三平台登录 Cookie（含 HttpOnly） |
| `scripting` | 在 DeepRead 页面里发起同源上传请求，复用管理员会话 |
| `tabs` | 找到/打开 DeepRead 标签页 |
| `storage` | 只保存 DeepRead 服务器地址 |
| 平台 host permissions | 仅限 `douyin.com`、`iesdouyin.com`、`bilibili.com`、`youtube.com`、`google.com` |
| 可选 host permissions | 你填写的 DeepRead 地址，首次上传时请求 |

## 隐私与范围

- 打开扩展时会读取三平台 Cookie 的**条数**用于显示登录状态，不显示也不上传值；
- 只有点击「读取并上传」时，才会把该平台的 Cookie 文本发送到**你填写的
  DeepRead 服务器**；上传前请确认扩展里显示的地址就是你自己的 DeepRead；
- 扩展不保存 Cookie 内容，`chrome.storage` 里只有 `serverUrl`；
- YouTube 会带上 `youtube.com` 的 Cookie，以及 `google.com` 下与登录相关的
  一组固定名称（`SID`、`SAPISID`、`LOGIN_INFO`、`__Secure-*PSID*` 等），
  不会上传 Google 搜索/广告类 Cookie；
- B站/抖音上传对应域名下的 Cookie。

> YouTube 的登录 Cookie 等同于 Google 账号登录态。只导入到你自己的 DeepRead，
> 并妥善保管服务器上的 `data/cookies/`；不要把该目录或备份分享给别人。

## 排查

| 现象 | 处理 |
| --- | --- |
| 「未读取到 Cookie」 | 先在浏览器登录该平台并刷新页面，再重新打开扩展 |
| 「请先在 DeepRead 登录管理员账号」 | 在 DeepRead 标签页登录管理员账号后重试 |
| 「当前账号不是管理员」 | Cookie 接口仅管理员可用，换管理员账号 |
| 「未授权访问该 DeepRead 地址」 | 再点一次，允许浏览器的权限请求 |
| 「打开 DeepRead 超时」 | 检查地址、端口、局域网/Tailscale 是否可达 |
| 导入后 B站仍没字幕 | Cookie 只解决登录态；源视频本身没有 CC 字幕时仍无法下载 |
| 扩展图标看不到 | 在浏览器的扩展菜单里固定；Edge 需开启开发人员模式 |

## 开发

纯静态文件，无需构建。语法与纯函数测试：

```bash
node --check extension/popup.js
node --check extension/cookie-format.js
node extension/test_cookie_format.js
```
