-- The voice assistant can propose a Squad chat message (postSquadMessage). Like its other proposals, nothing is posted until
-- the employee approves it in the app; the Squad chat route then checks the squad lock again and posts it under their name.
ALTER TABLE voice_actions DROP CONSTRAINT voice_actions_kind_check;
ALTER TABLE voice_actions ADD CONSTRAINT voice_actions_kind_check
    CHECK (kind IN ('access_request', 'kt_request', 'onboarding_task', 'leave_request', 'squad_message'));
