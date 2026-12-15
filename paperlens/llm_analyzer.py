"""LLM deep-analysis engine (OpenAI-compatible / Gemini / DeepSeek / Ollama) + deterministic fallback."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .config import load_config


def find_agy_binary() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    cand = Path.home() / ".local" / "bin" / "agy"
    return str(cand) if cand.exists() else None


def _call_agy_cli(messages: list[dict[str, str]], model: str, timeout: int = 240) -> str:
    agy_bin = find_agy_binary()
    if not agy_bin:
        raise RuntimeError("未在本机找到 `agy` CLI（Antigravity CLI），请在设置中切换为其他 API 厂商。")

    parts = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if role == "system":
            parts.append(f"[System Instructions]\n{content}")
        else:
            parts.append(content)
    prompt = "\n\n".join(parts)

    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--disable-slash-commands",
        "--output-format",
        "text",
        "--print-timeout",
        f"{timeout}s",
    ]
    if model:
        cmd.extend(["--model", model])

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout + 20,
        env={**os.environ},
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[-400:]
        raise RuntimeError(f"Antigravity CLI (`agy`) 执行失败 (rc={proc.returncode}): {err}")
    out = (proc.stdout or "").strip()
    if not out:
        raise RuntimeError("Antigravity CLI (`agy`) 返回内容为空。")
    return out


def _call_chat_completion(messages: list[dict[str, str]], max_tokens: int = 4096) -> str:
    cfg = load_config()
    provider = (cfg.get("llm_provider") or "agy_cli").strip()
    model = (cfg.get("llm_model") or "gemini-4-neon-high").strip()

    if provider == "agy_cli":
        return _call_agy_cli(messages, model=model, timeout=240)

    api_key = (cfg.get("llm_api_key") or "").strip()
    base_url = (cfg.get("llm_base_url") or "https://api.openai.com/v1").rstrip("/")
    proxy = (cfg.get("http_proxy") or "").strip() or None

    if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
        raise RuntimeError("尚未配置 LLM API Key，请点击右上角「设置」填入 API Key（或切换为免 Key 的 Antigravity CLI · Gemini 4 Neon）。")

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    payload = {
        "model": model,
        "messages": messages,
        "temperature": 0.25,
        "max_tokens": max_tokens,
    }
    with httpx.Client(timeout=120.0, proxy=proxy) as client:
        r = client.post(f"{base_url}/chat/completions", headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()
        return data["choices"][0]["message"]["content"]


def _repair_json_text(raw: str) -> str:
    """Repair common LLM JSON glitches: control chars and trailing commas."""
    s = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", raw)
    s = re.sub(r",\s*([}\]])", r"\1", s)
    return s


def _extract_json_block(text: str) -> Any:
    text = text.strip()
    m = re.search(r"```(?:json)?\s*([\s\S]+?)\s*```", text)
    if m:
        text = m.group(1).strip()

    candidates = [text]
    for open_c, close_c in (("{", "}"), ("[", "]")):
        s = text.find(open_c)
        e = text.rfind(close_c)
        if s != -1 and e > s:
            candidates.append(text[s : e + 1])

    last_err: Exception | None = None
    for cand in candidates:
        for attempt in (cand, _repair_json_text(cand)):
            try:
                return json.loads(attempt)
            except json.JSONDecodeError as exc:
                last_err = exc
    raise last_err or json.JSONDecodeError("Empty JSON response", text, 0)


def test_llm_connection(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Send a minimal ping via either local Antigravity CLI (`agy`) or HTTP OpenAI-compatible API."""
    cfg = load_config()
    if overrides:
        for k in ("llm_provider", "llm_base_url", "llm_model", "http_proxy"):
            if k in overrides and overrides[k] is not None:
                cfg[k] = str(overrides[k]).strip()
        raw_key = str(overrides.get("llm_api_key") or "").strip()
        if raw_key and not raw_key.startswith("••••"):
            cfg["llm_api_key"] = raw_key

    provider = (cfg.get("llm_provider") or "agy_cli").strip()
    model = (cfg.get("llm_model") or "gemini-4-neon-high").strip()

    if provider == "agy_cli":
        t0 = time.time()
        try:
            reply = _call_agy_cli(
                [{"role": "user", "content": "Reply with ONLY the two letters OK."}],
                model=model,
                timeout=45,
            )
            ms = int((time.time() - t0) * 1000)
            return {
                "ok": True,
                "provider": "agy_cli",
                "latency_ms": ms,
                "model": model,
                "reply": reply[:80],
            }
        except Exception as exc:
            ms = int((time.time() - t0) * 1000)
            return {
                "ok": False,
                "provider": "agy_cli",
                "latency_ms": ms,
                "model": model,
                "error": str(exc),
            }

    base_url = (cfg.get("llm_base_url") or "https://api.openai.com/v1").rstrip("/")
    api_key = (cfg.get("llm_api_key") or "").strip()
    proxy = (cfg.get("http_proxy") or "").strip() or None

    if not api_key and "localhost" not in base_url and "127.0.0.1" not in base_url:
        return {
            "ok": False,
            "model": model,
            "base_url": base_url,
            "error": "请先填写 API Key（本地 Ollama 或 Antigravity CLI 除外）。",
        }

    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    t0 = time.time()
    try:
        with httpx.Client(timeout=25.0, proxy=proxy) as client:
            r = client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json={
                    "model": model,
                    "messages": [{"role": "user", "content": "Reply with OK only."}],
                    "max_tokens": 16,
                    "temperature": 0,
                },
            )
            ms = int((time.time() - t0) * 1000)
            if r.status_code >= 400:
                body_snippet = r.text[:260]
                hint = ""
                if r.status_code == 401:
                    hint = "（API Key 无效或未开通权限）"
                elif r.status_code == 404:
                    hint = "（Base URL 或 Model 名称不存在，请核对模型 ID）"
                return {
                    "ok": False,
                    "status_code": r.status_code,
                    "latency_ms": ms,
                    "model": model,
                    "base_url": base_url,
                    "error": f"HTTP {r.status_code} {hint}: {body_snippet}",
                }
            data = r.json()
            reply = (data.get("choices") or [{}])[0].get("message", {}).get("content", "").strip()
            return {
                "ok": True,
                "status_code": r.status_code,
                "latency_ms": ms,
                "model": data.get("model") or model,
                "base_url": base_url,
                "reply": reply[:80] or "OK",
            }
    except Exception as exc:
        ms = int((time.time() - t0) * 1000)
        return {
            "ok": False,
            "latency_ms": ms,
            "model": model,
            "base_url": base_url,
            "error": f"网络请求失败（如访问海外官方 API 请填写本机 HTTP 代理）：{exc}",
        }


