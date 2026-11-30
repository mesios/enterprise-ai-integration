# PLM seed data (synthetic)

These three CSV files seed the mock PLM (`src/plm/mock_plm.py`). **Every part number, BOM, ECO, cost and lead time here is fictional.** Ratings follow common public practice (IEC 60076 / IEEE C57.12.00 voltage classes and power ratings), but nothing is copied from a manufacturer's catalogue or from any employer's data.

| File | One row per | Columns |
|---|---|---|
| `parts.csv` | part revision | `part_id, name, category, revision, lifecycle_status, standard, lead_time_weeks, unit_cost_eur, replacement_part_id, eco_reference` |
| `boms.csv` | product baseline | `bom_id, product_name, voltage_kv, power_mva, standard, cooling, max_noise_db, lifecycle_status` |
| `bom_items.csv` | BOM line | `bom_id, part_id, quantity` |

Current content: 33 parts, 6 BOMs (33/11 kV 26.66 MVA, 115/13.8 kV 40 MVA, 132/33 kV 40 MVA, 220/66 kV 100 MVA, 230/69 kV 100 MVA IEEE, 400/225 kV 250 MVA) and two obsolete parts with an ECO replacement (`ECO-2026-041`, `ECO-2026-058`).

## Rules checked at load time

The loader stops with the file and line number if:

- `lifecycle_status` is not `IN_WORK`, `RELEASED` or `OBSOLETE`;
- an `OBSOLETE` part has no `replacement_part_id` or no `eco_reference`, or the replacement is not in `parts.csv`;
- `voltage_kv` is not written like `400/225 kV` or `33 kV`;
- a `part_id` or `bom_id` appears twice;
- a BOM line points to an unknown BOM or part.

Only `RELEASED` BOMs are used for matching.

## Add a BOM

1. Add the new parts to `parts.csv` (fictional ids, e.g. `TANK-66-20-R1`).
2. Add one row to `boms.csv`, with `lifecycle_status` = `RELEASED`.
3. Add one `bom_items.csv` line per part, with its quantity.
4. Nothing to reset: the database is rebuilt automatically the next time it is opened, because the loader compares a SHA-256 of the three CSV files with the one stored at the last seeding. Restart the app if it is running.
5. Run `python -m pytest -q`: `tests/test_plm.py` checks that the seed loads and that matching still behaves.

To mark a part obsolete, set `lifecycle_status` to `OBSOLETE` and fill `replacement_part_id` and `eco_reference`. The harness then raises the alert and quotes cost and lead time after the ECO.
