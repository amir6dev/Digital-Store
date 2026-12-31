import os
import re
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy.engine import make_url


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, hide_input_in_errors=True, extra="forbid")
    env: Literal["dev", "test", "staging", "prod"]
    demo: bool = False
    url: SecretStr
    admin_ids: tuple[int, ...] = ()
    owner: int | None = Field(default=None, gt=0, le=2**63 - 1)
    token: SecretStr | None = None
    reservation_minutes: int = Field(default=10, ge=1, le=1440)
    stars_mode: Literal["off", "test", "live"] = "off"
    delivery_keys: SecretStr | None = None
    webhook_secret: SecretStr | None = None
    webhook_url: str | None = None
    support: str | None = None
    log_level: Literal["INFO", "WARNING", "ERROR"] = "INFO"

    @model_validator(mode="after")
    def validate_policy(self):
        if self.stars_mode != "off":
            if self.demo or (self.stars_mode == "live") != (self.env == "prod"):
                raise ValueError("Invalid Stars environment")
        if self.stars_mode != "off" and self.delivery_keys is None:
            if not self.webhook_secret or not re.fullmatch(
                r"[a-zA-Z0-9_-]{32,256}", self.webhook_secret.get_secret_value()
            ):
                raise ValueError("Invalid webhook secret")
            if not re.fullmatch(r"@[a-zA-Z0-9_]{5,32}", self.support or ""):
                raise ValueError("Payment support contact required")
            url = urlsplit(self.webhook_url or "")
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or url.path != "/telegram"
                or url.query
                or url.fragment
            ):
                raise ValueError("Public HTTPS webhook URL required")
        if self.demo and self.env not in ("dev", "test"):
            raise ValueError("Demo disabled in this environment")
        if self.admin_ids and (
            not self.demo or min(self.admin_ids) < 1 or max(self.admin_ids) >= 2**63
        ):
            raise ValueError("Invalid demo administrators")
        try:
            url = make_url(self.url.get_secret_value())
        except Exception:
            raise ValueError("Invalid database URL") from None
        local = self.env in ("test", "dev") and url.drivername == "sqlite"
        if local and url.database in (None, "", ":memory:"):
            raise ValueError("A persistent SQLite file is required")
        if not local and (url.drivername != "postgresql+psycopg" or not url.database):
            raise ValueError("Expected a PostgreSQL psycopg URL")
        return self

    @classmethod
    def load(cls, action):
        webhook = action in ("webhook", "register-webhook", "reconcile")
        worker = action == "deliver"
        migration = action == "migrate"
        raw = os.environ
        enabled = raw.get("DEMO_ENABLED", "false").lower()
        if enabled not in ("true", "false"):
            raise ValueError("Invalid DEMO_ENABLED")
        ids = raw.get("ADMIN_IDS", "")
        s = cls(
            env=raw["APP_ENV"],
            demo=enabled == "true",
            url=raw["MIGRATION_DATABASE_URL" if migration else "DATABASE_URL"],
            admin_ids=ids.split(",") if ids else (),
            owner=raw.get("OWNER_ID") if action == "bootstrap" else None,
            token=raw.get("BOT_TOKEN")
            if action == "run" or webhook or worker
            else None,
            stars_mode=raw.get("STARS_MODE", "off")
            if webhook or worker or action == "run"
            else "off",
            delivery_keys=raw.get("DELIVERY_KEYS") if worker else None,
            webhook_secret=raw.get("WEBHOOK_SECRET") if webhook else None,
            webhook_url=raw.get("WEBHOOK_URL") if webhook else None,
            support=raw.get("PAY_SUPPORT") if webhook else None,
            reservation_minutes=raw.get("RESERVATION_MINUTES", "10"),
            log_level=raw.get("LOG_LEVEL", "INFO"),
        )
        if action == "bootstrap" and (not s.owner or s.demo):
            raise ValueError("Core owner required")
        if worker and not s.delivery_keys:
            raise ValueError("Delivery keys required")
        if (worker or webhook) and s.stars_mode == "off":
            raise ValueError("Stars mode required")
        if action == "run" and s.stars_mode != "off":
            raise ValueError("Use webhook for payments")
        if (action == "run" or webhook or worker) and (not s.token or s.env == "test"):
            raise ValueError("Bot token required outside test")
        return s
