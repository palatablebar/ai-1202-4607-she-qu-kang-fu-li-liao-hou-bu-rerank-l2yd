import hashlib
import math
from typing import Dict, List, Sequence, Tuple

from clinicqueue.session_catalog.contracts import RehabSlotCatalogItem
from clinicqueue.slot_recall.contracts import RehabSlotRecallHit, RehabSlotRelaxationPlan
from clinicqueue.attendance_signals.contracts import RehabSlotResolvedSignal
from clinicqueue.diversity_reranker.contracts import RehabSlotRankedEntry


def cln_score_hit_logit(
    clinic_slot: RehabSlotCatalogItem,
    cln_hit: RehabSlotRecallHit,
    cln_sig: RehabSlotResolvedSignal,
) -> float:
    """统一的重排 logit：RRF 融合分 + 目录基础分 + 履约率 z 分 + 新档冷启扶植。"""
    cln_lg = (cln_hit.cln_rrf * 32.0) + (clinic_slot.cln_base_score * 1.4)
    cln_lg += max(-0.5, min(0.5, cln_sig.cln_zscore * 0.2))
    if clinic_slot.session_is_new:
        cln_lg += 0.35
    return cln_lg


def cln_stable_softmax(cln_logits: Sequence[float], cln_temp: float = 1.0) -> List[float]:
    if not cln_logits:
        return []
    cln_t = max(1e-6, float(cln_temp))
    cln_sc = [float(x) / cln_t for x in cln_logits]
    cln_pk = max(cln_sc)
    cln_ex = [math.exp(x - cln_pk) for x in cln_sc]
    cln_dn = sum(cln_ex)
    if cln_dn <= 0.0:
        return [1.0 / len(cln_logits) for _ in cln_logits]
    return [v / cln_dn for v in cln_ex]


def cln_hamilton_quota(cln_weights: Dict[str, float], cln_slots: int) -> Dict[str, int]:
    if cln_slots <= 0 or not cln_weights:
        return {}
    cln_tw = sum(max(0.0, v) for v in cln_weights.values())
    if cln_tw <= 0.0:
        cln_ks = sorted(cln_weights)
        cln_base = cln_slots // len(cln_ks)
        cln_rem = cln_slots % len(cln_ks)
        return {k: cln_base + (1 if i < cln_rem else 0) for i, k in enumerate(cln_ks)}
    cln_ex = {k: (max(0.0, v) / cln_tw) * cln_slots for k, v in cln_weights.items()}
    cln_fl = {k: int(math.floor(v)) for k, v in cln_ex.items()}
    cln_left = cln_slots - sum(cln_fl.values())
    cln_rems = sorted(cln_ex.keys(), key=lambda k: (-(cln_ex[k] - cln_fl[k]), k))
    for cln_rk in cln_rems[:cln_left]:
        cln_fl[cln_rk] += 1
    return cln_fl


