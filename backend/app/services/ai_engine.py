"""
AI engine — Claude-powered analysis and Q&A for the Meta Ads agent.

Design:
  • AsyncAnthropic client using CLAUDE_API_KEY
  • System prompt cached with cache_control so repeated calls don't re-tokenise it
  • analyze()  — forces structured output via tool_use (submit_recommendations tool)
  • ask()      — free-form Q&A streamed to avoid HTTP timeouts
  • pending{}  — in-memory store for recommendations awaiting Telegram approve/reject
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

import anthropic
import redis

from app.config import settings

_redis = redis.from_url(settings.REDIS_URL, decode_responses=True)
_ACTION_LOG_KEY = "ai:action_log"
_ACTION_LOG_MAX = 200
_PENDING_KEY    = "ai:pending"

logger = logging.getLogger(__name__)

# ── System prompt (cached) ────────────────────────────────────────────────────
_SYSTEM_PROMPT = """You are an expert Meta Ads analyst for a Malaysian e-commerce business running messaging campaigns. All monetary values are in RM (Malaysian Ringgit).

=== DECISION RULES (apply these strictly in order) ===

RULE 1 — Cost per Message > RM30:
- messages = 1 AND cost/msg > RM30 → PAUSE
- has any purchases (> 0) → REMAIN (override pause)
- has ROAS > 0 → REMAIN (override pause)

RULE 2 — Spend > RM30 with no messages:
- messages = 0, spend > RM30 → PAUSE
- messages = 1, spend < RM35 → MONITOR (not enough data yet)
- messages = 1, spend >= RM35 → PAUSE
- has purchases OR ROAS > 0 → REMAIN, UNLESS ROAS drops to <= 1.0 then PAUSE

RULE 3 — New ads (created_time within last 2 days):
- spend ~RM30, messages = 1 → label "average result" → REMAIN
- spend ~RM30, messages = 0 → label "potential ads" → REMAIN
- spend > RM30, messages >= 3 → label "potential good ads" → SCALE (increase_budget)
- spend > RM60, messages >= 5, cost/msg < RM25 → label "stable ads" → SCALE + DUPLICATE
- spend RM25–30, messages = 0, no purchase, no ROAS, CTR < 2% → PAUSE

RULE 4 — Duplicate recommendation:
When an ad is "stable" (spend > RM60, messages >= 5, cost/msg < RM25) or consistently performing well over 7 days, recommend DUPLICATE to test with different keyword targeting.
Only recommend duplicate if the ad does not already appear to be a duplicate (check if similar names exist).
Ideal target: 3–5 concurrent variants of a winning ad.

=== KEYWORD SETS AVAILABLE FOR DUPLICATION ===
1. "Engaged shopper / online shopping / online shopping rewards / supermarket"
2. "Health and wellness / beauty / personal care / natural product"
3. "Quality of life / health and wellness / physical exercise / healthy habits"
4. "Skincare and natural skincare / anti-aging cream / cosmetic / beauty salons"
5. "NIL" (no keyword targeting)

