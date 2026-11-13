UPDATE langgraph_service.agent_roster
SET roster_document = jsonb_set(
    roster_document,
    '{instance_assignments}',
    '{}'::jsonb,
    true
)
WHERE roster_document IS NOT NULL
  AND NOT (roster_document ? 'instance_assignments');