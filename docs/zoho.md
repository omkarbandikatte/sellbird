# Zoho Mail

Sellbird can send from a Zoho Mail mailbox and read its replies through
Zoho's REST API. This works on Zoho's free plan, which doesn't include IMAP or
SMTP, so the SMTP provider can't use a free Zoho mailbox.

## Set up

1. Open the Zoho API console for your data centre: `api-console.zoho.com`,
   or `.in`, `.eu`, `.com.au`, `.jp`, `.sa`, `.uk`, or `api-console.zohocloud.ca`.
   Choose **Add Client → Self Client → Create**.
2. In `.env`, add the Client ID and Client Secret from the **Client Secret** tab,
   and your data centre:

   ```
   ZOHO_CLIENT_ID=
   ZOHO_CLIENT_SECRET=
   ZOHO_REGION=com    # com, eu, in, com.au, jp, ca, sa or uk
   ```

3. In `sellbird.yaml` (or `sellbird.local.yaml` if you trained Sellbird), set
   `channels.email.provider: zoho`, and set `persona.email` to the mailbox's
   address.
4. Run `sellbird zoho auth` in your own terminal. It prints the scopes to paste
   into the console's **Generate Code** tab:
   `ZohoMail.accounts.READ,ZohoMail.folders.READ,ZohoMail.messages.ALL`.
   Paste the code at the hidden prompt. Sellbird stores the refresh token in
   `data/zoho_token.json`, readable only by you.
5. Run `sellbird zoho test`.

To disconnect, delete the Self Client in the API console and remove
`data/zoho_token.json`.

## What it does

- **Sending:** plain text, as the account's primary address, through the same
  Outbox approval, daily limit, pacing and send window as Gmail. A reply to a
  prospect uses Zoho's reply action, so it threads.
- **Reading replies:** Sellbird reads the last 7 days of the Inbox each cycle.
  It never marks mail read, moves it or deletes it. If the read fails, sending
  is held, because an unread reply might have been an opt-out.
- **Bounces:** Sellbird detects bounce notices and counts them toward
  `max_bounce_rate`. It marks the bounced address invalid when it can match the
  bounce to the email it sent.
- **Account check:** every send and read checks that the signed-in account is
  `persona.email`. A token for a different account sends nothing.

## Limits

- Zoho's API can't add custom headers, so Sellbird doesn't set
  `List-Unsubscribe`. The opt-out line in the email still works.
- A logo signature (`channels.email.signature.logo`) isn't supported yet. With
  one set, email waits in the Outbox.
- Only the main mailbox works for now. `sellbird inboxes connect` doesn't offer
  Zoho, and neither does the dashboard's Sending and keys screen.
- A free Zoho mailbox isn't meant for volume. Keep cold email to 10–20 a day,
  and add a DMARC record to the domain. Ideally, send from a separate domain
  rather than your main one: see [deliverability](deliverability.md).
