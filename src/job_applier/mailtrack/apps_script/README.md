# Gmail tracker: Apps Script setup (owner steps)

The script runs in YOUR Google account, reads only mail labelled `jobtrack`, and serves metadata only
(message id, date, sender domain, subject, a <=200 char snippet). It never sends or modifies mail.
Heartbeat: the feed's `heartbeat` is the time `dailyHeartbeat` last ran, so if the daily trigger dies the
tracker reports a stale heartbeat (> 3 days).

1. Gmail > Settings (gear) > See all settings > Filters and Blocked Addresses > Create a new filter.
   Use "Has the words" with something like `("thank you for applying" OR "your application" OR hackerrank OR
   codility OR interview OR unfortunately)` (or "From" your ATS domains). Click Create filter, tick
   **Apply the label** > New label `jobtrack`, optionally tick "Also apply filter to matching conversations", Create.
2. Go to https://script.google.com > New project. Name it `job-applier-mailtrack`.
3. Delete the default code; paste the contents of `Code.gs`. Save.
4. Project Settings (gear) > Script Properties > Add script property: name `TOKEN`, value a long random string
   (e.g. `python3 -c "import secrets;print(secrets.token_urlsafe(32))"`). Optionally `WINDOW_DAYS` = `30`. Save.
5. In the editor choose function `dailyHeartbeat` > Run. A consent screen appears: Review permissions, choose
   your account, "Advanced" > "Go to job-applier-mailtrack (unsafe)" (it is your own script), and Allow.
   **Note: it asks for Gmail access. Google offers no label-limited scope, so the script can in principle read
   all mail; it is written to read only label `jobtrack`. Read the code before approving.**
6. Triggers (clock icon) > Add Trigger: function `dailyHeartbeat`, event source Time-driven, Day timer, pick an hour. Save.
7. Deploy > New deployment > type Web app. Execute as: **Me**. Who has access: **Anyone**. Deploy, copy the
   Web app URL (ends in `/exec`). The token in the URL query is the only protection, so keep it secret.
8. In the project's `.env` add (do not commit):
   ```
   MAILTRACK_URL=<the /exec URL>
   MAILTRACK_TOKEN=<the same TOKEN value>
   ```
9. After editing the script later: Deploy > Manage deployments > edit > New version (the URL stays).

## Optional: narrow to read-only scopes
Project Settings > tick "Show appsscript.json manifest file in editor", then in `appsscript.json` set:
```
"oauthScopes": ["https://www.googleapis.com/auth/gmail.readonly",
                "https://www.googleapis.com/auth/script.external_request"]
```
Redeploy and re-run `dailyHeartbeat` to re-consent. `GmailApp.search` / `getMessages` are read-only calls and
should work under `gmail.readonly`, but this is UNVERIFIED: test it (run, then fetch the URL with `?t=TOKEN`).
If you get an authorization error, remove `oauthScopes` to restore the automatic broader scopes. Also note the
script uses no external requests; `script.external_request` may be dropped if it is not needed.

## Test
`<URL>?t=<TOKEN>` returns JSON `{version, generated_at, heartbeat, items}`. A wrong token returns `{"error":"forbidden"}`.
If a request returns an HTML Google login page, the deployment is not set to "Anyone" (or was removed).
