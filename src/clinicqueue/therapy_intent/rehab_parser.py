import re
import unicodedata
from typing import Dict, List, Sequence, Tuple

from clinicqueue.therapy_intent.contracts import (
    RehabSlotOverlapWarning,
    RehabSlotSenseResolution,
    RehabSlotTermRule,
    RehabSlotTokenSpan,
)

_CLN_TOKEN_RE = re.compile(r"[0-9a-zA-Z\u4e00-\u9fff][0-9a-zA-Z\u4e00-\u9fff._/-]*")


def cln_project_nfkc_offsets(session_query: str) -> Tuple[List[Tuple[int, int]], str, List[str]]:
    cln_spans: List[Tuple[int, int]] = []
    cln_chars: List[str] = []
    cln_pos = 0
    cln_len = len(session_query)
    while cln_pos < cln_len:
        cln_end = cln_pos + 1
        while cln_end < cln_len and unicodedata.combining(session_query[cln_end]):
            cln_end += 1
        cln_cluster = session_query[cln_pos:cln_end]
        cln_nfkc = unicodedata.normalize("NFKC", cln_cluster)
        cln_bare = "".join(ch for ch in cln_nfkc if not unicodedata.combining(ch))
        cln_low = cln_bare.lower()
        for cln_ch in cln_low:
            cln_chars.append(cln_ch)
            cln_spans.append((cln_pos, cln_end))
        cln_pos = cln_end
    return cln_spans, "".join(cln_chars), cln_chars


def cln_detect_rule_overlaps(cln_rules: Sequence[RehabSlotTermRule]) -> List[RehabSlotOverlapWarning]:
    cln_grouped: Dict[str, List[RehabSlotTermRule]] = {}
    for cln_rule in cln_rules:
        _, cln_k, _ = cln_project_nfkc_offsets(cln_rule.cln_alias_src)
        cln_grouped.setdefault(cln_k.strip(), []).append(cln_rule)
    cln_warns: List[RehabSlotOverlapWarning] = []
    for cln_src in sorted(cln_grouped):
        cln_ord = sorted(cln_grouped[cln_src], key=lambda r: (r.cln_eff_start, r.cln_eff_end, r.cln_rule_id))
        for cln_i in range(len(cln_ord)):
            cln_l = cln_ord[cln_i]
            for cln_j in range(cln_i + 1, len(cln_ord)):
                cln_r = cln_ord[cln_j]
                if cln_r.cln_eff_start < cln_l.cln_eff_end and cln_l.cln_eff_start < cln_r.cln_eff_end:
                    if cln_l.cln_canon_dst != cln_r.cln_canon_dst:
                        cln_warns.append(
                            RehabSlotOverlapWarning(
                                cln_alias_src=cln_src,
                                cln_first_rule=cln_l.cln_rule_id,
                                cln_second_rule=cln_r.cln_rule_id,
                                cln_ov_start=max(cln_l.cln_eff_start, cln_r.cln_eff_start),
                                cln_ov_end=min(cln_l.cln_eff_end, cln_r.cln_eff_end),
                            )
                        )
    return cln_warns


def cln_build_equivalence_classes(cln_rules: Sequence[RehabSlotTermRule]) -> Dict[str, Tuple[str, ...]]:
    cln_parent: Dict[str, str] = {}

    def cln_find(cln_node: str) -> str:
        while cln_parent[cln_node] != cln_node:
            cln_parent[cln_node] = cln_parent[cln_parent[cln_node]]
            cln_node = cln_parent[cln_node]
        return cln_node

    def cln_unite(cln_a: str, cln_b: str) -> None:
        cln_parent.setdefault(cln_a, cln_a)
        cln_parent.setdefault(cln_b, cln_b)
        cln_ra, cln_rb = cln_find(cln_a), cln_find(cln_b)
        if cln_ra != cln_rb:
            if cln_ra < cln_rb:
                cln_parent[cln_rb] = cln_ra
            else:
                cln_parent[cln_ra] = cln_rb

    for cln_rule in sorted(cln_rules, key=lambda r: r.cln_rule_id):
        _, cln_sn, _ = cln_project_nfkc_offsets(cln_rule.cln_alias_src)
        _, cln_cn, _ = cln_project_nfkc_offsets(cln_rule.cln_canon_dst)
        cln_sc, cln_cc = cln_sn.strip(), cln_cn.strip()
        if cln_sc and cln_cc:
            cln_unite(cln_sc, cln_cc)
            if cln_rule.cln_equiv_grp:
                cln_unite(cln_rule.cln_equiv_grp.lower(), cln_cc)

    cln_buckets: Dict[str, List[str]] = {}
    for cln_node in sorted(cln_parent):
        cln_buckets.setdefault(cln_find(cln_node), []).append(cln_node)
    cln_classes: Dict[str, Tuple[str, ...]] = {}
    for cln_members in cln_buckets.values():
        cln_sorted_m = tuple(sorted(set(cln_members)))
        cln_classes[cln_sorted_m[0]] = cln_sorted_m
    return cln_classes


