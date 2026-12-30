\set ON_ERROR_STOP on
\getenv app_pw APP_PASSWORD
\getenv migration_pw MIGRATION_PASSWORD
CREATE ROLE store_migrate LOGIN PASSWORD :'migration_pw';
CREATE ROLE store_app LOGIN PASSWORD :'app_pw';
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE,CREATE ON SCHEMA public TO store_migrate;
GRANT USAGE ON SCHEMA public TO store_app;
