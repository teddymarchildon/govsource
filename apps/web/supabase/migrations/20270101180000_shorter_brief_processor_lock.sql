-- A processor run that loses the database cannot release its lock, and every later
-- run skips until it expires. GitHub stops that job at 30 minutes, so 35 minutes
-- outlasts any live run. Source syncs can run for hours and keep the longer lock.
-- Keep this above timeout-minutes in .github/workflows/brief-processing.yml.
create or replace function public.begin_brief_source_run(p_source text,p_token uuid) returns boolean language plpgsql security invoker set search_path='' as $$
begin
 update public.brief_source_run set status='running',run_token=p_token,started_at=now(),
 lease_until=now()+case when p_source='processor' then interval '35 minutes' else interval '6 hours' end,error=null
 where source=p_source and (status<>'running' or lease_until<now());
 return found;
end $$;
