# BitaFlow 官方模型价格源 (`bitaflow-pricing`)

面向 **BitaFlow** 企业级 MaaS 平台的官方模型价格数据源工程（`OfficialPricingManifest`, `schema_version = 1`）。

采用 **“分厂商纯声明式 YAML + 双币种物理隔离 + AI 辅助核对构建”** 架构，编译产出静态标准清单 `dist/pricing-cn.json`（`CNY`）与 `dist/pricing-global.json`（`USD`），供 BitaFlow 管理后台一键拉取比对、自动填充上架参考价并检测渠道成本倒挂。

---

## 目录结构

```text
bitaflow-pricing/
├── providers/                  # 官方原生价格数据源（严守双币种物理隔离，不做跨币种汇率折算）
│   ├── cny/                    # 原生人民币计价厂商（DeepSeek / 阿里云百炼 / 火山方舟 / 智谱 / Kimi / MiniMax / 腾讯混元 / 百度千帆 / Vidu / 零一万物）
│   └── usd/                    # 原生美元计价厂商（OpenAI / Anthropic / Google Gemini / xAI / Mistral / Perplexity / Cohere / FLUX）
├── overrides/                  # 本地自定义覆写层（最高优先级，用于私有模型或特殊定价覆盖）
│   ├── cny.yaml
│   └── usd.yaml
├── scripts/
│   ├── build.py                # 核心编译器与同构强校验器（生成 dist/*.json 并输出涨降价 Diff 简报）
│   └── fetch_snapshot.py       # 官网定价页抓取清洗脚本（生成本地可读快照供 AI Agent 离线核对）
├── snapshots/                  # 官网快照本地缓存目录（Git 忽略）
├── dist/                       # 对外发布的标准静态 JSON 产物
│   ├── pricing-cn.json         # 供 BitaFlow 人民币结算站点拉取 (currency = "CNY")
│   └── pricing-global.json     # 供 BitaFlow 美元结算站点拉取 (currency = "USD")
├── .agents/skills/
│   └── update-pricing/SKILL.md # 内置 AI 价格核对与更新标准 SOP 技能
└── .github/workflows/
    └── validate.yml            # GitHub Actions 自动校验门禁（确保 YAML 与 dist 产物零漂移）
```

---

## 快速使用

环境依赖：Python 3.10+ 与 `PyYAML`（`pip install -r requirements.txt`）。

### 1. 日常构建与校验

```bash
# 全量编译 providers/{cny,usd}/*.yaml -> dist/pricing-{cn,global}.json，并打印异动简报
python3 scripts/build.py

# 仅校验并预览单个厂商
python3 scripts/build.py --currency CNY --provider deepseek
python3 scripts/build.py --currency USD --provider openai

# CI 一致性检查（校验所有字段合法性，且 dist/*.json 与 YAML 完全同步）
python3 scripts/build.py --check
```

### 2. 抓取官网快照 + AI 驱动更新

```bash
# 抓取指定厂商官网定价页快照至 snapshots/（纯前端渲染页可加 --via-jina）
python3 scripts/fetch_snapshot.py --provider deepseek
python3 scripts/fetch_snapshot.py --provider anthropic --via-jina
```

在 AI 编程助手（如 Antigravity）中可直接吩咐：
> “请按 `update-pricing` 技能核对更新 DeepSeek 与阿里云百炼的最新官网价格，并汇报变动清单。”

---

## YAML 计费定义规范

所有按 Token 计量的单价均以 **每百万 Tokens (`1M tokens`)** 的原生货币金额填写，`category` 取值为 `chat` | `image` | `video` | `audio` | `embedding` | `rerank`：

```yaml
provider: qwen
label: 阿里云百炼 (通义千问 / 通义万相)
currency: CNY
pricing_url: https://help.aliyun.com/zh/model-studio/billing-for-model-studio

models:
  # 1. 标准单档按量（支持 input / cached_input / cache_write / cache_write_1h / output 及多模态 Token）
  qwen-max:
    category: chat
    aliases: [qwen-max-latest, qwen3-max]
    input: 2.4
    cached_input: 0.48
    output: 9.6

  # 2. 多档上下文阶梯（前 N-1 档 max_len 严格递增，末档兜底不设 max_len）
  qwen-plus:
    category: chat
    tiers:
      - name: 0_128k
        max_len: 128000
        input: 0.8
        cached_input: 0.16
        output: 2.0
      - name: 128k_plus
        input: 2.4
        cached_input: 0.48
        output: 20.0

  # 3. 可选峰谷 / 法定节假日分时折扣（可挂载于单档或阶梯模型）
  qwen-offpeak-demo:
    category: chat
    input: 2.0
    output: 8.0
    time_rule:
      calendar_mode: weekend_holiday   # weekend_holiday | workday | daily
      window_kind: peak_windows        # peak_windows | offpeak_windows
      windows:
        - { start: "09:00", end: "18:00" }
      off_peak_ratio: 0.5

  # 4. 按次 / 按张固定计费
  cogview-4:
    category: image
    fixed: 0.06
    per_image: true

  # 5. 多模态任务插件表达式（变量与 BitaFlow 内置任务插件 UsageSchema 1:1 对齐）
  wan2.6-t2v:
    category: video
    expr: 'resolution == "720P" ? tier("720P", seconds * 0.6) : tier("base", seconds * 1)'
```

---

## 在 BitaFlow 管理后台接入

打开 BitaFlow 运营管理后台 **模型广场 / 模型管理 (`/models`)** → 点击右上角 **「同步官方价格」**，按站点结算货币填入对应的 HTTPS JSON 地址：

| 部署环境 / 访问方式 | 国内站 (`CNY`) 地址示例 | 国际站 (`USD`) 地址示例 |
|---|---|---|
| **jsDelivr CDN（国内服务器推荐）** | `https://fastly.jsdelivr.net/gh/ganwangzha/bitaflow-pricing@main/dist/pricing-cn.json` | `https://fastly.jsdelivr.net/gh/ganwangzha/bitaflow-pricing@main/dist/pricing-global.json` |
| **GitHub Raw 直连（海外服务器）** | `https://raw.githubusercontent.com/ganwangzha/bitaflow-pricing/main/dist/pricing-cn.json` | `https://raw.githubusercontent.com/ganwangzha/bitaflow-pricing/main/dist/pricing-global.json` |

- **私有仓库支持**：若托管在 GitHub 私有仓库，展开同步弹窗中的 **「私有仓库 Bearer 鉴权令牌」**，填入具备只读权限的 GitHub Fine-grained PAT（BitaFlow 服务端将加密落库并在拉取时自动携带 `Authorization: Bearer <token>`）。
