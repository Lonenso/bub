## Summary

Telegram gateway behavior around OpenAI/Codex-backed models is fragile and currently needs runtime-side workarounds in Bub.

While debugging `uv run bub gateway`, I ran into a chain of issues that appear to come from an impedance mismatch between:

- Bub’s Telegram channel/runtime behavior
- Bub’s default outbound model flow
- the `republic` OpenAI Codex adapter path
- Telegram’s own message constraints

The current local fix works around the symptoms, but the underlying design still feels brittle.

---

## Affected area

- `uv run bub gateway`
- Telegram channel integration
- OpenAI/Codex-backed models such as `openai:gpt-5.2` / `openai:gpt-5.4`
- skill-based Telegram sending vs normal outbound replies

---

## What happened

There were actually multiple related problems:

### 1. Telegram startup failed when proxy was enabled

`uv run bub gateway` crashed during Telegram startup with:

```txt
RuntimeError: The parameter `get_updates_proxy` may only be set, if no get_updates_request instance was set.
```

This happened because `telegram.py` set both:

- `get_updates_request(HTTPXRequest(...))`
- `get_updates_proxy(...)`

which are mutually exclusive in current `python-telegram-bot`.

---

### 2. OpenAI/Codex-backed models returned “empty response” even when the stream had text

With `openai:gpt-5.4` and later `openai:gpt-5.2`, the model repeatedly failed with:

```txt
temporary: openai:gpt-5.x: LLM call failed after retries
```

After enabling more diagnostics, the real intermediate error was:

```txt
[openai:gpt-5.x] attempt N/4 failed: [temporary] openai:gpt-5.x: empty response
```

But the raw Codex responses stream did contain valid output text deltas, e.g. `ok`.

The problem appears to be:

- stream events include valid `response.output_text.delta`
- `response.output_item.done` contains a valid assistant message item
- but final `response.completed.output` is sometimes empty
- `republic` then treats this as an empty response

So the adapter loses a valid streamed answer because it trusts the final completed payload too much.

---

### 3. A naive local workaround produced invalid `Response` objects

A first local patch attempted to reconstruct the final response payload manually. That caused:

```txt
invalid_input: openai:gpt-5.2: 54 validation errors for Response
```

This suggests the response shape is tricky enough that Bub should probably not be rebuilding Codex response payloads at this layer.

---

### 4. Telegram then failed again because the error message itself was too long

Once the validation error occurred, Bub tried to send the full stack-ish error text back to Telegram, which triggered:

```txt
telegram.error.BadRequest: Message is too long
```

So a model/provider failure cascaded into a second outbound delivery failure.

---

### 5. Telegram produced two replies for one inbound message

Even after the model path was working, one inbound Telegram message could result in two outbound messages:

1. one sent by the model via `skills/telegram/scripts/telegram_send.py`
2. one sent by Bub’s normal outbound dispatch path

The root cause is that, for Telegram inbound sessions, the model was still allowed to use the `telegram` skill even though the runtime already knows how to route the final answer back to Telegram.

That creates two overlapping reply mechanisms:

- model-driven explicit Telegram sends
- framework-driven implicit outbound delivery

---

## Expected behavior

For a normal Telegram inbound message:

1. `uv run bub gateway` should start reliably
2. the model should produce a normal response without adapter-specific empty-response failures
3. the final answer should be delivered once
4. provider/runtime errors should be logged clearly but not explode into oversized Telegram messages

---

## Actual behavior

Depending on model/provider path, a single inbound Telegram message could lead to one or more of:

- gateway startup failure
- repeated `empty response` retries
- invalid reconstructed response payloads
- Telegram `Message is too long` on error delivery
- duplicate Telegram replies

---

## Steps to reproduce

### Case A: Telegram startup + proxy conflict

1. Configure Telegram bot token and proxy:
   - `BUB_TELEGRAM_TOKEN=...`
   - `BUB_TELEGRAM_PROXY=...`
2. Run:
   ```bash
   uv run bub gateway
   ```
