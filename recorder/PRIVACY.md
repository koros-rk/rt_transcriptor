# rt-recorder privacy policy

Last updated: 2026-12-15

rt-recorder is a browser extension (Chrome, Firefox) that records the audio of your own Google
Meet and Zoom (web client) meetings and sends it to an rt-transcriptor server, which turns it into
a transcript. This policy covers the extension and the rt-transcriptor server it works with.

## What the extension collects

- **Meeting audio**, only after you press Record and until you press Stop (or the call ends):
  the other participants and your own microphone as the meeting uses it. Nothing is recorded
  before you press Record.
- **Your login** on the server (a user name, often an email address) and the **session token**
  the server issues. Your password is sent once to the server to log in and is not stored by the
  extension.
- **The server address** you enter in the settings.

The extension collects no browsing history, no page content, no clicks or other activity, and
contains no analytics, advertising or tracking code.

## Where the data goes

- Recordings and your login go **only to the server address you entered** (or the one built into
  the copy you received). The extension sends nothing to the extension's authors or anyone else.
- Until the server confirms them, audio packets wait in the browser's local storage (IndexedDB),
  at most 14 days, and are then deleted.
- If you are not logged in or the server is unreachable when you press Record, the recording is
  saved as a file on your own computer instead.

## What the server keeps

The rt-transcriptor server is run by its owner (you, your team or the person who gave you the
account). By default it keeps:

- the recording's audio and its transcript for **14 days**, after which both are deleted; you can
  delete a recording earlier from the extension's popup or the Telegram bot;
- your account: user name, password hash (never the password itself), session token hashes and,
  if you use the Telegram bot, your Telegram ID;
- login attempts with the IP address, for 30 days, to block password guessing.

Depending on how its owner configured it, the server may use outside services to process a
recording: a GPU cloud (Modal) to transcribe the audio, and a language model (Anthropic Claude) to
edit the text. They receive the recording or its text only to process it. If you use the Telegram
bot, transcripts you ask for are sent to you through Telegram. Ask the server's owner which of
these are enabled.

If you connect an AI agent (for example Claude) to your account, that agent reads your recordings'
transcripts on your behalf, and its provider receives what it reads. You can disconnect agents in the
bot at any time.

Data is not sold, not used for advertising and not used for anything other than giving you your
transcripts.

## Your choices

- Do not press Record, or press Stop, to record nothing more.
- Delete any recording from the popup or the bot; deleting your account in the bot removes your
  account and all your recordings from the server.
- Removing the extension deletes its settings, token and any packets still waiting in the browser.

## Contact

Questions about this policy or the extension: open an issue at
https://github.com/koros-rk/rt_transcriptor/issues. Questions about a particular server and its
data: its owner.
