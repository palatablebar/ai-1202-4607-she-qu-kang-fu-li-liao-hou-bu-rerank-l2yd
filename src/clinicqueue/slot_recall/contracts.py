from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


@dataclass(frozen=True)
class RehabSlotRecallHit:
    slot_id: str
    cln_bm25: float
    cln_sec_raw: float
    cln_rrf: float
    cln_ips: float
    cln_matched: Tuple[str, ...]
    cln_ch_note: str
    cln_tier: int = 0
    cln_qualified: bool = True
    cln_scope_reason: str = ""

    def serialize_cln_hit(self) -> Dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "bm25_raw": round(self.cln_bm25, 6),
            "secondary_raw": round(self.cln_sec_raw, 6),
            "rrf_score": round(self.cln_rrf, 6),
            "ips_weight": round(self.cln_ips, 6),
            "matched_terms": list(self.cln_matched),
            "channel_note": self.cln_ch_note,
            "relaxation_tier": self.cln_tier,
            "qualified": self.cln_qualified,
            "scope_reason": self.cln_scope_reason,
        }


@dataclass(frozen=True)
class RehabSlotRecallResult:
    cln_status: str
    cln_tier_used: int
    cln_trace: Tuple[str, ...] = field(default_factory=tuple)
    cln_hits: Tuple[RehabSlotRecallHit, ...] = field(default_factory=tuple)

    def serialize_cln_recall(self) -> Dict[str, Any]:
        return {
            "status_code": self.cln_status,
            "relaxation_tier": self.cln_tier_used,
            "relaxation_trace": list(self.cln_trace),
            "hits": [h.serialize_cln_hit() for h in self.cln_hits],
        }


@dataclass(frozen=True)
class RehabSlotRelaxationStep:
    """单层放宽边界的评估结果（L0 本组 / L1 同释义同项目跨组 / L2 全目录观测）。"""

    cln_level: int
    cln_code: str
    cln_label: str
    cln_boundary: str
    cln_qualified_count: int
    cln_slot_ids: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_cln_step(self) -> Dict[str, Any]:
        return {
            "level": self.cln_level,
            "code": self.cln_code,
            "label": self.cln_label,
            "boundary": self.cln_boundary,
            "qualified_count": self.cln_qualified_count,
            "slot_ids": list(self.cln_slot_ids),
        }


@dataclass(frozen=True)
class RehabSlotOodExclusion:
    """越界低相关空档：不占配额、不参与合格档概率归一化。"""

    cln_slot_id: str
    cln_reason_code: str
    cln_rrf_score: float
    cln_detail: str = ""

    def serialize_cln_ood(self) -> Dict[str, Any]:
        return {
            "slot_id": self.cln_slot_id,
            "reason_code": self.cln_reason_code,
            "rrf_score": round(self.cln_rrf_score, 6),
            "detail": self.cln_detail,
        }


@dataclass(frozen=True)
class RehabSlotRelaxationPlan:
    """层级化跨组放宽规划：记录每一层边界、本组/跨组合格排位与越界隔离清单。"""

    cln_zone: str = ""
    cln_enabled: bool = False
    cln_level_used: int = 0
    cln_level_code: str = "CLN_RELAX_HOME_GROUP"
    cln_level_label: str = ""
    cln_steps: Tuple[RehabSlotRelaxationStep, ...] = field(default_factory=tuple)
    cln_home_ids: Tuple[str, ...] = field(default_factory=tuple)
    cln_qualified_ids: Tuple[str, ...] = field(default_factory=tuple)
    cln_scope_ids: Tuple[str, ...] = field(default_factory=tuple)
    cln_ood: Tuple[RehabSlotOodExclusion, ...] = field(default_factory=tuple)
    cln_tier_by_id: Dict[str, int] = field(default_factory=dict)
    cln_trace: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_cln_relaxation(self) -> Dict[str, Any]:
        return {
            "enabled": self.cln_enabled,
            "home_zone": self.cln_zone,
            "level_used": self.cln_level_used,
            "level_code": self.cln_level_code,
            "level_label": self.cln_level_label,
            "ladder": [s.serialize_cln_step() for s in self.cln_steps],
            "home_qualified_ids": list(self.cln_home_ids),
            "qualified_ids": list(self.cln_qualified_ids),
            "scope_ids": list(self.cln_scope_ids),
            "ood_excluded": [o.serialize_cln_ood() for o in self.cln_ood],
            "tier_by_slot": dict(self.cln_tier_by_id),
            "trace": list(self.cln_trace),
        }
