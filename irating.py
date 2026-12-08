from __future__ import annotations

import argparse
import math
import os
from dataclasses import dataclass

import pandas as pd

# iRacing iRating constants
STARTING_IRATING = 1350
BR1 = 1600.0 / math.log(2.0)  # ~2308.312 scaling constant


@dataclass(frozen=True)
class DbConfig:
    host: str = os.getenv("PGHOST", "localhost")
    port: int = int(os.getenv("PGPORT", "5432"))
    dbname: str = os.getenv("PGDATABASE", "formulabi")
    user: str = os.getenv("PGUSER", "formulabi")
    password: str = os.getenv("PGPASSWORD", "formulabi")


def get_connection(cfg: DbConfig):
    """Connect to PostgreSQL using psycopg (v3) or psycopg2."""
    try:
        import psycopg

        return psycopg.connect(
            host=cfg.host,
            port=cfg.port,
            dbname=cfg.dbname,
            user=cfg.user,
            password=cfg.password,
        )
    except ImportError:
        try:
            import psycopg2

            return psycopg2.connect(
                host=cfg.host,
                port=cfg.port,
                dbname=cfg.dbname,
                user=cfg.user,
                password=cfg.password,
            )
        except ImportError as exc:
            raise SystemExit(
                "No PostgreSQL driver found. Install one with:\n"
                "  pip install psycopg[binary] pandas matplotlib"
            ) from exc


RACE_RESULTS_QUERY = """
SELECT
    dr.race_key,
    dr.season_year,
    dr.round,
    dr.race_name,
    dr.race_date,
    dd.driver_key,
    dd.jolpica_driver_id,
    dd.given_name || ' ' || dd.family_name AS driver_name,
    fr.grid_pos,
    fr.finish_pos,
    fr.position_text,
    fr.laps_completed,
    fr.status,
    fr.is_dnf
FROM dwh.fact_race_results fr
JOIN dwh.dim_race dr   ON dr.race_key   = fr.race_key
JOIN dwh.dim_driver dd ON dd.driver_key = fr.driver_key
WHERE fr.is_current = TRUE
ORDER BY dr.season_year ASC, dr.round ASC, fr.finish_pos ASC NULLS LAST;
"""


def load_race_results(cfg: DbConfig) -> pd.DataFrame:
    """Load all current race results from PostgreSQL into a DataFrame."""
    with get_connection(cfg) as conn:
        df = pd.read_sql_query(RACE_RESULTS_QUERY, conn)
    return df


