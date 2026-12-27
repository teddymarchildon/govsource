-- Drafts whose only remaining problem is wording go to the editor with the checker's
-- notes. Factual, timing, status and omission failures are still withheld, and these
-- drafts can never be published automatically.
create function public.brief_wording_review_only(p_verification jsonb) returns boolean
language sql immutable security invoker set search_path='' as $$
 select coalesce(
  p_verification @> '{"passed":false,"deterministic_passed":true,"factually_accurate":true,"status_correct":true}'::jsonb
  and p_verification->'material_omissions'='[]'::jsonb
  and p_verification->'editorial_quality' @> '{"reader_value":true,"adds_explanation":true,"context_not_metadata":true,"paraphrases_sources":true,"timing_clear":true}'::jsonb
  and (p_verification->'editorial_quality' @> '{"no_filler":false}'::jsonb
   or p_verification->'editorial_quality' @> '{"plain_language":false}'::jsonb)
  and nullif(btrim(p_verification->>'editor_notes'),'') is not null
  and jsonb_path_exists(p_verification,'strict $.claims[0]',silent=>true)
  and not jsonb_path_exists(p_verification,'$.claims[*] ? (!(@.supported == true))'),false);
$$;
revoke all on function public.brief_wording_review_only(jsonb) from public,anon,authenticated;
grant execute on function public.brief_wording_review_only(jsonb) to service_role;

-- Attempts keep the checker's real verdict: a wording-only draft is stored as not passed.
create or replace function public.finish_brief_job(p_id bigint,p_token uuid,p_status text,p_reason text,p_draft jsonb default null,p_verification jsonb default null,p_writer text default '',p_verifier text default '',p_prompt text default '') returns void language plpgsql security invoker set search_path='' as $$
begin
 if p_status not in ('verified','retry','withheld','skipped') then raise exception 'Invalid completion state'; end if;
 perform 1 from public.brief_job where id=p_id and status='processing' and lease_token=p_token and lease_until>now() for update;
 if not found then raise exception 'Job lease lost'; end if;
 if p_draft is not null then
 insert into public.brief_attempt(job_id,draft,verification,passed,prompt_version,writer_model,verifier_model)
 values(p_id,p_draft,coalesce(p_verification,'{}'),p_status='verified' and coalesce((p_verification->>'passed')::boolean,false),p_prompt,p_writer,p_verifier);
 end if;
 if p_status='verified' and (p_draft is null or not public.brief_wording_review_only(p_verification)) and (p_draft is null or coalesce((p_verification->>'passed')::boolean,false)=false or coalesce((p_verification->>'deterministic_passed')::boolean,false)=false) then raise exception 'Verification required'; end if;
 update public.brief_job set status=case when p_status='retry' and attempts>=3 then 'withheld' else p_status end,
 reason=left(p_reason,2000),last_error=case when p_status in ('retry','withheld') then left(p_reason,2000) else null end,
 lease_token=null,lease_until=null,updated_at=now(),next_attempt_at=now()+interval '30 minutes' where id=p_id;
end $$;

