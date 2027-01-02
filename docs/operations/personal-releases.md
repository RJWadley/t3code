# Personal updates over Tailscale

GitHub hosts the fork's source. WSL builds and signs releases locally. The GitHub personal release workflow and its draft signer should stay disabled in this setup.

## WSL

Keep the checkout at `~/Projects/t3code-personal` with the fork as origin and the original repository as upstream. Store `T3_PERSONAL_FEED_URL=https://<machine>.<tailnet>.ts.net:8443/` in `~/.local/share/t3-personal/feed.env` with your actual host. Use Tailscale Serve for the feed directory only. Leave signing keys, staging files and logs outside that directory.

The build needs the pinned Node runtime in Vite+, Chromium for the browser tests, the Android SDK and JDK under `~/.cache/t3-personal-android/tools`, and the PC toolchain below. The local signing material must match the pinned public key and APK certificate in `sign_release.py`.

### PC build

`scripts/personal-release/build-pc.sh <version> <absolute-output-dir>` runs in a disposable checkout that has its dependencies and a root `.env` copied from `.env.example`. It needs `T3_PERSONAL_FEED_URL` in the environment. It replaces the GitHub feed URL in `cliRelease.ts` and `personalUpdate.ts` before compiling and fails if either file or any shipped archive still has it. Never run it in your working copy, because it edits tracked files. `pc/prepare-workdir.sh <sha> <dir>` makes such a checkout.

It writes the Linux server, the Windows server, the Windows app zip, the installer and blockmap, and `latest.yml` and `latest-linux.yml`. It then tests the archives: the Linux smoke test, and the repo's Windows artifact check and server smoke test run with the Windows Node over WSL interop.

- **Toolchain:** it puts the Node version from `engines.node` in the Vite+ runtime first on `PATH`. `patchelf` comes from a one-off uv venv under `~/.cache/t3-personal-build/tools`. Nothing is installed globally.
- **Resource monitors:** it reuses the newest one installed under `~/.t3/runtime/versions` and `/mnt/c/Users/*/.t3/runtime/versions`, and keeps a copy in `~/.cache/t3-personal-build/resource-monitor` for when old runtimes are pruned. Override with `T3_PC_RM_LINUX` and `T3_PC_RM_WIN`. Nothing compiles Rust.
- **WSL interop:** Windows `.exe` files must run from WSL. The script checks this first and falls back to the newest live `/run/WSL/*_interop` socket.
- **Staging path:** the build stages under `/tmp/t3-personal-stage`. A path segment that starts with a dot makes electron-builder pack no native files into `server.asar`, so the script refuses such a path.

Builds are started by the per-nightly cadence below, not by hand. `bash scripts/personal-release/install-timers.sh` schedules the Mac transfer every 15 minutes, and also the old daily 03:30 nightly unless `~/.local/share/t3-personal/cadence-owns-builds` exists, in which case it leaves the nightly out. Inspect the jobs with `journalctl --user -u t3-personal-cadence -u t3-personal-pull-mac`.

`nightly.sh` is the build step the cadence calls. Given a candidate commit and an exact upstream tag it builds the PC and Android releases in a temporary clone, signs them and publishes them to the private feed. It skips a source the feed already holds (same fork commit, upstream commit and tree). Each release gets a new 0.2.N version and Android version code 1000 + N, and a signed `source.txt` plus `rebase.patch` that let the Mac reproduce the same Git tree. With the marker above present, a bare `nightly.sh` exits without building.

## Per-nightly cadence

Every published upstream nightly gets its own fork release, rebased onto that exact nightly, with release notes that name it. `t3-personal-cadence.timer` runs every 10 minutes (a tick with nothing new is two `ls-remote` calls), and each tick runs `fork_sync.py run --channel nightly --stack --each --build` from `~/Projects/t3code-personal`. Landing a change in that checkout therefore changes what the next tick runs.

