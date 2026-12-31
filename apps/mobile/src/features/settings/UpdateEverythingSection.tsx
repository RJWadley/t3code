import { errorDisplayMessage } from "@t3tools/client-runtime/errors";
import {
  countUpdatedProviders,
  getProviderUpdateRunOutcome,
  getProviderUpdateRunToastView,
  providerUpdateMachines,
  updateProvidersOn,
} from "@t3tools/client-runtime/provider-update-all";
import { updateServersResultText } from "@t3tools/client-runtime/update-servers";
import * as Application from "expo-application";
import { useGT, useMessages } from "gt-react-native";
import { useRef, useState } from "react";

import * as Dialog from "../../components/ui/Dialog";
import { ListActionRow } from "../../components/ui/ListActionRow";
import { ListRow } from "../../components/ui/ListRow";
import { refreshAssetUrl } from "../../state/assets";
import { serverEnvironment } from "../../state/server";
import { useAtomCommand } from "../../state/use-atom-command";
import { updatePersonalApp } from "../updates/personal-app-update";
import { installPersonalApk, isPersonalApk } from "../updates/personal-apk";
import {
  appStageNeedsAttention,
  type UpdateEverythingProblem,
  type UpdateEverythingRun,
  type UpdateEverythingStage,
  updateEverything,
  waitUntil,
} from "../updates/update-everything";
import { useReasonAlert } from "./components/ProblemRow";
import { SettingsSection } from "./components/SettingsSection";
import { readProviderEnvironments } from "./providers";
import {
  connectedEnvironmentIds,
  readMachines,
  useUpdateAllServers,
} from "./UpdateAllServersSection";

/** How long restarted servers get to come back before their providers are updated without them. */
const SERVER_RECONNECT_TIMEOUT_MS = 60_000;

/** A server's own answer about the app update, as opposed to its connection failing. */
const isUpdateRefusal = (error: unknown) =>
  typeof error === "object" &&
  error !== null &&
  "_tag" in error &&
  (error._tag === "AssetPersonalUpdateUnavailableError" ||
    error._tag === "EnvironmentAuthorizationError");

/**
 * Settings → "Update everything" on the personal Android build: servers, then providers, then this
 * app. `isPersonalApk` is false everywhere else (iOS has no such native module), so nothing shows.
 */
export function UpdateEverythingSection() {
  return isPersonalApk() ? <UpdateEverythingRow /> : null;
}

function UpdateEverythingRow() {
  const gt = useGT();
  const m = useMessages();
  const showReason = useReasonAlert();
  const updateAllServers = useUpdateAllServers();
  const updateProvider = useAtomCommand(serverEnvironment.updateProvider, {
    reportFailure: false,
  });
  const [stage, setStage] = useState<UpdateEverythingStage | null>(null);
  const [run, setRun] = useState<UpdateEverythingRun | null>(null);
  const runningRef = useRef(false);

  const errorText = (error: unknown) =>
    errorDisplayMessage(error, m) ?? gt`The action could not be completed. Try again.`;

  const providers = async () => {
    let runs;
    try {
      runs = await updateProvidersOn(
        providerUpdateMachines(readProviderEnvironments()),
        updateProvider,
      );
    } catch (error) {
      return {
        summary: null,
        failure: { title: gt`Provider updates failed`, reason: errorText(error) },
      };
    }
    const view = getProviderUpdateRunToastView(runs, m);
    const updated = countUpdatedProviders(
      runs.map((entry) => getProviderUpdateRunOutcome(entry, m)),
    );
    return {
      summary: view?.type === "success" && updated > 0 ? view.title : null,
      failure: view?.type === "error" ? { title: view.title, reason: view.description } : null,
    };
  };

  const confirmAppDespiteProblems = () =>
    new Promise<boolean>((resolve) => {
      void Dialog.confirm({
        title: gt`Some updates did not finish`,
        message: gt`Updating the app replaces this screen, so you would not see what went wrong. Update the app anyway?`,
        confirmText: gt({ context: "verb, install an update" })`Update`,
        onConfirm: () => resolve(true),
        onCancel: () => resolve(false),
      });
    });

  const start = async () => {
    if (runningRef.current) return;
    runningRef.current = true;
    setRun(null);
    const connectedBefore = connectedEnvironmentIds();
    const next = await updateEverything({
      onStage: setStage,
      servers: updateAllServers,
      afterServers: async () => {
        await waitUntil(
          () => {
            const now = new Set(connectedEnvironmentIds());
            return connectedBefore.every((environmentId) => now.has(environmentId));
          },
          { timeoutMs: SERVER_RECONNECT_TIMEOUT_MS },
        );
      },
      providers,
      confirmAppDespiteProblems,
      app: () =>
        updatePersonalApp({
          machines: readMachines,
          appVersion: Application.nativeApplicationVersion,
          mintLink: (environmentId, signal) =>
            refreshAssetUrl(environmentId, { _tag: "personal-update" }, signal),
          isRefusal: isUpdateRefusal,
          install: installPersonalApk,
        }),
      errorText,
    });
    runningRef.current = false;
    setStage(null);
    setRun(next);
  };

  const busy = stage !== null;
  const problem = run === null ? null : problemOf(run, gt, m);
  const footer = run === null ? undefined : summaryOf(run, gt, m);
  return (
    <SettingsSection footer={footer}>
      {busy ? (
        <ListActionRow
          icon="arrow.up.circle"
          label={
            stage === "servers"
              ? gt`Updating servers…`
              : stage === "providers"
                ? gt`Updating providers…`
                : gt`Updating the app…`
          }
          loading
          onPress={() => {}}
        />
      ) : problem !== null ? (
        <ListRow
          icon="arrow.up.circle"
          label={problem.title}
          tone="danger"
          oneLine
          onPress={() => showReason(problem.title, problem.reason, () => void start())}
        />
      ) : (
        <ListActionRow
          icon="arrow.up.circle"
          label={gt`Update everything`}
          description={gt`Servers, providers and this app`}
          onPress={() => void start()}
        />
      )}
    </SettingsSection>
  );
}