def cln_active_rule_groups(
    cln_rules: Sequence[RehabSlotTermRule], cln_at: str
) -> Dict[str, List[RehabSlotTermRule]]:
    """按规范化俗称键归集评估时点处于生效窗内的全部规则（保留高低优先级候选）。"""
    cln_groups: Dict[str, List[RehabSlotTermRule]] = {}
    for cln_rule in cln_rules:
        if cln_rule.cln_eff_start <= cln_at < cln_rule.cln_eff_end:
            _, cln_ns, _ = cln_project_nfkc_offsets(cln_rule.cln_alias_src)
            cln_key = cln_ns.strip()
            if cln_key:
                cln_groups.setdefault(cln_key, []).append(cln_rule)
    for cln_key in cln_groups:
        cln_groups[cln_key].sort(key=lambda r: (-r.cln_rule_prio, r.cln_rule_id))
    return cln_groups


def cln_select_best_rules(cln_rules: Sequence[RehabSlotTermRule], cln_at: str) -> Dict[str, RehabSlotTermRule]:
    cln_active = cln_active_rule_groups(cln_rules, cln_at)
    return {cln_key: cln_cands[0] for cln_key, cln_cands in cln_active.items() if cln_cands}


def cln_rule_scope_signatures(cln_rule: RehabSlotTermRule) -> Tuple[str, ...]:
    """由中选释义自身生成召回范围签名：规范名/俗称全串、等价组与 CJK 二元组。

    范围签名只来自优先级胜出的那一条释义，失败释义（如同俗称的低价热敷义）
    的规范词不会进入范围，避免跨科串档。
    """
    cln_sigs: List[str] = []
    cln_seen: set[str] = set()

    def _cln_add(cln_raw: str) -> None:
        _, cln_norm, _ = cln_project_nfkc_offsets(cln_raw)
        cln_key = cln_norm.strip().lower()
        if cln_key and cln_key not in cln_seen:
            cln_seen.add(cln_key)
            cln_sigs.append(cln_key)
        if any("一" <= ch <= "鿿" for ch in cln_key) and len(cln_key) >= 2:
            for cln_bi in range(len(cln_key) - 1):
                cln_bg = cln_key[cln_bi:cln_bi + 2]
                if cln_bg not in cln_seen:
                    cln_seen.add(cln_bg)
                    cln_sigs.append(cln_bg)

    _cln_add(cln_rule.cln_canon_dst)
    _cln_add(cln_rule.cln_alias_src)
    if cln_rule.cln_equiv_grp:
        _cln_add(cln_rule.cln_equiv_grp)
    return tuple(cln_sigs)


