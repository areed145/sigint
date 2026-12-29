# Know who is calling

With one `SIGINT_API_KEY`, Sigint takes the name in a request as given, so an alarm can say who saved it only if they were
honest. Give each agent and service a token of its own, and let people sign in, and Sigint knows. Both are optional, and it
works the same way in Dispatch and Helm.

Put both in one file and name it in `SIGINT_ACCESS`:

```yaml
callers:
  - {name: "agent:seer", token: "${SEER_SIGINT_TOKEN}"}
  - {name: "service:onboard", token: "${ONBOARD_SIGINT_TOKEN}", may: [setup]}
  - {name: "service:practice", token: "${PRACTICE_SIGINT_TOKEN}", may: [setup], exercises: [northfield]}
  - {name: "service:wall", token: "${WALL_SIGINT_TOKEN}", may: []}
sign_in:
  issuer: https://id.example.net          # Pocket ID's address
  audience: ["<client id of Conn>"]
  roles: {house: [ops]}                   # members of the group "house" have the role "ops"
  setup: [ops]                            # and may turn alarms on
```

Make a token with `openssl rand -hex 32`, put it in the environment of both sides, and restart Sigint. A token goes in
`Authorization: Bearer <token>` or `X-API-Key`, and `${NAME}` is read from the environment, so no secret is in the file. The
variable has to be the whole value: with text around it, Sigint doesn't start. A caller whose variable is empty can't get in,
and the log says so.

## What each may do

| `may` | Lets a caller |
|---|---|
| `[]` | Read |
| `[work]`, the default | Also label events, tune and pause, send data to monitors, and keep [draft alarms](../explanation/ops-os.md#drafts-and-trials) |
| `[work, setup]` | Also start a trial, turn an alarm on, change or remove one that runs, onboard and remove assets, change what a site adds, and open a file on the server (`file:` in the console) |

- **An agent can't have `setup`**; Sigint doesn't start with a file that gives it. So an agent proposes an alarm as a draft and a
  person turns it on. It can't pause an asset, change its thresholds or send a test alert either. It reads the
  [monitors API](../reference/rest.md) and changes nothing there, because the monitors behind the alarms are among them. It can
  still label events and score data that it sends.
- **A caller with `exercises` is for those sites only.** It may set them up, read their setups and take them away, and do or read nothing else, here or over MCP.
  Such a setup says `exercise: true`, has a `namespace` that no other site has, names the `historian` that its readings are in, and its assets are about no
  other `site`. The historian can't be one that a real site's setup names, so send the real sites' setups first where they have one of their own. An id that something else has is refused without saying who has it, which is in Sigint's log.
- **The [MCP server](deploy.md#mcp-server-for-agents) over HTTP lets in the same callers**, with the same rights as the monitors API:
  an agent with its own token reads and analyzes there, and changes no monitor. Over stdio it asks nobody, because whoever starts it already has
  Sigint's state.
- **A caller with its own token is only itself.** Naming someone else in `by` is refused with 403.
- **Anyone with `work` who isn't an agent can pause what is watched**, a single alarm's asset too, as in the console.
- **Conn keeps using the shared key**, which lets it say who is at the screen. A token of its own would make everything a person
  does there `service:conn`'s, and Sigint would refuse the person's name. With `sign_in` on, set `sign_in: true` for Sigint in
  Conn's config too, and what a person does goes with their own sign-in.
- **A person who signs in may do what `[work]` says**, and `setup` as well with a role that `sign_in.setup` names. A group that
  `roles` doesn't list counts as a role of the same name.
- **The shared key says nothing about who is asking.** A request with it names itself in `by`. Once `sign_in` is on it may
  only read, and so may the console at `/`, which uses it. With callers and no shared key there is no console at `/`.

If the provider can't be reached, sign-ins keep working with the keys Sigint already has. A Sigint that starts while it is
down answers 503 to people until it is back; callers with their own tokens are not affected.
