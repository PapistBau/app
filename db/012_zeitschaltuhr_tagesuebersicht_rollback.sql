-- Rückweg zu db/012: Zeitschaltuhr, Funktion und gespeicherten GitHub-Schlüssel entfernen.
-- Danach den Schlüssel auch bei GitHub löschen (Settings → Developer settings → Fine-grained tokens).
select cron.unschedule('tagesuebersicht') where exists (select 1 from cron.job where jobname = 'tagesuebersicht');
drop function if exists public.tagesuebersicht_anstossen();
delete from vault.secrets where name = 'github_tagesuebersicht';
drop extension if exists pg_cron;
drop extension if exists pg_net;
