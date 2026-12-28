-- Leave court cases out until an opinion's text is stored. A case name alone is a guess,
-- and an approved topic is never revisited. Filtering here also stops cases that are
-- waiting for text from using up each run's record limit.
create or replace function public.get_topic_classification_candidates(
    p_limit integer default 100,
    p_lookback_days integer default 90,
    p_record_type text default 'all'
)
returns table (
    record_type text,
    record_id bigint,
    source_updated_at timestamptz,
    record_data jsonb
)
language sql
stable
security invoker
set search_path = ''
as $$
    with candidate_records as (
        select
            'agency_document'::text as record_type,
            document.id as record_id,
            coalesce(
                document.updated_at at time zone 'UTC',
                document.publication_date::timestamp at time zone 'UTC',
                document.created_at
            ) as source_updated_at,
            jsonb_build_object(
                'id', document.id,
                'remote_document_number', document.remote_document_number,
                'title', document.title,
                'abstract', document.abstract,
                'type', document.type,
                'subtype', document.subtype,
                'publication_date', document.publication_date,
                'signing_date', document.signing_date,
                'president', document.president,
                'html_file_path', document.html_file_path
            ) as record_data
        from public.agency_document document
        where p_record_type in ('all', 'agency_document')
          and coalesce(
                document.updated_at at time zone 'UTC',
                document.publication_date::timestamp at time zone 'UTC',
                document.created_at
              ) >= now() - make_interval(days => greatest(p_lookback_days, 0))
          and not exists (
              select 1
              from public.agency_document_topic assignment
              where assignment.agency_document_id = document.id
                and assignment.assignment_status = 'approved'
          )

        union all

        select
            'cluster'::text as record_type,
            cluster.id as record_id,
            coalesce(
                cluster.source_date_modified,
                cluster.updated_at at time zone 'UTC',
                cluster.date_filed::timestamp at time zone 'UTC',
                cluster.created_at
            ) as source_updated_at,
            jsonb_build_object(
                'id', cluster.id,
                'remote_id', cluster.remote_id,
                'slug', cluster.slug,
                'case_name', cluster.case_name,
                'case_name_short', cluster.case_name_short,
                'date_filed', cluster.date_filed,
                'judges', cluster.judges
            ) as record_data
        from public.cluster cluster
        where p_record_type in ('all', 'cluster')
          and coalesce(
                cluster.source_date_modified,
                cluster.updated_at at time zone 'UTC',
                cluster.date_filed::timestamp at time zone 'UTC',
                cluster.created_at
              ) >= now() - make_interval(days => greatest(p_lookback_days, 0))
          and not exists (
              select 1
              from public.cluster_topic assignment
              where assignment.cluster_id = cluster.id
                and assignment.assignment_status = 'approved'
          )
          and exists (
              select 1
              from public.court_opinion opinion
              where opinion.cluster_id = cluster.id
                and (opinion.text_file_path is not null or opinion.html_file_path is not null)
          )
    ),
    limited_records as (
        select *
        from candidate_records
        order by source_updated_at desc, record_type, record_id desc
        limit least(greatest(p_limit, 1), 500)
    )
    select
        candidate.record_type,
        candidate.record_id,
        candidate.source_updated_at,
        case candidate.record_type
            when 'agency_document' then candidate.record_data || jsonb_build_object(
                'agencies', coalesce((
                    select jsonb_agg(agency.name order by agency.name)
                    from public.agency_agencydocument relationship
                    join public.agency agency on agency.id = relationship.agency_id
                    where relationship.agency_document_id = candidate.record_id
                ), '[]'::jsonb)
            )
            when 'cluster' then candidate.record_data || jsonb_build_object(
                'opinions', coalesce((
                    select jsonb_agg(
                        jsonb_build_object(
                            'type', opinion.type,
                            'text_file_path', opinion.text_file_path,
                            'html_file_path', opinion.html_file_path,
                            'source_sha1', opinion.source_sha1
                        )
                        order by opinion.id
                    )
                    from public.court_opinion opinion
                    where opinion.cluster_id = candidate.record_id
                ), '[]'::jsonb)
            )
        end as record_data
    from limited_records candidate
    order by candidate.source_updated_at desc, candidate.record_type, candidate.record_id desc;
$$;
