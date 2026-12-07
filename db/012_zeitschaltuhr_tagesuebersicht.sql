-- Zeitschaltuhr für die Tagesübersicht (Wunsch Andy 07.12.2026: Mail um 5:00 Uhr, egal ob der PC an ist).
-- Die Datenbank stößt jeden Morgen den GitHub-Ablauf "Tagesübersicht" an. Tabellen bleiben unverändert.
-- Der GitHub-Schlüssel liegt verschlüsselt im Supabase-Tresor (vault) unter dem Namen 'github_tagesuebersicht';
-- eingetragen wird er über scripts/github_schluessel.ps1 (nie im Klartext in Dateien oder im Chat).
-- Zeiten in UTC: 03:00 und 04:00 → eine davon ist immer 5:00 Uhr deutscher Zeit (Sommer/Winter).
-- Der Lauf um 4:00 Uhr deutscher Zeit (Winter) verschickt nichts: der Ablauf sendet erst ab 5 Uhr.
-- Rückweg: db/012_zeitschaltuhr_tagesuebersicht_rollback.sql

create extension if not exists pg_net;
create extension if not exists pg_cron;

create or replace function public.tagesuebersicht_anstossen() returns bigint
language plpgsql security definer set search_path = '' as $$
declare
  schluessel text;
begin
  select decrypted_secret into schluessel from vault.decrypted_secrets where name = 'github_tagesuebersicht';
  if schluessel is null then
    raise exception 'Kein GitHub-Schluessel hinterlegt (scripts/github_schluessel.ps1)';
  end if;
  return net.http_post(
    url := 'https://api.github.com/repos/PapistBau/app/actions/workflows/tagesuebersicht.yml/dispatches',
    body := '{"ref":"main"}'::jsonb,
    headers := jsonb_build_object(
      'Authorization', 'Bearer ' || schluessel,
      'Accept', 'application/vnd.github+json',
      'X-GitHub-Api-Version', '2022-11-28',
      'User-Agent', 'PapistBau-Zeitschaltuhr',
      'Content-Type', 'application/json'),
    timeout_milliseconds := 20000);
end $$;

-- nur die Datenbank selbst darf das aufrufen, nicht die App oder Fremde über die Schnittstelle
revoke all on function public.tagesuebersicht_anstossen() from public, anon, authenticated;

select cron.schedule('tagesuebersicht', '0 3,4 * * *', 'select public.tagesuebersicht_anstossen()');
