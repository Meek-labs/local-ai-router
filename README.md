<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://meek-labs.github.io/brand/meek-labs-dark-banner.png">
  <source media="(prefers-color-scheme: light)" srcset="https://meek-labs.github.io/brand/meek-labs-light-banner.png">
  <img alt="Meek Labs — Engineering Technology." src="https://meek-labs.github.io/brand/meek-labs-dark-banner.png" width="100%">
</picture>

# Local AI Router
**Meek Labs · Engineering Technology. · v0.1.0 public preview · MIT License**

[Project website](https://meek-labs.github.io/projects/local-ai-router/) · [Releases](https://github.com/Meek-labs/local-ai-router/releases) · [Report an issue](https://github.com/Meek-labs/local-ai-router/issues) · [Contributing](CONTRIBUTING.md)

> **Public preview v0.1.0** — AI Engineering. This is the canonical source repository. Clone it with `git clone https://github.com/Meek-labs/local-ai-router.git`, or download the original platform/starter-kit archives from [GitHub Releases](https://github.com/Meek-labs/local-ai-router/releases). The original website downloads remain available.

Connect an MCP-capable AI host to models running on your own computer through Bionic AI and LM Studio's local OpenAI-compatible API. The router provides explicit model selection, a short synchronous query, long-running background inference, and conservative protection against overlapping inference.

## Requirements and compatibility

- **Bionic AI / LM Studio is required for this setup.** Install Bionic AI and use its LM Studio local-model environment with the Developer API server running. Bionic's chat interface alone is not an API endpoint. Use a downloaded, local text-capable model; do not select a cloud-hosted inference provider.
- Python 3.12 recommended; the provided release uses MCP Python SDK v1.29.0.
- macOS or Linux with a private local filesystem; Windows 10/11 implementation included as an experimental preview. Windows uses a separate mandatory byte-range guard (msvcrt), rather than POSIX flock.
- An MCP client supporting stdio, or an eligible ChatGPT account and an authorized OpenAI Secure MCP Tunnel. The tunnel is optional and is not included with the router.
- Sufficient RAM/VRAM and storage for the model. Actual throughput and context size depend on the model and hardware.
- Release validation: Linux mock HTTP backend and actual MCP stdio tool-discovery tests; no live Bionic inference, macOS integration, or Windows integration was verified in the release environment.

## How it works

```text
AI host / MCP client
         |
         | stdio (or authenticated Secure MCP Tunnel)
         v
Local AI Router
         |
         | 1. GET /v1/models (discovery)
         | 2. Validate requested model, prompt and token limit
         | 3. Acquire shared per-user guard; persist safety marker
         | 4. POST /v1/chat/completions (non-streaming)
         v
Bionic AI / LM Studio local server (127.0.0.1:1234)
         |
         | Complete response -> clear marker -> release guard
         | Ambiguous failure -> keep marker -> manual recovery
         v
Return answer to MCP host (or retain background result temporarily)
```

1. The host explicitly chooses a model returned by `list_models`. The router does not automatically select a model, load arbitrary files or choose a cloud provider.
2. A single cooperating inference is permitted per OS user on this machine. The guard is shared by processes using the same state path; a simultaneous request is rejected with `busy`, not queued.
3. Before an inference request leaves the router, it records and flushes a reservation marker. The prompt goes to the local API as a single user message; no arbitrary system prompt or file is passed.
4. For a short query, the caller receives the result directly. For a long query, retain the returned job ID, then poll status and fetch the result when terminal.
5. A confirmed final API response clears the marker. If submission may have happened and the response is ambiguous (timeout, connection loss, HTTP error, missing final status, malformed/oversized response), the marker remains and further requests are refused until safe operator recovery.

## Installation

### 1. Install Bionic AI and enable the local API

Install [LM Studio / Bionic AI](https://lmstudio.ai/docs/app) on the computer that will perform inference. Download a compatible local text model in the app and enable the Developer API server. Keep the server on loopback (127.0.0.1); do not enable network-wide serving. Default port: 1234. If the server requires authentication, create a scoped API token in its settings and provide it only through `LM_API_TOKEN` on the local machine.

### 2. Set up Python (macOS / Linux)

Extract the release ZIP into a directory you control. In its terminal:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python router.py --check
.venv/bin/python -m unittest -v test_router.py
```

Use `python3` if it resolves to Python 3.12. The check lists models without inference. Start the backend first; make sure at least one locally available text model appears. If authentication is enabled, set the token securely in the environment of the router/client process. Never put it in a shared file, command history, or documentation.

### 3. Set up Python (Windows preview)

Open PowerShell inside the extracted folder. Install Python 3.12 from [Python.org](https://www.python.org/downloads/) if necessary. No activation or execution-policy change is required:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe router.py --check
.\.venv\Scripts\python.exe -m unittest -v test_router.py
```

Use a private NTFS directory for extraction and the user profile's LocalAppData state. Do not run on removable/network drives or a shared service account. The Windows implementation is experimental; run the mock tests and verify a real short Bionic query before relying on it.

### 4. Connect to an MCP client

Use an MCP client that supports local stdio subprocesses. Example configuration (illustrative generic MCP client format; exact schema varies):

```json
{
  "mcpServers": {
    "local-ai-router": {
      "command": "/absolute/path/to/.venv/bin/python",
      "args": ["/absolute/path/to/router.py"]
    }
  }
}
```

On Windows, use absolute paths with escaped backslashes (e.g. `C:\\Users\\YourUser\\LocalAIRouter\\.venv\\Scripts\\python.exe`) for the command and script. Adapt to the MCP client's own configuration format. Do not place credentials in a public configuration. A client normally launches the script directly rather than running it by hand; stdout is reserved for MCP messages.

### 5. Optional: connect to ChatGPT via Secure MCP Tunnel

Follow the official [OpenAI Secure MCP Tunnel guide](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) to create a tunnel in your own account, install the correct platform client, and configure its credentials securely. On a supported account, set up a named local stdio profile. Example for macOS/Linux with absolute paths and a user-created tunnel ID:

```bash
tunnel-client init --sample sample_mcp_stdio_local \
  --profile local-ai-router \
  --tunnel-id YOUR_TUNNEL_ID \
  --mcp-command "/absolute/path/to/.venv/bin/python /absolute/path/to/router.py"
tunnel-client doctor --profile local-ai-router --explain
tunnel-client run --profile local-ai-router
```

For Windows, install the compatible tunnel client if available and consult its `help quickstart` for Windows path/quoting syntax. Specify the Windows virtual-environment Python executable and the router script. Use the vendor's authentication mechanism and protect its credentials. Keep the backend loopback-only; never expose its port as a public MCP endpoint.

In ChatGPT, open Plugins, add a custom MCP server, choose **Tunnel**, select your authorized tunnel, review the tool list, and install the plugin. See [OpenAI's connection instructions](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt) for permissions and current UI. Availability depends on the account and workspace policy.

### 6. Test your first inference

Begin with `list_models()`. Then request a harmless short test:

```text
query_model(model="<exact model ID>", prompt="Reply with ROUTER OK", max_tokens=128)
```

For slower work:

```text
start_query(model="<exact model ID>", prompt="Explain TCP versus UDP", max_tokens=2048)
check_status(job_id="<returned ID>", wait_seconds=15)
get_result(job_id="<same ID>")
```

If status is running, poll again; don't create a duplicate job. If the result is missing, check the lock and backend before retrying. Model output is untrusted; verify it before acting on it.

## MCP tools and parameters

| Tool | Parameters | Result / behavior |
| --- | --- | --- |
| list_models | none | IDs exposed by the local API; known embedding-ID prefixes filtered heuristically. Not a proof that every ID supports chat. |
| query_model | model: string; prompt: string; max_tokens: integer = 2048 | Synchronous inference; best for predictably short tasks. |
| start_query | model: string; prompt: string; max_tokens: integer = 2048 | Returns job ID and running status if accepted. No waiting queue. |
| check_status | job_id: string; wait_seconds: integer = 15 | Wait clamped to 0–20 seconds; returns running/completed/failed/not_found and elapsed time. |
| get_result | job_id: string | Retrieves current or terminal job result; does not delete it. |

| Configuration | Default / limit |
| --- | --- |
| LOCAL_AI_PORT | 1234; integer 1–65535. Host is fixed to 127.0.0.1. |
| LM_API_TOKEN | Optional local backend bearer token. No default token. |
| LOCAL_AI_IDLE_TTL | 5 seconds; integer 1–86400; request parameter for idle unloading when supported, not a request deadline. |
| max_tokens | Default 2048, allowed 1–16384; output cap, not a guarantee. Backend context limits still apply. |
| prompt length | 1–16,000 characters, nonblank; character count is not token count. |
| Temperature | Fixed 0.4; not currently caller-configurable. |
| HTTP connect / discovery | 10 seconds per network operation. |
| Sync / background request | 105 / 900 seconds socket timeout; not a strict wall-clock deadline. |
| Poll wait | Default 15 seconds, clamped to 0–20 seconds. |
| Completed result TTL | 900 seconds (15 minutes), from completion; in memory only. |
| Job capacity | 32 retained background job records per process. Busy if full. |
| Response size | 16 MiB maximum JSON response body. |
| Model API | GET /v1/models; POST /v1/chat/completions, stream:false. |
| State file | macOS/Linux: ~/.local/state/meek-labs-router/.inference.lock; Windows: %LOCALAPPDATA%/MeekLabs/LocalAIRouter/.inference.lock. A separate .guard file enforces the lock. |

Idle TTL applies to supported just-in-time loaded models only; it does not forcibly unload an active model, and manually loaded models may stay resident. Increase it to reduce reload latency, especially on slower hardware. See [LM Studio idle TTL documentation](https://lmstudio.ai/docs/developer/core/ttl-and-auto-evict).

## Failures and recovery

| Status / symptom | What it means | What to do |
| --- | --- | --- |
| busy | Another cooperating request holds the guard or job capacity is full. | Continue without the local result or retry after completion. No job was queued. |
| running | Background request is still active. | Keep the ID; poll with check_status. |
| completed | Confirmed final response; guard released. | Retrieve the result; check finish_reason (length may mean truncated output). |
| failed before POST | Connection could not be established; no inference was submitted. | Check the server, port and token; retry only once safely resolved. |
| failed after POST / recovery_required | Termination is not confirmed; safety marker retained. | Do not retry blindly. Follow the recovery process below. |
| not_found | Job is unknown to this process, expired, or lost after restart. | Inspect current lock/backend before submitting again. |
| no models / validation error | Backend not ready, model ID invalid, unsupported model, prompt or token limit invalid. | Open Bionic / LM Studio, enable API and select a downloaded text model. |

Recovery is an operator action, not an MCP tool:

1. Inspect the marker: run `router.py --lock-status` using your virtual-environment Python.
2. Stop all router clients and any tunnels using this backend. Fully quit Bionic/LM Studio and its inference server; verify no other inference process remains. A closed port alone does not prove generation ended.
3. Run `router.py --recover-lock` with the same configured port. Type `BACKEND STOPPED` only after confirming shutdown. The command refuses if another router holds the guard, the configured port differs from the recorded port, or the API still accepts a connection.
4. Restart Bionic and the local server, then reconnect clients; run `--check` and a harmless short query.
5. Never delete or replace the guard or marker files while a router may be running. Do not bypass the marker to force a retry.

## Privacy, security and limitations

- The router uses direct loopback HTTP and no proxy redirects. It does not make cloud inference requests, persist prompt text or send telemetry. Model IDs, timestamps, process ID and job ID may appear in the local lock marker; model answers are temporarily held in memory. The backend, MCP host, tunnel and OS can have their own logging, retention and data policies.
- If a remote AI host makes a tool call, the host already receives the prompt and returned model output; a local model does not make the entire end-to-end session private or offline. Review provider and client policies before using sensitive material. Do not expose or reuse credentials.
- One inference is protected only among cooperating instances sharing the exact private state directory on the same OS user account and local filesystem. Direct API calls, other users, older unrelated routers and models running in the application can bypass it. It is not a distributed lock, multi-tenant service or hardened remote gateway.
- No auto model selection, parallel inference, queue, retry, streaming, cancellation, vision, tool execution, embeddings endpoint, persistent chat history or remote backend URLs. A background task is not durable across process termination or restarts.
- The router and local inference host must remain powered on and reachable. Sleep, shutdown and network disruption can interrupt remote access. A cloud VM cannot run a Mac's local models when that Mac is offline unless the model/runtime is installed on the VM itself.
- Windows is an experimental implementation, not a claim of live compatibility; use a private Windows user profile, local NTFS, and do not bypass ACL restrictions.
- The code is a public preview provided as-is. No production readiness, security certification, or uninterrupted inference is claimed.

## Source and verification

- [OpenAI-compatible LM Studio APIs](https://lmstudio.ai/docs/developer/openai-compat)
- [LM Studio API authentication](https://lmstudio.ai/docs/developer/core/authentication)
- [MCP Python SDK](https://py.sdk.modelcontextprotocol.io/fastmcp/)
- [Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels)
- Source files: router.py, requirements.txt, test_router.py, LICENSE, SECURITY.md. The package uses only the supplied Python code and the explicitly pinned MCP SDK dependency; dependencies/models have their own licenses.

Released under the MIT License. Contributions and issues are welcome through the Meek Labs GitHub repository.