create or replace function public.stage_verified_brief(p_job bigint) returns bigint language plpgsql security invoker set search_path='' as $$
declare j public.brief_job; a public.brief_attempt; c public.brief_source_change; cfg public.brief_pipeline_settings; result bigint; s text; d jsonb; wording boolean;
begin
 select * into cfg from public.brief_pipeline_settings where id for update;
 select * into j from public.brief_job where id=p_job for update;
 if j.brief_id is not null then return j.brief_id; end if;
 if (not cfg.editorial_review_required and j.manual_request_id is null) or j.status<>'verified' then return null; end if;
 s:=case j.source_type when 'bill' then 'congress' when 'cluster' then 'courtlistener' else 'federal_register' end;
 perform 1 where public.brief_source_ready(j.source_type,j.item_id);
 if not found then return null; end if;
 select * into c from public.brief_source_change where item_type=j.source_type and item_id=j.item_id for share;
 if c.revision is distinct from j.source_revision or public.brief_source_bundle(j.source_type,j.item_id) is distinct from j.source_metadata then return null; end if;
 select * into a from public.brief_attempt where job_id=j.id order by id desc limit 1;
 wording:=found and public.brief_wording_review_only(a.verification);
 if not wording and (a.id is null or not a.passed or a.verification->>'passed'<>'true' or a.verification->>'deterministic_passed'<>'true') then raise exception 'Verified evidence required'; end if;
 -- Older factual-only verification must be screened and written under the new rubric.
 if not wording and not public.brief_editorial_quality_passes(a.verification->'editorial_quality') then
   update public.brief_job set status='retry',attempts=0,next_attempt_at=now(),
     reason='Editorial quality re-screen required',updated_at=now() where id=j.id;
   return null;
 end if;
 -- Corrections never overwrite public copy without an editor's intervention.
 if j.target_brief_id is not null then
   update public.brief_job set status='withheld',reason='Correction requires editorial review of the saved verified attempt',updated_at=now() where id=j.id;
   return null;
 end if;
 if j.manual_request_id is null and exists(select 1 from public.brief b where b.primary_item_id=j.item_id
 and b.primary_item_type in (j.item_type,j.source_type)
 and b.generation_metadata->>'development_key'=j.development_key) then
 update public.brief_job set status='withheld',reason='This development already has a brief',updated_at=now() where id=j.id;
 return null;
 end if;
 d:=a.draft;
 insert into public.brief(title,slug,dek,points,context_markdown,primary_item_type,primary_item_id,policy_areas,sources,author_name,status,published_at,auto_generated,editor_notes,generation_metadata)
 values(d->>'title',d->>'slug',d->>'dek',d->'points',nullif(d->>'context_markdown',''),j.item_type,j.item_id,
 array(select jsonb_array_elements_text(d->'policy_areas')),d->'sources','GovSource Briefs','review',null,true,
 case when wording then left(a.verification->>'editor_notes',12000) end,
 jsonb_build_object('pipeline','continuous-v1','job_id',j.id,'attempt_id',a.id,'fingerprint',j.fingerprint,'development_key',j.development_key,'manual_request_id',j.manual_request_id,'original_brief_id',(select original_brief_id from public.brief_generation_request where id=j.manual_request_id),'prompt_version',a.prompt_version,'writer_model',a.writer_model,'verifier_model',a.verifier_model)
 || case when wording then '{"wording_review":true}'::jsonb else '{}'::jsonb end) returning id into result;
 insert into public.brief_related_item(brief_id,item_type,item_id,relation_role,sort_order)
 select result,b.primary_item_type,b.primary_item_id,'Earlier coverage',0 from public.brief b
 where b.primary_item_id=j.item_id and b.primary_item_type in (j.item_type,j.source_type) and b.id<>result limit 1 on conflict do nothing;
 update public.brief_job set brief_id=result,updated_at=now() where id=j.id;
 return result;
end $$;

-- Automatic publication skips wording-only drafts; they wait for editorial review.
create or replace function public.publishable_brief_jobs(p_limit integer default 10) returns table(id bigint) language sql stable security invoker set search_path='' as $$
 select j.id from public.brief_job j join public.brief_source_change c on c.item_type=j.source_type and c.item_id=j.item_id
 where j.status='verified' and j.brief_id is null and c.revision=j.source_revision and public.brief_source_ready(j.source_type,j.item_id)
 and (j.manual_request_id is not null or (select s.editorial_review_required from public.brief_pipeline_settings s where s.id)
  or not coalesce((select public.brief_wording_review_only(a.verification) from public.brief_attempt a where a.job_id=j.id order by a.id desc limit 1),false))
 order by j.priority desc,j.created_at limit greatest(1,least(p_limit,100));
$$;
