# 影视仓自动保活版（无需改 APK · 投影仪国内直连）

通过 **GitHub Actions 定时采集 + 深度测活 + 自动同步 Gitee**，为你的手机、电视、投影仪提供一个**永久不变的国内直连订阅地址**。

接口一旦失效，云端会在下一次巡检中自动淘汰死链并把当前最稳、最快的可用线路置顶，打开影视仓即可直接观看，**完全无感**。

---

## 核心能力

1. **多渠道自动发现**：支持同时从上游多仓/总仓（支持两层递归展开）、聚合导航网页、精选直连种子池中采集候选接口；
2. **完整 TVBox 解码校验**：模拟影视仓标准 UA (`okhttp/3.15`) 请求，自动处理 JSON 注释、`base64` 图片伪装、AES-128-CBC/ECB 加密配置；
3. **深度体检（防“假活”）**：不仅检测 HTTP 200，还会校验 `sites` 有效站点数量，并实测核心 `spider`（`.jar` 爬虫包）是否真实可下载；
4. **双产物输出**：
   - `dist/dc.json`（**推荐，多仓订阅**）：按综合得分与延迟排序，**第 1 条即为当前最稳最快线路**，其余作为一键切换的备用线路；
   - `dist/tvbox.json`（**单仓直连**）：自动提取第 1 名线路，将配置内的相对路径（如 `./xxx.jar`）转为绝对路径，并自动为 GitHub 链接套用国内加速前缀；
   - `dist/status.json`：最近一次测活的详细健康报告。

---

## 零成本上线步骤（约 5 分钟，一次配置永久生效）

### 第 1 步：创建两个公开代码仓库
1. 在 **GitHub** 新建一个公开仓库（例如 `yingshicang-auto`），把本项目代码推送上去。
2. 在 **Gitee（码云）** 新建一个**公开**仓库（例如 `yingshicang-auto`），作为投影仪国内直连的托管地。

### 第 2 步：获取 Gitee 私人令牌
1. 登录 Gitee → 点击右上角头像 → **设置** → 左侧 **私人令牌（Personal Access Tokens）** → **生成新令牌**；
2. 勾选 `projects` 权限，生成后复制保存好这个 Token。

### 第 3 步：在 GitHub 仓库配置 3 个 Secrets
打开你的 GitHub 仓库 → **Settings** → **Secrets and variables** → **Actions** → **New repository secret**，依次添加：

| Secret 名称 | 填写内容 |
| :--- | :--- |
| `GITEE_USERNAME` | 你的 Gitee 用户名（个人主页 URL 里的英文 ID） |
| `GITEE_REPO` | 你的 Gitee 仓库名（例如 `yingshicang-auto`） |
| `GITEE_TOKEN` | 第 2 步生成的 Gitee 私人令牌 |

### 第 4 步：手动触发第一次同步
打开 GitHub 仓库的 **Actions** 页面 → 点击左侧 **自动更新影视仓接口并同步到 Gitee** → 点击右侧 **Run workflow** 运行一次。

等待约 30 秒运行成功后，你就拥有了永久不变的国内直连地址：

- **多仓地址（推荐）**：
  `https://gitee.com/<你的Gitee用户名>/<你的Gitee仓库名>/raw/main/dist/dc.json`
- **单仓地址（备用）**：
  `https://gitee.com/<你的Gitee用户名>/<你的Gitee仓库名>/raw/main/dist/tvbox.json`

### 第 5 步：在投影仪的影视仓里配置（仅此一次）
1. 打开投影仪上的 **影视仓** → **配置**（或设置 → 配置地址）；
2. 填入上面的 **多仓地址 `dc.json`**（如果你的版本只支持单仓，就填 `tvbox.json`），确定保存；
3. 以后 GitHub Actions 每天会自动巡检 4 次（北京时间 02:00 / 08:00 / 14:00 / 20:00），自动把最稳最新的可用源同步到你的 Gitee 地址，投影仪每次打开即用。

---

## 日常维护与自定义

- **添加你常去的聚合网站或接口**：编辑 [`config/sources.json`](config/sources.json)，按需在 `web_pages`、`multi_repos` 或 `direct_urls` 中追加即可。
- **本地手动测试运行**：
  ```bash
  pip install -r requirements.txt
  python3 scripts/update_sources.py
  ```

> **声明**：本项目仅提供配置文件的自动化检测与格式校验工具，不存储、不分发任何影视内容。请遵守当地法律法规，仅供个人学习与技术交流使用。
