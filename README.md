# Palm Gap Trader（棕榈油 09:00 缺口策略 · 首创专版 App）

独立移动端 + 云端网关应用，专用于 **北京首创（`B北京首创`）单一资金账户** 与 **`DCE.p2705`** 合约，无需切换账户。

## 核心特性
- **单账户锁定与防重**：网关启动时通过 `state/hub.lock` 文件锁防止双开，固定绑定 `B北京首创` + `DCE.p2705`。
- **自动回测**：网关启动时及每日 `09:07`、`15:05` 自动拉取近 30 天 1 分钟 K 线执行 `PalmGapStrategy` 回测，也支持 App 内按 7/30/60 天手动刷新。
- **应用内自动更新**：推送 `main` 分支后由 GitHub Actions 自动打包 `app-release.apk` 并发布到 GitHub Releases，App 内一键检测并下载安装。

## 服务端启动（默认端口 8776）
```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
./venv/bin/python -m palm_gap_strategy.gap_hub \
  --port 8776 --symbol DCE.p2705 --lots 2 \
  --account-config /etc/palm_gap/config.shouchuang.json
```
