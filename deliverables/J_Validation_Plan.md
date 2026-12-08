# J. Validation Plan

## 1. Representative Test Scenarios (Synthetic / Redacted Data)
1. **Morning Pipeline Triage:** Ingest a 180-row synthetic Salesforce CSV containing Stage-4 deals >14 days, Track C (missing electric bill) flags, and open cases. Verify 100% deterministic flagging.
2. **Utility Bill Extraction:** Upload a redacted multi-page electric bill PDF; verify extracted kWh, rate tier, and meter ID match ground truth with page citations.
3. **Bilingual Proposal Recap + Compliance Guardrail:** Generate an English and Spanish recap from a synthetic LightReach/Sunnova quote PDF. Attempt to strip the disclaimer; verify Handl blocks approval.
4. **SSO Session Expiry Recovery:** Simulate an expired Salesforce browser session mid-capture; verify Handl pauses cleanly, prompts re-auth, and preserves queue state.

## 2. Success Criteria & Reliability Metrics
- **Deterministic Triage Accuracy:** 100% match on Stage-4 >14-day and Track C rules.
- **Extraction Accuracy:** ≥98% accuracy on kWh/rate totals with mandatory human verification before quoting.
- **Zero Unauthorized Sends:** 0% external messages sent without explicit `APPROVED` state in the audit log.
- **Time-to-Draft:** <5 seconds for briefs and standard follow-up drafts.

## 3. User Acceptance Testing (UAT) & Feedback Loop
- Run 2-week shadow/pilot with participating Trinity Solar reps.
- Collect lightweight thumbs-up/down + edit-distance metrics on drafted messages (measuring how much reps edit drafts before sending) rather than intrusive daily check-in prompts.
