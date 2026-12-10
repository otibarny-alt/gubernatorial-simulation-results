ODM INTERNAL NOMINATION VOTER VERIFICATION SYSTEM

WHAT THIS VERSION ADDS
1. Central PostgreSQL voting-status database.
2. Each polling officer account is assigned to one polling station.
3. Voter can only be approved for voting when the Kobo assigned station matches the logged-in officer's station.
4. Already-voted status is shared across all polling stations.
5. Entrance approval is atomic in PostgreSQL and can be consumed only once by the voting system.
6. Audit log records verification and entrance-approval events.
7. Admin page can create/disable polling-officer accounts.
8. Kobo remains the source for voter name, polling station and stored passport photograph.

RENDER DEPLOYMENT - IMPORTANT NEW STEP
Create a Render PostgreSQL database and add its INTERNAL DATABASE URL to the web service as:
DATABASE_URL

Keep these existing variables:
KOBO_BASE_URL
KOBO_ASSET_UID
KOBO_API_TOKEN
ID_FIELD
PHOTO_FIELD
FLASK_SECRET_KEY
AUTH_USERNAME
AUTH_PASSWORD_HASH

Add:
AUTH_POLLING_STATION = the exact Kobo polling station label assigned to the bootstrap admin
AUTH_ROLE = admin
ELECTION_ID = ODM_INTERNAL_NOMINATIONS

START COMMAND
gunicorn app:app

BUILD COMMAND
pip install -r requirements.txt

HEALTH CHECK
/health

ADMIN
After signing in as the bootstrap admin:
https://YOUR-SERVICE.onrender.com/admin/officers

Create a separate account for every polling station/officer and assign the exact polling-station label.

OPERATIONAL RULE
The entrance officer should press IDENTITY CONFIRMED — APPROVE FOR VOTING only after positively identifying the voter. The separate voting system marks the voter as VOTED only after the ballot is submitted.

BALLOT SECRECY
This system deliberately stores only whether the voter has voted. It does not store the voter's ballot choice.


V2 POLLING-STATION MATCHING
Officer station assignments can use either:
- the human-readable Kobo polling station label, e.g. Ratta Primary School, OR
- the stored choice value/code, e.g. ratta_primary_school.

The server compares the officer assignment against both forms.


V3 AGENTS-ONLY OFFICERS
- Officer eligibility comes only from the 2027 Agents Recruitment Kobo project.
- Activation verifies national ID + registered phone.
- Polling station is copied from the agent's selected_poll_station1 / poll_station_label.
- Agent position comes from partys_involvement/agent_position.
- Admin cannot manually create polling officers; only view/disable them.
- New Render variable required: AGENTS_ASSET_UID.


V4 - AGENTS CSV MEDIA FALLBACK
------------------------------
Agent activation now searches:
1. 2027 Agents Recruitment Kobo submissions.
2. If no submission is found, agents_registration.csv in that same project's Kobo media.

The application fetches the CSV through Kobo API v2 /assets/{asset_uid}/files/,
then follows the media file's content URL. The file is cached for 5 minutes.

CSV columns used:
national_id_no, phone_no, first_name, middle_name, surname,
county, constituency, ward, poll_station, poll_station_code

Because agents_registration.csv does not contain agent_position, presence in this named
agent registry is treated as an existing registered agent with internal agent_position
'registered_agent'.

Test record from the supplied CSV:
10703460 -> BARNABAS OTIENO OUMA -> RATTA PRIMARY SCHOOL

Optional Render variables:
AGENTS_CSV_FILENAME=agents_registration.csv
AGENTS_CSV_CACHE_SECONDS=300

Admin diagnostics:
GET /api/agent-csv-check?national_id=10703460
POST /api/refresh-agents-csv


V5 - DATABASE SCHEMA MIGRATION FIX
----------------------------------
This version fixes older PostgreSQL databases whose officers table was created before
derived_from_agent and the later agent columns existed.

