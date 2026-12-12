-- app: the "application" that generates the workload (owner of the tables).
-- advisor: what pg-ai-advisor connects as — read-only data access + statistics, nothing else.
CREATE ROLE app LOGIN PASSWORD 'app';
CREATE ROLE advisor LOGIN PASSWORD 'advisor';
GRANT pg_read_all_data, pg_read_all_stats TO advisor;
ALTER ROLE advisor SET default_transaction_read_only = on;
ALTER ROLE advisor SET statement_timeout = '60s';
GRANT ALL ON ALL TABLES IN SCHEMA public TO app;