- **What a tick does:** it takes every nightly published since the baseline (the newest nightly fork main already contains), oldest first, at most three per tick. For each it advances the local patch stack onto that exact tag, follows the tracked Captain PR, runs the gate (`gate.sh`: frozen install and `vp run check:changed` against the tag), keeps the result as the local ref `refs/stack/candidates/<tag>`, and hands it to `nightly.sh`.
- **Order:** it stops at the first tag that cannot finish, because order is the point. A conflict or failed gate is reported once and waits for a change. A failed build is retried on later ticks with a growing delay (15 minutes, 30, 1 hour, up to 6 hours).
- **It never** pushes, moves main or touches a running service. It writes local refs, its state, and what `nightly.sh` publishes to the private feed.
- **State** is written after every step, so a killed tick resumes with the kept candidate and never integrates or builds a tag twice. It lives in `~/.local/share/t3-personal/fork-sync/nightly.json`, the published versions in `releases.json`, and reports in `fork-sync/reports/`.
- **Look without changing anything:** `python3 scripts/personal-release/fork_sync.py status --channel nightly`, or the same `run` command with `--dry-run`, which prints the baseline and the pending tags. `bash scripts/personal-release/pull-mac.sh --status` shows the Mac side.
- **Fixing a conflict:** merge that nightly tag into fork main yourself, resolve the conflicts in the merge, and push a fast-forward. The next tick sees the tag in main, rebuilds the stack from main on it, and carries on with your resolution.
- **Captain PR:** the cadence ports only the commits the PR added since the previous release. A conflict, a file outside the allowed scope or a failing gate leaves those commits out of that release, reports once, and never holds back the upstream release. Exclusions are in `tracked-prs.json`.

### Reports to the Improvement Lead

The cadence reports to the Improvement Lead thread (`T3_FORK_SYNC_REPORT_THREAD` in the unit) when a nightly is blocked by a conflict or a failed gate, when a build fails (the first attempt and every third), when a release is built (once per release, naming the tag, version and exact source), and when the first-tick cap lifts. Nothing goes to a phone.

`report-to-lead.sh` queues each report in `fork-sync/reports/unsent/` first and removes it only after `t3 thread send` accepted it, oldest first. It waits while the thread has an open question or approval, because a message would be taken as its answer, and the unit runs a flush after every tick, failed or not, so a held report goes out as soon as the thread is free. A message to an idle or settled thread starts a new run, so reports wake it. If a queue stays full, the thread has been waiting on an answer: the report files are also kept in `fork-sync/reports/`.

### Supervised first build

The cadence was started with a drop-in, `~/.config/systemd/user/t3-personal-cadence.service.d/first-tick.conf`, that limits a tick to one nightly. `lift-first-tick-cap.sh` runs after every tick and removes the drop-in, reloads systemd and reports it once, as soon as the state records a release as built. That needs the build to have pinned exactly its candidate. Until then the cap stays, and a failed reload puts it back and tries again next tick.

### One trigger only

- `t3-personal-nightly.timer` is disabled, and `cadence-owns-builds` makes a bare `nightly.sh` exit without building. The marker is also what keeps `install-timers.sh` from scheduling the old nightly again.
- The GitHub `Personal release` workflow is disabled (`gh workflow disable personal-release.yml`), and the `PERSONAL_AUTO_RELEASE` repository variable stays unset as a second guard, so a scheduled GitHub run cannot publish. CI numbers releases `0.2.$run_number` and the local pipeline numbers from the feed, so both must never publish. A push to main still starts ordinary CI runs, which build nothing for the feed.
- Nothing else starts `sync-upstream.sh`. Do not start `t3-personal-cadence` or `t3-personal-nightly` by hand to force a release.

### Rollback

```
systemctl --user disable --now t3-personal-cadence.timer
rm -f ~/.local/share/t3-personal/cadence-owns-builds
rm -rf ~/.config/systemd/user/t3-personal-cadence.service.d ~/.config/systemd/user/t3-personal-cadence.{service,timer}
systemctl --user daemon-reload
systemctl --user enable --now t3-personal-nightly.timer
```

