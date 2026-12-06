import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from sqlalchemy import create_engine
from app.database import Base
from app import models  # register complete metadata
from app.db_migrations import run_auto_migration


class GoPayMigrationTests(unittest.TestCase):
    def test_existing_database_migration_is_additive_idempotent_and_preserves_legacy_rows(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'existing.db'
            engine = create_engine('sqlite:///' + str(path))
            Base.metadata.create_all(engine)
            engine.dispose()
            db = sqlite3.connect(path)
            # Model an existing pre-integration installation without copying customer data.
            db.execute('DROP INDEX ix_redemption_codes_bound_team_id')
            db.execute('DROP INDEX ix_redemption_codes_issued_by_request_id')
            for name in ['bound_team_id', 'bound_workspace_id', 'issued_by_request_id']:
                db.execute('ALTER TABLE redemption_codes DROP COLUMN ' + name)
            db.execute('ALTER TABLE teams DROP COLUMN managed_seat_type')
            db.execute('ALTER TABLE teams DROP COLUMN last_token_refresh_at')
            db.execute("INSERT INTO teams(id,email,account_id,access_token_encrypted,current_members,max_members,status,pool_type) VALUES(1,'legacy@example.test','legacy-space','unchanged-cipher',4,6,'active','normal')")
            db.execute("INSERT INTO redemption_codes(id,code,status,pool_type) VALUES(1,'LEGACY-CODE','unused','normal')")
            db.commit()
            before_team = db.execute('SELECT email,account_id,access_token_encrypted,current_members,max_members,status,pool_type FROM teams').fetchone()
            before_code = db.execute('SELECT code,status,pool_type FROM redemption_codes').fetchone()
            db.close()
            with patch('app.db_migrations.get_db_path', return_value=path):
                run_auto_migration()
                run_auto_migration()
            db = sqlite3.connect(path)
            self.assertEqual(before_team, db.execute('SELECT email,account_id,access_token_encrypted,current_members,max_members,status,pool_type FROM teams').fetchone())
            self.assertEqual(before_code, db.execute('SELECT code,status,pool_type FROM redemption_codes').fetchone())
            self.assertIsNone(db.execute('SELECT managed_seat_type FROM teams').fetchone()[0])
            self.assertIsNone(db.execute('SELECT last_token_refresh_at FROM teams').fetchone()[0])
            self.assertEqual(db.execute('SELECT bound_team_id,bound_workspace_id,issued_by_request_id FROM redemption_codes').fetchone(), (None, None, None))
            db.close()


if __name__ == '__main__':
    unittest.main()
