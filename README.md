# emby-enhancer

非侵入式、全自动化的 **Emby 旁路增强套件**，专为 Emby 4.10+ 与 OpenList / STRM 媒体库设计。

不修改 Emby 核心二进制、不改动 Emby 原生 SQLite 分词器，所有代理层拦截均具备异常熔断回退（Fail-Open），升级 Emby 零风险且不阻塞入库链路。

## 核心特性

1. **代理层中文 / 拼音 / 简繁 / 别名 / ID 搜索增强**
   - 接入反向代理（如 `emby-302-proxy`），拦截 `/Items`、`/Users/{uid}/Items`、`/Search/Hints` 的 `SearchTerm` 请求；
   - 支持拼音全拼、拼音首字母（含多音字）、繁体自动转简体、文件夹别名及 `tt...` / `tmdb:...` 直查；
   - 通过原生 `Ids=` 回查 Emby，完整保留用户权限、观看进度与 DTO 兼容性。
2. **MediaInfo 持久化缓存 + 新片入库自动预探测**
   - 按去签名的规范化云盘路径将 `MediaStreams` 持久化到独立 SQLite；
   - 低优先级后台自动探测未探测电影与剧集首集，检测到活跃播放会话时自动让路。
3. **多版本画质美化与智能排序**
   - 在影片详情与 `PlaybackInfo` 响应中自动按 `分辨率 > 杜比视界/HDR > REMUX > Atmos/DTS:X > 码率` 排序，并格式化清晰标签（如 `4K · REMUX · 杜比视界 · TrueHD Atmos · 59.7GB`）。
4. **豆瓣辅助刮削（限流 + 缓存）**
   - 通过豆瓣移动 Rexxar JSON 接口补全豆瓣评分（写入 `.nfo` `<tagline>` 与 `<uniqueid type="douban">`）、缺失中文简介及缺失海报，绝不覆盖有效 TMDB ID。
5. **片头片尾自动跳过（AniList / AniSkip + IntroDB）**
   - 后台刮削并缓存日漫与剧集片头片尾时间戳，通过代理层向剧集详情注入标准 `Chapters` 标记（`IntroStart` / `IntroEnd` / `CreditsStart`），零写入 Emby 数据库。
6. **智能内存看护 + 零阻塞事件唤醒 + 状态接口**
   - 入库脚本只需 `touch /var/lib/emby-enhancer/inbox.trigger`（0ms）即可异步唤醒全部增强队列；
   - 监控 `EmbyServer` 内存，超阈值且 `0` 活跃播放会话时自动优雅重启；
   - 提供 `/_enhancer/status` JSON 健康统计接口。
7. **OpenList 全盘低负载高精度和谐监控与通知（v1.2.0）**
   - **双速分区调度**：主影视库挂载支持 **每日 1 轮（Tier 1）**，其余网盘/归档挂载自动按 **3~5 天 1 轮（Tier 2）** 动态算节拍，断点续扫不重头；
   - **四重错峰让路**：容器实测 cgroup CPU `≥ 70%`（非容器宿主机自动回退 `load1 ≥ 1.5`）、可用内存 `< 550MB`、凌晨备份黑窗（`02:50~04:10`）或 Emby 正在播放/扫库时自动暂停退让；
   - **512B 真链深检 + 魔数校验**：仅消耗 `0.5 KB/文件` 检测 `403/404/违规`、CDN 真实 `Content-Range` 大小骤降（抓 8 秒违规提示片）、HTML/JSON 拦截页及视频容器魔数；
   - **15 分钟强制二次复核**：首次异常先挂起、15 分钟后 `refresh=true` 独立复核通过才告警，过滤瞬时网络抖动，支持临时中转区忽略删除防误报；
   - 支持 **AstrBot IM / 通用 Webhook** 推送，按目录聚合、24 小时去重，进度与告警可在 `/_enhancer/status` 实时查看。

## 快速开始

### 1. 安装依赖
```bash
pip install pypinyin zhconv
```

### 2. 配置
复制配置模板并根据环境修改：
```bash
mkdir -p /etc/emby-enhancer /var/lib/emby-enhancer
cp config.example.json /etc/emby-enhancer/config.json
```
所有功能均支持在 `/etc/emby-enhancer/config.json` 中独立开关（`enable_search`、`enable_multiversion`、`enable_mediainfo`、`enable_douban`、`enable_intro_skip`、`enable_memory_guard`）。

### 3. 运行与托管
- 测试通知通道：
  ```bash
  python3 -m emby_enhancer.daemon --test-notify
  ```
- 单次巡检：
  ```bash
  python3 -m emby_enhancer.daemon --once
  ```
- 常驻守护（Supervisor 配置见 [deploy/supervisord-emby-enhancer.conf](deploy/supervisord-emby-enhancer.conf)）：
  ```bash
  python3 -m emby_enhancer.daemon
  ```

### 4. 运行测试
```bash
python3 -m unittest discover -s tests -v
```
