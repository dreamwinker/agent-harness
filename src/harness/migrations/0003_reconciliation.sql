alter table tasks drop constraint tasks_status_check;
alter table tasks add constraint tasks_status_check check (
  status in ('created','running','waiting_approval','waiting_reconciliation',
             'succeeded','failed','aborted')
);

alter table effects
  add column version bigint not null default 1 check (version >= 1),
  add column retry_authorized boolean not null default false,
  add column reconciliation jsonb;
