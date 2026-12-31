# Security

This is a self-hosted preview, not a managed or audited service. Keep the local
model server bound to loopback. Never publish its port, credentials, prompts,
responses or tunnel IDs. The optional LM_API_TOKEN environment variable is
used only for the local backend; the router has no standalone remote
authentication layer. Use a trusted, authenticated MCP host/tunnel and limit
access to trusted operators. Model output is untrusted.

Report suspected vulnerabilities privately through the repository's security
reporting feature if available. Do not include secrets or unredacted logs.
For general issues, use the repository's issue tracker.