3. Observe startup failure involving `get_updates_request` + `get_updates_proxy`.

---

### Case B: Codex/OpenAI empty-response path

1. Configure model as an OpenAI/Codex-backed one, e.g.:
   ```bash
   export BUB_MODEL=openai:gpt-5.2
   ```
   or:
   ```bash
   export BUB_MODEL=openai:gpt-5.4
   ```
2. Start gateway:
   ```bash
   uv run bub gateway
   ```
3. Send a Telegram message to the bot
4. Inspect logs
5. Observe:
   - retries with `empty response`
   - or invalid response reconstruction / validation failures
   - possibly followed by Telegram `Message is too long`

---

### Case C: Duplicate reply behavior

1. Start Telegram gateway
2. Send a simple Telegram message such as `hi`
3. Inspect logs for both:
   - `telegram_send.py`
   - `dispatch_outbound`
4. Observe that one inbound message may trigger both paths

---

## Walkthrough / root cause analysis

### Telegram startup issue
This one is straightforward:

- Bub configures a custom `HTTPXRequest(read_timeout=30)`
- Bub also configures `get_updates_proxy(proxy)`
- current `python-telegram-bot` rejects that combination

This is a Bub-side integration bug.

---

### OpenAI/Codex “empty response” issue
This seems more like an upstream adapter boundary problem.

Observed behavior:

- raw stream events contain usable output
- final completed response sometimes does not preserve that output
- the runtime then concludes the response is empty

That strongly suggests the real fix belongs in the Codex adapter layer (likely `republic`), not in Bub.

Bub can add diagnostics or guardrails, but it probably should not permanently own provider-specific response reconstruction.

---

### Oversized error message issue
Bub currently forwards provider/runtime errors to Telegram too directly.

For Telegram specifically, the outbound error path should probably:

- truncate long messages
- summarize validation errors
- log full detail server-side only

Otherwise one failure can trigger a second failure while reporting the first.

---

### Duplicate reply issue
This looks like a design overlap.

For Telegram inbound sessions, Bub currently has:

- normal final-answer outbound routing
- plus an available Telegram skill that can also send messages

That means the model can choose to send via skill even when it should simply return text and let the runtime deliver it.

This should probably be addressed more systematically than by special-casing Telegram in Bub runtime logic.

---

## Why this feels awkward today

The current working behavior depends on runtime-side policy/workaround decisions such as:

- patching provider response handling in Bub
- changing system prompt guidance
- hiding Telegram skill in Telegram inbound sessions

That solves the immediate UX problem, but the layering feels off:

- provider response normalization should live in the provider adapter layer
- Telegram outbound semantics should be defined once, not split between skill and runtime
- transport-specific outbound limits should be handled in channel delivery code

---

## Suggested direction

### In Bub

1. Clearly separate:
   - “normal reply to current channel”
   - “explicit channel-side action via skill”
2. Ensure Telegram outbound errors are bounded/truncated
3. Avoid overlapping delivery mechanisms for standard Telegram replies

### In `republic`

1. Fix Codex/OpenAI response normalization when:
   - stream contains valid text
   - final completed payload has empty `output`
2. Surface clearer provider-specific errors
3. Avoid collapsing these into generic `empty response` when usable stream output exists

---

## Relevant symptoms / log snippets

### Startup

```txt
RuntimeError: The parameter `get_updates_proxy` may only be set, if no get_updates_request instance was set.
```

### Model retries

```txt
[openai:gpt-5.2] attempt 1/4 failed: [temporary] openai:gpt-5.2: empty response
```

### Invalid reconstruction

```txt
invalid_input: openai:gpt-5.2: 54 validation errors for Response
```

### Telegram delivery failure

```txt
telegram.error.BadRequest: Message is too long
```

### Duplicate-path symptom

Logs showed both:

- `telegram_send.py`
- normal `dispatch_outbound`

for a single inbound Telegram message.

---

## Open question

Should Bub treat Telegram exactly like other channels for normal final responses, and reserve the Telegram skill strictly for explicit side effects (reply-to/edit/proactive send)?
