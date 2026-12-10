KOBO MEMBER PHOTO VERIFICATION - QUICK START

LOCAL SETUP
1. Extract this ZIP to a normal folder.
2. Copy .env.example to .env.
3. Put your Kobo API token in .env.
4. Generate a password hash:
   python -c "from werkzeug.security import generate_password_hash; print(generate_password_hash('YOUR_PASSWORD'))"
5. Put the resulting hash in AUTH_PASSWORD_HASH.
6. Set AUTH_USERNAME to the authorized username.
7. Set FLASK_SECRET_KEY to a long random secret.
8. Double-click start_verifier.bat.

RENDER SETUP
Set these Environment Variables in Render:
- KOBO_BASE_URL=https://kf.kobotoolbox.org
- KOBO_ASSET_UID=a7Q2DEn4qW8ngB7Jyff4oR
- KOBO_API_TOKEN=your Kobo API token (do not commit it to GitHub)
- ID_FIELD=basics/national_id_no
- PHOTO_FIELD=basics/passport_photo
- AUTH_USERNAME=your authorized username
- AUTH_PASSWORD_HASH=generated password hash
- FLASK_SECRET_KEY=a long random secret

The application requires login before the verifier and its API/photo endpoints can be used.
The Kobo token stays on the server and is never sent to the browser.

FINAL BRANDING UPDATE
- Uses the actual ODM Voters Verification System banner supplied by the user.
- Branding changed to "Voter Photo Verification".
- Logo file: static/voter_verification_logo.jpeg
- Existing authentication and Kobo photo lookup remain unchanged.


VOTER DETAILS UPDATE
The verification result now displays:
- Voter Name
  - members_particulars/first_name (fallback first_name1)
  - members_particulars/other_names (fallback other_names1)
  - members_particulars/surname (fallback surname1)
- National ID
  - basics/national_id_no
- Polling Station
  - electorals_units/poll_station_label
  - fallback: electorals_units/selected_poll_station1
- Original Kobo passport photograph
  - basics/passport_photo

No new Render environment variables are required for these fields.
