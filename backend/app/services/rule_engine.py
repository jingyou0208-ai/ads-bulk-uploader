"""
Rule engine: evaluate ads/adsets against configurable threshold rules.

Rules are stored in memory.
Each rule supports:

  id                  str          — unique rule identifier
  name                str          — human-readable label
  entity_type         str          — "ad" | "adset" | "campaign"
  metric              str          — key in the entity dict (e.g. "cpc", "cost_per_msg")
  operator            str          — "gt" | "lt" | "gte" | "lte" | "eq"
  threshold           float        — comparison value
  action              str          — "pause"
  enabled             bool
  consecutive_checks  int          — must trigger N checks in a row before acting
  name_filter         str | None   — only apply to entities whose name contains this (case-insensitive)
  name_exclude        str | None   — skip entities whose name contains this (case-insensitive)
  secondary           dict | None  — additional condition that must ALSO be true:
                                     {"metric": str, "operator": str, "threshold": float}

"cost_per_msg" is a virtual metric injected by the scheduler before evaluation.
It equals cost_per_action["onsite_conversion.messaging_conversation_started_7d"].
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

_DEFAULT_RULES: list[dict] = [
    # ── Generic rules ──────────────────────────────────────────────────────────
    {
        "id": "rule_cpc_high",
        "name": "High CPC",
        "entity_type": "ad",
        "metric": "cpc",
        "operator": "gt",
        "threshold": 10.0,
        "action": "pause",
        "enabled": True,
        "consecutive_checks": 1,
        "name_exclude": "O2O",     # O2O ads use cost-per-message rules only
    },
    {
        "id": "rule_ctr_low",
        "name": "Low CTR",
        "entity_type": "ad",
        "metric": "ctr",
        "operator": "lt",
        "threshold": 0.3,
        "action": "pause",
        "enabled": True,
        "consecutive_checks": 2,
        "name_exclude": "O2O",     # O2O ads use cost-per-message rules only
    },
    {
        "id": "rule_zero_roas",
        "name": "Spend with zero ROAS",
        "entity_type": "adset",
        "metric": "spend",
        "operator": "gt",
        "threshold": 50.0,
        "action": "pause",
        "enabled": True,
        "consecutive_checks": 1,
        "name_exclude": "O2O",     # O2O adsets use cost-per-message rules instead
        # secondary condition checked in evaluate(): roas == 0
    },

]
# Note: ads with "O2O" in the name are fully excluded from all automation rules.
# They are managed manually only.

_OPS = {
    "gt":  lambda v, t: v > t,
    "lt":  lambda v, t: v < t,
    "gte": lambda v, t: v >= t,
    "lte": lambda v, t: v <= t,
    "eq":  lambda v, t: v == t,
}


@dataclass
class RuleEngine:
    _rules: list[dict] = field(default_factory=lambda: list(_DEFAULT_RULES))
    # {rule_id: {entity_id: strike_count}}
    _strikes: dict[str, dict[str, int]] = field(default_factory=dict)

    # ── Rule management ───────────────────────────────────────────────────────

    def get_rules(self) -> list[dict]:
        return [r.copy() for r in self._rules]

    def add_rule(self, rule: dict) -> str:
        rule = rule.copy()
        if "id" not in rule:
            rule["id"] = f"rule_{uuid.uuid4().hex[:8]}"
        rule.setdefault("enabled", True)
        rule.setdefault("consecutive_checks", 1)
        self._rules.append(rule)
        logger.info("Rule added: %s", rule["id"])
        return rule["id"]

    def toggle_rule(self, rule_id: str, enabled: bool) -> bool:
        for r in self._rules:
            if r["id"] == rule_id:
                r["enabled"] = enabled
                return True
        return False

    # ── Evaluation ────────────────────────────────────────────────────────────

    def evaluate(self, entities: list[dict], entity_type: str) -> list[dict]:
        """
        Check entities against rules of the matching entity_type.
        Returns a list of triggered actions:
          {"rule": rule_dict, "entity": entity_dict}
        """
        triggered = []
        rules = [r for r in self._rules if r["enabled"] and r["entity_type"] == entity_type]

        for entity in entities:
            if entity.get("effective_status") != "ACTIVE":
                continue

            entity_name = entity.get("name", "").lower()

            for rule in rules:
                # ── Name filters ──────────────────────────────────────────────
                nf = rule.get("name_filter")
                if nf and nf.lower() not in entity_name:
                    continue   # rule only applies to matching names

                ne = rule.get("name_exclude")
                if ne and ne.lower() in entity_name:
                    continue   # this entity is explicitly excluded

                # ── Primary metric check ──────────────────────────────────────
                metric_value = entity.get(rule["metric"], 0.0)

                # Skip if metric is 0 — no data yet (except spend)
                if metric_value == 0.0 and rule["metric"] != "spend":
                    continue

                op = _OPS.get(rule["operator"])
                if op is None:
                    continue

                fires = op(metric_value, rule["threshold"])

                # Legacy special case: zero ROAS spend rule requires roas == 0
                if rule["id"] == "rule_zero_roas":
                    fires = fires and entity.get("roas", 0.0) == 0.0

                # ── Secondary condition ───────────────────────────────────────
                secondary = rule.get("secondary")
                if fires and secondary:
                    sec_metric = secondary["metric"]
                    sec_val = entity.get(sec_metric, 0.0)
                    sec_op = _OPS.get(secondary["operator"])
                    if sec_op:
                        fires = fires and sec_op(sec_val, secondary["threshold"])

                # ── Strike counter ────────────────────────────────────────────
                entity_id = entity["id"]
                counter_key = rule["id"]
                self._strikes.setdefault(counter_key, {})

                if fires:
                    self._strikes[counter_key][entity_id] = (
                        self._strikes[counter_key].get(entity_id, 0) + 1
                    )
                    if self._strikes[counter_key][entity_id] >= rule["consecutive_checks"]:
                        triggered.append({"rule": rule, "entity": entity})
                        self._strikes[counter_key][entity_id] = 0  # reset after action
                        logger.info(
                            "Rule '%s' triggered on %s %s (metric=%s, value=%.4f)",
                            rule["name"], entity_type, entity_id,
                            rule["metric"], metric_value,
                        )
                else:
                    # Reset strike counter when condition no longer holds
                    self._strikes[counter_key].pop(entity_id, None)

        return triggered


# Module-level singleton
rule_engine = RuleEngine()