On startup the app now runs ALTER TABLE ... ADD COLUMN IF NOT EXISTS for:
polling_station_label
polling_station_value
role
active
derived_from_agent
agent_phone
agent_position
agent_submission_id
created_at

The bootstrap administrator is also reinserted/updated from the Render environment
variables on startup.

After deploying V5, restart the Render service once. Then admin login should work.


V6 - USER-FRIENDLY DISPLAY NAMES
--------------------------------
Internal codes are preserved for system matching and database logic, but the screen now
formats them for people.

Examples:
ODM_INTERNAL_NOMINATIONS -> Internal Party Nominations
ratta_primary_school -> Ratta Primary School

This is display-only. It does not change polling-station matching, stored database values,
Kobo values, or election IDs.

V7 LOGIN UX
- Login field now says National ID / Username.
- Login explains that activated officers use their National ID.
- Missing account, inactive account, and wrong password give different messages.
- Login and activation password fields have Show password / Hide password controls.

V8 AGENT CAPACITY AND OPT-OUT
- no_of_poll_stations in county_main.csv is treated as the polling-station stream count.
- Each stream allows 2 active agents.
- Capacity = streams x 2.
- Activation is first-come, first-served.
- PostgreSQL advisory locking prevents simultaneous activations from exceeding capacity.
- When full, additional agents are blocked.
- Active agents can use Opt Out / Release Slot.
- Opt-out immediately frees one slot.
- An opted-out agent can only reactivate later if a slot is available at that moment.
- The administrator page shows stream count, maximum agents and status.

V9 ENHANCED VOTER AUTHENTICATION
--------------------------------
The voter verification result now also displays:
- ID Photo (basics/id_photo)
- ODM Membership Number
- Date of Birth

Passport Photo remains displayed as before.

Default field paths:
ID_PHOTO_FIELD=basics/id_photo
DOB_FIELD=members_particulars/date_of_birth1
MEMBERSHIP_FIELD=members_particulars/odm_membership_no

Membership-number fallbacks are included for older/calculated form versions, including
stored_particulars_confirmed/odm_membership_no_calculation and related confirmation fields.

If a record has no ID-photo attachment or no membership/DOB value, the screen shows
Not available rather than failing verification.

V10 PHOTO ENLARGEMENT
---------------------
Passport Photo and ID Photo can now be tapped/clicked to open a full-screen enlarged view.
The enlarged image uses the original proxied Kobo image and keeps its aspect ratio.
On touch devices, browser pinch-to-zoom can be used for closer inspection.
Tap outside the image, use the close button, or press Escape to close.

V11 - FORGOT PASSWORD / EMAIL RECOVERY
--------------------------------------
Election officers now have a Forgot password? link on the sign-in screen.

Recovery process:
1. Officer enters National ID / Username.
2. System uses the email saved from the agent registration record.
3. A secure one-time password-reset link is emailed to the officer.
4. Link expires after 30 minutes by default.
5. Officer creates a new password.
6. The old reset link becomes invalid immediately after the password changes.

Agent email sources:
- Live Agents Recruitment submission:
  members_particulars/user_email1 (fallback user_email)
- agents_registration.csv:
  email column

Older already-activated officer accounts with no email saved are automatically refreshed
from the live/CSV agent source when password recovery is requested.

RENDER EMAIL SETTINGS REQUIRED:
RESET_TOKEN_MINUTES=30
SMTP_HOST
SMTP_PORT
SMTP_USERNAME
SMTP_PASSWORD
SMTP_FROM_EMAIL
SMTP_FROM_NAME
SMTP_USE_TLS

For Gmail SMTP:
SMTP_HOST=smtp.gmail.com
SMTP_PORT=587
SMTP_USE_TLS=true
Use a Google App Password as SMTP_PASSWORD. Do not use the normal Gmail password.

