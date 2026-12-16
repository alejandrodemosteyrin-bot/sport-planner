# WhatsApp setup

What has to exist on Meta's side before ADM Taller can send or receive a message. None
of this has been done yet. Steps and screen names are Meta's and change over time:
follow Meta's current documentation where it differs from this page.

## What you need

- A Meta Business portfolio for ADM Business Consulting, verified by Meta (business
  verification asks for company documents and can take days).
- A phone number that is not registered on WhatsApp or WhatsApp Business. It becomes
  the assistant's number, with the display name **ADM Taller** (display names are
  reviewed by Meta).
- The app deployed on HTTPS, so Meta can reach the webhook.

## Steps

1. In Meta for Developers, create an app of type Business and add the WhatsApp product.
2. Add the phone number and verify it by SMS or call. Note its **phone number ID**.
3. Create a system user in the Business settings, give it the app and the WhatsApp
   account, and generate a permanent token with the `whatsapp_business_messaging` and
   `whatsapp_business_management` permissions. This is `WHATSAPP_ACCESS_TOKEN`.
4. In the app's basic settings, copy the **app secret**. This is `WHATSAPP_APP_SECRET`.
   ADM Taller uses it to check that each webhook call really comes from Meta.
5. Choose any long random string as `WHATSAPP_VERIFY_TOKEN`.
6. Set these in the deployment, with `WHATSAPP_PHONE_NUMBER_ID` and
   `WHATSAPP_MODE=live`, and restart web and worker.
7. In the WhatsApp product's configuration, set the webhook:
   - Callback URL: `https://<your domain>/webhooks/whatsapp`
   - Verify token: the same string as `WHATSAPP_VERIFY_TOKEN`
   - Subscribe to the `messages` field.
8. Register the five templates (below) and wait for approval.
9. Add a test garage in the dashboard with your own number and send it a message.

## Templates

Outside the 24 hours after the mechanic's last message, WhatsApp only allows approved
templates. ADM Taller uses five, all in Spanish (Spain), category Utility:

| Name | When it is sent |
|---|---|
| `bienvenida` | When a garage is added in the dashboard |
| `plan_del_dia` | Automatic morning plan when the 24-hour window is closed. Has a "Ver plan" button |
| `revision_fin_de_dia` | Automatic end-of-day check when the window is closed. Has a "Ver repaso" button |
| `cuenta_suspendida` | When a garage is deactivated |
| `cuenta_reactivada` | When a garage is reactivated |

Run `admtaller print-templates` for the exact name, body, example values and button of
each one, and enter them in WhatsApp Manager exactly as printed. If Meta asks for a
wording change, change it in `src/admtaller/whatsapp/templates.py` too: the body there
is what the dashboard and the logs show.

When the window is open, plans and checks go as ordinary messages and no template is
used. A mechanic who asks for the plan himself always has the window open.

## Costs

Meta charges for template messages. What it charges for other messages, and how much,
is set by Meta and changes: check Meta's current price list for Spain before the pilot.
Then enter the price per template on the dashboard's health page so the monthly usage
shows a cost. No price is built into ADM Taller.

## Checks after going live

- Meta's webhook verification succeeds (the app answers the challenge).
- A text from the test number gets a confirmation.
- A voice note is transcribed and gets a confirmation.
- A message from a number that is not a garage gets no answer and appears in the logs
  as ignored.
- Deactivating the test garage sends the paused template; a message after that gets
  the paused notice once and is not processed.