State is additive and published versions stay, since the feed refuses rollbacks by design. The same commands are saved in `~/.local/share/t3-personal/cadence-rollback.txt`.

## Mac

On the Mac, set the same feed URL in the environment and run `bash scripts/personal-release/mac/launchagent.sh install`. The agent verifies signed source metadata and builds locally. WSL retrieves completed artifacts over SSH using the host alias `robbie`, checks their hashes and signs a separate feed under `mac/`. The agent runs installed copies of `t3-local-fallback.sh` and `verify_release.mjs` in `~/t3-fork/local-fallback/bin/`, so a change in the repository reaches the Mac only when someone runs `launchagent.sh install` there again.

Every release is built and delivered in order, including ones published while the Mac was asleep:

- **Signed index:** each release's signed payload carries `versions.txt`, every version the feed holds up to and including it. A feed without an index behaves as before, and an older Mac script ignores it.
- **Mac build:** each run builds every listed version above its newest staged one, oldest first, at most `T3_FALLBACK_MAX_PER_RUN` (default 3), each verified on its own. A failed version holds the later ones back until its retry, every 6 hours. A version that can never build on the Mac goes, one `0.2.N` per line, in `~/t3-fork/local-fallback/skip-versions`. The first run on a fresh Mac builds only the latest. While the Mac is on battery below 50% no build starts.
- **WSL delivery:** `pull-mac.sh` publishes finished Mac builds oldest first, waits for an unbuilt release rather than overtaking it, and never publishes a version older than the newest published. It bypasses only a release the Mac provably skipped.
- **Failure alerts:** `mac_alerts.py` runs at the start of each `pull-mac.sh` tick (`T3_MAC_ALERTS=0` turns it off). It tells the Improvement Lead thread once per incident when a Mac build failed or a release has waited more than 6 hours for its Mac build, reminds at most daily, and sends one note when it recovers. An unreachable Mac is not a failure, a version in `skip-versions` is silent, and an alert is held, not sent, while the thread has an open question. State is in `~/.local/share/t3-personal/mac-alerts.json`.

## Clients

Install a feed-aware build once on each device. Keep Tailscale connected on the desktop apps and servers that read the feed. Android needs the original personal signing certificate and may prompt for permission to install an APK. T3 Connect handles access to the servers independently of the update feed.

### Android app updates

The phone needs neither Tailscale nor a public feed. **Update everything** updates servers and providers first, and then fetches the APK from a connected personal server through its T3 Connect link:

- Start that server with `T3CODE_PERSONAL_UPDATE_DIR` set to the feed folder (`~/.local/share/t3-personal/feed` on WSL). Servers without it serve nothing, so stock builds and the Mac and PC servers expose no app. Only `t3-personal.apk` in that folder can be fetched, and only with `environment:maintain`.
- The app asks for a fresh signed link after servers have restarted, and replaces one that has expired. Android refuses an APK with another package, signer or an older versionCode, and the app reports it. Installation always waits for the user to confirm in Android's installer.
- With no personal server connected, or none answering within 20 seconds, the app step is skipped without a problem and says the app was not checked. A later run, once a server is back, picks it up as with a Mac that was asleep. Servers and providers never wait for it. The desktop apps do not update the phone.
- An installed build from before this feature has the old GitHub address and cannot update itself. Install the first build with this feature over wireless debugging.

## Context reminders

The server can remind a running agent at 50, 70, 85 and 95% of its context budget (`contextMilestoneRemindersEnabled`, off by default). Each reminder states the room left. At 50% and 70% it is a pacing note (judge progress against the work left; at 70% plan the next steps around the room) with no compaction advice, nothing to report to the user and no pressure to rush or cut scope. At 85% it asks the agent to plan to compact soon, and at 95% to compact before further substantial work, always via `t3_thread_compact` (`keep_working` resumes after compacting, `after_turn` compacts and stops), which only runs when the turn ends. The budget is the provider's configured auto-compact threshold when it reports one. It sends the highest crossed milestone once, into the live turn only and never while the model is writing its answer, and remembers what it sent across restarts. The `contextMilestoneRemindersEnabled` setting applies without a restart.

