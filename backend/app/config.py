from functools import lru_cache
from typing import Optional

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # ── Meta / Facebook ───────────────────────────────────────────────────────
    META_ACCESS_TOKEN: str
    EXTRA_META_TOKENS: str = ""     # tokens for ad accounts in other Businesses, comma-separated (see app/meta_tokens.py)
    AD_ACCOUNT_ID: str = ""         # default ad account (optional; the page lists all the token's accounts)
    # Per-account settings (optional). Format: act_111:PAGEID,act_222:PAGEID
    ACCOUNT_PAGES: str = ""         # usual Facebook Page per ad account (else: last Page picked, or the only Page)
    ACCOUNT_COUNTRIES: str = ""     # e.g. act_222:SG (others: MY)
    GSHEET_WEBHOOK_URL: str = ""      # Google Apps Script web app that writes the daily spend sheet; empty = off
    GSHEET_SECRET: str = ""           # shared key checked by that script
    GSHEET_ACCOUNTS: str = ""      # e.g. act_111,act_222 (accounts in the daily spend sheet)
    GSHEET_TIME: str = "00:10"        # daily upload time (container time zone)
    VERIFIED_ADVERTISER_ID: str = ""  # MY/SG beneficiary+payer; empty = copied from the account's newest ad set
    META_APP_ID: Optional[str] = None
    META_APP_SECRET: Optional[str] = None
    META_PAGE_ID: Optional[str] = None
    META_PAGE_TOKEN: Optional[str] = None
    UPLOADER_NAME: str = ""          # your short name, put in front of campaign / ad set names (e.g. JY)
    WHATSAPP_PHONE_NUMBER: str = ""   # set in backend/.env, digits only with country code

    # ── Telegram ─────────────────────────────────────────────────────────────
    TELEGRAM_TOKEN: str = ""
    MY_CHAT_ID: int = 0                # your Telegram user ID (always an admin)

    # Add the bot to a group → paste the group chat ID here (negative number).
    # All notifications will be sent to the group instead of your private DM.
    # Leave blank to keep DM-only mode.
    TELEGRAM_GROUP_ID: Optional[int] = None

    # Comma-separated Telegram user IDs of colleagues who can also control the bot.
    # e.g. ADMIN_USER_IDS=111111111,222222222
    # MY_CHAT_ID is always an admin regardless of this list.
    ADMIN_USER_IDS: str = ""

    # ── Anthropic (Claude) ────────────────────────────────────────────────────
    CLAUDE_API_KEY: str = ""

    # ── OpenAI ───────────────────────────────────────────────────────────────
    OPENAI_API_KEY: Optional[str] = None

    # ── Apify (Ad Library scraping) ───────────────────────────────────────────
    APIFY_API_TOKEN: Optional[str] = None

    # ── Read-only learning accounts (comma-separated, no automation runs on these) ──
    LEARNING_ACCOUNT_IDS: str = ""  # e.g. "act_111,act_222"
    EXTRA_AD_ACCOUNT_IDS: str = ""  # additional accounts comma-separated

    # ── Database ──────────────────────────────────────────────────────────────
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@db:5432/meta_ads_agent"
    REDIS_URL: str = "redis://redis:6379/0"

    # ── Brand report groups ───────────────────────────────────────────────────
    # JSON mapping of Telegram group ID → brand display name
    # e.g. BRAND_GROUPS='{"-1001111111111":"Brand A","-1002222222222":"Brand B"}'
    BRAND_GROUPS: str = "{}"

    # ── F.R.I.D.A.Y Dashboard ────────────────────────────────────────────────
    FRIDAY_USERNAME: str = "admin"
    FRIDAY_PASSWORD: str = "friday2024"
    FRIDAY_SECRET: str = "change-me-in-env"

    # ── App ───────────────────────────────────────────────────────────────────
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"

    # ── Scheduler ────────────────────────────────────────────────────────────
    CHECK_INTERVAL_MINUTES: int = 30

    model_config = {"env_file": ".env", "case_sensitive": True}

    @property
    def notify_chat_id(self) -> int:
        """Where to send notifications — group if configured, else owner DM."""
        return self.TELEGRAM_GROUP_ID if self.TELEGRAM_GROUP_ID else self.MY_CHAT_ID

    @property
    def admin_ids(self) -> set[int]:
        """All Telegram user IDs allowed to control the bot."""
        ids: set[int] = {self.MY_CHAT_ID}
        for raw in self.ADMIN_USER_IDS.split(","):
            raw = raw.strip()
            if raw.lstrip("-").isdigit():
                ids.add(int(raw))
        return ids


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()

from app import meta_tokens  # noqa: E402

meta_tokens.install(settings)
