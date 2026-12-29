# The website

Three phone screens over the engine's output: Readiness, Rivals, My move.
What it does and why: `../docs/web-app-design.md`. How it looks: `../DESIGN.md`.

```
api/          one file per address the site answers (/api/week, rivals, move, login)
server/       the work behind them: reading S3 and FPL, scoring, sign-in
src/api/      types shared by both sides, and the code that fetches
src/screens/  the three screens and sign-in
```

`server/live.ts`, `week.ts`, `move.ts` and `rivals.ts` do no fetching, so the
tests beside them need no network. `server/load.ts` does the fetching.

## Run it on a laptop

From `web/`, reading the engine files in `../data`:

```sh
npm ci
DATA_DIR=../data FPL_ENTRY_ID=<your entry id> SITE_PASSCODE=<12 or more characters> npm run dev
```

Checks: `npm test`, `npm run lint`, `npm run build`.

## Put it on Vercel (once)

1. Import the GitHub repo in Vercel with **Root Directory** set to `web`.
2. Deploy `FplOracleWebRead` (`../infra/README.md`) with that team and project
   name. OIDC must be on, in **Team** issuer mode (project settings, Security).
3. Set these on the project, for Production only:

   | Name | Value |
   | --- | --- |
   | `SITE_PASSCODE` | a long phrase, 12 or more characters |
   | `FPL_ENTRY_ID` | the owner's FPL entry id |
   | `FPL_ORACLE_DATA_BUCKET` | the data bucket's name |
   | `AWS_ROLE_ARN` | the `SiteRoleArn` output |
   | `DATA_REGION` | only if the bucket is not in `us-east-1` |

4. Redeploy. After that every push to `main` deploys.

On the phone: open the site in Chrome, sign in, then menu, **Add to Home
screen**, **Install**. Changing `SITE_PASSCODE` signs every device out.
