-- Read-only role for the scanner app. Re-runnable.  psql -v ro=PASSWORD -f deploy/readonly.sql
SELECT set_config('afia.ro_password', :'ro', false);
DO $$
DECLARE pw text := current_setting('afia.ro_password');
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'scanner_ro') THEN
    EXECUTE format('CREATE ROLE scanner_ro LOGIN PASSWORD %L', pw);
  ELSE
    EXECUTE format('ALTER ROLE scanner_ro PASSWORD %L', pw);
  END IF;
  EXECUTE format('GRANT CONNECT ON DATABASE %I TO scanner_ro', current_database());
END $$;
GRANT USAGE ON SCHEMA public TO scanner_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO scanner_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO scanner_ro;
