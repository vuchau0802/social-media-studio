def upgrade(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS generation_cost_reconciliations (
            usage_id INTEGER PRIMARY KEY REFERENCES generation_usage(id),
            charged_micro_usd INTEGER NOT NULL CHECK (charged_micro_usd >= 0),
            reason TEXT NOT NULL,
            reconciled_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
