# G. Data and Integration Map

| System / Source | Purpose | API Availability | Auth & Permissions | Read / Write Scope | Browser / Fallback Strategy |
|---|---|---|---|---|---|
| **Salesforce (Trinity Solar Org)** | System of record: Opportunity Dashboard, Cases, Chatter, Sales Calendar | Blocked by employer IT; no admin rights (VERIFIED) | User SSO (no service account) | **Read-only** (Pipeline stages, Track C, Cases) | **MVP:** Manual CSV export. **V1.1:** Read-only authenticated browser capture. |
| **Microsoft Outlook / Business Email** | Customer & internal email correspondence | Blocked by employer IT (VERIFIED) | User OAuth (unavailable) | **None** in MVP | User copies approved drafts into Outlook. |
| **iPhone Messages / SMS / WhatsApp** | Customer texting & follow-ups | No API; iMessage failed on work PC (VERIFIED) | Device-level | **None** in MVP | User sends approved drafts manually; future sanctioned SMS gateway. |
| **Proposal & Finance Portals** (`OneDRAW`, `LightReach`, `Sunnova`, `Enfin`, `OneDoc`) | System design, financing quotes, contracts | Not verified | User login | **Read-only** via exported PDFs | Rep uploads quote/proposal PDFs to Handl. |
| **Utility & Incentive Portals** (`O&R`, `ConEd`, `Central Hudson`, `NYSERDA`, `Tesla`) | Tariff rates, incentives, meter/battery data | Public web / no unified API | Public or customer-authorized | **Read-only** | Rep uploads utility bills; Handl references verified public tariff/incentive docs. |
| **Public Property Data** (`Westchester DataHub`, `Redfin`) | Lead/property research | Public ArcGIS endpoint (verified in David's audit) | Public | **Read-only** | Optional enrichment in V2+. |
