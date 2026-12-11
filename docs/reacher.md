# Reacher: free address checking you host yourself

[Reacher](https://github.com/reacherhq/check-if-email-exists) checks whether an
address exists by asking the recipient's mail server, the way a real email
would. Its backend runs in Docker, costs nothing per check and has no monthly
cap. Sellbird tries it before Reoon, ZeroBounce and Hunter. When Reacher can't
tell, Sellbird moves on to whichever of those has a key.

## It needs port 25

Reacher talks to mail servers on port 25. Most home and office networks allow
that. Most cloud servers and some ISPs block it, and then Reacher can't work.
Check on the machine that will run it:

- Windows (PowerShell): `Test-NetConnection gmail-smtp-in.l.google.com -Port 25`
  should say `TcpTestSucceeded : True`.
- macOS or Linux: `nc -vz -w 5 gmail-smtp-in.l.google.com 25` should say it
  connected.

## Run it

1. Install Docker Desktop (on Windows, keep "Use WSL 2" ticked; if Docker asks,
   run `wsl --install` then `wsl --update` in an Administrator PowerShell, and
   restart). Open it and wait for "Engine running". `docker run hello-world`
   should print a welcome message.
2. Start Reacher, set to come back whenever Docker starts:

   ```
   docker run -d --name reacher --restart unless-stopped -p 8080:8080 reacherhq/backend:latest
   ```

   `docker ps --filter name=reacher` should show it `Up`.
3. Test it with an address you own and one that can't exist at your domain.
   On Windows, use `Invoke-RestMethod`, since `curl` in PowerShell is a
   different command:

   ```powershell
   Invoke-RestMethod -Method Post -Uri http://localhost:8080/v0/check_email -ContentType "application/json" -Body '{"to_email":"you@yourdomain.example"}' | Select-Object input, is_reachable
   ```

   Your own address should come back `safe`, and the made-up one `invalid`.
   If both say `unknown`, the network is interfering with the checks.

To have Docker Desktop open by itself, tick **Settings → General → Start Docker
Desktop when you sign in**.

## Point Sellbird at it

In `.env`:

```
REACHER_URL=http://localhost:8080
```

If Reacher runs on a different machine from Sellbird, use that machine's
local IP address (`ipconfig` on Windows, the IPv4 address) and allow port
8080 through its firewall. If you set `RCH_HEADER_SECRET` on the Reacher
container, put the same value in `REACHER_SECRET`.

## How answers are used

| Reacher says | Sellbird marks the address |
|---|---|
| `safe` | verified |
| `invalid` | invalid, never sent |
| `risky` on a catch-all domain | risky (sent only with `send_to_risky: true`) |
| anything else, or no answer | asks the next verifier; with none, stays a guess and isn't sent |

## Everyday commands

| Task | Command |
|---|---|
| Stop | `docker stop reacher` |
| Start | `docker start reacher` |
| Logs | `docker logs reacher` |
| Update | `docker rm -f reacher`, `docker pull reacherhq/backend:latest`, then run step 2 again |
| Remove | `docker rm -f reacher` and `docker rmi reacherhq/backend:latest` |
