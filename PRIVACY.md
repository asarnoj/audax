# Privacy policy

Audax is a personal agent that one person runs for themselves, on their own hardware. It is not a service offered to anyone else, and the OAuth client used for Gmail and Google Health is used only by its owner.

**What it accesses.** With the owner's consent, Audax reads the owner's Gmail with the read-only scope `gmail.readonly`. It cannot send, delete or change mail, and the engine refuses a token with any wider scope.

If the owner connects it, Audax also reads the owner's Google Health data with three read-only scopes: activity and fitness, health metrics and measurements, and sleep. It cannot add, change or delete anything there, and the engine refuses a token with any other scope.

**How the data is used.** Mail is read on demand to give the owner's own agent context: a short overview for its nightly review, and searches when the owner asks. The content is processed by Claude (Anthropic) under the owner's own subscription, in the same way as everything else the owner asks the agent.

Health data is read only when the owner asks about their training in the chat. It is used to plan sessions and to show recovery, sleep and training load. What the answer needs is processed by Claude (Anthropic) under the owner's own subscription. The nightly reviews do not read it.

**What is stored.** The engine does not store what the tracker measured, and leaves it out of its saved run logs. It stores what the owner tells: logged sessions, places to train, and figures from the Google Health app the owner gives, with Audax's own estimate for the same day. What is said in the chat is stored like the rest of the conversation. Claude Code, which runs the chat, keeps its own session files on the owner's machine. The key to the health data is encrypted at rest. The owner can ask Audax to remove a logged session, and can delete everything by deleting the database.

The engine does not store mail. The agent may write short conclusions (for example "replied on 14 October, interview on 22 October") into the owner's private notes, which stay on the owner's own machines and backups.

**Sharing.** Nothing is sold, shared with third parties or used for advertising. Google user data is not used to train models.

The use of information received from Google Health API and/or Developer Tools will adhere to the Google Health API Developer and User Data Policy, including the Limited Use requirements.

**Revoking access.** The owner can revoke access at any time at https://myaccount.google.com/permissions.

Contact: through the GitHub repository, https://github.com/asarnoj/audax.