def cln_select_entries(
    cln_hits: Sequence[RehabSlotRecallHit],
    cln_imap: Dict[str, RehabSlotCatalogItem],
    cln_smap: Dict[str, RehabSlotResolvedSignal],
    cln_limit: int,
    cln_temp: float = 1.25,
    cln_ood_th: float = 0.015,
) -> Tuple[List[RehabSlotRankedEntry], Dict[str, int]]:
    cln_sc: List[Tuple[float, RehabSlotCatalogItem, RehabSlotRecallHit, RehabSlotResolvedSignal]] = []
    for cln_hit in cln_hits:
        clinic_slot = cln_imap[cln_hit.slot_id]
        cln_sig = cln_smap[cln_hit.slot_id]
        cln_lg = (cln_hit.cln_rrf * 32.0) + (clinic_slot.cln_base_score * 1.4)
        cln_lg += max(-0.5, min(0.5, cln_sig.cln_zscore * 0.2))
        if clinic_slot.session_is_new:
            cln_lg += 0.35
        cln_sc.append((cln_lg, clinic_slot, cln_hit, cln_sig))

    # 越界低相关（cln_qualified=False）档不进入概率归一化与配额权重；
    # 若调用方未做资格标注（默认全部合格），行为与旧版完全一致。
    cln_qualified_sc = [cln_row for cln_row in cln_sc if cln_row[2].cln_qualified]
    if cln_qualified_sc:
        cln_sc = cln_qualified_sc

    cln_probs = cln_stable_softmax([r[0] for r in cln_sc], cln_temp=cln_temp)
    cln_zw: Dict[str, float] = {}
    for cln_idx, (_, clinic_slot, _, _) in enumerate(cln_sc):
        cln_bk = "cln_new_explore" if ("diversity" == "feedback" and clinic_slot.session_is_new) else clinic_slot.therapist_group
        cln_zw[cln_bk] = cln_zw.get(cln_bk, 0.0) + max(0.1, cln_probs[cln_idx])
    cln_tn = min(cln_limit, len(cln_sc))
    cln_qts = cln_hamilton_quota(cln_zw, cln_tn)

    cln_cands = sorted(
        [(cln_probs[i], cln_sc[i][0], cln_sc[i][1], cln_sc[i][2], cln_sc[i][3]) for i in range(len(cln_sc))],
        key=lambda r: (-r[0], r[2].slot_id),
    )
    cln_chosen: List[RehabSlotRankedEntry] = []
    cln_used_c: Dict[str, int] = {}
    cln_used_id = set()

    for cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig in cln_cands:
        cln_bk = "cln_new_explore" if ("diversity" == "feedback" and clinic_slot.session_is_new) else clinic_slot.therapist_group
        if cln_used_c.get(cln_bk, 0) < cln_qts.get(cln_bk, 1) and len(cln_chosen) < cln_tn:
            cln_used_c[cln_bk] = cln_used_c.get(cln_bk, 0) + 1
            cln_used_id.add(clinic_slot.slot_id)
            cln_chosen.append(
                RehabSlotRankedEntry(
                    slot_id=clinic_slot.slot_id,
                    session_title=clinic_slot.session_title,
                    therapist_group=clinic_slot.therapist_group,
                    cln_score=cln_lg,
                    cln_prob=cln_pr,
                    cln_sig_val=cln_sig.cln_canon_val,
                    cln_sig_src=cln_sig.cln_src_kind,
                    cln_fb_reason=cln_sig.cln_fb_reason,
                    cln_dec_reason="CLN_COLDSTART_QUOTA" if ("diversity" == "feedback" and clinic_slot.session_is_new) else "CLN_DIVERSITY_QUOTA",
                    cln_ood=(cln_hit.cln_rrf < cln_ood_th),
                )
            )
    for cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig in cln_cands:
        if len(cln_chosen) >= cln_tn:
            break
        if clinic_slot.slot_id not in cln_used_id:
            cln_used_id.add(clinic_slot.slot_id)
            cln_chosen.append(
                RehabSlotRankedEntry(
                    slot_id=clinic_slot.slot_id,
                    session_title=clinic_slot.session_title,
                    therapist_group=clinic_slot.therapist_group,
                    cln_score=cln_lg,
                    cln_prob=cln_pr,
                    cln_sig_val=cln_sig.cln_canon_val,
                    cln_sig_src=cln_sig.cln_src_kind,
                    cln_fb_reason=cln_sig.cln_fb_reason,
                    cln_dec_reason="CLN_OVERFLOW_RANKED",
                    cln_ood=(cln_hit.cln_rrf < cln_ood_th),
                )
            )
    return cln_chosen, cln_qts