def cln_build_sense_resolutions(
    cln_rules: Sequence[RehabSlotTermRule],
    cln_at: str,
    cln_spans: Sequence[RehabSlotTokenSpan],
) -> Tuple[RehabSlotSenseResolution, ...]:
    """对原话中命中的每个俗称做同期规则优先级裁决，并固化原话字符位置。"""
    cln_groups = cln_active_rule_groups(cln_rules, cln_at)
    cln_out: List[RehabSlotSenseResolution] = []
    cln_seen_span: set[Tuple[int, int, str]] = set()
    for cln_sp in cln_spans:
        if not cln_sp.cln_rule_id:
            continue
        cln_key = cln_sp.cln_normalized.strip()
        cln_dedup = (cln_sp.cln_orig_start, cln_sp.cln_orig_end, cln_sp.cln_rule_id)
        if cln_dedup in cln_seen_span:
            continue
        cln_seen_span.add(cln_dedup)
        cln_cands = cln_groups.get(cln_key, [])
        cln_chosen = next((r for r in cln_cands if r.cln_rule_id == cln_sp.cln_rule_id), None)
        if cln_chosen is None:
            cln_chosen = cln_cands[0] if cln_cands else None
        if cln_chosen is None:
            continue
        cln_losers = [r for r in cln_cands if r.cln_rule_id != cln_chosen.cln_rule_id]
        cln_diff = [r for r in cln_losers if r.cln_canon_dst != cln_chosen.cln_canon_dst]
        cln_ov_s = cln_ov_e = ""
        cln_code = "CLN_SINGLE_ACTIVE_SENSE"
        if cln_diff:
            cln_ov_s = max([cln_chosen.cln_eff_start] + [r.cln_eff_start for r in cln_diff])
            cln_ov_e = min([cln_chosen.cln_eff_end] + [r.cln_eff_end for r in cln_diff])
            if cln_ov_s < cln_ov_e:
                cln_code = "CLN_PRIORITY_WIN_CONCURRENT_SENSE"
            else:
                cln_code = "CLN_PRIORITY_WIN_NON_OVERLAPPING_WINDOW"
        elif cln_losers:
            cln_code = "CLN_PRIORITY_WIN_SAME_CANONICAL"
        cln_out.append(
            RehabSlotSenseResolution(
                cln_surface=cln_sp.cln_surface,
                cln_orig_start=cln_sp.cln_orig_start,
                cln_orig_end=cln_sp.cln_orig_end,
                cln_alias_key=cln_key,
                cln_chosen_rule_id=cln_chosen.cln_rule_id,
                cln_chosen_canonical=cln_chosen.cln_canon_dst,
                cln_chosen_priority=cln_chosen.cln_rule_prio,
                cln_dropped_rule_ids=tuple(r.cln_rule_id for r in cln_diff),
                cln_dropped_canonicals=tuple(r.cln_canon_dst for r in cln_diff),
                cln_resolution_code=cln_code,
                cln_window_overlap_start=cln_ov_s,
                cln_window_overlap_end=cln_ov_e,
            )
        )
    return tuple(cln_out)


def _cln_append_terms(cln_exp: List[str], cln_seen: set, cln_text: str) -> None:
    for cln_w in cln_text.split():
        if cln_w and cln_w not in cln_seen:
            cln_seen.add(cln_w)
            cln_exp.append(cln_w)
    if cln_text and cln_text not in cln_seen:
        cln_seen.add(cln_text)
        cln_exp.append(cln_text)


