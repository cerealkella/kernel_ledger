"""Configuration for the GnuCash layer.

Replaces the old appdirs/config.toml lookup. Values come from
.streamlit/secrets.toml (see secrets.toml.example) so nothing about your
books lives in the repository.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

_DEFAULT_RECLASS = (
    {"prefix": "133", "name": "Corn", "income_code": "301c"},
    {"prefix": "134", "name": "Soybeans", "income_code": "303b"},
)


# Settings that live in one particular section. A copy placed anywhere else is silently ignored by TOML, so it is reported.
_HOME = {"bonus_entry_type": "lease", "base_rent_entry_type": "lease", "rent_codes": "lease", "terms_section": "lease",
         "reserved_keys": "lease", "labor_deposit_codes": "payroll", "deposit_vendors": "payroll",
         "market_depreciation_codes": "depreciation"}
_KNOWN = {"lease": {"rent_codes", "base_rent_entry_type", "bonus_entry_type", "terms_section", "reserved_keys"},
          "payroll": {"labor_deposit_codes", "deposit_vendors", "account_prefixes", "rules"},
          "depreciation": {"db_path", "account_prefixes", "market_depreciation_codes"}}


def config_warnings(cfg: Mapping[str, Any]) -> tuple[str, ...]:
    """Settings that will have no effect: a known key outside its own [section], or an unknown key inside [lease], [payroll]
    or [depreciation]. (A setting in the wrong table is easy to do: it is ignored without any error.)"""
    out = []
    for name, value in cfg.items():
        if not isinstance(value, Mapping):
            if name in _HOME:
                out.append(f"'{name}' is at the top of secrets.toml, so it is ignored. It belongs under [{_HOME[name]}].")
            continue
        for key in value:
            home = _HOME.get(key)
            if home and home != name:
                out.append(f"'{key}' is under [{name}], so it is ignored. It belongs under [{home}].")
            elif name in _KNOWN and key not in _KNOWN[name] and not home:
                out.append(f"[{name}] has a setting '{key}' that Kernel Ledger does not use (check the spelling).")
    return tuple(out)


@dataclass(frozen=True)
class Settings:
    business_path: Path
    personal_path: Path | None = None
    org_name: str = ""
    shares: int = 0
    discounts: Mapping[str, float] = field(default_factory=dict)

    # Account-code rules that used to be hard-coded in builder.py
    crops: tuple[str, ...] = ("Corn", "Soybeans")
    harvest_income_codes: tuple[str, ...] = ("301c", "303b")      # not cash, dropped
    inventory_reclass: tuple[Mapping[str, str], ...] = _DEFAULT_RECLASS
    prepaid_prefixes: tuple[str, ...] = ("146", "147")            # treated as expense
    nonfarm_prefix: str = "9"                                     # "NF EXPENSE"
    grain_deduction_names: tuple[str, ...] = ("Basis", "Hedging", "Checkoff", "Marketing", "Storage")
    harvested_account_names: tuple[str, ...] = ("Harvested",)      # the stock accounts the grain carryover report follows
    invoice_grain_account_names: tuple[str, ...] = ("Harvested", "Contracted", "Delivered", "Priced")   # besides harvest income, where grain invoice lines can land
    contracted_account_names: tuple[str, ...] = ("Contracted",)    # stock accounts holding contracted, undelivered bushels
    priced_account_names: tuple[str, ...] = ("Priced",)           # accounts whose invoice lines are priced grain not yet paid
    delivered_account_names: tuple[str, ...] = ("Delivered",)      # grain moved out of Harvested into these accounts counts as delivered

    # Depreciation register (its own small SQLite file; never inside the books)
    depreciation_path: Path | None = None
    depreciation_prefixes: tuple[str, ...] = ("156", "157", "158", "159", "160", "161", "162")    # account codes the editor offers when linking assets
    # Expense account(s) that carry the non-cash "market depreciation" entry written when equipment is sold, which zeroes the
    # asset's balance in the books. Tax depreciation comes from the register instead, so these never count as expenses.
    market_depreciation_codes: tuple[str, ...] = ("590",)

    # Payroll from employee vouchers (the quarterly invoices lodged against each employee)
    labor_deposit_codes: tuple[str, ...] = ("510", "511")      # federal and state labor-deposit accounts
    # Since 2025 federal deposits are bills from the IRS, with lines against each employee's payroll accounts
    deposit_vendors: tuple[str, ...] = (r"\birs\b", r"internal revenue")   # vendor-name patterns (case-insensitive)
    payroll_account_prefixes: tuple[str, ...] = ("54",)                     # employee payroll accounts (542, 545s, ...)
    payroll_rules: tuple[tuple[str, str], ...] = ()            # empty = ledger.payroll.DEFAULT_RULES; else ordered (category, regex)

    # Flexible-lease calculator
    config_warnings: tuple[str, ...] = ()                       # settings that have no effect (wrong table, misspelt)
    lease_rent_codes: tuple[str, ...] = ("424b", "424c")      # cash-rent expense accounts
    lease_base_action: str = "Project"                         # bill-entry type that marks BASE rent
    lease_bonus_action: str = "Hours"                       # bill-entry type given to bonus-rent lines (anything but the base type)
    lease_terms_section: str = "Vendor_Details"                # TOML table in the landowner's vendor notes
    lease_reserved_keys: tuple[str, ...] = ("Receive_1099", "Min", "Max")   # keys that are not crop percentages

    @classmethod
    def from_mapping(cls, cfg: Mapping[str, Any]) -> "Settings":
        books = cfg["books"]
        farm = cfg.get("farm", {})
        lease = cfg.get("lease", {})
        dep = cfg.get("depreciation", {})
        pay = cfg.get("payroll", {})
        defaults = cls.__dataclass_fields__
        return cls(
            business_path=Path(books["business_path"]).expanduser(),
            personal_path=Path(books["personal_path"]).expanduser() if books.get("personal_path") else None,
            org_name=cfg.get("site", {}).get("name", ""),
            shares=int(cfg.get("valuation", {}).get("shares", 0)),
            discounts=dict(cfg.get("discounts", {})),
            crops=tuple(farm.get("crops", defaults["crops"].default)),
            harvest_income_codes=tuple(farm.get("harvest_income_codes", defaults["harvest_income_codes"].default)),
            inventory_reclass=tuple(dict(r) for r in farm.get("inventory_reclass", _DEFAULT_RECLASS)),
            prepaid_prefixes=tuple(farm.get("prepaid_prefixes", defaults["prepaid_prefixes"].default)),
            nonfarm_prefix=str(farm.get("nonfarm_prefix", "9")),
            grain_deduction_names=tuple(farm.get("grain_deduction_names", defaults["grain_deduction_names"].default)),
            harvested_account_names=tuple(farm.get("harvested_account_names", defaults["harvested_account_names"].default)),
            invoice_grain_account_names=tuple(farm.get("invoice_grain_account_names", defaults["invoice_grain_account_names"].default)),
            contracted_account_names=tuple(farm.get("contracted_account_names", defaults["contracted_account_names"].default)),
            priced_account_names=tuple(farm.get("priced_account_names", defaults["priced_account_names"].default)),
            delivered_account_names=tuple(farm.get("delivered_account_names", defaults["delivered_account_names"].default)),
            depreciation_path=Path(dep["db_path"]).expanduser() if dep.get("db_path") else None,
            depreciation_prefixes=tuple(dep.get("account_prefixes", defaults["depreciation_prefixes"].default)),
            market_depreciation_codes=tuple(str(c) for c in dep.get("market_depreciation_codes", defaults["market_depreciation_codes"].default)),
            labor_deposit_codes=tuple(str(c) for c in pay.get("labor_deposit_codes", defaults["labor_deposit_codes"].default)),
            deposit_vendors=tuple(str(v) for v in pay.get("deposit_vendors", defaults["deposit_vendors"].default)),
            payroll_account_prefixes=tuple(str(v) for v in pay.get("account_prefixes", defaults["payroll_account_prefixes"].default)),
            payroll_rules=tuple((str(r[0]), str(r[1])) for r in pay.get("rules", ())),
            config_warnings=config_warnings(cfg),
            lease_rent_codes=tuple(lease.get("rent_codes", defaults["lease_rent_codes"].default)),
            lease_base_action=str(lease.get("base_rent_entry_type", "Project")),
            lease_bonus_action=str(lease.get("bonus_entry_type", "Hours")),
            lease_terms_section=str(lease.get("terms_section", "Vendor_Details")),
            lease_reserved_keys=tuple(lease.get("reserved_keys", defaults["lease_reserved_keys"].default)),
        )
