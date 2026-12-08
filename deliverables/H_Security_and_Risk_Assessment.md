# H. Security and Risk Assessment

## 1. Sensitive Data Categories
- **Customer PII:** Names, addresses, phone numbers, email addresses.
- **Financial & Utility Records:** Electric/gas bills, account/meter numbers, government IDs, property deeds, ACH details.
- **Commercial/Legal:** Signed contracts, financing terms, mandatory legal disclaimers.

## 2. Threat Model & Controls

| Threat / Risk | Evidence / Context | Recommended Control |
|---|---|---|
| **Unauthorized CRM/Email Access** | Employer blocks Salesforce & Outlook connectors | Never store employer credentials or bypass SSO/MFA. Use manual CSV/PDF uploads or strictly read-only, user-authenticated browser sessions. |
| **Compliance / Disclaimer Removal** | Observed Nov 23: rep requested proposal disclaimers be removed | Hardcode deterministic disclaimer-preservation checks; block export/approval if required legal text is missing. |
| **TCPA / Bulk SMS Violations** | Bulk SMS campaigns (`T-016`) carry high legal risk | Do not automate bulk SMS in MVP. Require sanctioned gateway + verified opt-in/opt-out + per-batch approval in V2+. |
| **Prompt Injection via Customer Docs/Emails** | Malicious text inside uploaded PDFs or customer replies | Treat all uploaded PDFs and customer messages as untrusted data; isolate extraction prompts from tool-execution permissions. |
| **Cross-Customer Data Leakage** | 150+ active deals managed concurrently | Enforce strict case-scoped context isolation keyed by Deal/Opportunity ID; redact PII in logs and test fixtures. |
| **Silent Browser Execution Failure** | UI clicks can fail or time out silently | Restrict browser to read-only capture; verify DOM state and row counts after every capture. |
