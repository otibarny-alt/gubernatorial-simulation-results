# Universal pre-voting reset

Deploy the Verification build first and the Voting System build second during
the same maintenance window. Keep the same election ID and bridge secret in
the two services. Keep the existing PostgreSQL settings and the voting-service
SQLite storage. The voting service should use one SQLite file for all its
workers. Independent voting-service instances with separate local disks must
be taken offline and have their local simulation files cleared separately.

Set `UNIVERSAL_RESET_BEFORE` on the voting service to the official voting
start date and time in ISO 8601 format with the Nairobi offset `+03:00`.
For example, a 7:00 a.m. opening uses `YYYY-MM-DDT07:00:00+03:00` with the
actual voting date. Leave the setting unset to disable new resets.

Open **Admin Data Files → Reset Verification & Voting Terminals**. In
**Universal Pre-Voting Reset**, type **CLEAR TEST DATA** and submit. The reset
applies across every station and stream regardless of the selected filters.
It clears the simulation history in this deployment, including prior simulated
votes, voter participation, station methods, and opening and closing reports.
Use it only on a deployment whose stored simulation history can be discarded.

If the application reports an incomplete reset, retry from the same page
before opening terminals. An incomplete operation is resumed without deleting
data again once cleanup has completed. Wait for the success message before
signing terminals in again. The operation clears staff leases, so pair the
Entrance and Voting terminals again and sign back in to the ID-to-Serial Lookup
terminal.
