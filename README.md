# 猎人导航 · 纯静态书签导航站

按一级分类分片懒加载的书签导航站，首屏只加载 `categories.json` + 当前分类分片，支持全局检索与本地备注。

## 站点结构

```
index.html            # 单页前端
categories.json       # 一级分类 / 二级标签目录树
search-index.json     # 全局检索索引
data/<cat_id>.json    # 各一级分类的书签分片
```

所有资源均为相对路径，可直接部署到 GitHub Pages、Cloudflare Pages、Netlify 等静态托管。

## 部署

推送到 `main` 分支即可，`.github/workflows/deploy-pages.yml` 会自动把静态文件发布到 GitHub Pages。

## 更新数据

本仓库只存放发布产物。书签源数据与清洗脚本在私有仓库维护，重新生成后覆盖本仓库的 `categories.json`、`search-index.json` 与 `data/` 即可。

> 数据由私有源仓库生成并发布，本仓库不保存原始书签，也不包含构建脚本。
