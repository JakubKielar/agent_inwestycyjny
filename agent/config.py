"""Wczytywanie konfiguracji (config.json) i stanu portfela (portfolio.json)."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "config.json"
PORTFOLIO_PATH = ROOT / "portfolio.json"

try:  # .env jest opcjonalny
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass


@dataclass
class EtfSpec:
    ticker: str
    name: str
    xtb_name: str
    target: float
    group: str
    hold_only: bool = False


@dataclass
class Config:
    raw: dict[str, Any]
    etfs: list[EtfSpec] = field(default_factory=list)

    @property
    def rebalance(self) -> dict[str, Any]:
        return self.raw["rebalance"]

    @property
    def screener(self) -> dict[str, Any]:
        return self.raw["screener"]

    @property
    def fx_margin(self) -> float:
        return float(self.raw.get("currency", {}).get("fx_margin", 0.005))

    def api_key(self, name: str) -> str:
        env_name = {
            "anthropic": "ANTHROPIC_API_KEY",
            "finnhub": "FINNHUB_API_KEY",
            "fred": "FRED_API_KEY",
            "gemini": "GEMINI_API_KEY",
            "bybit": "BYBIT_API_KEY",
            "bybit_secret": "BYBIT_API_SECRET",
            "brickset": "BRICKSET_API_KEY",
        }[name]
        return os.getenv(env_name) or self.raw.get("api_keys", {}).get(name, "") or ""

    def path(self, key: str) -> Path:
        p = ROOT / self.raw["output"][key]
        p.mkdir(parents=True, exist_ok=True)
        return p

    def ike_limit(self, year: int) -> float | None:
        v = self.raw.get("ike", {}).get("yearly_limits_pln", {}).get(str(year))
        return float(v) if v is not None else None


def load_config(path: Path = CONFIG_PATH) -> Config:
    raw = json.loads(path.read_text(encoding="utf-8"))
    etfs = [
        EtfSpec(
            ticker=e["ticker"],
            name=e.get("name", e["ticker"]),
            xtb_name=e.get("xtb_name", e.get("name", e["ticker"])),
            target=float(e["target"]),
            group=e.get("group", "global"),
            hold_only=bool(e.get("hold_only", False)),
        )
        for e in raw["etfs"]
    ]
    total = sum(e.target for e in etfs)
    if abs(total - 1.0) > 1e-6:
        raise ValueError(
            f"Wagi docelowe w config.json sumują się do {total:.4f}, a muszą do 1.00. Popraw je."
        )
    return Config(raw=raw, etfs=etfs)


# ---------------------------------------------------------------- portfel

BACKUP_DIR = ROOT / "data" / "backups"
MAX_BACKUPS = 100


EXAMPLE_PORTFOLIO_PATH = ROOT / "portfolio.example.json"


def load_portfolio(path: Path = PORTFOLIO_PATH) -> dict[str, Any]:
    if not path.exists() and path == PORTFOLIO_PATH and EXAMPLE_PORTFOLIO_PATH.exists():
        shutil.copy2(EXAMPLE_PORTFOLIO_PATH, path)   # pierwsze uruchomienie: start na danych demonstracyjnych
    data = json.loads(path.read_text(encoding="utf-8"))
    data.setdefault("positions", {})
    data.setdefault("stocks", {})
    data.setdefault("deposits", [])
    data.setdefault("executed_orders", [])
    data.setdefault("confirmed_plans", [])
    return data


def _backup(path: Path, backup_dir: Path) -> Path | None:
    """Kopia obecnego pliku przed nadpisaniem. Najstarsze kopie ponad MAX_BACKUPS są usuwane."""
    if not path.exists():
        return None
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst = backup_dir / f"portfolio_{stamp}.json"
    shutil.copy2(path, dst)
    for old in sorted(backup_dir.glob("portfolio_*.json"))[:-MAX_BACKUPS]:
        old.unlink(missing_ok=True)
    return dst


def save_portfolio(data: dict[str, Any], path: Path = PORTFOLIO_PATH, backup_dir: Path | None = None) -> None:
    _backup(path, backup_dir or (BACKUP_DIR if path == PORTFOLIO_PATH else path.parent / "backups"))
    data["updated"] = date.today().isoformat()
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def list_backups(backup_dir: Path = BACKUP_DIR) -> list[Path]:
    return sorted(backup_dir.glob("portfolio_*.json"))


def undo_last_save(path: Path = PORTFOLIO_PATH, backup_dir: Path = BACKUP_DIR) -> Path:
    """Przywraca stan sprzed ostatniego zapisu. Kolejne wywołanie cofa o następny krok."""
    backups = list_backups(backup_dir)
    if not backups:
        raise RuntimeError("Brak kopii zapasowych – nie ma czego cofnąć.")
    last = backups[-1]
    shutil.copy2(last, path)
    last.unlink()
    return last


def deposits_in_year(portfolio: dict[str, Any], year: int) -> float:
    return sum(
        float(d["amount_pln"])
        for d in portfolio.get("deposits", [])
        if str(d.get("date", "")).startswith(str(year))
    )


def total_deposits(portfolio: dict[str, Any]) -> float:
    return sum(float(d["amount_pln"]) for d in portfolio.get("deposits", []))


def record_deposit(portfolio: dict[str, Any], amount: float, note: str = "", when: date | None = None) -> None:
    portfolio.setdefault("deposits", []).append(
        {"date": (when or date.today()).isoformat(), "amount_pln": round(float(amount), 2), "note": note}
    )
    portfolio["cash_pln"] = round(float(portfolio.get("cash_pln", 0)) + float(amount), 2)