def classify_entries(race_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Filter a single race's entries according to the rules:
      - Exclude drivers who failed to qualify (DNQ / DNPQ).
      - Include drivers who qualified but did not start (DNS / Withdrawn).
    Returns (starters_df, dns_df).
    """
    pos_text = race_df["position_text"].fillna("").str.upper()
    status = race_df["status"].fillna("").str.lower()

    is_dnq = (
        (pos_text == "F")
        | status.str.contains("did not qualify", regex=False)
        | status.str.contains("did not prequalify", regex=False)
    )
    qualified = race_df[~is_dnq].copy()

    is_dns = (
        (pos_text == "W")
        | status.str.contains("did not start", regex=False)
        | (status == "withdrawn")
    )
    starters = qualified[~is_dns].copy()
    dns = qualified[is_dns].copy()
    return starters, dns


def assign_finishing_ranks(starters: pd.DataFrame, dns: pd.DataFrame) -> pd.DataFrame:
    """
    Assign 1-indexed finishing positions F_i for the iRating calculation.

    - Starters are ordered by official finish_pos (NULLs last), then laps_completed DESC.
    - Ties in finish_pos (e.g. 1950s shared drives) receive the average rank.
    - DNS drivers are placed at the bottom of the field with their average rank.
    """
    if not starters.empty:
        # Sort starters cleanly; preserve ties on finish_pos
        starters = starters.sort_values(
            by=["finish_pos", "laps_completed"],
            ascending=[True, False],
            na_position="last",
        ).reset_index(drop=True)

        # Sequential 1..S positions, then average across identical finish_pos (shared drives)
        starters["seq_rank"] = range(1, len(starters) + 1)
        has_pos = starters["finish_pos"].notna()
        starters.loc[has_pos, "rank"] = (
            starters.loc[has_pos]
            .groupby("finish_pos")["seq_rank"]
            .transform("mean")
        )
        starters.loc[~has_pos, "rank"] = starters.loc[~has_pos, "seq_rank"].astype(float)
        starters["is_dns"] = False

    if not dns.empty:
        num_starters = len(starters)
        num_dns = len(dns)
        # Average of positions (num_starters + 1) .. (num_starters + num_dns)
        avg_dns_rank = num_starters + (num_dns + 1) / 2.0
        dns = dns.copy()
        dns["rank"] = avg_dns_rank
        dns["is_dns"] = True

    combined = pd.concat([starters, dns], ignore_index=True)
    return combined


def pairwise_expectation(r_i: float, r_j: float) -> float:
    """iRacing pairwise win probability P(i beats j) given pre-race iRatings."""
    exp_i = math.exp(-r_i / BR1)
    exp_j = math.exp(-r_j / BR1)
    num = (1.0 - exp_i) * exp_j
    den = (1.0 - exp_j) * exp_i + num
    if den == 0.0:
        return 0.5
    return num / den


def compute_race_iratings(
    participants: pd.DataFrame,
    current_ratings: dict[int, int],
) -> list[dict]:
    """
    Compute iRating updates for every driver in a single race.
    Returns a list of per-driver race history records.
    """
    n_total = len(participants)
    if n_total < 2:
        return []

    n_dns = int(participants["is_dns"].sum())
    n_starters = n_total - n_dns
    if n_starters <= 0:
        return []

    driver_keys = participants["driver_key"].tolist()
    ranks = participants["rank"].tolist()
    is_dns_list = participants["is_dns"].tolist()
    pre_ratings = [current_ratings.get(dk, STARTING_IRATING) for dk in driver_keys]

    records = []
    for i in range(n_total):
        r_i = pre_ratings[i]
        f_i = ranks[i]

        # Sum pairwise expectations against all other drivers in the race
        expected_score = 0.0
        for j in range(n_total):
            if i == j:
                continue
            expected_score += pairwise_expectation(r_i, pre_ratings[j])

        # Fudge factor: 0 for DNS drivers, standard formula for starters
        if is_dns_list[i]:
            fudge = 0.0
        else:
            fudge = (((n_total - n_dns / 2.0) / 2.0) - f_i) / 100.0

        delta_float = (n_total - f_i - expected_score - fudge) * (200.0 / n_starters)
        new_rating = max(1, round(r_i + delta_float))
        delta_int = new_rating - r_i

        records.append(
            {
                "driver_key": driver_keys[i],
                "irating_before": r_i,
                "irating_delta": delta_int,
                "irating_after": new_rating,
                "rank": f_i,
                "is_dns": is_dns_list[i],
            }
        )

    return records


def calculate_all_iratings(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Iterate through every race chronologically from 1950 onward and compute
    each driver's iRating history and career summary.
    """
    current_ratings: dict[int, int] = {}
    history_rows: list[dict] = []

    # Preserve chronological race order
    race_order = (
        df[["race_key", "season_year", "round", "race_name", "race_date"]]
        .drop_duplicates(subset=["race_key"])
        .sort_values(["season_year", "round"])
    )

    grouped = {rk: grp for rk, grp in df.groupby("race_key", sort=False)}

    for race in race_order.itertuples(index=False):
        race_df = grouped[race.race_key]
        starters, dns = classify_entries(race_df)
        participants = assign_finishing_ranks(starters, dns)

        updates = compute_race_iratings(participants, current_ratings)
        if not updates:
            continue

        meta = participants.set_index("driver_key")[
            ["jolpica_driver_id", "driver_name"]
        ].to_dict("index")

        for upd in updates:
            dk = upd["driver_key"]
            current_ratings[dk] = upd["irating_after"]
            history_rows.append(
                {
                    "race_key": race.race_key,
                    "season_year": race.season_year,
                    "round": race.round,
                    "race_name": race.race_name,
                    "race_date": race.race_date,
                    "driver_key": dk,
                    "jolpica_driver_id": meta[dk]["jolpica_driver_id"],
                    "driver_name": meta[dk]["driver_name"],
                    **upd,
                }
            )

    history_df = pd.DataFrame(history_rows)

    # Build per-driver career summary
    idx_peak = history_df.groupby("driver_key")["irating_after"].idxmax()
    peaks = history_df.loc[
        idx_peak, ["driver_key", "irating_after", "season_year", "race_name"]
    ].rename(
        columns={
            "irating_after": "peak_irating",
            "season_year": "peak_season",
            "race_name": "peak_race",
        }
    )

    idx_last = history_df.groupby("driver_key").tail(1).set_index("driver_key")
    counts = history_df.groupby("driver_key").agg(
        races=("race_key", "count"),
        first_season=("season_year", "min"),
        last_season=("season_year", "max"),
        min_irating=("irating_after", "min"),
    )

    summary_df = (
        counts.join(
            idx_last[["jolpica_driver_id", "driver_name", "irating_after"]].rename(
                columns={"irating_after": "final_irating"}
            )
        )
        .merge(peaks, on="driver_key", how="left")
        .sort_values("peak_irating", ascending=False)
        .reset_index(drop=True)
    )

    return history_df, summary_df


def plot_driver_trajectories(
    history_df: pd.DataFrame,
    summary_df: pd.DataFrame,
    driver_ids: list[str] | None = None,
    top_n: int = 10,
) -> None:
    """Plot iRating trajectories over time using matplotlib."""
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print("\nmatplotlib is not installed; skipping chart (pip install matplotlib).")
        return

    if driver_ids:
        selected = summary_df[
            summary_df["jolpica_driver_id"].isin(driver_ids)
            | summary_df["driver_name"].str.lower().isin([d.lower() for d in driver_ids])
        ]
    else:
        selected = summary_df.head(top_n)

    if selected.empty:
        print("No matching drivers found to plot.")
        return

    plt.figure(figsize=(13, 7))
    for row in selected.itertuples(index=False):
        drv_hist = history_df[history_df["driver_key"] == row.driver_key].sort_values(
            ["season_year", "round"]
        )
        dates = pd.to_datetime(drv_hist["race_date"])
        plt.plot(
            dates,
            drv_hist["irating_after"],
            linewidth=1.8,
            label=f"{row.driver_name} (Peak: {row.peak_irating})",
        )

    plt.axhline(STARTING_IRATING, color="gray", linestyle="--", linewidth=1, alpha=0.7, label="Start (1350)")
    plt.title("Formula 1 Driver iRating History (1950–Present)")
    plt.xlabel("Season")
    plt.ylabel("iRating")
    plt.grid(True, alpha=0.3)
    plt.legend(loc="best", fontsize=9)
    plt.tight_layout()
    plt.show()


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute Formula 1 driver iRatings since 1950.")
    parser.add_argument("--top", type=int, default=25, help="Number of top drivers to print (default: 25).")
    parser.add_argument("--plot", action="store_true", help="Display a matplotlib chart of iRating trajectories.")
    parser.add_argument(
        "--drivers",
        type=str,
        default="",
        help="Comma-separated jolpica_driver_id or driver names to plot (defaults to top 10 by peak iRating).",
    )
    args = parser.parse_args()

    cfg = DbConfig()
    print(f"Connecting to PostgreSQL at {cfg.host}:{cfg.port}/{cfg.dbname}...")
    raw_df = load_race_results(cfg)
    print(f"Loaded {len(raw_df):,} current race result rows across {raw_df['race_key'].nunique():,} races.")

    history_df, summary_df = calculate_all_iratings(raw_df)
    print(
        f"Processed {history_df['race_key'].nunique():,} races "
        f"({history_df['season_year'].min()}–{history_df['season_year'].max()}) "
        f"for {len(summary_df):,} drivers.\n"
    )

    cols = [
        "driver_name",
        "peak_irating",
        "peak_season",
        "peak_race",
        "final_irating",
        "races",
        "first_season",
        "last_season",
    ]
    print(f"=== Top {args.top} Drivers by Peak iRating ===")
    print(summary_df[cols].head(args.top).to_string(index=False))

    print(f"\n=== Top {args.top} Drivers by Final / Latest iRating ===")
    by_final = summary_df.sort_values("final_irating", ascending=False)
    print(by_final[cols].head(args.top).to_string(index=False))

    if args.plot:
        driver_ids = [d.strip() for d in args.drivers.split(",") if d.strip()] or None
        plot_driver_trajectories(history_df, summary_df, driver_ids=driver_ids)


if __name__ == "__main__":
    main()