=== GENERAL GUIDELINES ===
- Only recommend actions for ACTIVE ads/adsets with meaningful spend
- Keep reason to ONE short sentence citing the specific metric, e.g. "Cost/Msg hit RM 32 with 0 purchases." or "Spent RM 65 with 5 messages, cost/msg RM 13 — stable."
- Urgency HIGH = money burning with no results; MEDIUM = needs watching; LOW = optimisation opportunity
- Base every decision strictly on the data provided. Do not invent metrics."""

# ── Tool schema for structured recommendations ────────────────────────────────
_RECOMMENDATION_TOOL: dict = {
    "name": "submit_recommendations",
    "description": (
        "Submit your structured analysis and actionable recommendations "
        "for the Meta Ads account. Call this exactly once."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "recommendations": {
                "type": "array",
                "description": "List of specific recommendations. Empty list if everything is healthy.",
                "items": {
                    "type": "object",
                    "properties": {
                        "entity_type": {
                            "type": "string",
                            "enum": ["ad", "adset", "campaign"],
                        },
                        "entity_id":   {"type": "string"},
                        "entity_name": {"type": "string"},
                        "action": {
                            "type": "string",
                            "enum": ["pause", "resume", "increase_budget", "decrease_budget", "monitor", "duplicate"],
                        },
                        "label": {
                            "type": "string",
                            "description": "Short performance label, e.g. 'average result', 'potential good', 'stable'. Leave empty if not applicable.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "One short sentence citing the key metric value that triggered this. Max 12 words.",
                        },
                        "confidence": {
                            "type": "number",
                            "description": "0.0 (uncertain) to 1.0 (very confident)",
                        },
                        "urgency": {
                            "type": "string",
                            "enum": ["low", "medium", "high"],
                        },
                    },
                    "required": [
                        "entity_type", "entity_id", "entity_name",
                        "action", "reason", "confidence", "urgency",
                    ],
                },
            },
            "summary": {
                "type": "string",
                "description": "2–3 sentence overview of account health and key findings.",
            },
            "overall_health": {
                "type": "string",
                "enum": ["good", "attention_needed", "critical"],
            },
        },
        "required": ["recommendations", "summary", "overall_health"],
    },
}


# ── Formatters ────────────────────────────────────────────────────────────────

def extract_key_metrics(entity: dict) -> dict:
    """Pull the 5 decision-making metrics out of a normalised entity dict."""
    actions = entity.get("actions", {})
    cost_per_action = entity.get("cost_per_action", {})

    # Messaging conversation started — try all known Meta action type keys
    msg_keys = [
        "onsite_conversion.messaging_conversation_started_7d",
        "messaging_conversation_started_7d",
        "onsite_conversion.total_messaging_connection",
    ]
    n_messages = next((actions[k] for k in msg_keys if k in actions), 0.0)
    cost_per_msg = next((cost_per_action[k] for k in msg_keys if k in cost_per_action), 0.0)

    # Purchases — try pixel and onsite variants
    purchase_keys = [
        "purchase",
        "offsite_conversion.fb_pixel_purchase",
        "onsite_conversion.purchase",
        "omni_purchase",
    ]
    purchases = next((actions[k] for k in purchase_keys if k in actions), 0.0)

    return {
        "spend": entity.get("spend", 0.0),
        "n_messages": n_messages,
        "cost_per_msg": cost_per_msg,
        "purchases": purchases,
        "roas": entity.get("roas", 0.0),
    }


def _fmt_campaigns(campaigns: list[dict]) -> str:
    if not campaigns:
        return "No campaigns found."
    lines = []
    for c in campaigns:
        m = extract_key_metrics(c)
        lines.append(
            f"Campaign: {c['name']} (ID: {c['id']})\n"
            f"  Status: {c.get('effective_status')} | Created: {c.get('created_time', 'N/A')}\n"
            f"  Spend: RM{c.get('spend', 0):.2f} | CTR: {c.get('ctr', 0):.3f}%\n"
            f"  Messages: {int(m['n_messages'])} | Cost/Msg: RM{m['cost_per_msg']:.2f}\n"
            f"  Purchases: {int(m['purchases'])} | ROAS: {c.get('roas', 0):.2f}x"
        )
    return "\n\n".join(lines)


def _fmt_adsets(adsets: list[dict]) -> str:
    if not adsets:
        return "No ad sets found."
    lines = []
    for s in adsets:
        m = extract_key_metrics(s)
        lines.append(
            f"Ad Set: {s['name']} (ID: {s['id']})\n"
            f"  Status: {s.get('effective_status')} | Created: {s.get('created_time', 'N/A')}\n"
            f"  Daily Budget: RM{s.get('daily_budget', 0):.2f} | Spend: RM{s.get('spend', 0):.2f}\n"
            f"  CTR: {s.get('ctr', 0):.3f}% | Messages: {int(m['n_messages'])} | Cost/Msg: RM{m['cost_per_msg']:.2f}\n"
            f"  Purchases: {int(m['purchases'])} | ROAS: {s.get('roas', 0):.2f}x"
        )
    return "\n\n".join(lines)


# ── Engine ────────────────────────────────────────────────────────────────────

class AIEngine:
    def __init__(self) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=settings.CLAUDE_API_KEY)
        self._model = "claude-sonnet-4-6"
        # pending is backed by Redis so bot + app containers share the same state

    def _system(self) -> list[dict]:
        """Return the cached system prompt block."""
        return [
            {
                "type": "text",
                "text": _SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ]

    # ── Q&A ───────────────────────────────────────────────────────────────────

    async def ask(
        self,
        question: str,
        campaigns: list[dict],
        adsets: list[dict],
        account_insights: dict | None = None,
    ) -> str:
        """Answer a free-form question using current campaign data as context."""
        parts = [
            f"QUESTION: {question}\n\n",
            f"=== CAMPAIGNS (last 7 days) ===\n{_fmt_campaigns(campaigns)}\n\n",
            f"=== AD SETS (last 7 days) ===\n{_fmt_adsets(adsets)}\n",
        ]
        if account_insights:
            i = account_insights
            parts.append(
                f"\n=== ACCOUNT TOTALS ===\n"
                f"Spend: ${i.get('spend', 0):.2f} | Impressions: {i.get('impressions', 0):,}\n"
                f"CTR: {i.get('ctr', 0):.3f}% | CPC: ${i.get('cpc', 0):.2f} | ROAS: {i.get('roas', 0):.2f}x\n"
            )

        # Stream to avoid HTTP timeouts on longer responses
        async with self._client.messages.stream(
            model=self._model,
            max_tokens=1024,
            system=self._system(),
            messages=[{"role": "user", "content": "".join(parts)}],
        ) as stream:
            final = await stream.get_final_message()

        return next(
            (b.text for b in final.content if b.type == "text"),
            "I couldn't generate a response.",
        )

    # ── Analysis ──────────────────────────────────────────────────────────────

    async def analyze(
        self,
        campaigns: list[dict],
        adsets: list[dict],
        min_confidence: float = 0.65,
    ) -> list[dict]:
        """
        Analyse the full account and return high-confidence recommendations.
        Uses tool_use with tool_choice=required so output is always structured.
        """
        context = (
            "Analyse this Meta Ads account and submit your recommendations.\n\n"
            f"=== CAMPAIGNS (last 7 days) ===\n{_fmt_campaigns(campaigns)}\n\n"
            f"=== AD SETS (last 7 days) ===\n{_fmt_adsets(adsets)}\n\n"
            f"Only include recommendations with confidence >= {min_confidence}. "
            "If everything is healthy, submit an empty recommendations list."
        )

        response = await self._client.messages.create(
            model=self._model,
            max_tokens=2048,
            system=self._system(),
            tools=[_RECOMMENDATION_TOOL],
            tool_choice={"type": "tool", "name": "submit_recommendations"},
            messages=[{"role": "user", "content": context}],
        )

        tool_block = next(
            (b for b in response.content if b.type == "tool_use"), None
        )
        if not tool_block:
            logger.warning("AI analysis returned no tool_use block")
            return []

        result = tool_block.input
        recs = result.get("recommendations", [])
        strong = [r for r in recs if r.get("confidence", 0) >= min_confidence]

        # Build entity lookup so we can attach live metrics to each rec
        entity_map = {e["id"]: e for e in (campaigns + adsets)}

        for rec in strong:
            rec["id"] = str(uuid.uuid4())
            rec["status"] = "pending"
            entity = entity_map.get(rec.get("entity_id", ""), {})
            rec["metrics_7d"] = extract_key_metrics(entity)
            _redis.hset(_PENDING_KEY, rec["id"], json.dumps(rec))

        logger.info(
            "AI analysis: %d recs total, %d above %.0f%% confidence | health=%s",
            len(recs),
            len(strong),
            min_confidence * 100,
            result.get("overall_health", "?"),
        )
        return strong

    # ── Pending recommendation lifecycle ──────────────────────────────────────

    @property
    def pending(self) -> dict[str, dict]:
        raw = _redis.hgetall(_PENDING_KEY)
        return {k: json.loads(v) for k, v in raw.items()}

    def approve(self, rec_id: str) -> dict | None:
        raw = _redis.hget(_PENDING_KEY, rec_id)
        if not raw:
            return None
        _redis.hdel(_PENDING_KEY, rec_id)
        rec = json.loads(raw)
        rec["status"] = "approved"
        return rec

    def reject(self, rec_id: str, reason: str = "") -> dict | None:
        raw = _redis.hget(_PENDING_KEY, rec_id)
        if not raw:
            return None
        _redis.hdel(_PENDING_KEY, rec_id)
        rec = json.loads(raw)
        rec["status"] = "rejected"
        rec["rejection_reason"] = reason
        logger.info("Rec %s rejected — reason: %s", rec_id, reason or "(none)")
        return rec

    def log_action(
        self,
        action: str,
        entity_type: str,
        entity_id: str,
        entity_name: str,
        triggered_by: str = "ai_approved",
        reason: str = "",
    ) -> None:
        entry = {
            "id": str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "action": action,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "entity_name": entity_name,
            "triggered_by": triggered_by,
            "reason": reason,
        }
        _redis.lpush(_ACTION_LOG_KEY, json.dumps(entry))
        _redis.ltrim(_ACTION_LOG_KEY, 0, _ACTION_LOG_MAX - 1)

    def get_action_log(self, limit: int = 50) -> list[dict]:
        raw = _redis.lrange(_ACTION_LOG_KEY, 0, limit - 1)
        return [json.loads(r) for r in raw]


# Module-level singleton
ai_engine = AIEngine()