def cln_rewrite_with_spans(
    session_query: str,
    cln_active_map: Dict[str, RehabSlotTermRule],
) -> Tuple[str, str, List[RehabSlotTokenSpan], List[str]]:
    """规范化改写原话并产出字符级跨度。

    规则俗称若作为更长 CJK 片段的子串出现（口述自然包裹，如
    “帮我挂肩周松解空档明天上午”），跨度收缩到俗称自身在原话中的精确
    字符区间；未被俗称覆盖的前后缀按普通片段另记跨度，保证偏移可回溯。
    """
    cln_cspans, cln_norm_txt, _ = cln_project_nfkc_offsets(session_query)
    cln_tok_spans: List[RehabSlotTokenSpan] = []
    cln_parts: List[str] = []
    cln_exp: List[str] = []
    cln_seen: set = set()

    def _cln_emit_plain(cln_a: int, cln_b: int, cln_text: str) -> None:
        if cln_a >= len(cln_cspans) or cln_b - 1 >= len(cln_cspans) or cln_b <= cln_a:
            return
        cln_os = cln_cspans[cln_a][0]
        cln_oe = cln_cspans[cln_b - 1][1]
        cln_surf = session_query[cln_os:cln_oe]
        cln_tok_spans.append(
            RehabSlotTokenSpan(
                cln_surface=cln_surf,
                cln_normalized=cln_text,
                cln_orig_start=cln_os,
                cln_orig_end=cln_oe,
                cln_rewritten=cln_text,
                cln_rule_id="",
            )
        )
        cln_parts.append(cln_text)
        _cln_append_terms(cln_exp, cln_seen, cln_text)

    def _cln_emit_rule(cln_a: int, cln_b: int, cln_key: str, cln_rule: RehabSlotTermRule) -> None:
        if cln_a >= len(cln_cspans) or cln_b - 1 >= len(cln_cspans):
            return
        cln_os = cln_cspans[cln_a][0]
        cln_oe = cln_cspans[cln_b - 1][1]
        cln_surf = session_query[cln_os:cln_oe]
        _, cln_cn, _ = cln_project_nfkc_offsets(cln_rule.cln_canon_dst)
        cln_rw = cln_cn.strip()
        cln_tok_spans.append(
            RehabSlotTokenSpan(
                cln_surface=cln_surf,
                cln_normalized=cln_key,
                cln_orig_start=cln_os,
                cln_orig_end=cln_oe,
                cln_rewritten=cln_rw,
                cln_rule_id=cln_rule.cln_rule_id,
            )
        )
        cln_parts.append(cln_rw)
        for cln_w in cln_rw.split():
            if cln_w and cln_w not in cln_seen:
                cln_seen.add(cln_w)
                cln_exp.append(cln_w)
        if cln_key and cln_key not in cln_seen:
            cln_seen.add(cln_key)
            cln_exp.append(cln_key)

    for cln_m in _CLN_TOKEN_RE.finditer(cln_norm_txt):
        cln_ns, cln_ne = cln_m.start(), cln_m.end()
        if cln_ns >= len(cln_cspans) or cln_ne - 1 >= len(cln_cspans):
            continue
        cln_tn = cln_m.group(0)
        cln_matches: List[Tuple[int, int, str, RehabSlotTermRule]] = []
        cln_exact = cln_active_map.get(cln_tn)
        if cln_exact is not None:
            cln_matches.append((cln_ns, cln_ne, cln_tn, cln_exact))
        else:
            cln_occupied = [False] * max(0, cln_ne - cln_ns)
            for cln_sk in sorted(cln_active_map, key=lambda k: (-len(k), k)):
                if not cln_sk:
                    continue
                cln_cursor = cln_tn.find(cln_sk)
                while cln_cursor != -1:
                    cln_rel_a, cln_rel_b = cln_cursor, cln_cursor + len(cln_sk)
                    if not any(cln_occupied[cln_rel_a:cln_rel_b]):
                        cln_matches.append(
                            (cln_ns + cln_rel_a, cln_ns + cln_rel_b, cln_sk, cln_active_map[cln_sk])
                        )
                        for cln_oi in range(cln_rel_a, cln_rel_b):
                            cln_occupied[cln_oi] = True
                    cln_cursor = cln_tn.find(cln_sk, cln_cursor + 1)
            cln_matches.sort(key=lambda x: (x[0], -(x[1] - x[0])))

        if not cln_matches:
            _cln_emit_plain(cln_ns, cln_ne, cln_tn)
            continue

        cln_cursor = cln_ns
        for cln_a, cln_b, cln_sk, cln_rule in cln_matches:
            if cln_a > cln_cursor:
                cln_frag = cln_norm_txt[cln_cursor:cln_a].strip()
                if cln_frag:
                    _cln_emit_plain(cln_cursor, cln_a, cln_norm_txt[cln_cursor:cln_a])
            _cln_emit_rule(cln_a, cln_b, cln_sk, cln_rule)
            cln_cursor = cln_b
        if cln_cursor < cln_ne:
            cln_tail = cln_norm_txt[cln_cursor:cln_ne].strip()
            if cln_tail:
                _cln_emit_plain(cln_cursor, cln_ne, cln_norm_txt[cln_cursor:cln_ne])

    return cln_norm_txt, " ".join(cln_parts), cln_tok_spans, cln_exp


def cln_merge_dialog_context(cln_cur_terms: List[str], cln_history: List[str]) -> Tuple[str, ...]:
    cln_extra: List[str] = []
    for cln_hint in cln_history[:2]:
        cln_clean = cln_hint.strip()
        if cln_clean and cln_clean not in cln_cur_terms:
            cln_extra.append(cln_clean)
    return tuple(cln_extra)

