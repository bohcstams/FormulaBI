# FormulaBI

A Formula 1 Business Intelligence system combining historical data (1950–present) from Jolpica-F1 with post-2023 telemetry, weather, and race control data from OpenF1, visualized in Power BI.

## 1. Set Up the Database

Start the PostgreSQL 16 container using Docker Compose:

```bash
docker compose -f db/docker-compose.yml up -d
```

This starts `formulabi-postgres` on `localhost:5432` (database/user/password: `formulabi`) and automatically initializes the `etl`, `stg`, and `dwh` schemas from `db/init/`.

## 2. Populate the Database (ETL)

1. Install **Pentaho Data Integration** (Spoon/Kitchen) and place the PostgreSQL JDBC `.jar` into `data-integration/lib/`.
2. Run **`etl/job_init_all.kjb`** (in Spoon or via `Kitchen.bat`):
   ```bat
   Kitchen.bat /file:"etl\job_init_all.kjb" /level:Basic
   ```
   This downloads and loads the historical Jolpica CSV dump from 1950 (`job_load_dump.kjb`), then runs `job_weekly_update.kjb` to fetch recent race weekends from the Jolpica & OpenF1 APIs and populate all `dwh` dimension and fact tables.
3. For ongoing weekly updates, run `etl/run_weekly_update.bat` (or schedule it in Windows Task Scheduler).

## 3. View the Power BI Report

1. Open **`FormulaBI.pbix`** in **Microsoft Power BI Desktop**.
2. Click **Home → Refresh** to pull the populated `dwh` tables from `localhost:5432` (`formulabi`).
