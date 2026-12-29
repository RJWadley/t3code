# Personal T3 releases

The source branch is `personal/releases` on `RJWadley/t3code`. Keep personal features as separate commits above upstream main. Pushes build a candidate without publishing. The workflow checks out the branch and replays the patches on the latest published upstream nightly in a disposable runner. If the local base is newer, the runner keeps it. A conflict stops the build. Resolve conflicts on the source branch and push again.

The build jobs apply the same binary patch to the recorded fork revision and check the Git tree hash. The public release tag identifies that fork revision. To reproduce the rebased source, check out the tag, apply its `rebase.patch` with `git apply --index --allow-empty` and compare `git write-tree` with the Tree entry in `source.txt`.

## Enable releases

GitHub must see the personal workflows on the default branch to offer manual dispatch and scheduled releases. Keep the two workflow files in sync there. A push to the personal branch alone only tests and builds. Leave the existing upstream publishing workflows alone and do not push a version tag manually.

Use **Actions → Personal release → Run workflow**. Leave Publish off for a dry run. After verifying artifacts, select Publish to create a stable GitHub Release. Version numbers use `0.2.<workflow run number>`. To enable daily checks for new nightlies, set repository variable `PERSONAL_AUTO_RELEASE=true`. Remove it to pause. A failed build leaves the current release available. Start a fresh run after a failed upload.

The default target is the Linux x64 server for WSL. Enable `PERSONAL_DESKTOP=true` only after configuring the Mac and Windows signing credentials. Once desktop releases begin, keep those builds enabled to preserve the desktop manifests. The workflow uses the public Connect identifiers from `.env.example`.

## Update installed copies

Install the fork once on each target and use the stable channel. Start with a disposable installation. A stock server lacks the GitHub mirror URL handling in the fork. Use the [managed policy locations and validation steps](../user/managed-policy.md) to merge this setting into the local policy. A policy applies to the whole machine, including any stock installations that read it.

```json
{
  "schemaVersion": 1,
  "organization": "RJWadley",
  "limits": {
    "updates": {
      "mode": "auto",
      "allowNightly": false,
      "feedUrl": "https://github.com/RJWadley/t3code/releases/latest/download/"
    }
  }
}
```

Restart the test installation and check `t3 policy show`. Test an upgrade between two releases before moving the live service. Verify the version after restart, Captain availability and a connected worker completing a task. Keep the previous installer and a data backup. Mobile OTA uses a separate Expo project.
