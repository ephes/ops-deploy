-- The database of Zulip in the shared cluster: only creates what is missing.
-- Zulip connects over the socket as the system user of the same name, without a password.
select 'create role zulip login' where not exists (select from pg_roles where rolname = 'zulip')
\gexec
select $$create database zulip owner zulip encoding 'UTF8' lc_collate 'C.UTF-8' lc_ctype 'C.UTF-8' template template0$$
where not exists (select from pg_database where datname = 'zulip')
\gexec
revoke connect on database zulip from public;
\connect zulip
-- Search in every language. The migrations run as zulip and may not create an extension.
create extension if not exists pgroonga;
