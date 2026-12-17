#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
BitaFlow 官方模型价格源编译器与强校验器 (schema_version = 1)

职责：
1. 读取 providers/cny/*.yaml 与 providers/usd/*.yaml（物理隔离双币种原生数据源）
2. 执行与 BitaFlow 服务端 (service/price_sync.go) 严格同构的契约与表达式静态校验
3. 编译输出 dist/pricing-cn.json (CNY) 与 dist/pricing-global.json (USD)
4. 对比已有产物，输出新增、调价与移除模型的核对简报
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import re
import sys
from pathlib import Path
from typing import Any

import yaml

ROOT_DIR = Path(__file__).resolve().parent.parent
PROVIDERS_DIR = ROOT_DIR / "providers"
OVERRIDES_DIR = ROOT_DIR / "overrides"
DIST_DIR = ROOT_DIR / "dist"

SCHEMA_VERSION = 1

CURRENCY_TARGETS = {
    "CNY": {
        "subdir": PROVIDERS_DIR / "cny",
        "override": OVERRIDES_DIR / "cny.yaml",
        "output": DIST_DIR / "pricing-cn.json",
    },
    "USD": {
        "subdir": PROVIDERS_DIR / "usd",
        "override": OVERRIDES_DIR / "usd.yaml",
        "output": DIST_DIR / "pricing-global.json",
    },
}

VALID_CATEGORIES = {"chat", "image", "video", "audio", "embedding", "rerank"}
VALID_CALENDAR_MODES = {"weekend_holiday", "workday", "daily"}
VALID_WINDOW_KINDS = {"peak_windows", "offpeak_windows"}
RATE_FIELDS = (
    "input",
    "cached_input",
    "cache_write",
    "cache_write_1h",
    "output",
    "image_input",
    "image_output",
    "audio_input",
    "audio_output",
    "fixed",
)
ALLOWED_MODEL_KEYS = set(RATE_FIELDS) | {
    "provider",
    "category",
    "description",
    "note",
    "aliases",
    "per_image",
    "tiers",
    "time_rule",
    "expr",
}
ALLOWED_TIER_KEYS = set(RATE_FIELDS) | {"name", "max_len", "per_image"}
HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


class ValidationError(Exception):
    pass


def fmt_rate(val: float) -> str:
    rounded = round(val * 1_000_000) / 1_000_000
    if rounded == 0:
        return "0"
    s = f"{rounded:.6f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def check_non_neg_number(ctx: str, field: str, val: Any) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValidationError(f"{ctx}: 字段 '{field}' 必须为数值，当前为 {val!r}")
    fval = float(val)
    if math.isnan(fval) or math.isinf(fval) or fval < 0:
        raise ValidationError(f"{ctx}: 字段 '{field}' 不能为负数或非法浮点数 ({val!r})")
    return round(fval, 6)


def validate_tier_dict(ctx: str, raw: dict[str, Any], require_max_len: bool, forbid_max_len: bool) -> dict[str, Any]:
    unknown = set(raw.keys()) - ALLOWED_TIER_KEYS
    if unknown:
        raise ValidationError(f"{ctx}: 存在未知阶梯字段 {sorted(unknown)}")

    out: dict[str, Any] = {}
    if "name" in raw and raw["name"] is not None:
        name = str(raw["name"]).strip()
        if '"' in name or "\\" in name:
            raise ValidationError(f"{ctx}: tier.name 不能包含双引号或反斜杠")
        if name:
            out["name"] = name

    max_len = raw.get("max_len")
    if require_max_len:
        if isinstance(max_len, bool) or not isinstance(max_len, int) or max_len <= 0:
            raise ValidationError(f"{ctx}: 前序阶梯必须提供正整数 max_len")
        out["max_len"] = max_len
    elif forbid_max_len and max_len is not None:
        raise ValidationError(f"{ctx}: 最后一个兜底阶梯不得设置 max_len")

    has_fixed = "fixed" in raw and raw["fixed"] is not None
    if has_fixed:
        out["fixed"] = check_non_neg_number(ctx, "fixed", raw["fixed"])
        if raw.get("per_image"):
            if not isinstance(raw["per_image"], bool):
                raise ValidationError(f"{ctx}: per_image 必须为布尔值")
            out["per_image"] = True
        return out

    has_in = "input" in raw and raw["input"] is not None
    has_out = "output" in raw and raw["output"] is not None
    if not has_in and not has_out:
        raise ValidationError(f"{ctx}: 按量阶梯须至少填写 input 或 output（或使用 fixed）")

    for rf in RATE_FIELDS:
        if rf == "fixed":
            continue
        if rf in raw and raw[rf] is not None:
            out[rf] = check_non_neg_number(ctx, rf, raw[rf])

    return out


def validate_time_rule(ctx: str, raw: Any, tier_count: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError(f"{ctx}: time_rule 必须为字典对象")
    allowed = {"calendar_mode", "window_kind", "windows", "off_peak_ratio", "off_peak_rates"}
    unknown = set(raw.keys()) - allowed
    if unknown:
        raise ValidationError(f"{ctx}: time_rule 存在未知字段 {sorted(unknown)}")

    out: dict[str, Any] = {}
    cal_mode = str(raw.get("calendar_mode", "weekend_holiday")).strip().lower()
    if cal_mode not in VALID_CALENDAR_MODES:
        raise ValidationError(f"{ctx}: time_rule.calendar_mode 无效 ({cal_mode!r})，可选 {sorted(VALID_CALENDAR_MODES)}")
    out["calendar_mode"] = cal_mode

    win_kind = str(raw.get("window_kind", "peak_windows")).strip().lower()
    if win_kind not in VALID_WINDOW_KINDS:
        raise ValidationError(f"{ctx}: time_rule.window_kind 无效 ({win_kind!r})，可选 {sorted(VALID_WINDOW_KINDS)}")
    out["window_kind"] = win_kind

    if "windows" in raw and raw["windows"] is not None:
        if not isinstance(raw["windows"], list) or len(raw["windows"]) == 0:
            raise ValidationError(f"{ctx}: time_rule.windows 必须为非空数组")
        wins = []
        for idx, w in enumerate(raw["windows"]):
            if not isinstance(w, dict):
                raise ValidationError(f"{ctx}: time_rule.windows[{idx}] 必须为对象")
            st = str(w.get("start", "")).strip()
            ed = str(w.get("end", "")).strip()
            if not HHMM_RE.match(st) or not HHMM_RE.match(ed) or st == ed:
                raise ValidationError(f"{ctx}: time_rule.windows[{idx}] 时间格式须为 HH:MM 且起止不相等 ({st} ~ {ed})")
            wins.append({"start": st, "end": ed})
        out["windows"] = wins

    if "off_peak_ratio" in raw and raw["off_peak_ratio"] is not None:
        ratio = check_non_neg_number(ctx, "time_rule.off_peak_ratio", raw["off_peak_ratio"])
        if ratio <= 0 or ratio > 10:
            raise ValidationError(f"{ctx}: time_rule.off_peak_ratio 必须在 (0, 10] 范围内")
        out["off_peak_ratio"] = ratio

    if "off_peak_rates" in raw and raw["off_peak_rates"] is not None:
        if not isinstance(raw["off_peak_rates"], list) or len(raw["off_peak_rates"]) == 0:
            raise ValidationError(f"{ctx}: time_rule.off_peak_rates 必须为非空数组")
        if len(raw["off_peak_rates"]) > tier_count:
            raise ValidationError(f"{ctx}: time_rule.off_peak_rates 长度不能超过阶梯数 ({tier_count})")
        rates = []
        for idx, r in enumerate(raw["off_peak_rates"]):
            if not isinstance(r, dict):
                raise ValidationError(f"{ctx}: off_peak_rates[{idx}] 必须为对象")
            r_clean: dict[str, Any] = {}
            for k in ("input", "cached_input", "output", "fixed"):
                if k in r and r[k] is not None:
                    r_clean[k] = check_non_neg_number(ctx, f"off_peak_rates[{idx}].{k}", r[k])
            rates.append(r_clean)
        out["off_peak_rates"] = rates

    return out


def validate_expr_syntax(ctx: str, expr: str) -> str:
    cleaned = expr.strip()
    if not cleaned:
        raise ValidationError(f"{ctx}: expr 不能为空字符串")
    if len(cleaned) > 4096:
        raise ValidationError(f"{ctx}: expr 长度超过 4096 字符上限")
    # 检查括号与引号配对
    depth = 0
    in_str: str | None = None
    escape = False
    for ch in cleaned:
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if in_str:
            if ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'"):
            in_str = ch
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                raise ValidationError(f"{ctx}: expr 括号不匹配（多余右括号）")
    if in_str is not None:
        raise ValidationError(f"{ctx}: expr 字符串引号未闭合")
    if depth != 0:
        raise ValidationError(f"{ctx}: expr 括号未闭合")
    if "tier(" not in cleaned and "fixed(" not in cleaned:
        raise ValidationError(f"{ctx}: expr 建议包裹 tier(\"label\", ...) 或 fixed(...) 以对齐 BitaFlow 审计档位规范")
    return cleaned


def normalize_model_spec(file_ctx: str, model_name: str, raw: Any, default_provider: str) -> dict[str, Any]:
    ctx = f"{file_ctx} -> 模型 '{model_name}'"
    if not isinstance(raw, dict):
        raise ValidationError(f"{ctx}: 配置必须为字典对象")

    unknown = set(raw.keys()) - ALLOWED_MODEL_KEYS
    if unknown:
        raise ValidationError(f"{ctx}: 存在未知字段 {sorted(unknown)}")

    spec: dict[str, Any] = {}
    provider = str(raw.get("provider") or default_provider).strip()
    if not provider:
        raise ValidationError(f"{ctx}: 缺少 provider 标识")
    spec["provider"] = provider

    category = str(raw.get("category") or "chat").strip().lower()
    if category not in VALID_CATEGORIES:
        raise ValidationError(f"{ctx}: category '{category}' 无效，允许值: {sorted(VALID_CATEGORIES)}")
    spec["category"] = category

    if raw.get("description"):
        spec["description"] = str(raw["description"]).strip()
    if raw.get("note"):
        spec["note"] = str(raw["note"]).strip()

    if "aliases" in raw and raw["aliases"] is not None:
        if not isinstance(raw["aliases"], list):
            raise ValidationError(f"{ctx}: aliases 必须为字符串数组")
        aliases: list[str] = []
        seen_a: set[str] = set()
        for a in raw["aliases"]:
            astr = str(a).strip()
            if not astr:
                continue
            alow = astr.lower()
            if alow == model_name.lower():
                raise ValidationError(f"{ctx}: alias '{astr}' 与主模型名称重复")
            if alow not in seen_a:
                seen_a.add(alow)
                aliases.append(astr)
        if aliases:
            spec["aliases"] = aliases

    has_expr = "expr" in raw and raw["expr"] is not None
    has_tiers = "tiers" in raw and raw["tiers"] is not None
    has_top_rates = any(raw.get(k) is not None for k in RATE_FIELDS)

    modes_count = sum([bool(has_expr), bool(has_tiers), bool(has_top_rates)])
    if modes_count == 0:
        raise ValidationError(f"{ctx}: 必须配置单价 (input/output/fixed)、阶梯 (tiers) 或原生表达式 (expr) 之一")
    if modes_count > 1:
        raise ValidationError(f"{ctx}: 顶层单价、tiers 与 expr 互斥，请只保留其中一种计费定义方式")

    tier_count = 1
    if has_expr:
        if raw.get("time_rule") is not None:
            raise ValidationError(f"{ctx}: 使用原生 expr 时请直接将分时逻辑写入表达式，不支持叠加 time_rule")
        spec["expr"] = validate_expr_syntax(ctx, str(raw["expr"]))
        return spec

    if has_tiers:
        if not isinstance(raw["tiers"], list) or len(raw["tiers"]) == 0:
            raise ValidationError(f"{ctx}: tiers 必须为非空数组")
        tiers_raw = raw["tiers"]
        tier_count = len(tiers_raw)
        tiers_clean: list[dict[str, Any]] = []
        prev_max = 0
        for idx, t in enumerate(tiers_raw):
            if not isinstance(t, dict):
                raise ValidationError(f"{ctx}: tiers[{idx}] 必须为对象")
            is_last = idx == tier_count - 1
            t_clean = validate_tier_dict(
                f"{ctx}.tiers[{idx}]",
                t,
                require_max_len=(tier_count > 1 and not is_last),
                forbid_max_len=is_last,
            )
            if not is_last and tier_count > 1:
                cur_max = t_clean["max_len"]
                if cur_max <= prev_max:
                    raise ValidationError(f"{ctx}.tiers[{idx}]: max_len ({cur_max}) 必须严格大于上一档 ({prev_max})")
                prev_max = cur_max
            tiers_clean.append(t_clean)
        spec["tiers"] = tiers_clean
    else:
        flat_clean = validate_tier_dict(ctx, {k: raw[k] for k in raw if k in ALLOWED_TIER_KEYS}, False, False)
        for k, v in flat_clean.items():
            if k != "name":
                spec[k] = v

    if "time_rule" in raw and raw["time_rule"] is not None:
        spec["time_rule"] = validate_time_rule(ctx, raw["time_rule"], tier_count)

    return spec


def summarize_model_spec(spec: dict[str, Any], currency: str) -> str:
    sym = "¥" if currency == "CNY" else "$"
    if "expr" in spec:
        return f"expr: {spec['expr']}"
    if "fixed" in spec:
        unit = "/张" if spec.get("per_image") else "/次"
        return f"按次 {sym}{fmt_rate(spec['fixed'])}{unit}"
    if "tiers" in spec:
        t0 = spec["tiers"][0]
        if "fixed" in t0:
            return f"{len(spec['tiers'])}档按次 (首档 {sym}{fmt_rate(t0['fixed'])})"
        in_v = fmt_rate(t0.get("input", 0))
        out_v = fmt_rate(t0.get("output", 0))
        suffix = f" ({len(spec['tiers'])}档阶梯)"
        if "time_rule" in spec:
            suffix += "+分时"
        return f"入 {sym}{in_v} / 出 {sym}{out_v}{suffix}"
    in_v = fmt_rate(spec.get("input", 0))
    out_v = fmt_rate(spec.get("output", 0))
    parts = [f"入 {sym}{in_v}"]
    if "cached_input" in spec:
        parts.append(f"缓 {sym}{fmt_rate(spec['cached_input'])}")
    parts.append(f"出 {sym}{out_v}")
    summary = " / ".join(parts)
    if "time_rule" in spec:
        summary += " (+分时)"
    return summary


def load_currency_sources(
    currency: str,
    provider_filter: str | None = None,
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, Any]]]:
    cfg = CURRENCY_TARGETS[currency]
    subdir: Path = cfg["subdir"]
    override_path: Path = cfg["override"]

    if not subdir.exists():
        return {}, {}

    yaml_files = sorted(subdir.glob("*.yaml"))
    providers_meta: dict[str, dict[str, str]] = {}
    models_map: dict[str, dict[str, Any]] = {}
    global_lookup: dict[str, str] = {}  # lower_name_or_alias -> canonical_model_Source

    for yf in yaml_files:
        rel = yf.relative_to(ROOT_DIR)
        with yf.open("r", encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        if not isinstance(doc, dict):
            raise ValidationError(f"{rel}: 顶层必须为 YAML 映射对象")

        file_currency = str(doc.get("currency", "")).strip().upper()
        if file_currency != currency:
            raise ValidationError(f"{rel}: 声明的 currency ({file_currency!r}) 与目录币种 ({currency}) 不一致（严禁混写币种）")

        provider_id = str(doc.get("provider", "")).strip()
        if not provider_id:
            raise ValidationError(f"{rel}: 顶层缺少 provider 字段")

        if provider_filter and provider_id.lower() != provider_filter.lower():
            continue

        label = str(doc.get("label", "")).strip()
        pricing_url = str(doc.get("pricing_url", "")).strip()
        if not label:
            raise ValidationError(f"{rel}: 顶层缺少 label 字段")
        if not pricing_url.startswith("https://"):
            raise ValidationError(f"{rel}: pricing_url 必须为 https:// 开头的官方定价页地址")

        if provider_id in providers_meta:
            raise ValidationError(f"{rel}: provider '{provider_id}' 在同一币种目录中重复定义")
        providers_meta[provider_id] = {
            "label": label,
            "pricing_url": pricing_url,
        }

        raw_models = doc.get("models")
        if not isinstance(raw_models, dict) or len(raw_models) == 0:
            raise ValidationError(f"{rel}: models 必须为非空映射字典")

        for raw_name, raw_spec in raw_models.items():
            m_name = str(raw_name).strip()
            if not m_name:
                raise ValidationError(f"{rel}: 存在空模型名称")
            norm_spec = normalize_model_spec(str(rel), m_name, raw_spec, provider_id)

            low_canon = m_name.lower()
            if low_canon in global_lookup:
                raise ValidationError(
                    f"{rel}: 模型 '{m_name}' 与已注册的模型或别名冲突 (来自 {global_lookup[low_canon]})"
                )
            global_lookup[low_canon] = f"{rel}:{m_name}"

            for alias in norm_spec.get("aliases", []):
                low_a = alias.lower()
                if low_a in global_lookup:
                    raise ValidationError(
                        f"{rel}: 模型 '{m_name}' 的别名 '{alias}' 与已有模型或别名冲突 (来自 {global_lookup[low_a]})"
                    )
                global_lookup[low_a] = f"{rel}:{m_name}(alias)"

            models_map[m_name] = norm_spec

    # 可选本地覆写层（overrides/{cny,usd}.yaml）
    if not provider_filter and override_path.exists():
        rel_ov = override_path.relative_to(ROOT_DIR)
        with override_path.open("r", encoding="utf-8") as f:
            ov_doc = yaml.safe_load(f) or {}
        if not isinstance(ov_doc, dict):
            raise ValidationError(f"{rel_ov}: 顶层必须为字典对象")
        ov_models = ov_doc.get("models") or {}
        if not isinstance(ov_models, dict):
            raise ValidationError(f"{rel_ov}: models 必须为字典对象")
        for raw_name, raw_spec in ov_models.items():
            m_name = str(raw_name).strip()
            fallback_prov = models_map.get(m_name, {}).get("provider", "custom")
            models_map[m_name] = normalize_model_spec(str(rel_ov), m_name, raw_spec, fallback_prov)

    sorted_providers = dict(sorted(providers_meta.items(), key=lambda kv: kv[0]))
    sorted_models = dict(sorted(models_map.items(), key=lambda kv: kv[0]))
    return sorted_providers, sorted_models


def diff_manifests(
    old_models: dict[str, dict[str, Any]],
    new_models: dict[str, dict[str, Any]],
    currency: str,
) -> tuple[list[str], list[tuple[str, str, str]], list[str]]:
    added: list[str] = []
    changed: list[tuple[str, str, str]] = []
    removed: list[str] = []

    for m, spec in new_models.items():
        if m not in old_models:
            added.append(f"{m} ({summarize_model_spec(spec, currency)})")
        elif old_models[m] != spec:
            old_s = summarize_model_spec(old_models[m], currency)
            new_s = summarize_model_spec(spec, currency)
            if old_s == new_s:
                changed.append((m, "元数据/别名/备注变更", new_s))
            else:
                changed.append((m, old_s, new_s))

    for m in old_models:
        if m not in new_models:
            removed.append(m)

    return added, changed, removed


def process_currency(
    currency: str,
    check_only: bool,
    force_touch: bool,
    provider_filter: str | None,
) -> bool:
    out_path: Path = CURRENCY_TARGETS[currency]["output"]
    providers, models = load_currency_sources(currency, provider_filter)

    if not models:
        if provider_filter:
            return True
        raise ValidationError(f"[{currency}] 未找到任何有效模型定义，请检查 providers/{currency.lower()}/ 目录")

    if provider_filter:
        print(f"✅ [{currency}] 厂商过滤 '{provider_filter}' 校验通过: 共 {len(models)} 个模型")
        for m, spec in models.items():
            print(f"   • {m:<34} {summarize_model_spec(spec, currency)}")
        return True

    old_doc: dict[str, Any] = {}
    if out_path.exists():
        try:
            with out_path.open("r", encoding="utf-8") as f:
                old_doc = json.load(f)
        except Exception as exc:
            if check_only:
                raise ValidationError(f"{out_path.relative_to(ROOT_DIR)} JSON 解析失败: {exc}") from exc
            old_doc = {}

    old_providers = old_doc.get("providers") if isinstance(old_doc.get("providers"), dict) else {}
    old_models = old_doc.get("models") if isinstance(old_doc.get("models"), dict) else {}

    content_identical = (
        old_doc.get("schema_version") == SCHEMA_VERSION
        and old_doc.get("currency") == currency
        and old_providers == providers
        and old_models == models
    )

    today_str = dt.date.today().isoformat()
    if content_identical and not force_touch and isinstance(old_doc.get("updated_at"), str) and old_doc["updated_at"]:
        updated_at = old_doc["updated_at"]
    else:
        updated_at = today_str

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "currency": currency,
        "updated_at": updated_at,
        "providers": providers,
        "models": models,
    }
    rendered = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"

    if check_only:
        if not out_path.exists():
            print(f"❌ [{currency}] 缺少构建产物 {out_path.relative_to(ROOT_DIR)}，请运行 python3 scripts/build.py", file=sys.stderr)
            return False
        current_raw = out_path.read_text(encoding="utf-8")
        if not content_identical or current_raw != rendered:
            print(
                f"❌ [{currency}] {out_path.relative_to(ROOT_DIR)} 与 providers/{currency.lower()}/*.yaml 未同步，"
                f"请运行 python3 scripts/build.py 重新构建",
                file=sys.stderr,
            )
            return False
        print(
            f"✅ [{currency}] {out_path.relative_to(ROOT_DIR)} 校验通过 "
            f"({len(providers)} 家厂商, {len(models)} 个官方模型, updated_at={updated_at})"
        )
        return True

    added, changed, removed = diff_manifests(old_models, models, currency)
    DIST_DIR.mkdir(parents=True, exist_ok=True)
    out_path.write_text(rendered, encoding="utf-8")

    alias_total = sum(len(s.get("aliases", [])) for s in models.values())
    cat_counts: dict[str, int] = {}
    for s in models.values():
        c = s.get("category", "chat")
        cat_counts[c] = cat_counts.get(c, 0) + 1
    cat_summary = ", ".join(f"{k}:{v}" for k, v in sorted(cat_counts.items()))

    print(f"\n📦 [{currency}] 已生成 {out_path.relative_to(ROOT_DIR)}")
    print(f"   厂商数: {len(providers)} | 主模型数: {len(models)} (含别名 +{alias_total}) | 分类: {cat_summary}")
    if not added and not changed and not removed:
        print("   变更摘要: 无价格或模型变动")
    else:
        if added:
            print(f"   🟢 新增模型 ({len(added)}):")
            for item in added[:25]:
                print(f"      + {item}")
            if len(added) > 25:
                print(f"      ... 其余 {len(added) - 25} 个新增模型已省略")
        if changed:
            print(f"   🟡 价格/配置调整 ({len(changed)}):")
            for m, old_s, new_s in changed:
                print(f"      ~ {m}: {old_s}  ==>  {new_s}")
        if removed:
            print(f"   🔴 移除模型 ({len(removed)}): {', '.join(removed)}")

    return True


def main() -> int:
    parser = argparse.ArgumentParser(description="BitaFlow 官方模型价格源构建与校验工具")
    parser.add_argument("--currency", choices=["CNY", "USD"], help="仅构建或校验指定币种")
    parser.add_argument("--provider", type=str, help="仅校验并预览指定厂商 ID（如 deepseek, openai）")
    parser.add_argument("--check", action="store_true", help="CI 校验模式：验证 YAML 合法性及 dist/*.json 是否完全同步")
    parser.add_argument("--touch", action="store_true", help="强制刷新 updated_at 为今日日期")
    args = parser.parse_args()

    currencies = [args.currency] if args.currency else ["CNY", "USD"]
    ok = True
    try:
        for cur in currencies:
            if not process_currency(cur, check_only=args.check, force_touch=args.touch, provider_filter=args.provider):
                ok = False
    except ValidationError as err:
        print(f"\n❌ 价格源契约校验失败:\n   {err}", file=sys.stderr)
        return 1

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