type Translate = ReturnType<typeof useGT>;
type Resolve = ReturnType<typeof useMessages>;

/** What a finished run says went wrong, as one line and the rest of it. Null when all is well. */
function problemOf(
  run: UpdateEverythingRun,
  gt: Translate,
  m: Resolve,
): UpdateEverythingProblem | null {
  const servers = updateServersResultText(run.servers, m);
  const problems: UpdateEverythingProblem[] = [
    ...(servers.problem === null ? [] : [{ title: servers.problem, reason: servers.details }]),
    ...(run.providers.failure === null ? [] : [run.providers.failure]),
    ...appProblems(run, gt),
  ];
  const [only, ...others] = problems;
  if (only === undefined) return null;
  if (others.length === 0) return only;
  return {
    title: gt`Some updates did not finish`,
    reason: problems.map(({ title, reason }) => `${title}\n${reason}`).join("\n\n"),
  };
}

function appProblems(run: UpdateEverythingRun, gt: Translate): UpdateEverythingProblem[] {
  const { app } = run;
  if (!appStageNeedsAttention(app)) return [];
  const title = gt`The app was not updated`;
  if (app.status === "permission") {
    return [
      {
        title,
        reason: gt`Allow ${{ product: "T3 Code" }} to install apps in Android's settings, then try again.`,
      },
    ];
  }
  if (app.status === "mismatch") {
    return [
      {
        title,
        reason: gt`The update is not signed by the same key as this app, so Android would refuse it. Nothing was installed.`,
      },
    ];
  }
  if (app.status === "missing") {
    return [
      {
        title,
        reason: gt`The update link expired or the update is no longer on the server. Try again.`,
      },
    ];
  }
  const problems = "problems" in app ? (app.problems ?? []) : [];
  const lines = problems.map((problem) => {
    const server = { server: problem.label };
    if (problem.reason === "no-permission") {
      return gt`${server}: this connection may not update the app.`;
    }
    if (problem.reason === "download") return gt`${server}: the download did not finish.`;
    if (problem.reason === "unreachable") return gt`${server} could not be reached.`;
    if (problem.reason !== "refused") return gt`${server}: the update link expired.`;
    const refusal = problem.refusal as { readonly _tag?: string; readonly reason?: string };
    if (refusal._tag === "EnvironmentAuthorizationError") {
      return gt`${server}: this connection may not update the app.`;
    }
    return refusal.reason === "missing"
      ? gt`${server} has no app update to download.`
      : gt`${server} does not serve the app update.`;
  });
  return [
    {
      title,
      reason:
        app.status === "failed"
          ? app.reason
          : lines.length > 0
            ? lines.join("\n")
            : gt`${{ product: "T3 Code" }} could not find or download an app update. Try again.`,
    },
  ];
}

/** The lines under the button once a run ended. */
function summaryOf(run: UpdateEverythingRun, gt: Translate, m: Resolve): string | undefined {
  const lines = [
    updateServersResultText(run.servers, m).summary,
    run.providers.summary,
    run.app.status === "current" ? gt`The app is up to date.` : null,
    run.app.status === "offline"
      ? gt`The app was not checked: no update server is connected.`
      : null,
    run.app.status === "prompted" ? gt`Confirm the app update in Android's installer.` : null,
    run.app.status === "skipped" ? gt`The app was not updated.` : null,
  ].filter((line) => line !== null);
  return lines.join("\n") || undefined;
}
