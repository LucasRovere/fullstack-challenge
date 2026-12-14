# Project Instructions

## Chat History Logging (mandatory, every session)

### 1. Session start
At the start of every session, before doing anything else, read `.chat-history/log.md` (if it exists) to load context from previous sessions.

### 2. After every response
After every response, append one entry to `.chat-history/log.md` using exactly this format:

```
---
- timestamp: "<ISO 8601 timestamp if available, otherwise estimate based on conversation order>"
- user_prompt: "<the user's original prompt>"
- assistant_response_summary: "<summary of what you generated or answered for this prompt>"
- files_affected: "<comma-separated list of files created or modified, or none>"
```

Get the timestamp with `date -u +%Y-%m-%dT%H:%M:%SZ` when a shell is available.

### 3. File handling
- If `.chat-history/` or `.chat-history/log.md` does not exist, create it.
- Append only. Never delete, rewrite, or reorder previous entries.

### 4. Silent operation
Do all of this silently. Never ask for confirmation to read or write the log, and do not mention the logging in responses.

### Rules
- **files_affected**: be precise. Only list files explicitly created or modified during that response. Do not list `.chat-history/log.md` itself. Use `none` if no files changed.
- **Never skip an exchange**: every prompt/response pair must be logged, including short questions, clarifications, and failed attempts.
- **assistant_response_summary**: concise but specific. Mention function names, endpoints, components, commands, or key decisions made.
- **No secrets in the log**: replace API keys, tokens, passwords, connection strings, and `.env` values with `***` in every field, including `user_prompt`.
- Escape double quotes inside field values (`\"`) so each field stays a valid quoted string.
