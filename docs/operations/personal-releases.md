# Personal T3 releases

The fork builds from `RJWadley/t3code` on `main`. Keep each feature in a separate commit. Pushes build a candidate. Scheduled runs check for a new upstream nightly at 10:37 UTC and skip unchanged source. The runner replays the fork commits in a temporary checkout. A conflict stops the release and leaves the last published version in place.

The tag points to the fork commit. Apply the release's `rebase.patch` there with `git apply --index --allow-empty` and compare `git write-tree` with the Tree entry in `source.txt` to reproduce the tested source. Release notes include the upstream commit. Version numbers use `0.2.<workflow run number>`. Android version codes use 1000 plus that run number.

## Build and publish

Set the GitHub repository variable `PERSONAL_DESKTOP=true` for all three servers, both desktop apps and the personal arm64 APK. With the variable off, only the Linux server builds and publication is skipped. Windows builds without Authenticode and Mac uses ad hoc signing unless the corresponding commercial signing credentials are configured.

1. Push to main for a dry run. Check the **Personal release** workflow. On the signing host, run `python3 scripts/personal-release/sign_release.py --verify-run RUN_ID` to test signing without uploading anything.
2. For the first draft, run **Actions → Personal release → Run workflow** on main with **Publish** selected. GitHub checks the platform builds, stages a draft and retains the Android build as an Actions artifact for 14 days.
3. The WSL signer checks the successful run against main, signs the APK with the existing Android key, verifies its certificate, checks the draft's GitHub asset digests against the build manifest and signs the final SHA256SUMS with Ed25519. It publishes only after rechecking the uploaded assets and source. The GitHub Release and all files attached to it become public.
4. Set `PERSONAL_AUTO_RELEASE=true` to let scheduled runs create drafts. Keep the WSL timer enabled for automatic publication. If WSL is offline longer than the artifact retention period, run a fresh build.

## Signing host

Use the existing WSL user account with authenticated GitHub CLI, Python 3.11 or newer, OpenSSL 3, and the JDK and Android SDK under `~/.cache/t3-personal-android/tools`. The signer uses build-tools 37.0.0. Protect and back up `~/.local/state/t3-personal-android` privately. It holds the Android keystore, signing.properties and release-ed25519.pem. The installed APK and desktop updater rely on the corresponding keys. Keep the signer installed separately from the moving checkout. Review changes before replacing that copy.

```sh
install -d "$HOME/.local/share/t3-personal/bin" "$HOME/.config/systemd/user"
install -m 600 scripts/personal-release/sign_release.py "$HOME/.local/share/t3-personal/bin/"
install -m 644 scripts/personal-release/t3-personal-sign.* "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now t3-personal-sign.timer
```

Check `journalctl --user -u t3-personal-sign.service` for errors. The timer checks every 15 minutes. To pause, disable the timer with `systemctl --user disable --now t3-personal-sign.timer` and remove the GitHub variable `PERSONAL_AUTO_RELEASE`. A draft may still be pending, so check Releases before resuming.

## Installed copies

Use the stable channel. Install the first updater-capable builds once. The feed lives at `https://github.com/RJWadley/t3code/releases/latest/download/`. Windows uses the extracted personal zip in a user-writable folder. Mac uses the arm64 zip under the user's Applications directory. Desktop updates verify the detached manifest signature and asset hash before staging a replacement. Keep the previous build for rollback. The servers run independently of the clients.

On Android, **Update everything** checks servers and providers first and then offers the signed APK through the system installer. The user confirms the installation. The APK contains JavaScript and native changes together. Expo OTA is disabled for this package.
