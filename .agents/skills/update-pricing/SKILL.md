---
name: update-pricing
description: 核对、同步并构建 BitaFlow 官方模型价格源（bitaflow-pricing）。当用户要求抓取或核对某家/全量大模型厂商最新官网定价、新增官方模型价格、调整阶梯/缓存/分时/多模态任务计费表达式，并重新生成 pricing-cn.json 与 pricing-global.json 时使用。
---

# BitaFlow 官方模型价格源更新指南 (update-pricing)

本仓库维护符合 BitaFlow `OfficialPricingManifest`（`schema_version = 1`）契约的双币种官方模型价格源。执行价格核对与更新时，严格遵循以下五步 SOP：

## 1. 严守双币种物理隔离原则

- **`providers/cny/*.yaml`**：仅收录官方以 **人民币 (`CNY`)** 原生计价的厂商与模型，最终编译至 `dist/pricing-cn.json`。
- **`providers/usd/*.yaml`**：仅收录官方以 **美元 (`USD`)** 原生计价的厂商与模型，最终编译至 `dist/pricing-global.json`。
- **禁止跨币种心算折算**：绝不在 `cny/` 中手工折算海外美元模型，也绝不在 `usd/` 中折算国内人民币模型。
- **优先使用 `aliases` 归并同价变体**：日期后缀（如 `claude-sonnet-4-5-20250929`）或上游渠道别名（如 `deepseek-v3`）若与主型号计费完全一致，统一放入主型号的 `aliases` 数组，避免冗余重复条目。

## 2. 抓取官网最新定价页快照

在仓库根目录执行快照抓取脚本，获取目标厂商官方 `pricing_url` 的可读文本（对动态 SPA 页面可追加 `--via-jina`）：

```bash
# 单厂商定向抓取（推荐）
python3 scripts/fetch_snapshot.py --provider deepseek
python3 scripts/fetch_snapshot.py --provider openai --via-jina

# 按币种批量抓取
python3 scripts/fetch_snapshot.py --currency CNY
```

抓取结果保存在 `snapshots/<cny|usd>/<provider>.md`。若官网页面因反爬或交互折叠未能完整展开表格，可配合 Web 搜索交叉核实官方公开单价，**严禁凭空猜测单价**。

## 3. 更新声明式 YAML 配置

按模型计费形态选择对应的声明式写法（三者互斥，不可混填）：

1. **单档按量 / 按次计费**（单位：元或美元 / **百万 Tokens**，或单次/单张金额）：
   - Token 维度：`input`、`cached_input`、`cache_write`、`cache_write_1h`、`output`、`image_input`、`image_output`、`audio_input`、`audio_output`。
   - 按次/按张固定价：`fixed: 0.04`（按张乘算时追加 `per_image: true`）。
2. **多档上下文阶梯 (`tiers`)**：
   - 前 `N-1` 档必须声明严格递增的正整数 `max_len`（单位：Token 数，如 `128000`、`200000`、`272000`）；
   - 最后一档作为兜底档位，**不得**设置 `max_len`。
3. **多模态任务插件表达式 (`expr`)**：
   - 生视频、多档位生图、音乐等由 BitaFlow 任务插件驱动的模型，其变量名与枚举值必须与 `BitaFlow/apps/server/internal/service/plugins.go` 中的 `UsageSchema` / `UsageProfiles` **1:1 对齐**，并采用 `tier("档位名", ...)` 包裹（例如 `'resolution == "720P" ? tier("720P", seconds * 0.6) : tier("base", seconds * 1)'`），确保 BitaFlow 管理后台的可视化条件单价矩阵可无损双向回显。

`category` 仅允许使用 BitaFlow 标准枚举：`chat`、`image`、`video`、`audio`、`embedding`、`rerank`。

## 4. 编译产物与契约强校验

修改完 YAML 后，运行构建器生成静态 JSON 并检查校验结果：

```bash
# 单厂商快速语法预览
python3 scripts/build.py --currency CNY --provider deepseek

# 全量编译生成 dist/pricing-cn.json 与 dist/pricing-global.json 并输出异动 Diff
python3 scripts/build.py

# CI 一致性终检（确认返回码为 0）
python3 scripts/build.py --check
```

## 5. 输出核对简报

完成构建后，向用户汇报清晰的变更清单（区分 `CNY` 与 `USD`）：
- **新增模型**：模型名、归属厂商与单价/阶梯摘要；
- **调价模型**：调价前 vs 调价后的单价对比及涨跌幅；
- **待人工确认项**：若某模型存在官网促销截止日期或口径歧义，在 `note` 字段注明并在汇报中显式提醒。
