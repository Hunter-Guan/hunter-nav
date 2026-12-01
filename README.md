# 图欧风 · 纯静态分片书签导航站

零成本、零外部 CDN 依赖的静态书签导航站，支持 10,000+ 书签按需分片懒加载、全局加权检索、`👍` 推荐与 `▲` 需科学上网一键筛选、大分区子标签过滤、本地备注与配置备份。

## 快速部署

### 方式一：Cloudflare Pages（推荐，1 分钟上线）
1. 解压 `tuo-nav-site.zip`。
2. 打开 Cloudflare Dashboard → **Workers & Pages** → **Create** → **Pages** → **Direct Upload**。
3. 直接拖入解压后的 `tuo-nav-site` 文件夹即可获得免费 HTTPS 域名。

### 方式二：GitHub Pages 自动构建发布
仓库已内置 `.github/workflows/deploy-pages.yml`：
1. 将本目录推送到 GitHub 仓库的 `main` 分支，并在 **Settings → Pages** 中将 Source 设为 **GitHub Actions**。
2. 以后更新书签时，只需把新导出的浏览器书签命名为 `bookmarks.html` 放入根目录并推送，GitHub Actions 会自动运行 `build_bookmarks.py` 清洗、切分 JSON 并发布上线。

## 本地更新与死链测活

```bash
python3 build_bookmarks.py 你的书签.html -o .
python3 build_bookmarks.py 你的书签.html -o . --check-dead --workers 32
python3 -m http.server 8080
```
