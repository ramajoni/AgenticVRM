"""Connect EspoCRM to the Virtual RM: a Lead added in the CRM makes the Virtual RM write to the customer.

    python scripts/espocrm_setup.py --vrm-url http://172.31.80.1:8000

Reads ESPOCRM_URL, ESPOCRM_ADMIN_USER and ESPOCRM_ADMIN_PASSWORD from the environment or .env, then:
  1. adds a "Loan product" dropdown to Leads (options: the products in the client config), any applicant
     fields the config maps (e.g. employment type), and - for Telegram-first or delivery setups - the fields
     the Virtual RM writes back (reference, status, customer link, delivery acknowledgement); puts them on
     the Lead forms
  2. creates the webhook  Lead.create -> <vrm-url>/crm/espocrm/webhook  (replacing an earlier identical one)
  3. writes ESPOCRM_WEBHOOK_ID and ESPOCRM_WEBHOOK_SECRET to .env
Safe to run again. EspoCRM refuses private webhook addresses unless allowed on its server; the script
prints that command when the Virtual RM URL is not public.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from vrm.core.config import load_config  # noqa: E402
from vrm.integrations.crm import WEBHOOK_PATH  # noqa: E402

ENV_FILE = ROOT / ".env"
FIELD = "cLoanProduct"  # EspoCRM prefixes custom fields with "c": loanProduct -> cLoanProduct


def read_env() -> dict[str, str]:
    values = {}
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                key, value = line.split("=", 1)
                values[key.strip()] = re.sub(r"\s+#.*$", "", value).strip()
    return values | {k: v for k, v in os.environ.items() if k.startswith("ESPOCRM_")}


def write_env(updates: dict[str, str]) -> None:
    lines = ENV_FILE.read_text(encoding="utf-8").splitlines() if ENV_FILE.exists() else []
    for key, value in updates.items():
        idx = next((i for i, line in enumerate(lines) if line.startswith(f"{key}=")), None)
        if idx is None:
            lines.append(f"{key}={value}")
        else:
            lines[idx] = f"{key}={value}"
    ENV_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ensure_field(api: httpx.Client, field: str, defs: dict) -> str:
    """Create or update a custom Lead field. field: the attribute name, e.g. cLoanProduct."""
    current = api.get(f"Admin/fieldManager/Lead/{field}")
    if current.status_code == 200:
        if "options" in defs:  # never drop options existing records may still hold
            kept = [o for o in current.json().get("options", []) if o not in defs["options"]]
            defs = defs | {"options": defs["options"] + kept}
        api.put(f"Admin/fieldManager/Lead/{field}", json=defs).raise_for_status()
        print(f"  Lead field {field}: updated")
    else:
        api.post("Admin/fieldManager/Lead", json={"name": field[1].lower() + field[2:], **defs}).raise_for_status()
        print(f"  Lead field {field}: created")
    return field


def ensure_product_field(api: httpx.Client, product_names: list[str]) -> str:
    return ensure_field(api, FIELD, {"type": "enum", "label": "Loan product", "options": [""] + product_names,
                                     "default": ""})


def ensure_on_layouts(api: httpx.Client, rows: list[list]) -> None:
    """Add rows of fields under the name, on the full form and the quick-create form (skips fields already there)."""
    for name in ("detail", "detailSmall"):
        r = api.get(f"Lead/layout/{name}")
        layout = r.json() if r.status_code == 200 else None
        if not isinstance(layout, list) or not layout or "rows" not in layout[0]:
            continue
        present = {c.get("name") for panel in layout for row in panel.get("rows", []) for c in row if isinstance(c, dict)}
        new_rows = [[{"name": f} if f else False for f in row] for row in rows if not all(f in present for f in row if f)]
        if not new_rows:
            print(f"  layout {name}: up to date")
            continue
        layout[0]["rows"][1:1] = new_rows
        api.put(f"Lead/layout/{name}", json=layout).raise_for_status()
        print(f"  layout {name}: added {', '.join(c['name'] for row in new_rows for c in row if c)}")


def replace_webhook(api: httpx.Client, event: str, url: str) -> dict:
    existing = api.get("Webhook", params={"select": "id,event,url", "maxSize": 200}).json().get("list", [])
    for hook in existing:
        if hook.get("event") == event and hook.get("url") == url:
            api.delete(f"Webhook/{hook['id']}").raise_for_status()
            print(f"  removed earlier webhook {hook['id']}")
    r = api.post("Webhook", json={"event": event, "url": url, "isActive": True})
    if r.status_code >= 400:
        sys.exit(f"Creating the webhook failed ({r.status_code}): {r.headers.get('X-Status-Reason') or r.text[:300]}")
    hook = r.json()
    if not hook.get("secretKey"):
        hook["secretKey"] = api.get(f"Webhook/{hook['id']}").json().get("secretKey")
    return hook


def is_private(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return host == "localhost" or "." not in host


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--vrm-url", required=True, help="Virtual RM base URL as EspoCRM's server can reach it")
    p.add_argument("--event", default="Lead.create", help="EspoCRM webhook event (default: Lead.create)")
    p.add_argument("--config", default=os.environ.get("VRM_CONFIG", "config/northstar_finance.yaml"))
    p.add_argument("--no-product-field", action="store_true", help="do not add the Loan product field")
    args = p.parse_args()

    env = read_env()
    missing = [k for k in ("ESPOCRM_URL", "ESPOCRM_ADMIN_USER", "ESPOCRM_ADMIN_PASSWORD") if not env.get(k)]
    if missing:
        sys.exit(f"Set {', '.join(missing)} in .env or the environment.")
    auth = base64.b64encode(f"{env['ESPOCRM_ADMIN_USER']}:{env['ESPOCRM_ADMIN_PASSWORD']}".encode()).decode()
    api = httpx.Client(base_url=env["ESPOCRM_URL"].rstrip("/") + "/api/v1",
                       headers={"Espo-Authorization": auth}, timeout=120)
    me = api.get("App/user")
    if me.status_code != 200:
        sys.exit(f"Cannot sign in to EspoCRM at {env['ESPOCRM_URL']} ({me.status_code}).")
    print(f"EspoCRM: signed in as {me.json()['user']['userName']}")

    cfg = load_config(ROOT / args.config)
    rows: list[list] = []
    if not args.no_product_field:
        field = ensure_product_field(api, [prod.name for prod in cfg.products.values()])
        rows.append([field, False])
        if cfg.crm.product_field != field:
            print(f"  NOTE: set crm.product_field: {field} in {args.config} so the Virtual RM reads it")
    for fact, attr in cfg.crm.profile_fields.items():  # applicant facts the Virtual RM reads from the lead
        labels = {label: None for p in cfg.products.values() for f in p.applicant_fields if f.id == fact
                  for label in f.options.values()}
        ensure_field(api, attr, {"type": "enum", "label": fact.replace("_", " ").capitalize(),
                                 "options": [""] + list(labels), "default": ""})
        rows.append([attr, False])
    if cfg.crm.application_no_field:  # the loan application number the welcome message quotes
        rows.append([ensure_field(api, cfg.crm.application_no_field,
                                  {"type": "varchar", "label": "Loan application no.", "maxLength": 60}), False])
    if {"tg", "wc"} & set(cfg.crm.channel_preference) or cfg.destination:  # fields the Virtual RM writes back
        for attr, label in (("cVrmUrid", "Virtual RM reference"), ("cVrmStatus", "Virtual RM status"),
                            ("cVrmLink", "Customer's chat link"), ("cVrmAck", "Delivery acknowledgement")):
            ensure_field(api, attr, {"type": "varchar", "label": label, "maxLength": 255})
        rows += [["cVrmUrid", "cVrmStatus"], ["cVrmLink", "cVrmAck"]]
    ensure_on_layouts(api, rows)

    url = args.vrm_url.rstrip("/") + WEBHOOK_PATH
    hook = replace_webhook(api, args.event, url)
    write_env({"ESPOCRM_WEBHOOK_ID": hook["id"], "ESPOCRM_WEBHOOK_SECRET": hook["secretKey"]})
    print(f"  webhook {hook['id']}: {args.event} -> {url}")
    print(f"  wrote ESPOCRM_WEBHOOK_ID and ESPOCRM_WEBHOOK_SECRET to {ENV_FILE.name}; restart the Virtual RM")

    target = urlparse(url)
    if is_private(target.hostname or ""):
        addr = f"{target.hostname}:{target.port or (443 if target.scheme == 'https' else 80)}"
        print(f"\nEspoCRM blocks private webhook addresses by default. If not done already, run on its server:\n"
              f"  docker exec espocrm php command.php config:set webhookAllowedAddressList "
              f"'[\"{addr}\"]' --type=json")


if __name__ == "__main__":
    main()
