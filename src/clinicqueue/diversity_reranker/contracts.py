from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from clinicqueue.slot_recall.contracts import RehabSlotRelaxationPlan


@dataclass(frozen=True)
class RehabSlotRankedEntry:
    slot_id: str
    session_title: str
    therapist_group: str
    cln_score: float
    cln_prob: float
    cln_sig_val: float
    cln_sig_src: str
    cln_fb_reason: str
    cln_dec_reason: str
    cln_ood: bool = False
    cln_exp_arm: str = ""
    cln_quote: str = ""
    cln_qstart: int = -1
    cln_qend: int = -1
    cln_members: Tuple[str, ...] = field(default_factory=tuple)
    cln_relax_tier: int = 0
    cln_is_home: bool = False
    cln_scope_reason: str = ""

    def serialize_cln_entry(self) -> Dict[str, Any]:
        cln_out: Dict[str, Any] = {
            "slot_id": self.slot_id,
            "title": self.session_title,
            "therapist_group": self.therapist_group,
            "final_score": round(self.cln_score, 6),
            "calibrated_prob": round(self.cln_prob, 6),
            "signal": {
                "value": round(self.cln_sig_val, 6),
                "unit": "ratio",
                "source": self.cln_sig_src,
                "fallback_reason": self.cln_fb_reason,
            },
            "decision_reason": self.cln_dec_reason,
            "ood_rejected": self.cln_ood,
            "relaxation_tier": self.cln_relax_tier,
            "home_group": self.cln_is_home,
            "scope_reason": self.cln_scope_reason,
        }
        if self.cln_exp_arm:
            cln_out["assigned_arm"] = self.cln_exp_arm
        if self.cln_quote:
            cln_out["citation"] = {
                "quote": self.cln_quote,
                "start": self.cln_qstart,
                "end": self.cln_qend,
            }
        if self.cln_members:
            cln_out["cluster_members"] = list(self.cln_members)
        return cln_out


@dataclass(frozen=True)
class RehabSlotRankingPlan:
    cln_outcome_code: str
    cln_entries: Tuple[RehabSlotRankedEntry, ...] = field(default_factory=tuple)
    cln_quotas: Dict[str, int] = field(default_factory=dict)
    cln_exp_arm: str = ""
    cln_tripped: bool = False
    cln_trip_msg: str = ""
    cln_answer: str = ""
    cln_relaxation: Optional[RehabSlotRelaxationPlan] = None

    def serialize_cln_plan(self) -> Dict[str, Any]:
        return {
            "outcome_code": self.cln_outcome_code,
            "ranked_sessions": [e.serialize_cln_entry() for e in self.cln_entries],
            "quota_allocation": dict(self.cln_quotas),
            "experiment_arm": self.cln_exp_arm,
            "breaker_tripped": self.cln_tripped,
            "breaker_reason": self.cln_trip_msg,
            "grounded_answer": self.cln_answer,
            "relaxation": self.cln_relaxation.serialize_cln_relaxation() if self.cln_relaxation is not None else None,
        }
