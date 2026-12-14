"""Immutable daily shadow portfolio for the zero-survivorship Macro ETF CoreBlend."""
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
from zoneinfo import ZoneInfo
import pandas as pd
import yfinance as yf

from research.gates import evaluate
from research.macro_strategy import MACRO_UNIVERSE, core_blend_weights
from research.portfolio_sim import PortfolioCosts, simulate_portfolio
from research.simulator import validate_bars
from scripts.reconcile_paper_account import PaperReader


class MissedMacroShadowSessionError(ValueError):
    """Raised when a scheduled macro shadow run misses a session."""


def _record_halted(root: Path, payload: dict) -> None:
    status_path = root / "status.json"
    existing = {}
    if status_path.exists():
        try:
            existing = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            existing = {}
    merged = {**existing, **payload, "status": "HALTED_MISSED_SESSION"}
    status_path.write_text(json.dumps(merged, indent=2), encoding="utf-8")


def advance_macro_shadow(
    folder: str | Path,
    now: datetime | None = None,
    protocol_path: str = "research/experiments/macro-etf-2026-12-15.json",
    halt_on_gap: bool = False,
):
    now = now or datetime.now(timezone.utc)
    protocol = json.loads(Path(protocol_path).read_text(encoding="utf-8"))
    start = protocol["prospective_holdout"][0]
    day = now.astimezone(ZoneInfo("America/New_York")).date()
    root = Path(folder)
    root.mkdir(parents=True, exist_ok=True)
    status_file = root / "status.json"
    if halt_on_gap and status_file.exists():
        try:
            if json.loads(status_file.read_text(encoding="utf-8")).get("status") == "HALTED_MISSED_SESSION":
                print("Macro shadow already halted on missed session; skipping.")
                return False
        except Exception:
            pass

    calendar = PaperReader().get(
        "/v2/calendar",
        {"start": (day - timedelta(days=460)).isoformat(), "end": day.isoformat()},
    )
    completed = [
        r for r in calendar
        if datetime.fromisoformat(r["date"] + "T" + r["close"]).replace(tzinfo=ZoneInfo("America/New_York")) < now
    ]
    if not completed:
        return None
    session = completed[-1]["date"]
    if session < start:
        status_file.write_text(json.dumps({"status": "WAITING_FOR_START", "start": start}), encoding="utf-8")
        return None

    identity = hashlib.sha256(
        b"".join(
            Path(p).read_bytes()
            for p in (protocol_path, "research/macro_strategy.py", "research/portfolio_sim.py", "research/macro_shadow.py")
        )
    ).hexdigest()

    state_file = root / "state.json"
    previous = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else None
    if previous and previous.get("identity") != identity:
        raise ValueError("Macro shadow code or protocol changed; explicit new registration required")
    if previous and previous.get("last_session") == session:
        return True
    if previous and (len(completed) < 2 or completed[-2]["date"] != previous["last_session"]):
        msg = "Missed macro shadow observation; refusing retrospective backfill"
        if halt_on_gap:
            _record_halted(root, {
                "last_session": previous["last_session"],
                "expected_prior_session": completed[-2]["date"] if len(completed) >= 2 else None,
                "observed_session": session,
                "halted_at": now.isoformat(),
                "reason": msg,
            })
            raise MissedMacroShadowSessionError(msg)
        raise ValueError(msg)
    if not previous and session != start:
        msg = "Missed initial macro shadow session; requires newly registered experiment"
        if halt_on_gap:
            _record_halted(root, {
                "start": start,
                "observed_session": session,
                "halted_at": now.isoformat(),
                "reason": msg,
            })
            raise MissedMacroShadowSessionError(msg)
        raise ValueError(msg)

    frames = {}
    fetch_days = 15 if previous else 450
    for symbol in protocol["universe"]:
        prior_csv = (root / previous["last_session"] / f"{symbol}.csv") if previous else None
        fresh = yf.Ticker(symbol).history(
            start=(day - timedelta(days=fetch_days)).isoformat(),
            end=(day + timedelta(days=1)).isoformat(),
            auto_adjust=True,
        )
        by_date = {t.date().isoformat(): row for t, row in fresh.iterrows()}
        wanted = [completed[-1]] if previous else completed[-280:]
        rows, times = [], []
        for item in wanted:
            row = by_date[item["date"]]
            rows.append(row[["Open", "High", "Low", "Close", "Volume"]])
            times.append(
                datetime.fromisoformat(item["date"] + "T" + item["close"]).replace(tzinfo=ZoneInfo("America/New_York"))
            )
        new_df = pd.DataFrame(rows, index=pd.DatetimeIndex(times))
        if previous and prior_csv is not None:
            old = pd.read_csv(prior_csv, index_col=0)
            old.index = pd.to_datetime(old.index, utc=True)
            new_df.index = new_df.index.tz_convert("UTC")
            new_df = pd.concat([old, new_df])
        else:
            new_df.index = new_df.index.tz_convert("UTC")
        validate_bars(new_df)
        frames[symbol] = new_df

    dates = frames[protocol["universe"][0]].index
    close_df = pd.DataFrame({s: frames[s]["Close"].astype(float) for s in protocol["universe"]}, index=dates)
    months = pd.Series(dates.month, index=dates)
    is_month_end = (months != months.shift(-1)).values
    cols = sorted(protocol["universe"])
    w_df = pd.DataFrame(0.0, index=dates, columns=cols)

    # Carry forward active holdout weights only from start session onward
    current = {}
    in_holdout = False
    for t, ts in enumerate(dates):
        d_str = ts.tz_convert("America/New_York").date().isoformat()
        if d_str >= start and (not in_holdout or is_month_end[t]):
            in_holdout = True
            current = core_blend_weights(
                close_df.iloc[: t + 1],
                m2_weight=protocol["candidate"]["m2_weight"],
                paa_weight=protocol["candidate"]["paa_weight"],
                m2_sma=protocol["candidate"]["m2_sma"],
                paa_sma=protocol["candidate"]["paa_sma"],
                paa_vol_cap=protocol["candidate"]["paa_vol_cap"],
            )
        for s, val in current.items():
            if s in w_df.columns:
                w_df.iloc[t, w_df.columns.get_loc(s)] = float(val)

    sim_out = simulate_portfolio(frames, w_df, initial=100000.0, costs=PortfolioCosts(**protocol["costs"]))
    generation = Path(tempfile.mkdtemp(prefix=".pending-", dir=root))
    for symbol, frame in frames.items():
        frame.to_csv(generation / f"{symbol}.csv")
    summary = {
        "experiment_id": protocol["experiment_id"],
        "last_session": session,
        "kind": "SIMULATED_MACRO_CORE_SHADOW",
        "metrics": sim_out["metrics"],
        "equity": sim_out["metrics"]["final_equity"],
        "target_weights_next_open": {k: round(float(v), 4) for k, v in current.items()},
        "fills": sim_out["fills"],
        "promotion": evaluate({}, cannot_promote_before=protocol["cannot_promote_before"]),
    }
    (generation / "result.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    dest = root / session
    if dest.exists():
        if (dest / "result.json").read_bytes() != (generation / "result.json").read_bytes():
            raise ValueError("Existing macro generation differs; manual recovery required")
    else:
        os.replace(generation, dest)

    pointer = root / "state.pending.json"
    pointer.write_text(json.dumps({"last_session": session, "identity": identity}, indent=2), encoding="utf-8")
    os.replace(pointer, state_file)
    status_file.write_text(
        json.dumps({k: v for k, v in summary.items() if k != "fills"}, indent=2),
        encoding="utf-8",
    )
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--protocol", default="research/experiments/macro-etf-2026-12-15.json")
    parser.add_argument("--halt-on-gap", action="store_true")
    args = parser.parse_args()
    try:
        advance_macro_shadow(args.output, protocol_path=args.protocol, halt_on_gap=args.halt_on_gap)
    except MissedMacroShadowSessionError as exc:
        print("ERROR:", exc)
        sys.exit(1)
