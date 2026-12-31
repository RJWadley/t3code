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

Run `bash scripts/personal-release/install-timers.sh` to schedule the build for 03:30 local time and the Mac transfer every 15 minutes. Inspect the jobs with `journalctl --user -u t3-personal-nightly -u t3-personal-pull-mac`. To run the nightly job now, use `systemctl --user start t3-personal-nightly`.

The nightly job checks fork main and the latest upstream nightly in a temporary clone. It skips unchanged revisions. The fork takes upstream with ordinary merge commits (no force push), so the job merges the newest nightly tag into its clone only when fork main does not already contain it. A merge conflict or failed build leaves the previous build available and sends no alert. Fix it by merging the upstream nightly into fork main yourself, resolving conflicts in that merge, and pushing a fast-forward before the next run. The source description and binary patch let the Mac reproduce the same Git tree. Each release uses a new 0.2.N version and Android version code 1000 + N.

## Mac

On the Mac, set the same feed URL in the environment and run `bash scripts/personal-release/mac/launchagent.sh install`. The agent verifies signed source metadata and builds locally. WSL retrieves completed artifacts over SSH using the host alias `robbie`, checks their hashes and signs a separate feed under `mac/`. A sleeping Mac can catch up later.

## Clients

Install a feed-aware build once on each device. Keep Tailscale connected on the desktop apps and servers that read the feed. Android needs the original personal signing certificate and may prompt for permission to install an APK. T3 Connect handles access to the servers independently of the update feed.

### Android app updates

The phone needs neither Tailscale nor a public feed. **Update everything** updates servers and providers first, and then fetches the APK from a connected personal server through its T3 Connect link:

- Start that server with `T3CODE_PERSONAL_UPDATE_DIR` set to the feed folder (`~/.local/share/t3-personal/feed` on WSL). Servers without it serve nothing, so stock builds and the Mac and PC servers expose no app. Only `t3-personal.apk` in that folder can be fetched, and only with `environment:maintain`.
- The app asks for a fresh signed link after servers have restarted, and replaces one that has expired. Android refuses an APK with another package, signer or an older versionCode, and the app reports it. Installation always waits for the user to confirm in Android's installer.
- With no personal server connected, or none answering within 20 seconds, the app step is skipped without a problem and says the app was not checked. A later run, once a server is back, picks it up as with a Mac that was asleep. Servers and providers never wait for it. The desktop apps do not update the phone.
- An installed build from before this feature has the old GitHub address and cannot update itself. Install the first build with this feature over wireless debugging.

## Context reminders

The server can remind a running agent at 50, 70, 85 and 95% of its context budget (`contextMilestoneRemindersEnabled`, off by default). It sends the highest crossed milestone once, into the live turn only and never while the model is writing its answer, and remembers what it sent across restarts. The `contextMilestoneRemindersEnabled` setting applies without a restart.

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
- **Some threads always keep the card:** a captain, a delegated task, a workflow step, and a thread with
  background work or delegated children, since a move does not carry those along live.
- **Access never grows.** A thread arrives in the lower of its own mode and the link's. Over a link below
  full access it stays fenced until you adopt it on the other machine.
- **Turn it off** by removing the line and restarting the service. Moves already under way finish.
- **Check it works** by asking an agent to move to a listed machine: the thread should leave when its turn
  ends with no card to answer, and an unlisted machine should still show the card.

## Agent-requested compaction

Context reminders point agents, captains included, to `t3_thread_compact`. `keep_working` compacts once the turn ends and then sends one follow-up notice that resumes the unfinished work from the summary; `after_turn` compacts and stops. Nothing is sent while the turn runs, so a final answer is never interrupted.

A request is dropped, never retried, when the turn does not complete, newer or queued work exists, a question or approval is open, the provider session changed, or the context was compacted meanwhile. The follow-up is sent only after the compaction completes, so a failed compaction resumes nothing. Requests live in memory and a server restart forgets them. Codex, Claude and Antigravity are supported; a turn that a compaction restarted cannot ask for `keep_working` again.

## Database migration numbers

A database records each migration by id, and a build refuses to start on a database that holds a different name at an id it knows. The fork shipped 192 as `ContextMilestones` before upstream used 192, so the fork's own migrations live in `apps/server/src/persistence/MigrationsFork.ts` and `MigrationsFork/`, apart from upstream's list in `Migrations.ts` and its files in `Migrations/`. Merging upstream never edits either, so a new upstream migration merges without a conflict.

Each upstream migration is recorded under its upstream id plus one for every fork id at or below it. With the fork at 192, upstream's 192 is recorded as 193 and its 193 as 194. A database already at 192 runs only the ones it lacks, and a new one runs them in order. Logs and the history table show the recorded id, so upstream's `192_RunInstanceExecutionOrder.ts` appears as `193_RunInstanceExecutionOrder`.

- **Add a fork migration** by appending it to `forkMigrations` with the build's migration head plus one, adding it to `SHIPPED_FORK_MIGRATIONS` in `MigrationsFork.test.ts`, and putting its file in `MigrationsFork/`. Never edit or insert before an id that has shipped.
- **Tests keep upstream's numbers.** `runMigrations({ toMigrationInclusive: N })` takes an upstream id and runs everything up to the id recorded for it, so upstream's per-migration tests merge unchanged. A fork migration has no upstream id to stop at, so a target computed from the recorded head wants `upstreamMigrationId(head - 1)`, as `Sqlite.test.ts` does; `MigrationsFork.test.ts` fails on a target written as the head itself.
- **A merge can still need a hand** when upstream starts naming an id in `LATEST_DEADLINE_BREAKING_MIGRATION_ID`, `LONG_MIGRATION_IDS` or the prefetch list at or past the first fork id. `MigrationsFork.test.ts` fails on it, which stops the nightly before it builds. Map the id with `runtimeMigrationId`.
- **A database written by an upstream build** holds upstream's numbers, so this build refuses it with `would skip 192_ContextMilestones (recorded: …)`. An older fork build refuses a database that has run a newer migration. Restore a backup to go back.
