-- Session core and active mode state (included in session archives and trash)
CREATE TABLE sessions (
 session_id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL CHECK(kind IN ('primary','subagent')),
 root_session_id TEXT NOT NULL REFERENCES sessions DEFERRABLE INITIALLY DEFERRED,
 namespace TEXT NOT NULL DEFAULT 'default' CHECK(length(namespace) BETWEEN 1 AND 128),
 parent_session_id TEXT, delegation_id TEXT, workspace TEXT, model_route TEXT, reasoning_json TEXT,
 approval_mode TEXT NOT NULL CHECK(approval_mode IN ('ask','review','full_auto')),
 unattended INTEGER NOT NULL DEFAULT 0 CHECK(unattended IN (0,1)),
 title TEXT NOT NULL, title_source TEXT NOT NULL, pinned INTEGER NOT NULL, archived INTEGER NOT NULL, tags_json TEXT,
 status TEXT NOT NULL DEFAULT 'idle' CHECK(status IN ('idle','running','suspended','failed')),
 queue_paused INTEGER NOT NULL DEFAULT 0 CHECK(queue_paused IN (0,1)),
 active_run_id TEXT, history_epoch INTEGER NOT NULL DEFAULT 0, last_message_id TEXT,
 media_elided_through_seq INTEGER NOT NULL DEFAULT 0, active_compaction_id TEXT, mode_version INTEGER,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, last_activity_at TEXT NOT NULL,
 UNIQUE(session_id,root_session_id),
 FOREIGN KEY(delegation_id,parent_session_id,root_session_id) REFERENCES delegations(delegation_id,parent_session_id,root_session_id) DEFERRABLE INITIALLY DEFERRED,
 CHECK((kind='primary' AND root_session_id=session_id AND parent_session_id IS NULL AND delegation_id IS NULL)
    OR (kind='subagent' AND root_session_id<>session_id AND parent_session_id<>session_id AND parent_session_id IS NOT NULL AND delegation_id IS NOT NULL)),
 FOREIGN KEY(parent_session_id,root_session_id) REFERENCES sessions(session_id,root_session_id) DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(session_id,active_run_id) REFERENCES runs(session_id,run_id) DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(session_id,last_message_id) REFERENCES messages(session_id,message_id) DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(session_id,active_compaction_id) REFERENCES compactions(session_id,compaction_id) DEFERRABLE INITIALLY DEFERRED,
 FOREIGN KEY(session_id,mode_version) REFERENCES mode_versions(session_id,version) DEFERRABLE INITIALLY DEFERRED
);
CREATE INDEX sessions_list ON sessions(archived,pinned DESC,last_activity_at DESC,session_id);
CREATE INDEX sessions_tree ON sessions(root_session_id,session_id);
CREATE INDEX sessions_parent ON sessions(parent_session_id) WHERE parent_session_id IS NOT NULL;
CREATE INDEX sessions_active_mode ON sessions(session_id,mode_version) WHERE mode_version IS NOT NULL;
CREATE TABLE mode_versions (
 session_id TEXT NOT NULL REFERENCES sessions, version INTEGER NOT NULL CHECK(typeof(version)='integer' AND version>0), modes_json TEXT NOT NULL,
 PRIMARY KEY(session_id,version)
);
-- Execution runs, input queue, and canonical message transcript (archived and trashed)
CREATE TABLE runs (
 run_id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL REFERENCES sessions,
 history_epoch INTEGER NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL, driver_id TEXT NOT NULL,
 status TEXT NOT NULL CHECK(status IN ('queued','running','suspended','completed','terminated')),
 suspend_reason TEXT CHECK(suspend_reason IN ('approval','user_input','child_wait')),
 termination_reason TEXT CHECK(termination_reason IN ('aborted','failed','paused')),
 abort_requested INTEGER NOT NULL, budget_json TEXT, checkpoint_json TEXT NOT NULL, error TEXT,
 created_at TEXT NOT NULL, updated_at TEXT NOT NULL, active_batch_id TEXT,
 UNIQUE(session_id,run_id), CHECK((status='suspended')=(suspend_reason IS NOT NULL)),
 CHECK((status='terminated')=(termination_reason IS NOT NULL))
);
CREATE INDEX runs_session ON runs(session_id);
CREATE TABLE queued_inputs (
 input_id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL REFERENCES sessions, seq INTEGER NOT NULL,
 source TEXT NOT NULL, mode TEXT NOT NULL, owner_activation_id TEXT, history_epoch INTEGER, coalesce_key TEXT,
 status TEXT NOT NULL CHECK(status IN ('pending','held','consumed','cancelled')), payload_json TEXT NOT NULL,
 consumed_by_run_id TEXT, created_at TEXT NOT NULL, UNIQUE(session_id,seq), UNIQUE(session_id,input_id),
 FOREIGN KEY(session_id,consumed_by_run_id) REFERENCES runs(session_id,run_id)
);
CREATE INDEX inputs_pending ON queued_inputs(session_id,status,seq);
CREATE UNIQUE INDEX inputs_coalesce ON queued_inputs(session_id,source,COALESCE(owner_activation_id,''),coalesce_key) WHERE status='pending';
CREATE TABLE messages (
 session_id TEXT NOT NULL REFERENCES sessions, seq INTEGER NOT NULL CHECK(typeof(seq)='integer' AND seq>0),
 message_id TEXT NOT NULL UNIQUE,
 run_id TEXT, turn_id TEXT, role TEXT NOT NULL CHECK(role IN ('user','assistant','tool_result','harness','system')), text_content TEXT, content_json TEXT,
 reasoning_text TEXT, continuation_json TEXT, meta_json TEXT, input_id TEXT UNIQUE, before_mode_version INTEGER,
 created_at TEXT NOT NULL, PRIMARY KEY(session_id,seq), UNIQUE(session_id,message_id),
 CHECK((text_content IS NULL)<>(content_json IS NULL)),
 FOREIGN KEY(session_id,input_id) REFERENCES queued_inputs(session_id,input_id),
 FOREIGN KEY(session_id,run_id) REFERENCES runs(session_id,run_id),
 FOREIGN KEY(session_id,before_mode_version) REFERENCES mode_versions(session_id,version)
);
CREATE INDEX messages_run ON messages(session_id,run_id,seq);
-- Session-owned and pre-session draft resources (session_resources & link tables archived; prepared_resources is local staging)
CREATE TABLE session_resources (
 session_id TEXT NOT NULL REFERENCES sessions, resource_id TEXT NOT NULL, name TEXT NOT NULL, media_type TEXT NOT NULL, created_at TEXT NOT NULL,
 internal INTEGER NOT NULL CHECK(internal IN (0,1)), PRIMARY KEY(session_id,resource_id)
);
CREATE TABLE prepared_resources (
 session_id TEXT NOT NULL, resource_id TEXT NOT NULL, name TEXT NOT NULL, media_type TEXT NOT NULL, created_at TEXT NOT NULL,
 internal INTEGER NOT NULL CHECK(internal IN (0,1)), PRIMARY KEY(session_id,resource_id)
);
CREATE TABLE message_resources (
 session_id TEXT NOT NULL, message_id TEXT NOT NULL, position INTEGER NOT NULL, resource_id TEXT NOT NULL,
 PRIMARY KEY(session_id,message_id,position),
 FOREIGN KEY(session_id,message_id) REFERENCES messages(session_id,message_id) ON DELETE CASCADE,
 FOREIGN KEY(session_id,resource_id) REFERENCES session_resources(session_id,resource_id)
);
-- Tool execution facts and tool-media ownership (archived and trashed)
CREATE TABLE tool_calls (
 session_id TEXT NOT NULL, run_id TEXT NOT NULL, batch_id TEXT NOT NULL, tool_call_id TEXT NOT NULL,
 attempt INTEGER NOT NULL CHECK(attempt>0), seq INTEGER NOT NULL, tool_name TEXT NOT NULL,
 arguments_json TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN (
 'ready','running','waiting_approval','waiting_child','waiting_user','completed','failed','aborted','unknown_outcome')),
 interaction_json TEXT, started_at TEXT, host_json TEXT NOT NULL, authority_json TEXT NOT NULL,
 PRIMARY KEY(session_id,run_id,batch_id,tool_call_id,attempt),
 UNIQUE(session_id,run_id,batch_id,seq,attempt),
 CHECK(status NOT IN ('running','unknown_outcome') OR started_at IS NOT NULL),
 FOREIGN KEY(session_id,run_id) REFERENCES runs(session_id,run_id)
);
CREATE TABLE tool_outcomes (
 session_id TEXT NOT NULL, run_id TEXT NOT NULL, batch_id TEXT NOT NULL, tool_call_id TEXT NOT NULL,
 attempt INTEGER NOT NULL, result_json TEXT NOT NULL, is_error INTEGER NOT NULL, control_json TEXT, notice TEXT,
 PRIMARY KEY(session_id,run_id,batch_id,tool_call_id,attempt),
 FOREIGN KEY(session_id,run_id,batch_id,tool_call_id,attempt) REFERENCES tool_calls
);
CREATE TABLE outcome_resources (
 session_id TEXT NOT NULL, run_id TEXT NOT NULL, batch_id TEXT NOT NULL, tool_call_id TEXT NOT NULL,
 attempt INTEGER NOT NULL, resource_id TEXT NOT NULL, PRIMARY KEY(session_id,run_id,batch_id,tool_call_id,attempt,resource_id),
 FOREIGN KEY(session_id,run_id,batch_id,tool_call_id,attempt) REFERENCES tool_outcomes ON DELETE CASCADE,
 FOREIGN KEY(session_id,resource_id) REFERENCES session_resources(session_id,resource_id)
);
CREATE INDEX outcome_resource_owners ON outcome_resources(session_id,resource_id);
-- Model request context snapshots and compaction lineage (archived and trashed)
CREATE TABLE request_snapshots (
 request_id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL, history_epoch INTEGER NOT NULL,
 model_route TEXT NOT NULL, context_json TEXT NOT NULL, created_at TEXT NOT NULL,
 settled_at TEXT, interrupted INTEGER, response_id TEXT,
 FOREIGN KEY(session_id,run_id) REFERENCES runs(session_id,run_id)
);
CREATE INDEX requests_latest ON request_snapshots(session_id,history_epoch);
CREATE TABLE compactions (
 compaction_id TEXT PRIMARY KEY NOT NULL, session_id TEXT NOT NULL REFERENCES sessions,
 history_epoch INTEGER NOT NULL, through_message_id TEXT NOT NULL, previous_id TEXT,
 summary TEXT NOT NULL, created_at TEXT NOT NULL, media_elided_through_seq INTEGER NOT NULL DEFAULT 0,
 trigger TEXT NOT NULL CHECK(trigger IN ('auto','manual')), strategy_id TEXT NOT NULL, model_route TEXT, covered_message_count INTEGER NOT NULL,
 estimated_tokens_before INTEGER, metrics_after_json TEXT, duration_seconds REAL,
 UNIQUE(session_id,compaction_id),
 FOREIGN KEY(session_id,previous_id) REFERENCES compactions(session_id,compaction_id)
);
-- Subagent delegation contracts (archived and trashed)
CREATE TABLE delegations (
 delegation_id TEXT PRIMARY KEY NOT NULL, root_session_id TEXT NOT NULL, parent_session_id TEXT NOT NULL,
 parent_run_id TEXT NOT NULL, idempotency_key TEXT NOT NULL, task TEXT NOT NULL, definition_json TEXT NOT NULL,
 execution_mode TEXT NOT NULL, budget_json TEXT, child_session_id TEXT UNIQUE, status TEXT NOT NULL,
 result_json TEXT, revision INTEGER NOT NULL, authority_json TEXT NOT NULL,
 parent_batch_id TEXT, parent_tool_call_id TEXT, closed INTEGER NOT NULL, UNIQUE(root_session_id,idempotency_key),
 UNIQUE(delegation_id,parent_session_id,root_session_id),
 FOREIGN KEY(parent_session_id,root_session_id) REFERENCES sessions(session_id,root_session_id),
 FOREIGN KEY(parent_session_id,parent_run_id) REFERENCES runs(session_id,run_id)
);
CREATE INDEX delegations_parent ON delegations(root_session_id,parent_run_id);
CREATE INDEX delegations_parent_run ON delegations(parent_run_id);
-- Scheduled automation tasks and executions (home-local; excluded from session archives)
CREATE TABLE tasks (
 task_id TEXT PRIMARY KEY NOT NULL, title TEXT NOT NULL, schedule_json TEXT NOT NULL, target_json TEXT NOT NULL,
 revision INTEGER NOT NULL, enabled INTEGER NOT NULL, next_run_at TEXT, status TEXT NOT NULL,
 active_execution_id TEXT, last_execution_id TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE task_executions (
 execution_id TEXT PRIMARY KEY NOT NULL, task_id TEXT NOT NULL REFERENCES tasks ON DELETE CASCADE,
 scheduled_at TEXT NOT NULL, session_id TEXT NOT NULL, run_id TEXT NOT NULL, status TEXT NOT NULL,
 result_json TEXT, task_revision INTEGER NOT NULL, claimed_at TEXT NOT NULL, cancel_requested INTEGER NOT NULL, awaiting_approval INTEGER NOT NULL,
 error TEXT, target_json TEXT NOT NULL, ended_at TEXT, UNIQUE(task_id,scheduled_at)
);
CREATE UNIQUE INDEX executions_run ON task_executions(run_id);
-- Home-global usage and billing ledger (usage_bindings is archived with sessions; entries and audit stay home-local)
CREATE TABLE usage_entries (
 request_id TEXT NOT NULL, session_id TEXT, root_session_id TEXT, run_id TEXT,
 provider TEXT NOT NULL, model TEXT NOT NULL, purpose TEXT NOT NULL, owner_id TEXT,
 input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cost_microusd INTEGER, endpoint_id TEXT, workspace TEXT, billing_mode TEXT NOT NULL,
 cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL, run_kind TEXT, occurred_at TEXT NOT NULL,
 entry_id TEXT NOT NULL PRIMARY KEY
);
CREATE UNIQUE INDEX usage_identity ON usage_entries(
 purpose,COALESCE(run_id,owner_id),provider,COALESCE(endpoint_id,''),model,request_id
);
CREATE TABLE usage_audit (
 sequence INTEGER PRIMARY KEY, event_type TEXT NOT NULL CHECK(event_type IN ('record','replace','reset')),
 entry_id TEXT REFERENCES usage_entries, at TEXT NOT NULL, note TEXT, revision INTEGER,
 input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_write_tokens INTEGER,
 cost_microusd INTEGER, selection_json TEXT
);
CREATE TABLE usage_adjustments (
 entry_id TEXT PRIMARY KEY REFERENCES usage_entries, sequence INTEGER NOT NULL REFERENCES usage_audit
) WITHOUT ROWID;
CREATE VIEW billed_usage AS
SELECT e.entry_id,e.request_id,e.provider,e.model,e.session_id,e.run_id,e.root_session_id,e.purpose,
       e.owner_id,e.endpoint_id,e.workspace,e.billing_mode,e.run_kind,e.occurred_at,
       COALESCE(a.input_tokens,e.input_tokens) AS input_tokens,
       COALESCE(a.output_tokens,e.output_tokens) AS output_tokens,
       COALESCE(a.cache_read_tokens,e.cache_read_tokens) AS cache_read_tokens,
       COALESCE(a.cache_write_tokens,e.cache_write_tokens) AS cache_write_tokens,
       CASE WHEN a.sequence IS NULL THEN e.cost_microusd ELSE a.cost_microusd END AS cost_microusd,
       COALESCE(a.revision,1) AS revision,a.at AS modified_at,a.note
  FROM usage_entries e LEFT JOIN usage_adjustments u USING(entry_id)
  LEFT JOIN usage_audit a ON a.sequence=u.sequence
 WHERE a.sequence IS NULL OR a.event_type='replace';
CREATE TABLE usage_bindings (
 session_id TEXT NOT NULL, request_id TEXT NOT NULL, binding TEXT NOT NULL,
 PRIMARY KEY(session_id,binding,request_id)
);
CREATE INDEX usage_run ON usage_entries(run_id);
CREATE INDEX usage_session_request ON usage_entries(session_id,request_id);
CREATE INDEX usage_tree ON usage_entries(root_session_id);
CREATE INDEX usage_period ON usage_entries(occurred_at,provider);

-- Session branch/side lineage (archived and trashed)
CREATE TABLE session_lineage (
 session_id TEXT PRIMARY KEY REFERENCES sessions, source_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('branch','side')), fork_message_id TEXT, fork_run_id TEXT,
 source_epoch INTEGER NOT NULL, source_seq INTEGER NOT NULL
);
CREATE INDEX lineage_source ON session_lineage(source_id,kind);
-- Session tool approvals (home-local, never archived or trashed)
CREATE TABLE session_tool_grants (
 session_id TEXT NOT NULL REFERENCES sessions ON DELETE CASCADE,
 identity TEXT NOT NULL, binding_json TEXT NOT NULL, base_dir TEXT NOT NULL,
 PRIMARY KEY(session_id, identity)
);
-- Recycle bin and interrupted-move recovery sentinels (home-local)
CREATE TABLE trash_trees (
 trash_id TEXT PRIMARY KEY, root_session_id TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE trash_records (
 trash_id TEXT NOT NULL REFERENCES trash_trees, table_name TEXT NOT NULL, position INTEGER NOT NULL,
 records_json TEXT NOT NULL, PRIMARY KEY(trash_id,table_name,position)
);
