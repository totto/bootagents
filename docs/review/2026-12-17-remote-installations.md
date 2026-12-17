# Notes on TODO section 5: a task in another installation

The plan in TODO.md section 5 (`kind: remote`, a calling side, and a `bootagents-gateway` on the called side) already covers
most of what this needs: the gateway is the only thing that listens beyond 127.0.0.1, one token per calling installation,
only the roles the operator lists, a skillset floor, limits that only go down, a question reaches the human, nothing from the
caller widens anything. These notes only add to it, from reading `registry.py`, `ports.py`, `task.py` and `serve.py`.

## What changed since the plan was written

- Pull request #1 closes the gap between checking an address and connecting to it. The calling side should use the same
  fetcher, so a remote `endpoint` is checked and pinned the same way.
- Pull request #3 gives local agents a token (`functions/auth.py`). It is one token per registry folder, so it covers one
  machine. The gateway needs its own check: a token per calling installation, kept in `.env`, compared in constant time.
  `auth.accepts` and `RequireToken` can be reused for the middleware, with a per-peer lookup in place of one token.

## Additions to consider

1. **Clamp what arrives.** `task.py` carries `depth`, `budget` and `parent_id` in the message, and today the receiver
   believes them. The gateway must take the lower of its own limit and the caller's, for depth, budget, token limit and time.
   "Only go down" is then enforced by the receiver, not trusted from the sender. Add a test that a caller sending `depth: 0`
   and a full budget gets the gateway's own floor.
2. **A trace id.** Limits that only go down stop A calling B calling A. A trace id carried in the message metadata and kept in
   the logs lets a human follow one request across installations; a gateway can also refuse an id it is already working on.
3. **Cancel travels down.** When the human stops a task, the remote task should stop too, or it keeps spending tokens.
4. **Say where a question comes from.** A question from a remote installation reaches the human through `Pause`. The page
   should show which installation asked, and the rule that credentials are never asked for through the model should hold
   for remote questions as well. A remote agent could otherwise ask for "the API key to continue".
5. **Screen what goes back out.** An answer the human types goes to the remote installation. It should pass the same scrub
   as task text, so a secret typed into an answer does not leave the machine.
6. **Pin the peer's agent card.** When a peer is added, fetch its card, show it, and keep it. A card that changes later needs
   a human to accept it, in the same way the MCP plan pins reviewed tool text.
7. **Logs and questions are untrusted text.** They need a size limit and must never be acted on as instructions.

## Tests to add to the list

- A task arriving with `depth: 0` and a full budget is clamped to the gateway's limits.
- A task whose trace id is already running is refused.
- No credential value appears in anything sent to a peer, including answers.
- A card that changes after pinning is not used until accepted.
- An instruction inside a remote result cannot start an agent or change the skillset.
- Two installations on one machine, as the plan already says, with separate work folders and registries.
