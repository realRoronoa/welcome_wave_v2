-- The voice assistant can propose time off (requestLeave). Like its other proposals, nothing is created until the employee
-- confirms it in the app; the Time off rules then apply and a manager decides.
ALTER TABLE voice_actions DROP CONSTRAINT voice_actions_kind_check;
ALTER TABLE voice_actions ADD CONSTRAINT voice_actions_kind_check
    CHECK (kind IN ('access_request', 'kt_request', 'onboarding_task', 'leave_request'));