The built-in reminders and an external reminder service share no state, so running both sends every reminder twice. Cut over in this order: stop the external service from sending context reminders, then turn the setting on. A thread already past a milestone at that moment gets one repeat of its current milestone, because the new state starts empty. Turning the setting off again stops the built-in reminders at once.

## Agent moves without a card

An agent's request to move its thread normally asks you to approve a card. For your own machines you
can skip that. On each server, add the ids of your other machines to `service.env` in its T3 home
(`~/.t3/service.env` on WSL, `%USERPROFILE%\.t3\service.env` on Windows), then restart that service:

```
T3CODE_AUTO_MOVE_ENVIRONMENT_IDS=<id of another machine>,<id of a third machine>
```

- **Ids are per server and stay out of git.** The list on a machine names where its agents may move
  threads. Find ids in Settings → Environments or with `t3_environment_links`. Never infer them from labels.
- **A link must already exist** from that server to each listed machine, answer now, and not be
  read-only. Without one, the request is the usual card, as it is for any machine not listed.
- **Some threads always keep the card:** a lead, a delegated task, a workflow step, and a thread with
  background work or delegated children, since a move does not carry those along live.
- **Access never grows.** A thread arrives in the lower of its own mode and the link's. Over a link below
  full access it stays fenced until you adopt it on the other machine.
- **Turn it off** by removing the line and restarting the service. Moves already under way finish.
- **Check it works** by asking an agent to move to a listed machine: the thread should leave when its turn
  ends with no card to answer, and an unlisted machine should still show the card.

## Agent-requested compaction

Context reminders point agents, leads included, to `t3_thread_compact`. `keep_working` compacts once the turn ends and then sends one follow-up notice that resumes the unfinished work from the summary; `after_turn` compacts and stops. Nothing is sent while the turn runs, so a final answer is never interrupted.

A request is dropped, never retried, when the turn does not complete, newer or queued work exists, a question or approval is open, the provider session changed, or the context was compacted meanwhile. The follow-up is sent only after the compaction completes, so a failed compaction resumes nothing. Requests live in memory and a server restart forgets them. Codex, Claude and Antigravity are supported; a turn that a compaction restarted cannot ask for `keep_working` again.

## Database migration numbers

A database records each migration by id, and a build refuses to start on a database that holds a different name at an id it knows. The fork shipped 192 as `ContextMilestones` before upstream used 192, so the fork's own migrations live in `apps/server/src/persistence/MigrationsFork.ts` and `MigrationsFork/`, apart from upstream's list in `Migrations.ts` and its files in `Migrations/`. Merging upstream never edits either, so a new upstream migration merges without a conflict.

Each upstream migration is recorded under its upstream id plus one for every fork id at or below it. With the fork at 192, upstream's 192 is recorded as 193 and its 193 as 194. A database already at 192 runs only the ones it lacks, and a new one runs them in order. Logs and the history table show the recorded id, so upstream's `192_RunInstanceExecutionOrder.ts` appears as `193_RunInstanceExecutionOrder`.

- **Add a fork migration** by appending it to `forkMigrations` with the build's migration head plus one, adding it to `SHIPPED_FORK_MIGRATIONS` in `MigrationsFork.test.ts`, and putting its file in `MigrationsFork/`. Never edit or insert before an id that has shipped.
- **Tests keep upstream's numbers.** `runMigrations({ toMigrationInclusive: N })` takes an upstream id and runs everything up to the id recorded for it, so upstream's per-migration tests merge unchanged. A fork migration has no upstream id to stop at, so a target computed from the recorded head wants `upstreamMigrationId(head - 1)`, as `Sqlite.test.ts` does; `MigrationsFork.test.ts` fails on a target written as the head itself.
- **A merge can still need a hand** when upstream starts naming an id in `LATEST_DEADLINE_BREAKING_MIGRATION_ID`, `LONG_MIGRATION_IDS` or the prefetch list at or past the first fork id. `MigrationsFork.test.ts` fails on it, which stops the nightly before it builds. Map the id with `runtimeMigrationId`.
- **A database written by an upstream build** holds upstream's numbers, so this build refuses it with `would skip 192_ContextMilestones (recorded: …)`. An older fork build refuses a database that has run a newer migration. Restore a backup to go back.

