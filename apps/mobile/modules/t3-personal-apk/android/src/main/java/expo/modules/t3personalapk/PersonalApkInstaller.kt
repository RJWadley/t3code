package expo.modules.t3personalapk

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.IntentSender
import android.content.pm.PackageInstaller
import android.os.Build
import java.io.File
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException

/** Lets the receiver tell the waiting install call that the system confirmation screen is up. */
object PersonalApkInstallSignals {
  private val pending = ConcurrentHashMap<Int, CompletableFuture<Boolean>>()

  fun expect(sessionId: Int): CompletableFuture<Boolean> =
    CompletableFuture<Boolean>().also { pending[sessionId] = it }

  fun complete(sessionId: Int, prompted: Boolean) {
    pending.remove(sessionId)?.complete(prompted)
  }

  fun forget(sessionId: Int) {
    pending.remove(sessionId)
  }
}

/** Stages an APK in a PackageInstaller session and waits for the user-confirmation prompt to open. */
object PersonalApkInstaller {
  const val ACTION_INSTALL_STATUS = "expo.modules.t3personalapk.INSTALL_STATUS"
  private const val PROMPT_TIMEOUT_SECONDS = 30L
  private const val PREFERENCES = "t3_personal_apk"
  private const val KEY_SESSION_ID = "session_id"
  private const val NO_SESSION = -1

  /** Returns true once the system install confirmation was started. The caller may then delete [apk]. */
  fun commitAndAwaitPrompt(context: Context, apk: File): Boolean {
    val installer = context.packageManager.packageInstaller
    abandonPreviousSession(context, installer)
    val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL).apply {
      setAppPackageName(context.packageName)
      setSize(apk.length())
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
        // Always show the system confirmation, even for an update of an app this app installed.
        setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_REQUIRED)
      }
    }
    val sessionId = installer.createSession(params)
    sessions(context).edit().putInt(KEY_SESSION_ID, sessionId).apply()
    val prompted = PersonalApkInstallSignals.expect(sessionId)
    var shown = false
    try {
      installer.openSession(sessionId).use { session ->
        apk.inputStream().use { input ->
          session.openWrite("base.apk", 0, apk.length()).use { output ->
            input.copyTo(output)
            session.fsync(output)
          }
        }
        session.commit(statusIntentSender(context, sessionId))
      }
      shown = awaitPrompt(prompted)
    } finally {
      PersonalApkInstallSignals.forget(sessionId)
      // A prompt that is showing owns the session; anything else must not linger.
      if (!shown) abandon(installer, sessionId)
    }
    return shown
  }

  private fun awaitPrompt(prompted: CompletableFuture<Boolean>): Boolean =
    try {
      prompted.get(PROMPT_TIMEOUT_SECONDS, TimeUnit.SECONDS)
    } catch (_: TimeoutException) {
      false
    }

  private fun statusIntentSender(context: Context, sessionId: Int): IntentSender {
    // The system adds the status extras, so the intent must be mutable.
    val mutable = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) PendingIntent.FLAG_MUTABLE else 0
    val intent = Intent(context, PersonalApkInstallReceiver::class.java).setAction(ACTION_INSTALL_STATUS)
    return PendingIntent.getBroadcast(context, sessionId, intent, PendingIntent.FLAG_UPDATE_CURRENT or mutable)
      .intentSender
  }

  internal fun sessions(context: Context) = context.getSharedPreferences(PREFERENCES, Context.MODE_PRIVATE)

  /** Abandons only the session this module created last time (e.g. an unanswered prompt), nothing else. */
  internal fun abandonPreviousSession(context: Context, installer: PackageInstaller) {
    val preferences = sessions(context)
    val previous = preferences.getInt(KEY_SESSION_ID, NO_SESSION)
    preferences.edit().remove(KEY_SESSION_ID).apply()
    if (previous != NO_SESSION && installer.getSessionInfo(previous) != null) abandon(installer, previous)
  }

  private fun abandon(installer: PackageInstaller, sessionId: Int) {
    try {
      installer.abandonSession(sessionId)
    } catch (_: SecurityException) {
      // Already committed, finished or abandoned.
    }
  }
}