def cln_select_relaxed_entries(
    cln_hits: Sequence[RehabSlotRecallHit],
    cln_imap: Dict[str, RehabSlotCatalogItem],
    cln_smap: Dict[str, RehabSlotResolvedSignal],
    cln_limit: int,
    cln_plan: RehabSlotRelaxationPlan,
    cln_temp: float = 1.25,
) -> Tuple[List[RehabSlotRankedEntry], Dict[str, int]]:
    """层级放宽排班选择器（本组保序优先，跨组配额补位）。

    与旧选择器的关键差异（对应任务约束）：

    - 温度 softmax 只在**合格空档**集合上归一化：越界低相关档是否出现、
      有多少，都不会改变合格档的 ``calibrated_prob``；
    - Hamilton 组配额权重同样只累计合格档，OOD 组不占配额；
    - 第一阶段先按同尺分数保序录取本组已合格档（本组席位不被跨组配额
      挤占）；第二阶段才在剩余席位内对跨组档做技师分散配额与溢出补位，
      从而“跨组补位保住本组已合格的排位”；
    - 每条结果带 ``relaxation_tier/home_group/scope_reason`` 注记。
    """
    cln_qids = set(cln_plan.cln_qualified_ids)
    cln_home = set(cln_plan.cln_home_ids)
    cln_tier_map = dict(cln_plan.cln_tier_by_id)

    cln_sc: List[Tuple[float, RehabSlotCatalogItem, RehabSlotRecallHit, RehabSlotResolvedSignal]] = []
    for cln_hit in cln_hits:
        if cln_hit.slot_id not in cln_qids or cln_hit.slot_id not in cln_imap:
            continue
        clinic_slot = cln_imap[cln_hit.slot_id]
        cln_sig = cln_smap[cln_hit.slot_id]
        cln_sc.append((cln_score_hit_logit(clinic_slot, cln_hit, cln_sig), clinic_slot, cln_hit, cln_sig))

    if not cln_sc:
        return [], {}

    cln_probs = cln_stable_softmax([r[0] for r in cln_sc], cln_temp=cln_temp)
    cln_prob_by_id = {cln_sc[i][1].slot_id: cln_probs[i] for i in range(len(cln_sc))}
    cln_tn = min(int(cln_limit), len(cln_sc))

    cln_rows = [
        (cln_probs[i], cln_sc[i][0], cln_sc[i][1], cln_sc[i][2], cln_sc[i][3])
        for i in range(len(cln_sc))
    ]
    cln_home_rows = sorted(
        [r for r in cln_rows if r[2].slot_id in cln_home],
        key=lambda r: (-r[0], r[2].slot_id),
    )
    cln_cross_rows = sorted(
        [r for r in cln_rows if r[2].slot_id not in cln_home],
        key=lambda r: (-r[0], r[2].slot_id),
    )

    def _cln_build_entry(
        cln_pr: float,
        cln_lg: float,
        clinic_slot: RehabSlotCatalogItem,
        cln_hit: RehabSlotRecallHit,
        cln_sig: RehabSlotResolvedSignal,
        cln_reason: str,
    ) -> RehabSlotRankedEntry:
        cln_is_home = clinic_slot.slot_id in cln_home
        return RehabSlotRankedEntry(
            slot_id=clinic_slot.slot_id,
            session_title=clinic_slot.session_title,
            therapist_group=clinic_slot.therapist_group,
            cln_score=cln_lg,
            cln_prob=cln_pr,
            cln_sig_val=cln_sig.cln_canon_val,
            cln_sig_src=cln_sig.cln_src_kind,
            cln_fb_reason=cln_sig.cln_fb_reason,
            cln_dec_reason=cln_reason,
            cln_ood=False,
            cln_relax_tier=int(cln_tier_map.get(clinic_slot.slot_id, 0 if cln_is_home else 1)),
            cln_is_home=cln_is_home,
            cln_scope_reason=cln_hit.cln_scope_reason,
        )

    cln_chosen: List[RehabSlotRankedEntry] = []
    cln_used_id = set()
    cln_qts: Dict[str, int] = {}
    cln_cross_reason = "CLN_CROSS_GROUP_RELAX_FILL" if cln_plan.cln_enabled else "CLN_DIVERSITY_QUOTA"

    # 阶段一：本组已合格档按分数保序优先占席（上限为排班总量）。
    for cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig in cln_home_rows:
        if len(cln_chosen) >= cln_tn:
            break
        cln_chosen.append(
            _cln_build_entry(cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig, "CLN_HOME_QUALIFIED_RANK")
        )
        cln_used_id.add(clinic_slot.slot_id)
        cln_qts[clinic_slot.therapist_group] = cln_qts.get(clinic_slot.therapist_group, 0) + 1

    # 阶段二：剩余席位在跨组档之间按概率权重做 Hamilton 分散配额。
    cln_remaining = cln_tn - len(cln_chosen)
    cln_cross_zw: Dict[str, float] = {}
    for cln_pr, _, clinic_slot, _, _ in cln_cross_rows:
        cln_bk = clinic_slot.therapist_group
        cln_cross_zw[cln_bk] = cln_cross_zw.get(cln_bk, 0.0) + max(0.1, cln_pr)
    cln_cross_qts = cln_hamilton_quota(cln_cross_zw, cln_remaining) if cln_remaining > 0 else {}
    for cln_bk, cln_qv in cln_cross_qts.items():
        cln_qts[cln_bk] = cln_qv

    cln_used_c: Dict[str, int] = {}
    for cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig in cln_cross_rows:
        if len(cln_chosen) >= cln_tn:
            break
        cln_bk = clinic_slot.therapist_group
        if cln_used_c.get(cln_bk, 0) < cln_cross_qts.get(cln_bk, 1):
            cln_used_c[cln_bk] = cln_used_c.get(cln_bk, 0) + 1
            cln_used_id.add(clinic_slot.slot_id)
            cln_chosen.append(
                _cln_build_entry(cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig, cln_cross_reason)
            )

    # 配额未填满（如某组候选不足）时，按同尺顺序溢出补位，仍只取合格档。
    for cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig in cln_cross_rows:
        if len(cln_chosen) >= cln_tn:
            break
        if clinic_slot.slot_id not in cln_used_id:
            cln_used_id.add(clinic_slot.slot_id)
            cln_chosen.append(
                _cln_build_entry(cln_pr, cln_lg, clinic_slot, cln_hit, cln_sig, "CLN_OVERFLOW_RANKED")
            )
            cln_qts[clinic_slot.therapist_group] = cln_qts.get(clinic_slot.therapist_group, 0) + 1

    return cln_chosen, cln_qts