## Captains, Leads and Captains again

The fork shipped Captain mode, then (builds 0.2.104 to 0.2.106) followed an upstream PR that called it T3 Leads, and now follows the same PR back to T3 Captains. Three names are therefore alive in databases, settings and peers. Migration `LeadRename` (`MigrationsFork/194_LeadRename.ts`) shipped and never changes: it rewrites a thread's `captain` and `captainEndedAt`, a marker's `captainThread` and the command types in receipts to their lead names. `CaptainRename` (`MigrationsFork/195_CaptainRename.ts`) reverses exactly that, so a database ends on the captain names whether it came from a Captain build (194, then 195), a Lead build (195) or a fresh install. Only top-level keys and exact type names change, ids that say `captain` or `lead` stay, and the code that looks for one by prefix reads both (`packages/shared/src/legacyLead.ts`).

Still read in the older names, applied where the data arrives so merging upstream never edits them (`packages/contracts/src/legacyLead.ts`, `packages/shared/src/legacyLead.ts`):

- a `settings.json` with `leadsEnabled` or `captainModeEnabled`, and a managed policy that locks either (the lock carries to `captainsEnabled`; without that the policy would name a setting this build cannot manage). `leadsEnabled`, the newer, wins when a file holds both;
- a client or outbox that sends `thread.lead.set`, `thread.lead.assign` or `lead: true` on a new thread;
- unsent drafts and queued messages that start a thread as a lead, on web and both mobile apps;
- `/lead` in the composer, a transcript that names `t3_lead_thread`, and a session that still calls it (a captain can use it; no list offers it).

This build always writes and sends the new names. A client or server from a Lead build keeps working with it but does not read `captainsEnabled`, so it shows no Captains. The phone apps no longer carry a Captains switch (upstream removed it): a machine that has Captains on shows them, and the setting is turned on at the machine. A move sends no role either way (`OrchestratorMcpThreadImportInput` has no captain field, pinned in `legacyLead.test.ts`). Going back to a build from before 195 needs the backup the updater takes, since the database holds the new names. Retire all of this when no database or peer from the Lead builds is left.

**Numbering.** A fork id must be above every id a shipped build recorded, so `CaptainRename` is 195 (194 shipped). Pin a new one in `SHIPPED_FORK_MIGRATIONS` in `MigrationsFork.test.ts`. `withForkMigrations` refuses a hole in the ids at startup; a build that skipped one could write a database that the build bringing it refuses ("would skip ...").

**After upstream merged the PR (nightly 7146).** The tracker retires the stack commits that carry the PR's trailers once its merge is in the sync target, so the compatibility above must never share a commit with them. In the stack it is `feat(captain): keep Lead data, settings and peers working`, a commit with no PR trailer that holds fork migrations 194 and 195, both `legacyLead.ts` readers and their call sites, and nothing of the PR's own feature. The fork's other changes inside the files the PR adds are in `chore(fork): keep the fork's own changes in the files the Captains port touched`. Main still holds the PR's follow-up and the compatibility as one commit (`b6ddbd82598`); that is history, and the stack no longer carries it. A stack commit that has the trailers and also touches a fork migration or a `legacyLead`/`legacyCaptain` reader still stops the plan (`compat-in-port`): split it first, never retire it. The fork's own additions to files the PR adds are listed in `tracked-prs.json` with their reasons.
