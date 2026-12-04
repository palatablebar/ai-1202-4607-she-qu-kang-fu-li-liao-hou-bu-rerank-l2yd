"""理疗候补排班的层级化跨组放宽规划。

业务规则（对应候补入口的口述诉求排班）：

1. ``L0 本组``：仅取排号员所属 ``therapist_group`` 的合格空档；
2. 本组合格档不足时逐级放宽到 ``L1 同释义同项目跨组``——跨技师组但必须落在
   原话中选（高优先级）俗称释义的范围签名内，避免“跨得太宽排进别科”；
3. 超出放宽边界或相关性不足的空档标记为越界低相关（OOD）：不进配额权重、
   不参与合格档温度概率归一化，只在 ``ood_excluded`` 留痕；
4. 跨组补位按“本组已合格排位优先且保序、跨组档按同尺排序补位”组装排班，
   每层每档都在结果中注明 ``relaxation_tier`` / ``home_group``，排班表顶层
   注明实际使用的放宽层级。

本模块只做纯规划与序列化，不访问数据库，便于单元测试与复用。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, Sequence, Tuple

from clinicqueue.session_catalog.contracts import RehabSlotCatalogItem
from clinicqueue.slot_recall.contracts import (
    RehabSlotOodExclusion,
    RehabSlotRecallHit,
    RehabSlotRelaxationPlan,
    RehabSlotRelaxationStep,
)
from clinicqueue.therapy_intent.contracts import RehabSlotParsedQuery

CLN_LEVEL_HOME = 0
CLN_LEVEL_SCOPE = 1
CLN_LEVEL_OPEN_OBSERVE = 2

CLN_CODE_HOME = "CLN_RELAX_HOME_GROUP"
CLN_CODE_SCOPE = "CLN_RELAX_SAME_SPECIALTY"
CLN_CODE_GLOBAL = "CLN_RELAX_GLOBAL_QUALIFIED"
CLN_CODE_OPEN = "CLN_RELAX_OPEN_QUALIFIED"

CLN_LABEL_HOME = "L0 仅本组空档（未触发跨组放宽）"
CLN_LABEL_SCOPE = "L1 同释义同项目跨组补位（守住高优先级释义范围，不进别科）"
CLN_LABEL_GLOBAL = "L0 全局合格候选（入口未指定本组 therapist_group）"
CLN_LABEL_OPEN = "L2 全目录合格候选（观测层，越界低相关档不自动入排）"

CLN_OOD_SCOPE_MISMATCH = "CLN_OOD_SCOPE_MISMATCH"
CLN_OOD_LOW_RELEVANCE = "CLN_OOD_LOW_RELEVANCE"
CLN_SCOPE_CANONICAL = "CLN_SCOPE_CANONICAL_MATCH"
CLN_SCOPE_BIGRAM = "CLN_SCOPE_BIGRAM_MATCH"
CLN_RELEVANCE_FLOOR = "CLN_RELEVANCE_FLOOR_PASS"


def cln_slot_blob(clinic_slot: RehabSlotCatalogItem) -> str:
    """与召回通道一致的可检索文档串（标题/编码/标签/meta.passage）。"""
    return (
        f"{clinic_slot.session_title} {clinic_slot.session_code} "
        f"{' '.join(clinic_slot.cln_tags)} {clinic_slot.cln_meta.get('passage', '')}"
    ).lower()


def cln_match_scope(
    clinic_slot: RehabSlotCatalogItem,
    cln_scope_signatures: Sequence[str],
) -> Tuple[bool, str]:
    """判定空档是否落在中选释义的业务范围内。

    全串（规范名/俗称/等价组）命中为强匹配；否则要求至少两个 CJK 二元组
    同时命中，避免单个通用字造成的伪相关。
    """
    cln_blob = cln_slot_blob(clinic_slot)
    cln_bigrams_hit = set()
    for cln_sig in cln_scope_signatures:
        cln_key = str(cln_sig).strip().lower()
        if not cln_key:
            continue
        if len(cln_key) >= 4 and cln_key in cln_blob:
            return True, CLN_SCOPE_CANONICAL
        if len(cln_key) == 2 and cln_key in cln_blob:
            cln_bigrams_hit.add(cln_key)
    if len(cln_bigrams_hit) >= 2:
        return True, CLN_SCOPE_BIGRAM
    return False, CLN_OOD_SCOPE_MISMATCH


def cln_prepare_relaxation(
    cln_hits: Sequence[RehabSlotRecallHit],
    cln_imap: Dict[str, RehabSlotCatalogItem],
    cln_parsed: RehabSlotParsedQuery,
    cln_zone: str,
    cln_limit: int,
    cln_relevance_floor: float = 0.015,
) -> Tuple[RehabSlotRelaxationPlan, Tuple[RehabSlotRecallHit, ...]]:
    """对统一尺度召回命中做合格/越界裁决并生成分层放宽规划。

    返回规划与带 ``cln_qualified/cln_scope_reason`` 标注的命中元组。
    """
    cln_signatures = tuple(cln_parsed.cln_scope_terms)
    cln_annotated: list[RehabSlotRecallHit] = []
    cln_ood: list[RehabSlotOodExclusion] = []
    cln_qualified_ids: list[str] = []
    cln_scope_ids: list[str] = []

    for cln_hit in cln_hits:
        cln_slot = cln_imap.get(cln_hit.slot_id)
        if cln_slot is None:
            continue
        if cln_signatures:
            cln_in_scope, cln_reason = cln_match_scope(cln_slot, cln_signatures)
            cln_qualified = bool(cln_in_scope)
        else:
            cln_in_scope = bool(cln_hit.cln_rrf >= cln_relevance_floor)
            cln_reason = CLN_RELEVANCE_FLOOR if cln_in_scope else CLN_OOD_LOW_RELEVANCE
            cln_qualified = cln_in_scope
        cln_annotated.append(
            replace(
                cln_hit,
                cln_qualified=cln_qualified,
                cln_scope_reason=cln_reason,
            )
        )
        if cln_qualified:
            cln_qualified_ids.append(cln_hit.slot_id)
        if cln_in_scope:
            cln_scope_ids.append(cln_hit.slot_id)
        else:
            cln_ood.append(
                RehabSlotOodExclusion(
                    cln_slot_id=cln_hit.slot_id,
                    cln_reason_code=CLN_OOD_SCOPE_MISMATCH if cln_signatures else CLN_OOD_LOW_RELEVANCE,
                    cln_rrf_score=float(cln_hit.cln_rrf),
                    cln_detail=cln_reason,
                )
            )

    cln_scope_set = set(cln_scope_ids)
    cln_trace: list[str] = []

    if not cln_zone:
        cln_tier_by_id = {sid: CLN_LEVEL_HOME for sid in cln_qualified_ids}
        cln_steps = (
            RehabSlotRelaxationStep(
                cln_level=CLN_LEVEL_HOME,
                cln_code=CLN_CODE_GLOBAL,
                cln_label=CLN_LABEL_GLOBAL,
                cln_boundary="global:qualified_visible",
                cln_qualified_count=len(cln_qualified_ids),
                cln_slot_ids=tuple(cln_qualified_ids),
            ),
        )
        cln_trace.append(f"cln:relax_global_qualified={len(cln_qualified_ids)}")
        cln_trace.append(f"cln:ood_excluded_count={len(cln_ood)}")
        for cln_ood_item in cln_ood:
            cln_trace.append(f"cln:ood_excluded:{cln_ood_item.cln_slot_id}:{cln_ood_item.cln_reason_code}")
        cln_plan = RehabSlotRelaxationPlan(
            cln_zone="",
            cln_enabled=False,
            cln_level_used=CLN_LEVEL_HOME,
            cln_level_code=CLN_CODE_GLOBAL,
            cln_level_label=CLN_LABEL_GLOBAL,
            cln_steps=cln_steps,
            cln_home_ids=(),
            cln_qualified_ids=tuple(cln_qualified_ids),
            cln_scope_ids=tuple(cln_scope_ids),
            cln_ood=tuple(cln_ood),
            cln_tier_by_id=cln_tier_by_id,
            cln_trace=tuple(cln_trace),
        )
        return cln_plan, tuple(cln_annotated)

    cln_home_ids = [
        sid for sid in cln_qualified_ids if cln_imap[sid].therapist_group == cln_zone
    ]
    cln_l1_ids = [sid for sid in cln_qualified_ids if sid in cln_scope_set]
    cln_l2_ids = list(cln_qualified_ids)

    cln_steps = (
        RehabSlotRelaxationStep(
            cln_level=CLN_LEVEL_HOME,
            cln_code=CLN_CODE_HOME,
            cln_label=CLN_LABEL_HOME,
            cln_boundary=f"therapist_group=={cln_zone}",
            cln_qualified_count=len(cln_home_ids),
            cln_slot_ids=tuple(cln_home_ids),
        ),
        RehabSlotRelaxationStep(
            cln_level=CLN_LEVEL_SCOPE,
            cln_code=CLN_CODE_SCOPE,
            cln_label=CLN_LABEL_SCOPE,
            cln_boundary="winning_sense_scope:same_therapy_line_cross_group",
            cln_qualified_count=len(cln_l1_ids),
            cln_slot_ids=tuple(cln_l1_ids),
        ),
        RehabSlotRelaxationStep(
            cln_level=CLN_LEVEL_OPEN_OBSERVE,
            cln_code=CLN_CODE_OPEN,
            cln_label=CLN_LABEL_OPEN,
            cln_boundary="all_qualified_visible (observation only; OOD never quota)",
            cln_qualified_count=len(cln_l2_ids),
            cln_slot_ids=tuple(cln_l2_ids),
        ),
    )

    cln_tier_by_id: Dict[str, int] = {}
    for sid in cln_qualified_ids:
        if cln_imap[sid].therapist_group == cln_zone:
            cln_tier_by_id[sid] = CLN_LEVEL_HOME
        elif sid in cln_scope_set:
            cln_tier_by_id[sid] = CLN_LEVEL_SCOPE
        else:
            cln_tier_by_id[sid] = CLN_LEVEL_OPEN_OBSERVE

    cln_trace.append(f"cln:relax_l0_home_qualified={len(cln_home_ids)} need={int(cln_limit)}")
    cln_trace.append(f"cln:relax_l1_same_scope_qualified={len(cln_l1_ids)}")
    cln_trace.append(f"cln:relax_l2_all_qualified={len(cln_l2_ids)} (observation)")
    for cln_ood_item in cln_ood:
        cln_trace.append(f"cln:ood_excluded:{cln_ood_item.cln_slot_id}:{cln_ood_item.cln_reason_code}")

    cln_plan = RehabSlotRelaxationPlan(
        cln_zone=cln_zone,
        cln_enabled=True,
        cln_level_used=CLN_LEVEL_HOME if len(cln_home_ids) >= max(1, int(cln_limit)) else CLN_LEVEL_SCOPE,
        cln_level_code=CLN_CODE_HOME,
        cln_level_label=CLN_LABEL_HOME,
        cln_steps=cln_steps,
        cln_home_ids=tuple(cln_home_ids),
        cln_qualified_ids=tuple(cln_qualified_ids),
        cln_scope_ids=tuple(cln_l1_ids),
        cln_ood=tuple(cln_ood),
        cln_tier_by_id=cln_tier_by_id,
        cln_trace=tuple(cln_trace),
    )
    return cln_plan, tuple(cln_annotated)


def cln_render_relaxation_payload(
    cln_plan: RehabSlotRelaxationPlan,
    cln_entries: Sequence[Any],
) -> Dict[str, object]:
    """结合最终入排条目，渲染排班表所需的放宽层级注记。

    实际使用层级取入排条目里的最高 ``relaxation_tier``：本组档恒为 L0，
    只有真正补进来的跨组档才把排班表标注升级到 L1/L2。
    """
    cln_tiers = [int(getattr(e, "cln_relax_tier", 0)) for e in cln_entries]
    if cln_tiers:
        cln_applied = max(cln_tiers)
    elif cln_plan.cln_enabled:
        # 合格集为空（例如词典换义后原俗称范围已无合格档）：按规划到达的边界层注记。
        cln_applied = int(cln_plan.cln_level_used)
    else:
        cln_applied = CLN_LEVEL_HOME
    cln_home_ranked = [e.slot_id for e in cln_entries if bool(getattr(e, "cln_is_home", False))]
    cln_cross_fill = [e.slot_id for e in cln_entries if not bool(getattr(e, "cln_is_home", False))]

    if not cln_plan.cln_enabled:
        cln_code, cln_label = CLN_CODE_GLOBAL, CLN_LABEL_GLOBAL
        cln_applied = CLN_LEVEL_HOME
    elif cln_applied >= CLN_LEVEL_OPEN_OBSERVE:
        cln_code, cln_label = CLN_CODE_OPEN, CLN_LABEL_OPEN
    elif cln_applied == CLN_LEVEL_SCOPE:
        cln_code, cln_label = CLN_CODE_SCOPE, CLN_LABEL_SCOPE
    else:
        cln_code, cln_label = CLN_CODE_HOME, CLN_LABEL_HOME

    return {
        "enabled": cln_plan.cln_enabled,
        "mode": "auto",
        "home_zone": cln_plan.cln_zone,
        "level_used": cln_applied,
        "level_code": cln_code,
        "level_label": cln_label,
        "relaxation_applied": bool(cln_cross_fill),
        "ladder": [s.serialize_cln_step() for s in cln_plan.cln_steps],
        "home_qualified_ids": list(cln_plan.cln_home_ids),
        "home_ranked_ids": cln_home_ranked,
        "cross_fill_ids": cln_cross_fill,
        "qualified_ids": list(cln_plan.cln_qualified_ids),
        "scope_ids": list(cln_plan.cln_scope_ids),
        "ood_excluded": [o.serialize_cln_ood() for o in cln_plan.cln_ood],
        "trace": list(cln_plan.cln_trace),
    }


def cln_legacy_relaxation_payload(cln_zone: str, cln_trace: Sequence[str], cln_tier_used: int) -> Dict[str, object]:
    """relaxation=off 时的退化注记，保持旧版本组硬过滤行为可观测。"""
    return {
        "enabled": False,
        "mode": "off",
        "home_zone": cln_zone,
        "level_used": int(cln_tier_used),
        "level_code": "CLN_RELAXATION_DISABLED",
        "level_label": "放宽已关闭：沿用入口分区硬过滤（守组模式）",
        "relaxation_applied": False,
        "ladder": [],
        "home_qualified_ids": [],
        "home_ranked_ids": [],
        "cross_fill_ids": [],
        "qualified_ids": [],
        "scope_ids": [],
        "ood_excluded": [],
        "trace": list(cln_trace),
    }
