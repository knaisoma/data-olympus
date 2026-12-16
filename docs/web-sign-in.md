# Sign in to Data Olympus

An external identity provider is optional. We recommend OpenID Connect (OIDC) for corporate environments that already manage staff accounts centrally. You can start with personal tokens and add OIDC later.

| Setup | How people sign in |
| --- | --- |
| Local evaluation | Open `/ui/` on trusted localhost. With authentication unconfigured, everyone shares one local identity. Keep this mode bound to loopback. |
| Shared instance or team preview | Give each person a separate token and leave `KB_OIDC` unset. |
| Corporate single sign-on | Configure `KB_OIDC` and map each provider account to a Data Olympus person. |
| Both methods | Set `"token_login": true` inside `KB_OIDC` to offer personal tokens alongside organization sign-in. |

## Set up a team without an external provider

1. Configure [named people and their agents](agora.md#participants) in `KB_AUTH_PRINCIPALS`. Give each person a unique token and each agent its own credential linked to its owner. Sharing the operator token would make everyone appear as one person.
2. Leave `KB_OIDC` unset. Set `KB_AUTH_REQUIRED=true` to prevent the server from starting without credentials. This works with personal tokens alone.
3. Open `/ui/` over HTTPS and enter your personal token. Check **Agora → Preferences → My agents** to confirm your roster. People need `agora_read` to view the board and `agora_post` to answer or approve requests.

Directed approvals, the personal inbox and agent naming work with either sign-in method. When adding OIDC later, map subjects to the same person IDs to keep existing memberships, preferences and agent ownership.

## Configure optional corporate sign-in

The browser supports one OIDC issuer per instance. Enabling OIDC hides and disables browser token sign-in by default. Choose both methods explicitly if your team needs a transition period. A provider outage does not automatically enable another sign-in method.

1. Register a web client using Authorization Code with PKCE S256. Set its exact redirect URI to `https://olympus.example.org/ui/oidc/callback`, using your own public origin. Use HTTPS for the application and all provider endpoints.
2. Configure [named people and their agents](agora.md#participants) in `KB_AUTH_PRINCIPALS`. Set `KB_AUTH_REQUIRED=on`. Give each person and agent its own credential. Use `agora_read` for viewing and `agora_post` for responding. Never share a person's token with an agent. The browser does not need the person's token when using OIDC.
3. Inject `OIDC_CLIENT_SECRET` from your secret manager. Set `KB_OIDC` to a JSON object like the example below. Restart the server. Open `/ui/` and choose **Sign in with your organization**.

```json
{
  "issuer": "https://id.example.org/realms/team",
  "origin": "https://olympus.example.org",
  "client_id": "olympus",
  "scopes": ["openid", "profile", "teams"],
  "audiences": ["engineering"],
  "attributes": {"display_name": "profile.full_name", "principal": "employee.id"},
  "required_claims": {"groups": "team-a", "email_verified": true},
  "accounts": {
    "issuer-subject-7": {"person": "ana", "principal": "E7"},
    "issuer-subject-8": {"person": "ben", "principal": "E8"}
  }
}
```

This example requires both `olympus` and `engineering` in the ID token audience. It checks the employee ID for each subject, verified email and membership in `team-a`. Adapt these to the claims your provider actually issues in the ID token. For a minimal setup, keep just `issuer`, `origin`, `client_id` and `accounts`, with only `person` under each subject.

## Configure claim and endpoint mapping

| Setting | Meaning |
| --- | --- |
| `accounts` | Map each exact issuer subject (`sub`) to a named person. Unknown subjects and agents cannot sign in. Avoid mapping multiple subjects to one person because they would share approval authority. |
| `attributes.principal` | Defaults to `sub`. To require a second identifier, specify its claim path and set `principal` for every account. This check is in addition to the subject binding. |
| `attributes.display_name` | Defaults to `name`. The signed-in person sees this label beside their stable ID. |
| `required_claims` | Every named claim must match the configured string, integer or boolean exactly. A list claim must include that value. Literal keys take precedence over dotted paths. |
| `scopes` | Defaults to `openid` and `profile`. Include `openid` in any custom list. |
| `audiences` | Exact additional audiences beyond the mandatory client ID. Defaults to none. Multiple audiences require `azp` equal to the client ID. |
| `algorithms` | Defaults to `["RS256"]`. Also supports `PS256` and `ES256`. |
| `authorization_url`, `token_url`, `jwks_uri` | Optional HTTPS endpoint overrides. Missing endpoints come from the issuer's discovery document. Public keys are cached for 60 seconds. |
| `client_auth` | Defaults to `basic`. Use `post` for a provider requiring a secret in the request body or `none` for a public client with PKCE. |
| `token_login` | Defaults to false when OIDC is enabled. Set true to also allow person tokens on the browser sign-in page. API and MCP credentials continue to work independently. |

When `KB_OIDC` is set, omitted fields can also come from `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_TOKEN_URL`, `OIDC_JWKS_URI`, `OIDC_AUDIENCE` (one extra audience) and `JWT_ALGORITHMS` (comma-separated). When the web interface is enabled, invalid settings prevent startup. Unset `KB_OIDC` to return to the existing sign-in mode.

## Operate a preview

Keep the browser routes on one HTTPS origin. Forward the original scheme and host, set `FORWARDED_ALLOW_IPS` to the actual trusted proxy addresses and allow streaming on `/agora/events`. Browser sessions last up to eight hours. Restarting clears them.

For OIDC, exclude callback query strings from access logs and route the callback and session to the same server process. Sign-in attempts expire after five minutes. ID token expiry can shorten the browser session. Signing out ends the Data Olympus session only.

Before inviting testers, sign in as two different people. Check that their rosters differ, a directed request reaches the intended inbox, only the assigned approver can decide, and pending requests survive closing and reopening the browser. Confirm that a removed member loses access. Use test data and a separate client for staging.
