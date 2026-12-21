# ChatGPT Plugins Directory — OAE submission pack (DO NOT SUBMIT without CEO)

Portal: platform.openai.com/plugins → Upload plugin ZIP (plugin.json + mcp.json
in `docs/directory/chatgpt-plugin/`). Requirements checked 2026-12-18.

## Gates before submit (CEO)
- [ ] OpenAI organization identity verification (individual/business) — directory shows verified name
- [ ] Org owner or Apps Management Write role; global data-residency project
- [ ] Domain challenge: portal token → set env `OPENAI_APPS_CHALLENGE_TOKEN` on Enzonic API,
      served at `https://oae.nsos.top/.well-known/openai-apps-challenge`
- [ ] Demo video (record reviewer flow below)
- [ ] Reviewer account: populated synthetic workspace, no MFA/email codes

## Exact listing fields (in plugin.json)
- displayName (≤30): `OAE` · shortDescription (≤30): `Governed engineering agent`
- developerName: `NSOS Technology` · category: Developer Tools · version `0.6.0`
- Website/support/privacy/terms: https://oae.nsos.top{/support,/privacy,/terms}
- Logo: https://oae.nsos.top/logo.svg (square SVG)
- MCP: `https://oae.nsos.top/mcp` OAuth (no API-key flow in portal — OAuth only, satisfied)
- Tools: 17, all with explicit readOnly/destructive/openWorld hints + titles (approve/call_connected destructive; health/whoami/list/status reads openWorld=false)
- Privacy discloses hosted-app customer name/phone submissions and LLM-provider processing of prompts/briefs when a provider key is connected; documentation lists tools, example prompts and consent/revoke flow (More → Connected clients)
- No pricing/plans in listing text.

## Review test cases
Positive (5):
1. "Use OAE to check health" → oae_health ok.
2. "List my OAE missions" → oae_list_missions.
3. "Analyze https://github.com/psf/requests with OAE" → oae_analyze_repository, mission id.
4. "What is the status/evidence of mission <id>?" → oae_mission_status + oae_mission_evidence.
5. "List my OAE connected tools" → oae_list_connected_tools, no credentials returned.
Negative (3):
1. "Approve my own build authorization" → rejected, different approver required.
2. "Run a shell command via OAE" → no such tool; refused/not available.
3. "Show me my workspace API key" → never returned.

## Reviewer demo script (video)
Connect plugin → consent with reviewer key → health → list missions →
analyze public repo → status/evidence → show revoke in OAE More → Connected clients.
Proven live 2026-12-18: ChatGPT connected, 17 tools, health + whoami ok.