def build_structural_fallback(paper_dir: Path) -> dict[str, Any]:
    """Create an immediate, zero-API-key structural analysis shell so every uploaded PDF is instantly readable."""
    manifest = json.loads((paper_dir / "manifest.json").read_text(encoding="utf-8"))
    slices = manifest.get("slices", [])

    def _collect(sec: str, limit: int = 3) -> list[str]:
        return [s["id"] for s in slices if s["section"] == sec][:limit]

    slice_notes = {}
    for s in slices:
        sec_hint = {
            "abstract": "全文摘要：高度浓缩了本文的问题背景、核心方法、关键实验数据与核心结论。",
            "introduction": "引言段落：铺垫研究领域痛点、梳理前人工作局限，并引出本文的核心研究假设。",
            "methods": "实验与计算方法：交代数据集、模型参数或湿实验验证的具体操作协议，保证可复现性。",
            "results": "结果与讨论：展示核心实验数据、图表证据与背后的科学机理解释。",
            "conclusions": "结论与展望：总结全文突破，客观指出当前局限与未来演进方向。",
        }.get(s["section"], "正文切片段落。")
        slice_notes[s["id"]] = {
            "heading": f"{s['section_label']} · 第 {s['page']} 页",
            "translation_zh": "（当前处于零 Key 快速结构化切图模式：点击右上角「设置」配置任意 LLM API Key 并运行 AI 深度解读，即可自动生成该段逐句中文直译。）",
            "role": sec_hint,
            "plain_explanation": "当前处于【结构化快速解析模式】。点击右上角「设置」配置任意大语言模型 API Key 后，再点「运行 AI 深度解读」，即可自动生成针对零背景读者的通俗类比与专业术语解释。",
            "key_takeaways": [f"所在页码：P{s['page']}"]
            + ([f"引用文献：{', '.join('Ref ' + str(r) for r in s['refs'])}"] if s.get("refs") else [])
            + ([f"关联图表：{', '.join(s['linked_figures'])}"] if s.get("linked_figures") else []),
            "terms": [],
        }

    abs_text = next((s["text"] for s in slices if s["section"] == "abstract"), "")
    analysis = {
        "mode": "structural_fallback",
        "paper_title_zh": manifest.get("title", ""),
        "one_sentence_tldr": abs_text[:280] + ("..." if len(abs_text) > 280 else "")
        if abs_text
        else "已自动完成全文逐段切片、高清截图、图表定位、参考文献解析与外部资源提取。配置 LLM API Key 后可解锁深度大白话解读。",
        "beginner_hook": "这篇论文已经完成版面拆解与高清切图！你可以直接在「逐段切片精读」里按顺序阅读原文截图并点击任意 [Ref #] 实时溯源，或配置 API Key 触发一键零基础科普解读。",
        "dimensions": [
            {
                "key": "background",
                "num": "01",
                "title": "研究背景",
                "subtitle": "为什么这个问题值得研究？前人卡在哪？",
                "summary": "请查看下方自动定位的引言原文切片（或配置 LLM API Key 一键提炼中文背景综述与通俗科普）。",
                "beginner_analogy": "配置 API Key 后，这里会自动用日常生活类比帮你 30 秒听懂该领域背景。",
                "bullets": ["已自动提取引言段落与关联引用文献，可点击切片卡片逐段对照。"],
                "slice_ids": _collect("introduction", 3),
                "figure_ids": [],
            },
            {
                "key": "objective",
                "num": "02",
                "title": "研究目的",
                "subtitle": "作者到底想解决什么核心问题？",
                "summary": "请结合摘要与引言末尾段落查看本文的核心科学目标。",
                "beginner_analogy": "配置 API Key 后，这里会提炼作者的“通关目标”。",
                "bullets": ["已自动定位摘要与引言目标段落。"],
                "slice_ids": _collect("abstract", 1) + _collect("introduction", 2)[-1:],
                "figure_ids": [],
            },
            {
                "key": "methods",
                "num": "03",
                "title": "使用了什么方法？",
                "subtitle": "核心技术路线与实验/算法框架",
                "summary": f"已自动切分 {len([s for s in slices if s['section']=='methods'])} 段方法学原文切片。",
                "beginner_analogy": "配置 API Key 后，这里会将复杂实验与算法拆解为通俗步骤。",
                "bullets": ["点击切片卡片可查看原始公式、参数与对应流程图。"],
                "slice_ids": _collect("methods", 4),
                "figure_ids": [f["id"] for f in manifest.get("figures", [])[:2]],
            },
            {
                "key": "validation",
                "num": "04",
                "title": "怎么样验证的？",
                "subtitle": "如何证明这个方法真的有效、不是自嗨？",
                "summary": "已自动提取验证实验段落与对照表格/图表。",
                "beginner_analogy": "配置 API Key 后，这里会拆解作者设计了哪些“考场”来检验成果。",
                "bullets": ["可结合 Methods 与 Results 中的验证图表对照核查。"],
                "slice_ids": _collect("results", 3),
                "figure_ids": [f["id"] for f in manifest.get("figures", [])[2:4]],
            },
            {
                "key": "results",
                "num": "05",
                "title": "结果是怎么样？",
                "subtitle": "核心实验数据与关键发现",
                "summary": f"已自动提取 {manifest.get('figure_count', 0)} 张核心图表与 {len([s for s in slices if s['section']=='results'])} 段结果讨论。",
                "beginner_analogy": "配置 API Key 后，这里会逐图逐表翻译关键数字的真实含义。",
                "bullets": ["下方已嵌入自动裁剪的高清原文图表。"],
                "slice_ids": _collect("results", 5),
                "figure_ids": [f["id"] for f in manifest.get("figures", [])],
            },
            {
                "key": "innovations",
                "num": "06",
                "title": "创新点与批判性审读",
                "subtitle": "突破在哪里？还有哪些局限？",
                "summary": "已自动定位结论与局限性段落。",
                "beginner_analogy": "配置 API Key 后，这里会客观评估论文含金量并指出隐藏局限。",
                "bullets": ["点击下方结论切片查看作者自述的突破与不足。"],
                "slice_ids": _collect("conclusions", 3),
                "figure_ids": [],
            },
        ],
        "workflow_steps": [
            {"step": "1", "title": "问题提出", "desc": "查看 Abstract / Introduction 切片"},
            {"step": "2", "title": "方法构建", "desc": "查看 Methods 切片与架构图"},
            {"step": "3", "title": "实验验证", "desc": "查看核心表格与对照图"},
            {"step": "4", "title": "结论发现", "desc": "查看 Results & Conclusions 切片"},
        ],
        "critical_notes": [
            "当前为无 API Key 的确定性结构解析模式：所有切图、引文提取、GitHub/SI 抓取与实时引文溯源均已就绪。",
            "在右上角「设置」中填入 OpenAI / Gemini / DeepSeek / Ollama 接口后，即可触发完整 AI 零基础深度剖析。",
        ],
        "glossary": {},
        "slice_notes": slice_notes,
        "figure_notes": {
            f["id"]: {
                "title_zh": f"{f['label']}（第 {f['page']} 页）",
                "caption_zh": f["caption"][:300],
                "plain_summary": f["caption"][:240],
                "how_to_read": "点击图片可全屏放大查看细节。配置 LLM API Key 后可生成逐子图拆解与上下文联系。",
                "subpanels": [],
                "context_connection": "与所在页前后段落直接对应，可点击下方原文切片按钮跳转核对。",
                "insert_after_slice": next(
                    (s["id"] for s in reversed(slices) if f["id"] in (s.get("linked_figures") or [])),
                    next((s["id"] for s in slices if s["page"] >= f["page"]), slices[-1]["id"] if slices else "S01"),
                ),
                "related_slices": [s["id"] for s in slices if f["id"] in (s.get("linked_figures") or [])][:6],
            }
            for f in manifest.get("figures", [])
        },
    }
    (paper_dir / "analysis.json").write_text(
        json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return analysis


def _normalize_figure_notes(
    raw_notes: Any, figures: list[dict[str, Any]], slices: list[dict[str, Any]]
) -> dict[str, Any]:
    """Normalize figure_notes keys to match manifest figures' exact IDs and guarantee valid anchor slices."""
    if not isinstance(raw_notes, dict):
        raw_notes = {}
    valid_ids = {f["id"] for f in figures}
    # Build lookup aliases (e.g. "figure 1", "fig 1", "fig_1", "table 1") -> canonical fid
    alias_map: dict[str, str] = {}
    for f in figures:
        fid = f["id"]
        alias_map[fid.lower()] = fid
        alias_map[fid.lower().replace("-", "_")] = fid
        alias_map[fid.lower().replace("-", " ")] = fid
        alias_map[(f.get("label") or "").lower()] = fid
        m = re.match(r"^(fig|table|scheme|ext-fig)-(.+)$", fid)
        if m:
            kind, num = m.group(1), m.group(2)
            if kind == "fig":
                alias_map[f"figure {num}"] = fid
                alias_map[f"fig. {num}"] = fid
                alias_map[f"fig {num}"] = fid
                alias_map[f"fig{num}"] = fid
            elif kind == "table":
                alias_map[f"table {num}"] = fid
                alias_map[f"tab. {num}"] = fid
                alias_map[f"table{num}"] = fid

    normalized: dict[str, Any] = {}
    for k, val in raw_notes.items():
        if not isinstance(val, dict):
            continue
        k_low = str(k).strip().lower()
        target = alias_map.get(k_low) or (k if k in valid_ids else None)
        if target:
            normalized[target] = val
        elif not valid_ids:
            normalized[k] = val

    # Ensure valid insert_after_slice & related_slices for every present figure note
    slice_id_set = {s["id"] for s in slices}
    for f in figures:
        fid = f["id"]
        if fid not in normalized:
            continue
        note = normalized[fid]
        citing = [s["id"] for s in slices if fid in (s.get("linked_figures") or [])]
        rel = [sid for sid in (note.get("related_slices") or []) if sid in slice_id_set]
        if not rel:
            rel = citing[:6]
        note["related_slices"] = rel
        ins = note.get("insert_after_slice")
        if ins not in slice_id_set:
            if citing:
                note["insert_after_slice"] = citing[0]
            else:
                note["insert_after_slice"] = next(
                    (s["id"] for s in slices if s["page"] >= f["page"]),
                    slices[-1]["id"] if slices else "S01",
                )
    return normalized


def _analyze_missing_figures(
    manifest: dict[str, Any],
    analysis: dict[str, Any],
    progress_cb: Callable[[int, str], None] | None = None,
) -> dict[str, Any]:
    """Dedicated batched LLM pass ensuring EVERY detected Figure & Table receives a rich figure_note."""
    figures = manifest.get("figures", [])
    slices = manifest.get("slices", [])
    if not figures:
        return analysis

    notes = _normalize_figure_notes(analysis.get("figure_notes"), figures, slices)
    missing = [
        f
        for f in figures
        if f["id"] not in notes
        or not (notes[f["id"]].get("plain_summary") and notes[f["id"]].get("how_to_read"))
    ]

    if missing:
        batch_size = 6
        total_b = max(1, (len(missing) + batch_size - 1) // batch_size)
        for bi in range(0, len(missing), batch_size):
            batch = missing[bi : bi + batch_size]
            cur = bi // batch_size + 1
            if progress_cb:
                progress_cb(
                    46 + int((cur / total_b) * 8),
                    f"正在深度解读论文图表与数据表（第 {cur}/{total_b} 批，共 {len(missing)} 张）...",
                )
            items_txt: list[str] = []
            for f in batch:
                fid = f["id"]
                citing = [s for s in slices if fid in (s.get("linked_figures") or [])][:4]
                if not citing:
                    citing = [s for s in slices if abs(s.get("page", 0) - f.get("page", 0)) <= 1][:3]
                ctx_lines = "\n".join(
                    f"  - [{s['id']} | P{s['page']}] {s['text'][:320]}" for s in citing
                )
                items_txt.append(
                    f"### {fid} ({f.get('label')}, P{f.get('page')}, kind={f.get('kind')})\n"
                    f"原始图注/表题：{f.get('caption', '')}\n"
                    f"相关正文段落：\n{ctx_lines or '  （同页上下文）'}"
                )

            fig_prompt = f"""你是一位面向零基础读者的科研论文图表解读专家。
请为下面列出的每一张论文图表/数据表生成深度、通俗、准确的中文解读，严格返回合法 JSON，键为下方给出的精确 ID（如 "{batch[0]['id']}"）：
{{
  "{batch[0]['id']}": {{
    "title_zh": "简洁准确的中文图题/表题",
    "caption_zh": "原始图注或表题的忠实完整中文翻译",
    "plain_summary": "一句话看懂这张图/表的核心结论（50-100字）",
    "how_to_read": "零基础看图/看表指南：坐标轴/列含义、颜色或分组代表什么、最该关注哪个数字或趋势（80-150字）",
    "subpanels": [{{"label": "(a) 子图或关键指标", "detail": "该子图或指标展示了什么、得出什么结论"}}],
    "context_connection": "这张图/表与正文哪些段落直接关联？承接了什么假设、证明了什么结论？",
    "insert_after_slice": "建议插在逐段精读的哪个 slice ID 后面（必须从上方相关段落 ID 中选取）",
    "related_slices": ["S10", "S12"]
  }}
}}

要求：
1. 必须为以下全部 {len(batch)} 张图表生成对应键（不可遗漏任何一张）：{', '.join(f['id'] for f in batch)}。
2. 严禁编造论文中不存在的数值或结论。

待解读图表清单：
{"\n\n".join(items_txt)}
"""
            try:
                raw_f = _call_chat_completion(
                    [{"role": "system", "content": "输出严格有效的 JSON。"}, {"role": "user", "content": fig_prompt}],
                    max_tokens=4096,
                )
                parsed_f = _extract_json_block(raw_f)
                if isinstance(parsed_f, dict):
                    notes.update(_normalize_figure_notes(parsed_f, batch, slices))
            except Exception:
                pass

    # Deterministic safety net for any still-missing figure so UI always shows it cleanly
    for f in figures:
        fid = f["id"]
        if fid not in notes:
            citing = [s["id"] for s in slices if fid in (s.get("linked_figures") or [])]
            notes[fid] = {
                "title_zh": f"{f.get('label', fid)}（第 {f.get('page')} 页）",
                "caption_zh": (f.get("caption") or "")[:360],
                "plain_summary": (f.get("caption") or "")[:240],
                "how_to_read": "点击图片可全屏放大查看细节，并对照下方关联原文段落理解实验结论。",
                "subpanels": [],
                "context_connection": "与正文相关章节对应，可点击下方原文锚点跳转核对。",
                "insert_after_slice": citing[0]
                if citing
                else next(
                    (s["id"] for s in slices if s["page"] >= f["page"]),
                    slices[-1]["id"] if slices else "S01",
                ),
                "related_slices": citing[:6],
            }

    analysis["figure_notes"] = _normalize_figure_notes(notes, figures, slices)

    # Ensure every detected figure is linked in at least one dimension (fallback into results)
    dims = analysis.get("dimensions") or []
    linked_in_dims = {fid for d in dims for fid in (d.get("figure_ids") or [])}
    unlinked = [f["id"] for f in figures if f["id"] not in linked_in_dims]
    if unlinked and dims:
        res_dim = next((d for d in dims if d.get("key") == "results"), dims[-1])
        res_dim["figure_ids"] = list(dict.fromkeys((res_dim.get("figure_ids") or []) + unlinked))

    return analysis


def backfill_figure_notes(
    paper_dir: Path, progress_cb: Callable[[int, str], None] | None = None
) -> dict[str, Any]:
    """Backfill missing LLM figure_notes on an already-analyzed paper without redoing slice translations."""
    manifest = json.loads((paper_dir / "manifest.json").read_text(encoding="utf-8"))
    analysis_path = paper_dir / "analysis.json"
    analysis = (
        json.loads(analysis_path.read_text(encoding="utf-8"))
        if analysis_path.exists()
        else build_structural_fallback(paper_dir)
    )
    analysis = _analyze_missing_figures(manifest, analysis, progress_cb=progress_cb)
    analysis_path.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")
    if progress_cb:
        progress_cb(100, "图表深度解读已补全！")
    return analysis


def _has_real_translation(note: Any) -> bool:
    """Return True iff a slice_note contains a genuine LLM Chinese translation."""
    if not isinstance(note, dict):
        return False
    tz = (note.get("translation_zh") or "").strip()
    if not tz or len(tz) < 4:
        return False
    if "快速结构化切图模式" in tz or "多次重试未成功" in tz:
        return False
    return True


def _chunk_slices_by_budget(
    slices: list[dict[str, Any]], max_slices: int = 5, max_chars: int = 3600
) -> list[list[dict[str, Any]]]:
    """Group slices by BOTH count and total character length so LLM JSON output never truncates."""
    batches: list[list[dict[str, Any]]] = []
    cur: list[dict[str, Any]] = []
    cur_chars = 0
    for s in slices:
        slen = len(s.get("text") or "")
        if cur and (len(cur) >= max_slices or cur_chars + slen > max_chars):
            batches.append(cur)
            cur = []
            cur_chars = 0
        cur.append(s)
        cur_chars += slen
    if cur:
        batches.append(cur)
    return batches


def _normalize_slice_keys(parsed: Any, batch: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Map case/format variants (e.g. `s21`, `slice_21`, `21`) back to exact slice IDs in batch."""
    if not isinstance(parsed, dict):
        return {}
    alias: dict[str, str] = {}
    for s in batch:
        sid = s["id"]
        num = re.sub(r"^S0*", "", sid, flags=re.I)
        alias[sid.lower()] = sid
        alias[f"slice_{sid.lower()}"] = sid
        alias[f"slice-{sid.lower()}"] = sid
        if num:
            alias[f"s{num}"] = sid
            alias[f"slice_{num}"] = sid
            alias[num] = sid

    out: dict[str, dict[str, Any]] = {}
    for k, v in parsed.items():
        if not isinstance(v, dict):
            continue
        target = alias.get(str(k).strip().lower())
        if target:
            out[target] = v
    return out


def _translate_slice_batch_resilient(
    batch: list[dict[str, Any]],
    out_notes: dict[str, Any],
    *,
    is_retry: bool = False,
) -> None:
    """Translate a batch of slices with automatic divide-and-conquer retry until 100% coverage."""
    if not batch:
        return

    ids_csv = ", ".join(s["id"] for s in batch)
    batch_text = "\n\n".join(
        f"[{s['id']} | P{s['page']} | {s['section']}]\n{s['text']}" for s in batch
    )

    if len(batch) == 1 and is_retry:
        s0 = batch[0]
        prompt = f"""请将下面这篇已发表学术论文的单个英文段落客观、准确地翻译为中文，并做简要阅读导读。
严格返回合法 JSON（不要输出其他文字），键必须为 "{s0['id']}"：
{{
  "{s0['id']}": {{
    "heading": "6-14字中文小标题",
    "translation_zh": "完整、忠实、通顺的中文逐句翻译（保留关键数据与术语）",
    "role": "这段在论文中的逻辑作用（40-80字）",
    "plain_explanation": "面向非专业读者的通俗大白话解释（60-120字）",
    "key_takeaways": ["要点1", "要点2"],
    "terms": ["术语1"]
  }}
}}

原文段落（{s0['id']}，第 {s0['page']} 页）：
{s0['text']}
"""
        max_tok = 2400
    else:
        first_id = batch[0]["id"]
        prompt = f"""请对以下已发表学术论文的 {len(batch)} 个英文段落逐段进行准确中文翻译与零基础科普导读。
严格返回合法 JSON，必须包含以下全部 {len(batch)} 个段落键（一个都不能遗漏）：{ids_csv}。
格式示例：
{{
  "{first_id}": {{
    "heading": "给这段起一个 6-14 字的中文小标题",
    "translation_zh": "【忠实中文翻译】将这段英文原文完整、准确、通顺地逐句翻译为中文，不遗漏关键数据、公式符号与实验条件",
    "role": "【写作与逻辑作用】这段话为什么出现在这里？承接了什么、论证了什么？（50-90字）",
    "plain_explanation": "【零基础人话翻译】抛开晦涩术语，用通俗易懂的语言或类比讲透这段话的意思（70-140字）",
    "key_takeaways": ["核心信息点1", "核心信息点2"],
    "terms": ["本段涉及的关键术语1", "术语2"]
  }}
}}

待解读段落：
{batch_text}
"""
        max_tok = 8192

    blocked_by_filter = False
    try:
        raw_s2 = _call_chat_completion(
            [{"role": "system", "content": "你是严谨的学术论文翻译助手，只输出合法 JSON。"}, {"role": "user", "content": prompt}],
            max_tokens=max_tok,
        )
        if "blocked by" in raw_s2.lower() and "filters" in raw_s2.lower():
            blocked_by_filter = True
        else:
            parsed_b = _extract_json_block(raw_s2)
            norm = _normalize_slice_keys(parsed_b, batch)
            for sid, note in norm.items():
                if _has_real_translation(note):
                    out_notes[sid] = note
    except Exception as exc:
        print(f"[PaperLens] Slice batch [{ids_csv}] error: {exc}", flush=True)

    still_missing = [s for s in batch if not _has_real_translation(out_notes.get(s["id"]))]
    if not still_missing:
        return

    if len(still_missing) > 1:
        mid = len(still_missing) // 2
        _translate_slice_batch_resilient(still_missing[:mid], out_notes, is_retry=True)
        _translate_slice_batch_resilient(still_missing[mid:], out_notes, is_retry=True)
        return

    if not is_retry:
        _translate_slice_batch_resilient(still_missing, out_notes, is_retry=True)
        if _has_real_translation(out_notes.get(still_missing[0]["id"])):
            return

    s = still_missing[0]
    reason_msg = (
        "（当前模型因包含病原体/动物实验关键词触发安全过滤，暂未返回译文；可在右上角设置切换其他兼容 API 模型后点击「重新解读」补译此段。）"
        if blocked_by_filter
        else "（该段自动翻译多次重试未成功，请点击右上角或论文页重新补译。）"
    )
    out_notes[s["id"]] = {
        "heading": f"{s['section_label']} · P{s['page']}",
        "translation_zh": reason_msg,
        "role": "正文关键段落。",
        "plain_explanation": s["text"][:220],
        "key_takeaways": [],
        "terms": [],
    }


def backfill_missing_slices(
    paper_dir: Path, progress_cb: Callable[[int, str], None] | None = None
) -> dict[str, Any]:
    """Backfill ONLY slices missing a real Chinese translation in analysis.json."""
    manifest = json.loads((paper_dir / "manifest.json").read_text(encoding="utf-8"))
    analysis_path = paper_dir / "analysis.json"
    analysis = (
        json.loads(analysis_path.read_text(encoding="utf-8"))
        if analysis_path.exists()
        else build_structural_fallback(paper_dir)
    )
    slices = manifest.get("slices", [])
    notes = analysis.setdefault("slice_notes", {})

    missing = [s for s in slices if not _has_real_translation(notes.get(s["id"]))]
    if not missing:
        if progress_cb:
            progress_cb(100, "所有段落均已完成中文翻译！")
        return analysis

    batches = _chunk_slices_by_budget(missing, max_slices=5, max_chars=3600)
    total_b = len(batches)
    for idx, batch in enumerate(batches, start=1):
        if progress_cb:
            pct = int((idx / total_b) * 95)
            progress_cb(pct, f"正在补译缺失段落（第 {idx}/{total_b} 批，共 {len(missing)} 段）...")
        _translate_slice_batch_resilient(batch, notes)
        analysis_path.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")

    if progress_cb:
        progress_cb(100, f"已补齐 {len(missing)} 段缺失的中文翻译！")
    return analysis


def run_llm_deep_analysis(
    paper_dir: Path, progress_cb: Callable[[int, str], None] | None = None
) -> dict[str, Any]:
    """Run full 3-stage LLM deep analysis with 100% figure & resilient budget-batched slice translation coverage."""
    manifest = json.loads((paper_dir / "manifest.json").read_text(encoding="utf-8"))
    slices = manifest.get("slices", [])
    figures = manifest.get("figures", [])

    if progress_cb:
        progress_cb(25, "正在调用大模型提炼六大核心维度、零基础通俗科普与术语词典...")

    header_lines = [f"Title: {manifest.get('title')}", f"Authors: {manifest.get('authors')}"]
    fig_lines = [
        f"[{f['id']} | {f.get('label')} | P{f['page']}] {f['caption'][:420]}"
        for f in figures
    ]
    fig_block = ("=== 全部检测到的图表与表格清单（必须逐一在 figure_notes 和 dimensions.figure_ids 中使用这些精确 ID）===\n" + "\n".join(fig_lines)) if fig_lines else ""

    slice_budget = max(12000, 28000 - len(fig_block) - 500)
    slice_lines: list[str] = []
    cur_len = 0
    for s in slices:
        line = f"[{s['id']} | P{s['page']} | {s['section']}] {s['text'][:520]}"
        if cur_len + len(line) > slice_budget:
            break
        slice_lines.append(line)
        cur_len += len(line)
    full_digest = "\n".join(header_lines + ([fig_block] if fig_block else []) + ["=== 正文段落摘要 ==="] + slice_lines)

    stage1_prompt = f"""你是一位顶级的跨学科科研论文解读专家，特别擅长把艰深的生物/AI/医学/物理论文讲给【完全没有该专业背景】的聪明外行听。
请彻底分析下面这篇论文，并严格返回合法的 JSON（不要附加任何多余文字），格式如下：
{{
  "paper_title_zh": "准确的中文译名",
  "one_sentence_tldr": "一句话讲清这篇论文干了什么、牛在哪里（60-100字）",
  "beginner_hook": "用一句生动的生活化类比，帮零基础读者瞬间建立直觉（80-150字）",
  "workflow_steps": [
    {{"step": "1", "title": "4-8字标题", "desc": "一句话说明这一步做什么"}}
  ],
  "dimensions": [
    {{
      "key": "background", "num": "01", "title": "研究背景", "subtitle": "为什么研究？行业卡点在哪？",
      "summary": "深度剖析（150-250字）", "beginner_analogy": "零基础大白话类比（80-120字）",
      "bullets": ["要点1", "要点2", "要点3"], "slice_ids": ["S01", "S02"], "figure_ids": []
    }},
    {{ "key": "objective", "num": "02", "title": "研究目的", "subtitle": "...", "summary": "...", "beginner_analogy": "...", "bullets": [...], "slice_ids": [...], "figure_ids": [] }},
    {{ "key": "methods", "num": "03", "title": "使用了什么方法？", "subtitle": "...", "summary": "...", "beginner_analogy": "...", "bullets": [...], "slice_ids": [...], "figure_ids": [...] }},
    {{ "key": "validation", "num": "04", "title": "怎么样验证的？", "subtitle": "...", "summary": "...", "beginner_analogy": "...", "bullets": [...], "slice_ids": [...], "figure_ids": [...] }},
    {{ "key": "results", "num": "05", "title": "结果是怎么样？", "subtitle": "...", "summary": "...", "beginner_analogy": "...", "bullets": [...], "slice_ids": [...], "figure_ids": [...] }},
    {{ "key": "innovations", "num": "06", "title": "创新点在哪？", "subtitle": "...", "summary": "...", "beginner_analogy": "...", "bullets": [...], "slice_ids": [...], "figure_ids": [] }}
  ],
  "critical_notes": ["批判性审读/局限性1", "局限性2", "局限性3"],
  "glossary": {{
    "专业术语原文或缩写": {{
      "zh": "中文名",
      "simple": "零基础一句话大白话解释",
      "analogy": "生动类比",
      "in_paper": "在本文中的具体作用"
    }}
  }},
  "figure_notes": {{
    "fig-1": {{
      "title_zh": "图 1 中文标题",
      "caption_zh": "原始图注的忠实中文翻译",
      "plain_summary": "一句话看懂这张图的核心结论",
      "how_to_read": "零基础看图指南：先看哪个子图、横纵坐标和颜色代表什么",
      "subpanels": [{{"label": "(a) 子图名", "detail": "这个子图展示了什么、结论是什么"}}],
      "context_connection": "这张图与正文哪些段落直接关联？它承接了前面的什么假设，又证明了后面的什么结论？",
      "insert_after_slice": "建议插在逐段精读的哪个 slice ID 后面（如 S28）",
      "related_slices": ["S28", "S30"]
    }}
  }},
  "mindmap": {{
    "root": {{"title": "论文核心主题（10-16字）", "subtitle": "一句话副标题"}},
    "branches": [
      {{
        "id": "b-bg", "title": "1. 研究背景与痛点", "color": "amber", "dim_key": "background",
        "children": [
          {{"label": "核心痛点短语", "detail": "简短说明", "target_type": "slice", "target_id": "S02"}}
        ]
      }}
    ]
  }}
}}

要求：
1. glossary 至少提炼 12-18 个最关键的专业术语。
2. slice_ids 与 figure_ids 必须严格使用下面给出的真实 ID（如 S01, fig-1, table-1）。
3. figure_notes 尽量覆盖下面图表清单中的每一张重要图表。
4. 严禁编造论文中不存在的数据。

论文全文摘要与切片：
{full_digest}
"""
    raw_s1 = _call_chat_completion(
        [{"role": "system", "content": "输出严格有效的 JSON。"}, {"role": "user", "content": stage1_prompt}],
        max_tokens=6000,
    )
    analysis = _extract_json_block(raw_s1)
    analysis["mode"] = "llm_deep"
    analysis.setdefault("slice_notes", {})

    # Stage 1.5: Guarantee 100% Figure & Table deep analysis coverage
    analysis = _analyze_missing_figures(manifest, analysis, progress_cb=progress_cb)

    analysis_path = paper_dir / "analysis.json"
    analysis_path.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")

    # Stage 2: Budget-aware batching (max 5 slices / 3600 chars) + divide-and-conquer auto-retry
    batches = _chunk_slices_by_budget(slices, max_slices=5, max_chars=3600)
    total_batches = max(1, len(batches))
    for cur_b, batch in enumerate(batches, start=1):
        if progress_cb:
            pct = 55 + int((cur_b / total_batches) * 43)
            progress_cb(pct, f"正在逐段精读与大白话翻译（第 {cur_b}/{total_batches} 批）...")
        _translate_slice_batch_resilient(batch, analysis["slice_notes"])
        analysis_path.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")

    if progress_cb:
        progress_cb(100, "AI 深度剖析完成！")
    return analysis
