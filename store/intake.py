"""Local intake over standard input on a trusted host. No code arguments or chat uploads."""

import argparse
import getpass
import os
import sys
import warnings

from store.config import Settings
from store.infra.db import check_schema, database
from store.modules.catalog import Invalid, require
from store.modules.inventory import REASONS, Vault, stage, summary


def keys():
    return Vault(
        bytes.fromhex(os.environ["STOCK_KEY"]),
        bytes.fromhex(os.environ["STOCK_INDEX_KEY"]),
        os.environ.get("STOCK_KEY_VERSION", "1"),
    )


def main():
    parser = argparse.ArgumentParser(
        description="Prepare stock. Review in the bot before confirmation."
    )
    for name in ("plan", "supplier", "reference", "cost", "currency"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--purchased")
    parser.add_argument("--expires")
    parser.add_argument("--format", choices=("single", "txt", "csv"), default="single")
    args = parser.parse_args()
    try:
        cfg = Settings.load("bootstrap")
        vault = keys()
        engine = database(cfg)
        try:
            with engine.connect() as c:
                check_schema(c, cfg)
                require(c, cfg.owner)
            if args.format == "single":
                if not sys.stdin.isatty():
                    raise Invalid("برای ورودی غیرتعاملی از --format txt استفاده کنید.")
                with warnings.catch_warnings():
                    warnings.simplefilter("error", getpass.GetPassWarning)
                    lines = [getpass.getpass("License: ")]
            else:
                data = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
                if len(data) > 4 * 1024 * 1024:
                    raise Invalid("حداکثر حجم ورودی ۴ مگابایت است.")
                lines = data.decode("utf-8-sig").splitlines()
            batch = stage(
                engine,
                cfg.owner,
                vault,
                args.plan,
                args.supplier,
                args.reference,
                args.cost,
                args.currency,
                lines,
                fmt="csv" if args.format == "csv" else "txt",
                purchased=args.purchased,
                expires=args.expires,
            )
            with engine.connect() as c:
                info, errors = summary(c, cfg.owner, batch)
            print(
                f"Batch #{batch} | pending {info.pending} | rejected {len(errors)} | {info.status}"
            )
            for n, reason in errors:
                print(n, REASONS[reason])
        finally:
            engine.dispose()
    except Invalid as exc:
        raise SystemExit(str(exc)) from None
    except Exception as exc:
        raise SystemExit(
            f"Intake failed ({type(exc).__name__}). Check permissions, keys, database and UTF-8 input."
        ) from None


if __name__ == "__main__":
    main()
