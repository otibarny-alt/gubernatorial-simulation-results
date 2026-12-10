# Station voting method

Deploy the two ZIPs to the existing Render services in the same maintenance window.
Deploy the voting service first, then the voter-verification service. Preserve the
existing databases, environment variables and shared bridge secret. Both services
must use the same election ID and the shared voter-status and admission database.
The verification service creates the new station-method table at startup.

An administrator should reset existing terminal pairs so both devices can sign
in again. Keep existing vote and tally records. A station with existing activity
can pair using the same method where the records allow it. If prior records
contain both methods or conflict with the selected method, reconcile them before
pairing. Restarting or resetting a terminal does not clear the station's method.

## Pair, vote, and close

1. Sign in to the Entrance Verification Terminal. On the Voting Terminal login,
   enter the pairing code and choose Electronic Voting or Paper Voting.
2. Open the stream in Voting Stream Control. Pair every other stream at that
   polling station with the same method. The first successful pair locks it
   for the configured election ID.
3. In Electronic Voting mode, verify each voter at the entrance and cast their
   ballot at the Voting Terminal. Close the stream and open the electronic tally.
4. In Paper Voting mode, verify each voter and issue their paper ballots. Close
   the stream before entering the counted totals per candidate. Submit and lock
   the paper tally. A stream with a locked paper tally cannot reopen.

Before using this with live voters, test both modes in staging with two streams
at one station and a second station. Confirm the conflicting pairing is refused,
paper tally entry requires a closed paper stream, and paper-mode sessions cannot
open or submit an electronic ballot.
