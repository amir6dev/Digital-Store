import os
from typing import Literal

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
    log_level: Literal["INFO", "WARNING", "ERROR"] = "INFO"

    @model_validator(mode="after")
    def validate_policy(self):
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
            token=raw.get("BOT_TOKEN") if action == "run" else None,
            reservation_minutes=raw.get("RESERVATION_MINUTES", "10"),
            log_level=raw.get("LOG_LEVEL", "INFO"),
        )
        if action == "bootstrap" and (not s.owner or s.demo):
            raise ValueError("Core owner required")
        if action == "run" and (not s.token or s.env == "test"):
            raise ValueError("Bot token required outside test")
        return s