Security:
- The public recovery page does not reveal whether an ID/account exists.
- Reset tokens are signed with FLASK_SECRET_KEY.
- Token validity is tied to the current password hash, making each link effectively one-time-use.

V12 KENYA FORMAT VALIDATION
- Kenyan National ID: digits only, 7 or 8 digits.
- Kenyan mobile at agent activation: exactly 10 digits starting 07 or 01.
- Examples accepted: 0712345678 and 0112345678.
- +254, spaces, letters and other formats are rejected on activation.
- Server-side checks back up browser validation.
- Text admin username remains allowed.


V13 - EDIT EXISTING REGISTRATION
--------------------------------
Adds an ADMIN-ONLY "Edit Registration" workflow.

How it works:
1. Administrator enters National ID.
2. App locates the exact existing Kobo submission using KOBO_ASSET_UID.
3. App displays the matched person's details for confirmation.
4. Administrator clicks "Open This Registration for Editing".
   The Kobo editing form opens in a new browser tab so this administration page remains available.
5. The app requests Kobo's official Enketo edit URL for that exact submission:
   /api/v2/assets/{asset_uid}/data/{submission_id}/enketo/edit/
6. Kobo opens the original form populated with the existing answers.
7. Saving the edit updates the existing submission/revision rather than creating an
   unrelated duplicate.

IMMUTABLE NATIONAL ID
The companion XLSForm included separately must also be deployed. It detects Enketo edit
mode using /data/meta/deprecatedID and makes national_id_no read-only only during edits.
For a brand-new registration, National ID remains editable.

This approach intentionally uses Kobo's normal Enketo edit workflow so:
- form calculations recalculate normally;
- relevance and constraints still run;
- image/file fields can be replaced;
- the same Kobo submission is edited;
- no raw API field patching is used.

Security:
- Edit Registration is admin-only.
- The submission ID is stored server-side in the session.
- Before opening the edit URL, the app reloads the submission and verifies that its
  National ID still matches the National ID used to begin the edit session.
V14 - ENTRANCE APPROVAL HANDOFF TO VOTING SYSTEM
------------------------------------------------
- Positive identification now creates a short-lived entrance approval instead of marking the voter as voted.
- The voting system must use the same DATABASE_URL and ELECTION_ID.
- Set ENTRANCE_APPROVAL_MINUTES to the same value in both services (default: 30).
- Each approval is restricted to the voter's polling station and can be consumed only once.
- The voting system records VOTED only after the simulated ballot is submitted.
V15 - ADMIN LINKS MOVED TO VOTING SIMULATION ADMIN
--------------------------------------------------
- Removed Manage Officers and Edit Registration from the voter-verification working screen.
- These management routes remain protected and are linked from the Voting Simulation Admin Data Files page.
V16 - ADMIN BACK LINKS
----------------------
- The Manage Officers and Edit Registration Back links now return to the Voting Simulation main admin page.
- Configure VOTING_SIMULATION_ADMIN_URL if the simulation service URL changes.
V18 — KOBO MEDIA MEMBERSHIP FALLBACK

Voter lookup now checks two membership sources in this order:
1. Live Kobo Membership Registration submissions.
2. membership_registration.csv stored in the same Kobo project's media files.

An ID is reported as unregistered only when both sources return no match. If Kobo is
temporarily unavailable and the CSV also has no match, the app reports a lookup error
instead of incorrectly declaring the voter unregistered. The packaged CSV is used as a
safe fallback when the Kobo media file cannot be reached.

Optional Render variables:
MEMBERSHIP_CSV_FILENAME=membership_registration.csv
MEMBERSHIP_CSV_CACHE_SECONDS=300

V19 — POLLING-STATION MATCHING FIX
----------------------------------
- Polling-station choice values and display labels now use one canonical comparison key.
- Case, spaces, underscores, hyphens, punctuation and Unicode spacing no longer cause
  a correct station to be reported as WRONG STATION.
- Verification and final voter approval both use the corrected server-side comparison.
