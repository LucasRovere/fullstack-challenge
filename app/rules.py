"""Approval thresholds and roles, loaded from app/rules.json (versioned; quotes store the version used)."""
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Optional

RULES_PATH = Path(__file__).resolve().parent / "rules.json"


@dataclass(frozen=True)
class Rules:
    version: str
    vp_discount_over_pct: Decimal  # effective discount strictly above -> VP
    manager_discount_over_pct: Decimal  # effective discount strictly above -> regional manager
    manager_net_total_at_least: Decimal  # net total at or above -> regional manager
    vp_role: str
    manager_role: str
    specialist_role: str


def load_rules(path: Optional[Path] = None) -> Rules:
    data = json.loads(Path(path or RULES_PATH).read_text())
    return Rules(
        version=data["version"],
        vp_discount_over_pct=Decimal(data["vp_sales"]["discount_over_pct"]),
        manager_discount_over_pct=Decimal(data["regional_manager"]["discount_over_pct"]),
        manager_net_total_at_least=Decimal(data["regional_manager"]["net_total_at_least"]),
        vp_role=data["vp_sales"]["role"],
        manager_role=data["regional_manager"]["role"],
        specialist_role=data["specialist"]["role"],
    )
